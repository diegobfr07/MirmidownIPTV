"""Gerenciador de cache local de miniaturas em SSD (thumbs_cache) com pre-carregamento acumulativo entre sessoes."""

from __future__ import annotations

import hashlib
import io
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import httpx

from app.core.config import USER_AGENT
from app.core.net_guard import (
    UnsafeMediaUrlError,
    build_ssrf_request_hook,
    is_safe_media_fetch_url,
)
from app.core.security import is_safe_http_url
from app.repositories.media_repo import MediaRepository

logger = logging.getLogger("mirmidown.thumb_cache")

MAX_RAW_IMAGE_BYTES = 3 * 1024 * 1024  # 3 MB max por imagem bruta
MAX_THUMB_WIDTH = 320
MAX_THUMB_PIXELS = 25_000_000  # 25 MP limite anti-decompression-bomb
DEFAULT_MAX_DISK_BYTES = 800 * 1024 * 1024  # 800 MB teto de disco no SSD
DEFAULT_WORKERS = 6
DEFAULT_HTTP_TIMEOUT_SECS = 4.0
DEFAULT_BATCH_SIZE = 100
FAILED_COOLDOWN_SECS = 180.0
REJECTED_COOLDOWN_SECS = 1800.0  # 30 min cache negativo para SVG/HTML/bomb/SSRF
MAX_FAILED_CACHE_ENTRIES = 5000
PRUNE_INTERVAL_WRITES = 80


class _RejectedMediaError(ValueError):
    """Erro controlado para payloads rejeitados permanentemente (SVG, HTML, bomb)."""


def _sniff_mime_and_ext(data: bytes, content_type_header: str = "") -> tuple[str, str] | None:
    """Valida magic bytes / content-type de imagem raster real (bloqueia SVG/HTML/XML)."""
    if not data:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("image/png", ".png")
    if data.startswith(b"\xff\xd8\xff"):
        return ("image/jpeg", ".jpg")
    if data.startswith(b"RIFF") and len(data) >= 12 and data[8:12] == b"WEBP":
        return ("image/webp", ".webp")
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return ("image/gif", ".gif")
    head_low = data[:256].lstrip().lower()
    # Rejeita explicitamente SVG / XML / HTML / script / JSON disfarcados antes do fallback de header
    if (
        head_low.startswith((b"<!doctype", b"<html", b"<svg", b"<?xml", b"<script", b"{", b"["))
        or b"<svg" in head_low
        or b"<script" in head_low
    ):
        return None
    ct = (content_type_header or "").split(";")[0].strip().lower()
    if ct == "image/webp":
        return ("image/webp", ".webp")
    if ct == "image/png":
        return ("image/png", ".png")
    if ct in {"image/jpeg", "image/jpg"}:
        return ("image/jpeg", ".jpg")
    if ct == "image/gif":
        return ("image/gif", ".gif")
    return None


def _compress_thumbnail_bytes(
    raw_data: bytes,
    detected_mime: str,
    detected_ext: str,
    *,
    max_width: int = MAX_THUMB_WIDTH,
) -> tuple[bytes, str, str] | None:
    """Redimensiona (<= 320px largura) e comprime em WebP/JPEG via Pillow respeitando limite de 25 MP."""
    if detected_mime == "image/svg+xml":
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw_data)) as img:
            w, h = img.size
            if w <= 0 or h <= 0:
                return None
            if (w * h) > MAX_THUMB_PIXELS:
                logger.debug("Miniatura rejeitada por excesso de pixels: %dx%d", w, h)
                return None
            if detected_mime == "image/gif":
                return (raw_data, detected_mime, detected_ext)

            img.load()
            if w > max_width:
                new_h = max(1, int(round(h * (max_width / float(w)))))
                resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
                img = img.resize((max_width, new_h), resampling)

            has_alpha = img.mode in {"RGBA", "LA"} or (
                img.mode == "P" and "transparency" in img.info
            )
            out = io.BytesIO()
            try:
                target_img = img.convert("RGBA") if has_alpha else img.convert("RGB")
                target_img.save(out, format="WEBP", quality=82, method=4)
                comp = out.getvalue()
                if comp:
                    return (comp, "image/webp", ".webp")
            except Exception:
                out = io.BytesIO()
                if has_alpha:
                    img.convert("RGBA").save(out, format="PNG", optimize=True)
                    comp = out.getvalue()
                    if comp:
                        return (comp, "image/png", ".png")
                else:
                    img.convert("RGB").save(out, format="JPEG", quality=82, optimize=True)
                    comp = out.getvalue()
                    if comp:
                        return (comp, "image/jpeg", ".jpg")
    except Exception as exc:
        if type(exc).__name__ == "DecompressionBombError":
            logger.debug("Miniatura rejeitada por DecompressionBombError: %s", exc)
            return None
        if detected_mime == "image/gif":
            return None
    return (raw_data, detected_mime, detected_ext)


class ThumbCacheService:
    """Cache SSD em %LOCALAPPDATA%\\MirmidownIPTV\\thumbs_cache com pre-carregamento acumulativo e pausa no player."""

    def __init__(
        self,
        cache_dir: Path,
        media_repo: MediaRepository | None = None,
        *,
        is_playback_active: Callable[[], bool] | None = None,
        max_workers: int = DEFAULT_WORKERS,
        timeout_secs: float = DEFAULT_HTTP_TIMEOUT_SECS,
        max_disk_bytes: int = DEFAULT_MAX_DISK_BYTES,
        batch_size: int = DEFAULT_BATCH_SIZE,
        http_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._cache_dir = Path(cache_dir)
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._media_repo = media_repo
        self._is_playback_active = is_playback_active
        self._max_workers = max(1, min(8, int(max_workers)))
        self._timeout_secs = max(0.5, float(timeout_secs))
        self._max_disk_bytes = max(1024 * 1024, int(max_disk_bytes))
        self._batch_size = max(10, int(batch_size))

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._failed_until: dict[str, float] = {}
        self._in_flight: dict[str, threading.Event] = {}
        self._writes_since_prune = 0

        # Fila prioritaria sob demanda (scroll / viewport atual)
        self._priority_cond = threading.Condition()
        self._priority_queue: OrderedDict[str, str] = OrderedDict()

        # Controle do coordenador acumulativo entre sessoes
        self._progressive_source_id: int | None = None
        self._progressive_generation = 0
        self._progressive_thread: threading.Thread | None = None
        self._paused_for_playback = False

        # Metricas observaveis
        self._disk_hits = 0
        self._network_saved = 0
        self._failed_count = 0
        self._pause_ticks = 0

        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(
                connect=min(2.5, self._timeout_secs),
                read=self._timeout_secs,
                write=min(3.0, self._timeout_secs),
                pool=min(3.0, self._timeout_secs),
            ),
            "limits": httpx.Limits(
                max_connections=self._max_workers * 3,
                max_keepalive_connections=self._max_workers * 2,
                keepalive_expiry=20.0,
            ),
            "follow_redirects": True,
            "verify": False,
            "headers": {"User-Agent": USER_AGENT},
            "event_hooks": {
                "request": [build_ssrf_request_hook(resolve_dns=(http_transport is None))],
            },
        }
        if http_transport is not None:
            client_kwargs["transport"] = http_transport
        self._http_client = httpx.Client(**client_kwargs)

        self._priority_executor = ThreadPoolExecutor(
            max_workers=min(4, self._max_workers),
            thread_name_prefix="mirmidown-thumb-hi",
        )
        self._priority_thread = threading.Thread(
            target=self._priority_dispatcher_loop,
            name="mirmidown-thumb-priority",
            daemon=True,
        )
        self._priority_thread.start()

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir

    @property
    def paused_for_playback(self) -> bool:
        return self._paused_for_playback

    @staticmethod
    def url_hash(url: str) -> str:
        return hashlib.sha1(url.strip().encode("utf-8")).hexdigest()

    def _mark_failed_locked(self, clean: str, *, rejected: bool = False) -> None:
        now = time.monotonic()
        self._failed_count += 1
        ttl = REJECTED_COOLDOWN_SECS if rejected else FAILED_COOLDOWN_SECS
        self._failed_until[clean] = now + ttl
        if len(self._failed_until) > MAX_FAILED_CACHE_ENTRIES:
            stale = [u for u, until in self._failed_until.items() if until <= now]
            for u in stale:
                self._failed_until.pop(u, None)

    def find_cached_file(self, url: str) -> Path | None:
        clean = (url or "").strip()
        if not clean.startswith(("http://", "https://")):
            return None
        digest = self.url_hash(clean)
        for ext in (".webp", ".jpg", ".png", ".gif"):
            p = self._cache_dir / f"{digest}{ext}"
            if p.is_file():
                return p
        return None

    def get_cached_bytes(self, url: str) -> tuple[bytes, str] | None:
        """Retorna (bytes, mime) diretamente do SSD se a capa ja estiver em thumbs_cache."""
        path = self.find_cached_file(url)
        if path is None:
            return None
        try:
            data = path.read_bytes()
            if not data or len(data) > MAX_RAW_IMAGE_BYTES:
                return None
            sniffed = _sniff_mime_and_ext(data)
            if sniffed is None:
                return None
            with self._lock:
                self._disk_hits += 1
            return (data, sniffed[0])
        except OSError:
            return None

    def fetch_and_cache(
        self,
        url: str,
        *,
        source_id: int | None = None,
        mark_db: bool = True,
    ) -> tuple[bytes, str] | None:
        """Garante capa no SSD (hit em disco ou download validado + compressao <= 320px) e marca thumb_cached=1."""
        if self._stop_event.is_set() or not url:
            return None
        clean = url.strip()
        if not is_safe_http_url(clean) or not is_safe_media_fetch_url(clean, resolve_dns=False):
            return None

        # 1. Hit instantaneo em SSD
        existing = self.get_cached_bytes(clean)
        if existing is not None:
            if mark_db and self._media_repo is not None:
                try:
                    self._media_repo.mark_thumb_cached_by_url(clean, source_id=source_id)
                except Exception:
                    pass
            return existing

        now = time.monotonic()
        with self._lock:
            if self._failed_until.get(clean, 0.0) > now:
                return None
            wait_evt = self._in_flight.get(clean)
            if wait_evt is not None:
                is_owner = False
            else:
                wait_evt = threading.Event()
                self._in_flight[clean] = wait_evt
                is_owner = True

        if not is_owner:
            wait_evt.wait(timeout=self._timeout_secs + 1.0)
            return self.get_cached_bytes(clean)

        result: tuple[bytes, str] | None = None
        try:
            raw_chunks: list[bytes] = []
            total = 0
            ct_header = ""
            with self._http_client.stream("GET", clean) as resp:
                if resp.status_code != 200:
                    raise httpx.HTTPStatusError("HTTP error", request=resp.request, response=resp)
                ct_header = resp.headers.get("content-type", "")
                cl = resp.headers.get("content-length")
                if cl and cl.isdigit() and int(cl) > MAX_RAW_IMAGE_BYTES:
                    raise ValueError("Imagem excede limite de 3 MB")
                for chunk in resp.iter_bytes(chunk_size=16384):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_RAW_IMAGE_BYTES:
                        raise ValueError("Imagem excede limite de 3 MB")
                    raw_chunks.append(chunk)

            raw_bytes = b"".join(raw_chunks)
            sniffed = _sniff_mime_and_ext(raw_bytes, ct_header)
            if sniffed is None:
                legacy_svg = self._cache_dir / f"{self.url_hash(clean)}.svg"
                if legacy_svg.exists():
                    try:
                        legacy_svg.unlink()
                    except OSError:
                        pass
                raise _RejectedMediaError("Conteudo nao e uma imagem raster valida")

            comp_result = _compress_thumbnail_bytes(
                raw_bytes, sniffed[0], sniffed[1], max_width=MAX_THUMB_WIDTH
            )
            if comp_result is None:
                raise _RejectedMediaError("Imagem rejeitada pelo limite de pixels ou formato")
            comp_bytes, final_mime, final_ext = comp_result
            digest = self.url_hash(clean)
            target_path = self._cache_dir / f"{digest}{final_ext}"
            tmp_path = self._cache_dir / f".{digest}.{threading.get_ident()}.tmp"
            try:
                tmp_path.write_bytes(comp_bytes)
                os.replace(tmp_path, target_path)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass

            if mark_db and self._media_repo is not None:
                try:
                    self._media_repo.mark_thumb_cached_by_url(clean, source_id=source_id)
                except Exception:
                    logger.debug("Falha ao marcar thumb_cached=1 para %s", clean, exc_info=True)

            should_prune = False
            with self._lock:
                self._network_saved += 1
                self._failed_until.pop(clean, None)
                self._writes_since_prune += 1
                if self._writes_since_prune >= PRUNE_INTERVAL_WRITES:
                    self._writes_since_prune = 0
                    should_prune = True

            if should_prune:
                self.prune_if_needed()

            result = (comp_bytes, final_mime)
        except (UnsafeMediaUrlError, _RejectedMediaError):
            with self._lock:
                self._mark_failed_locked(clean, rejected=True)
        except Exception:
            with self._lock:
                self._mark_failed_locked(clean, rejected=False)
        finally:
            with self._lock:
                evt = self._in_flight.pop(clean, None)
            if evt is not None:
                evt.set()

        return result

    def _is_playback_busy(self) -> bool:
        if self._is_playback_active is None:
            return False
        try:
            return bool(self._is_playback_active())
        except Exception:
            return False

    def prefetch_thumbs(self, urls: Iterable[str | None], *, source_id: int | None = None) -> int:
        """Enfileira URLs de alta prioridade (ex.: proximos 60 cards no scroll) sem bloquear a UI."""
        if self._stop_event.is_set():
            return 0
        added = 0
        with self._priority_cond:
            for raw in urls:
                if not raw:
                    continue
                clean = str(raw).strip()
                if not clean.startswith(("http://", "https://")):
                    continue
                if self.find_cached_file(clean) is not None:
                    if self._media_repo is not None:
                        try:
                            self._media_repo.mark_thumb_cached_by_url(clean, source_id=source_id)
                        except Exception:
                            pass
                    continue
                self._priority_queue[clean] = clean
                self._priority_queue.move_to_end(clean)
                added += 1
                while len(self._priority_queue) > 400:
                    self._priority_queue.popitem(last=False)
            if added > 0:
                self._priority_cond.notify_all()
        return added

    def _priority_dispatcher_loop(self) -> None:
        while not self._stop_event.is_set():
            batch: list[str] = []
            with self._priority_cond:
                while not self._stop_event.is_set() and not self._priority_queue:
                    self._priority_cond.wait(timeout=0.5)
                while self._priority_queue and len(batch) < 12:
                    url, _ = self._priority_queue.popitem(last=True)  # LIFO: mais recente primeiro
                    batch.append(url)
            if not batch or self._stop_event.is_set():
                continue
            if self._is_playback_busy():
                # Devolve para fila e aguarda player pausar/parar
                with self._priority_cond:
                    for url in reversed(batch):
                        self._priority_queue[url] = url
                self._paused_for_playback = True
                self._pause_ticks += 1
                self._stop_event.wait(0.4)
                continue
            self._paused_for_playback = False
            futs = [self._priority_executor.submit(self.fetch_and_cache, u) for u in batch]
            for fut in as_completed(futs):
                if self._stop_event.is_set():
                    break
                try:
                    fut.result()
                except Exception:
                    pass

    def start_progressive_preload(
        self,
        source_id: int,
        *,
        priority_urls: Iterable[str | None] | None = None,
    ) -> None:
        """Inicia/retoma o pre-carregamento acumulativo para a fonte ativa (Prioridade 1 -> Prioridade 2 SQLite)."""
        if self._stop_event.is_set() or self._media_repo is None:
            return
        clean_priority: list[str] = []
        if priority_urls:
            seen: set[str] = set()
            for raw in priority_urls:
                if not raw:
                    continue
                u = str(raw).strip()
                if u.startswith(("http://", "https://")) and u not in seen:
                    seen.add(u)
                    clean_priority.append(u)

        with self._lock:
            self._progressive_generation += 1
            gen = self._progressive_generation
            self._progressive_source_id = int(source_id)

        t = threading.Thread(
            target=self._progressive_loop,
            args=(int(source_id), gen, clean_priority),
            name=f"mirmidown-thumb-prog-{source_id}",
            daemon=True,
        )
        self._progressive_thread = t
        t.start()

    def _wait_if_playback_active(self, gen: int) -> bool:
        """Pausa o pre-carregamento enquanto o player estiver tocando. Retorna False se deve encerrar."""
        while not self._stop_event.is_set():
            with self._lock:
                if gen != self._progressive_generation:
                    return False
            if not self._is_playback_busy():
                self._paused_for_playback = False
                return True
            self._paused_for_playback = True
            self._pause_ticks += 1
            self._stop_event.wait(0.35)
        return False

    def _progressive_loop(self, source_id: int, gen: int, priority_urls: list[str]) -> None:
        if self._media_repo is None:
            return
        with ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="mirmidown-thumb-bg") as pool:
            # Prioridade 1: itens da Home + primeiros lotes das abas principais
            if priority_urls:
                for start in range(0, len(priority_urls), self._max_workers * 3):
                    if not self._wait_if_playback_active(gen):
                        return
                    chunk = priority_urls[start : start + self._max_workers * 3]
                    futs = [pool.submit(self.fetch_and_cache, u, source_id=source_id) for u in chunk]
                    for fut in as_completed(futs):
                        if self._stop_event.is_set():
                            return
                        try:
                            fut.result()
                        except Exception:
                            pass

            # Prioridade 2: varredura acumulativa em lotes paginados de 100 itens com thumb_cached = 0
            after_id = 0
            while not self._stop_event.is_set():
                if not self._wait_if_playback_active(gen):
                    return
                try:
                    batch = self._media_repo.list_uncached_thumb_batch(
                        source_id,
                        limit=self._batch_size,
                        after_id=after_id,
                    )
                except Exception:
                    logger.debug("Aviso ao listar lote acumulativo de capas", exc_info=True)
                    return

                if not batch:
                    break

                after_id = batch[-1][0]
                unique_urls: list[str] = []
                seen_batch: set[str] = set()
                for _item_id, url in batch:
                    if url not in seen_batch:
                        seen_batch.add(url)
                        unique_urls.append(url)

                for start in range(0, len(unique_urls), self._max_workers * 2):
                    if not self._wait_if_playback_active(gen):
                        return
                    sub = unique_urls[start : start + self._max_workers * 2]
                    futs = [pool.submit(self.fetch_and_cache, u, source_id=source_id) for u in sub]
                    for fut in as_completed(futs):
                        if self._stop_event.is_set():
                            return
                        try:
                            fut.result()
                        except Exception:
                            pass

        self.prune_if_needed()

    def prune_if_needed(self) -> int:
        """Mantem o cache em disco dentro do limite maximo (padrao 800 MB), removendo os arquivos mais antigos."""
        try:
            entries: list[tuple[float, int, Path]] = []
            total_size = 0
            for p in self._cache_dir.iterdir():
                if not p.is_file() or p.name.startswith("."):
                    continue
                try:
                    st = p.stat()
                    total_size += st.st_size
                    entries.append((st.st_mtime, st.st_size, p))
                except OSError:
                    continue
            if total_size <= self._max_disk_bytes:
                return 0
            entries.sort(key=lambda item: item[0])  # mais antigos primeiro
            target = int(self._max_disk_bytes * 0.90)
            removed = 0
            for _mtime, sz, path in entries:
                if total_size <= target:
                    break
                try:
                    path.unlink()
                    total_size -= sz
                    removed += 1
                except OSError:
                    continue
            return removed
        except OSError:
            return 0

    def clear_cache(self) -> int:
        removed = 0
        with self._lock:
            self._failed_until.clear()
        for p in list(self._cache_dir.glob("*")):
            if p.is_file():
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        if self._media_repo is not None:
            try:
                self._media_repo.reset_thumb_cached_flags()
            except Exception:
                pass
        return removed

    def get_stats(self, source_id: int | None = None) -> dict[str, Any]:
        progress = (
            self._media_repo.count_thumb_cache_progress(source_id)
            if (self._media_repo is not None and source_id is not None)
            else {"total": 0, "cached": 0, "pending": 0}
        )
        with self._lock:
            return {
                "cache_dir": str(self._cache_dir),
                "disk_hits": self._disk_hits,
                "network_saved": self._network_saved,
                "failed_count": self._failed_count,
                "paused_for_playback": self._paused_for_playback,
                "pause_ticks": self._pause_ticks,
                **progress,
            }

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._lock:
            self._progressive_generation += 1
        with self._priority_cond:
            self._priority_queue.clear()
            self._priority_cond.notify_all()
        try:
            self._priority_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        if self._priority_thread.is_alive():
            self._priority_thread.join(timeout=1.5)
        if self._progressive_thread is not None and self._progressive_thread.is_alive():
            self._progressive_thread.join(timeout=1.5)
        try:
            self._http_client.close()
        except Exception:
            pass
