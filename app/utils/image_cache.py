"""Cache assincrono de miniaturas em Python puro com fila prioritaria (alta LIFO / baixa background), HTTPX persistente e LRU."""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable
from pathlib import Path

import httpx

from app.core.config import USER_AGENT
from app.core.net_guard import (
    ALLOWED_RASTER_MIME_TYPES,
    UnsafeMediaUrlError,
    build_ssrf_request_hook,
    is_safe_media_fetch_url,
)
from app.core.security import is_safe_http_url

logger = logging.getLogger("mirmidown.image_cache")

MAX_MEMORY_ITEMS = 400
MAX_MEMORY_BYTES = 48 * 1024 * 1024  # 48 MiB teto de miniaturas em RAM
MAX_IMAGE_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_WORKERS = 6
MAX_LOW_QUEUE_SIZE = 2500
FAILED_URL_COOLDOWN_SECONDS = 120.0
REJECTED_URL_COOLDOWN_SECONDS = 1800.0  # 30 min cache negativo para SVG/HTML/SSRF
MAX_FAILED_CACHE_ENTRIES = 5000


def _sniff_content_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    if data.startswith(b"RIFF") and len(data) >= 12 and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def _looks_like_markup_or_text(data: bytes) -> bool:
    head = data[:256].lstrip().lower()
    return (
        head.startswith((b"<!doctype", b"<html", b"<svg", b"<?xml", b"<script", b"{", b"["))
        or b"<svg" in head
        or b"<script" in head
    )


class ImageCache:
    """Cache de miniaturas em memoria LRU + disco com pool HTTPX persistente (<=4 workers) e fila prioritaria."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        max_memory_items: int = MAX_MEMORY_ITEMS,
        max_memory_bytes: int = MAX_MEMORY_BYTES,
        max_workers: int = DEFAULT_MAX_WORKERS,
        http_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._cache_dir = Path(cache_dir)
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._max_memory_items = max(1, int(max_memory_items))
        self._max_memory_bytes = max(1024 * 1024, int(max_memory_bytes))
        self._max_workers = max(1, min(8, int(max_workers)))

        self._cond = threading.Condition()
        self._memory: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
        self._memory_bytes: int = 0
        self._high_queue: OrderedDict[str, str] = OrderedDict()
        self._low_queue: OrderedDict[str, str] = OrderedDict()
        self._in_flight: dict[str, threading.Event] = {}
        self._failed_until: dict[str, float] = {}
        self._stop_event = threading.Event()
        self._http_transport = http_transport

        client_kwargs: dict[str, object] = {
            "timeout": httpx.Timeout(connect=3.0, read=5.0, write=3.0, pool=3.0),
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
        self._http_client = httpx.Client(**client_kwargs)  # type: ignore[arg-type]

        self._memory_hits = 0
        self._disk_hits = 0
        self._network_loads = 0
        self._failed_loads = 0
        self._ssd_cache: object | None = None

        self._workers: list[threading.Thread] = []
        for idx in range(self._max_workers):
            t = threading.Thread(
                target=self._worker_loop,
                name=f"mirmidown2-img-{idx + 1}",
                daemon=True,
            )
            t.start()
            self._workers.append(t)

    @property
    def memory_size(self) -> int:
        with self._cond:
            return len(self._memory)

    @property
    def memory_bytes(self) -> int:
        with self._cond:
            return self._memory_bytes

    @property
    def memory_hits(self) -> int:
        return self._memory_hits

    @property
    def disk_hits(self) -> int:
        return self._disk_hits

    @property
    def network_loads(self) -> int:
        return self._network_loads

    @property
    def failed_loads(self) -> int:
        return self._failed_loads

    def attach_ssd_cache(self, ssd_cache: object | None) -> None:
        """Conecta o ThumbCacheService em SSD (%LOCALAPPDATA%\\MirmidownIPTV\\thumbs_cache) para hits instantaneos."""
        self._ssd_cache = ssd_cache

    def _disk_path(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self._cache_dir / f"{digest}.img"

    def _put_memory_locked(self, url: str, data: bytes, mime: str) -> None:
        prev = self._memory.get(url)
        if prev is not None:
            self._memory_bytes = max(0, self._memory_bytes - len(prev[0]))
        self._memory[url] = (data, mime)
        self._memory_bytes += len(data)
        self._memory.move_to_end(url)
        while len(self._memory) > self._max_memory_items or (
            self._memory_bytes > self._max_memory_bytes and len(self._memory) > 1
        ):
            _, (evicted_data, _) = self._memory.popitem(last=False)
            self._memory_bytes = max(0, self._memory_bytes - len(evicted_data))

    def trim_memory_cache(self, keep_ratio: float = 0.25) -> int:
        """Libera itens mais antigos da RAM sob pressao de memoria sem afetar o cache SSD."""
        ratio = max(0.0, min(1.0, float(keep_ratio)))
        evicted = 0
        now = time.monotonic()
        with self._cond:
            target = int(len(self._memory) * ratio)
            while len(self._memory) > target:
                _, (evicted_data, _) = self._memory.popitem(last=False)
                self._memory_bytes = max(0, self._memory_bytes - len(evicted_data))
                evicted += 1
            stale_failed = [u for u, until in self._failed_until.items() if until <= now]
            for u in stale_failed:
                self._failed_until.pop(u, None)
        return evicted

    def _mark_failed_locked(self, url: str, *, rejected: bool = False) -> None:
        now = time.monotonic()
        self._failed_loads += 1
        ttl = REJECTED_URL_COOLDOWN_SECONDS if rejected else FAILED_URL_COOLDOWN_SECONDS
        self._failed_until[url] = now + ttl
        if len(self._failed_until) > MAX_FAILED_CACHE_ENTRIES:
            stale = [u for u, until in self._failed_until.items() if until <= now]
            for u in stale:
                self._failed_until.pop(u, None)

    def fetch_bytes(self, url: str | None, *, timeout_secs: float = 6.0) -> tuple[bytes, str] | None:
        """Retorna (bytes, mime) da miniatura via LRU -> disco -> fila prioritaria (LIFO) para o servidor local."""
        if self._stop_event.is_set() or not url:
            return None
        clean = url.strip()
        if not is_safe_http_url(clean) or not is_safe_media_fetch_url(clean, resolve_dns=False):
            return None

        # 1. Hit instantaneo em memoria LRU ou cache negativo
        now = time.monotonic()
        with self._cond:
            cached = self._memory.get(clean)
            if cached is not None:
                self._memory_hits += 1
                self._memory.move_to_end(clean)
                return cached
            if self._failed_until.get(clean, 0.0) > now:
                return None

        # 1b. Hit instantaneo no cache SSD otimizado (thumbs_cache)
        ssd = self._ssd_cache
        if ssd is not None and hasattr(ssd, "get_cached_bytes"):
            ssd_hit = ssd.get_cached_bytes(clean)  # type: ignore[attr-defined]
            if ssd_hit is not None:
                data, mime = ssd_hit
                with self._cond:
                    self._disk_hits += 1
                    self._put_memory_locked(clean, data, mime)
                return (data, mime)

        # 2. Hit rapido em disco local (cache legado)
        disk_path = self._disk_path(clean)
        if disk_path.exists():
            try:
                data = disk_path.read_bytes()
                if data and len(data) <= MAX_IMAGE_BYTES:
                    mime = _sniff_content_type(data)
                    if mime != "application/octet-stream":
                        with self._cond:
                            self._disk_hits += 1
                            self._put_memory_locked(clean, data, mime)
                        return (data, mime)
                # Remove arquivo legado invalido (ex.: SVG antigo) e aplica cache negativo
                try:
                    disk_path.unlink()
                except OSError:
                    pass
                with self._cond:
                    self._mark_failed_locked(clean, rejected=True)
                return None
            except OSError:
                pass

        # 3. Enfileira em ALTA prioridade (LIFO) e aguarda conclusao do worker
        now = time.monotonic()
        with self._cond:
            if self._failed_until.get(clean, 0.0) > now:
                return None

            evt = self._in_flight.get(clean)
            if evt is None:
                evt = threading.Event()
                self._in_flight[clean] = evt
                self._low_queue.pop(clean, None)
                self._high_queue[clean] = clean
                self._high_queue.move_to_end(clean)
                self._cond.notify()

        evt.wait(timeout=max(0.5, float(timeout_secs)))

        with self._cond:
            cached = self._memory.get(clean)
            if cached is not None:
                return cached
        if disk_path.exists():
            try:
                data = disk_path.read_bytes()
                mime = _sniff_content_type(data)
                if data and mime != "application/octet-stream":
                    return (data, mime)
            except OSError:
                pass
        return None

    def demote_pending_to_background(self) -> int:
        moved = 0
        with self._cond:
            while self._high_queue:
                url, _ = self._high_queue.popitem(last=False)
                if url not in self._low_queue and len(self._low_queue) < MAX_LOW_QUEUE_SIZE:
                    self._low_queue[url] = url
                    moved += 1
        return moved

    def preload_batch(
        self,
        urls: Iterable[str | None | tuple[str | None, tuple[int, int]]],
        *,
        timeout_secs: float = 5.5,
        on_progress: object | None = None,
    ) -> dict[str, int]:
        """Pre-carrega em paralelo um lote prioritario de miniaturas em disco + LRU durante o splash de abertura."""
        if self._stop_event.is_set():
            return {"requested": 0, "completed": 0, "cached": 0}

        clean_urls: list[str] = []
        seen: set[str] = set()
        now = time.monotonic()
        for raw in urls:
            raw_url = raw[0] if isinstance(raw, tuple) else raw
            if not raw_url:
                continue
            clean = raw_url.strip()
            if not is_safe_http_url(clean) or not is_safe_media_fetch_url(clean, resolve_dns=False) or clean in seen:
                continue
            seen.add(clean)
            clean_urls.append(clean)

        total = len(clean_urls)
        if total == 0:
            return {"requested": 0, "completed": 0, "cached": 0}

        wait_events: list[tuple[str, threading.Event]] = []
        already_done = 0

        for url in clean_urls:
            with self._cond:
                if url in self._memory:
                    already_done += 1
                    continue
                if self._failed_until.get(url, 0.0) > now:
                    already_done += 1
                    continue

            ssd = self._ssd_cache
            if ssd is not None and hasattr(ssd, "get_cached_bytes"):
                ssd_hit = ssd.get_cached_bytes(url)  # type: ignore[attr-defined]
                if ssd_hit is not None:
                    data, mime = ssd_hit
                    with self._cond:
                        self._disk_hits += 1
                        self._put_memory_locked(url, data, mime)
                    already_done += 1
                    continue

            disk_path = self._disk_path(url)
            if disk_path.exists():
                try:
                    data = disk_path.read_bytes()
                    mime = _sniff_content_type(data)
                    if data and len(data) <= MAX_IMAGE_BYTES and mime != "application/octet-stream":
                        with self._cond:
                            self._disk_hits += 1
                            self._put_memory_locked(url, data, mime)
                        already_done += 1
                        continue
                except OSError:
                    pass

            with self._cond:
                evt = self._in_flight.get(url)
                if evt is None:
                    evt = threading.Event()
                    self._in_flight[url] = evt
                    self._low_queue.pop(url, None)
                    self._high_queue[url] = url
                    self._high_queue.move_to_end(url)
                wait_events.append((url, evt))

        if wait_events:
            with self._cond:
                self._cond.notify_all()

        if callable(on_progress):
            try:
                on_progress(already_done, total)
            except Exception:
                pass

        deadline = time.monotonic() + max(0.2, float(timeout_secs))
        completed_new = 0
        pending = list(wait_events)
        while pending and time.monotonic() < deadline and not self._stop_event.is_set():
            still_pending: list[tuple[str, threading.Event]] = []
            for url, evt in pending:
                if evt.is_set():
                    completed_new += 1
                else:
                    still_pending.append((url, evt))
            pending = still_pending
            if callable(on_progress):
                try:
                    on_progress(already_done + completed_new, total)
                except Exception:
                    pass
            if pending:
                time.sleep(0.06)

        with self._cond:
            cached_count = sum(1 for u in clean_urls if u in self._memory)
        return {
            "requested": total,
            "completed": already_done + completed_new,
            "cached": cached_count,
        }

    def enqueue_background_urls(
        self,
        urls: Iterable[str | None | tuple[str | None, tuple[int, int]]],
    ) -> int:
        """Enfileira miniaturas em BAIXA prioridade para aquecimento continuo em disco + memoria LRU."""
        if self._stop_event.is_set():
            return 0
        now = time.monotonic()
        queued = 0
        ssd = self._ssd_cache
        with self._cond:
            for raw in urls:
                if len(self._low_queue) >= MAX_LOW_QUEUE_SIZE:
                    break
                raw_url = raw[0] if isinstance(raw, tuple) else raw
                if not raw_url:
                    continue
                clean = raw_url.strip()
                if not is_safe_http_url(clean) or not is_safe_media_fetch_url(clean, resolve_dns=False):
                    continue
                if clean in self._memory or clean in self._high_queue or clean in self._low_queue:
                    continue
                if self._failed_until.get(clean, 0.0) > now:
                    continue
                if ssd is not None and hasattr(ssd, "find_cached_file") and ssd.find_cached_file(clean) is not None:  # type: ignore[attr-defined]
                    continue
                if self._disk_path(clean).exists():
                    continue
                self._low_queue[clean] = clean
                queued += 1
            if queued > 0:
                self._cond.notify_all()
        return queued

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._cond:
                while not self._stop_event.is_set() and not self._high_queue and not self._low_queue:
                    self._cond.wait(timeout=0.5)
                if self._stop_event.is_set():
                    break
                if self._high_queue:
                    url, _ = self._high_queue.popitem(last=True)
                    is_high = True
                elif self._low_queue:
                    url, _ = self._low_queue.popitem(last=False)
                    is_high = False
                else:
                    continue
                evt = self._in_flight.get(url)
                if evt is None:
                    evt = threading.Event()
                    self._in_flight[url] = evt

            try:
                self._download_to_cache(url, put_memory=is_high)
            except UnsafeMediaUrlError:
                with self._cond:
                    self._mark_failed_locked(url, rejected=True)
            except Exception:
                with self._cond:
                    self._mark_failed_locked(url, rejected=False)
            finally:
                with self._cond:
                    ev = self._in_flight.pop(url, None)
                    if ev is not None:
                        ev.set()
                    if not self._high_queue and not self._low_queue and not self._in_flight:
                        self._cond.notify_all()

    def _download_to_cache(self, url: str, *, put_memory: bool) -> None:
        if not is_safe_media_fetch_url(url, resolve_dns=False):
            with self._cond:
                self._mark_failed_locked(url, rejected=True)
            return

        ssd = self._ssd_cache
        if ssd is not None and hasattr(ssd, "fetch_and_cache"):
            was_cached = hasattr(ssd, "find_cached_file") and ssd.find_cached_file(url) is not None  # type: ignore[attr-defined]
            ssd_res = ssd.fetch_and_cache(url)  # type: ignore[attr-defined]
            if ssd_res is not None:
                data, mime = ssd_res
                with self._cond:
                    if was_cached:
                        self._disk_hits += 1
                    else:
                        self._network_loads += 1
                    if put_memory or len(self._memory) < self._max_memory_items:
                        self._put_memory_locked(url, data, mime)
                return
            with self._cond:
                self._mark_failed_locked(url, rejected=False)
            return

        disk_path = self._disk_path(url)
        if disk_path.exists():
            try:
                data = disk_path.read_bytes()
                mime = _sniff_content_type(data)
                if data and mime != "application/octet-stream":
                    with self._cond:
                        self._disk_hits += 1
                        if put_memory or len(self._memory) < self._max_memory_items:
                            self._put_memory_locked(url, data, mime)
                    return
                try:
                    disk_path.unlink()
                except OSError:
                    pass
                with self._cond:
                    self._mark_failed_locked(url, rejected=True)
                return
            except OSError:
                pass

        try:
            resp = self._http_client.get(url)
        except UnsafeMediaUrlError:
            with self._cond:
                self._mark_failed_locked(url, rejected=True)
            return
        if resp.status_code != 200:
            with self._cond:
                self._mark_failed_locked(url, rejected=False)
            return

        data = resp.content
        if not data or len(data) > MAX_IMAGE_BYTES:
            with self._cond:
                self._mark_failed_locked(url, rejected=False)
            return

        if _looks_like_markup_or_text(data):
            with self._cond:
                self._mark_failed_locked(url, rejected=True)
            return

        mime = _sniff_content_type(data)
        if mime == "application/octet-stream":
            ct = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            if ct == "image/jpg":
                ct = "image/jpeg"
            if ct in ALLOWED_RASTER_MIME_TYPES:
                mime = ct
            else:
                with self._cond:
                    self._mark_failed_locked(url, rejected=True)
                return

        try:
            disk_path.parent.mkdir(parents=True, exist_ok=True)
            disk_path.write_bytes(data)
        except OSError:
            pass

        with self._cond:
            self._network_loads += 1
            if put_memory or len(self._memory) < self._max_memory_items:
                self._put_memory_locked(url, data, mime)

    def wait_for_idle(self, timeout_ms: int = 2000) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_ms / 1000.0)
        with self._cond:
            while self._high_queue or self._low_queue or self._in_flight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def clear_cache(self) -> int:
        with self._cond:
            self._memory.clear()
            self._memory_bytes = 0
            self._high_queue.clear()
            self._low_queue.clear()
            self._failed_until.clear()
        removed = 0
        if self._cache_dir.exists():
            for path in self._cache_dir.glob("*.img"):
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
        if self._ssd_cache is not None and hasattr(self._ssd_cache, "clear_cache"):
            try:
                removed += int(self._ssd_cache.clear_cache())  # type: ignore[attr-defined]
            except Exception:
                pass
        return removed

    def shutdown(self, timeout_ms: int = 1500) -> None:
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        with self._cond:
            self._high_queue.clear()
            self._low_queue.clear()
            for ev in self._in_flight.values():
                ev.set()
            self._cond.notify_all()
        per_worker = max(0.05, (timeout_ms / 1000.0) / max(1, len(self._workers)))
        for worker in self._workers:
            worker.join(timeout=per_worker)
        try:
            self._http_client.close()
        except Exception:
            pass
