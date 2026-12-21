"""Gerenciador real de downloads VOD assincronos via httpx com fila, pausa/retomada Range e limpeza (Python puro)."""

from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.config import (
    ALLOWED_DOWNLOAD_CONCURRENT,
    ALLOWED_DOWNLOAD_SPEED_LIMITS_MBS,
    DEFAULT_DOWNLOAD_MAX_CONCURRENT,
    DEFAULT_DOWNLOAD_SPEED_LIMIT_MBS,
    USER_AGENT,
    get_default_downloads_dir,
    normalize_download_max_concurrent,
    normalize_download_speed_limit_mbs,
)
from app.core.credentials import extract_credentials_from_url, resolve_playable_url
from app.core.security import resolve_safe_path, sanitize_safe_filename, validate_http_url
from app.core.database import Database
from app.models.entities import DownloadTask, MediaItem, SourceProfile
from app.repositories.library_repo import LibraryRepository
from app.utils.event_signal import EventSignal

logger = logging.getLogger("mirmidown.downloads")

MEDIA_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".ts", ".m4v"}
ACTIVE_OR_DONE_STATUSES = {"queued", "downloading", "paused", "completed"}
_STATUS_PRIORITY: dict[str, int] = {
    "paused": 1,
    "queued": 2,
    "downloading": 3,
    "completed": 4,
}
CHUNK_SIZE_BYTES = 512 * 1024  # 512 KiB streaming direto para disco (baixo uso fixo de RAM)
DB_PROGRESS_FLUSH_INTERVAL_SECS = 0.45  # Throttle de gravacao no SQLite (~450ms) sem commit por chunk
MAX_CONCURRENT_DOWNLOADS = DEFAULT_DOWNLOAD_MAX_CONCURRENT  # Padrao: 0 (Ilimitado)
_INVALID_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_DUP_SUFFIX_RE = re.compile(r"\s*\(\d+\)\s*$")
_SEASON_EP_GAP_RE = re.compile(r"\b([st]\d{1,2})[\s._\-]+(e\d{1,3})\b", re.IGNORECASE)
_NORM_SEP_RE = re.compile(r"[^\w]+", re.UNICODE)


@dataclass
class LocalMediaFile:
    name: str
    path: Path
    size_bytes: int


@dataclass
class EnqueueDownloadResult:
    """Resultado estruturado de enfileiramento com protecao contra duplicidade."""

    task: DownloadTask | None
    already_exists: bool
    status: str
    progress_pct: float
    message: str
    destination_path: str = ""


def normalize_download_title(title_or_filename: str) -> str:
    """Normaliza titulo ou nome de arquivo para deduplicacao entre listas diferentes.

    Ex.: '9mm: São Paulo S01 E01' e '9mm_ Sao Paulo S01E01.mp4' -> '9mm sao paulo s01e01'.
    """
    raw = (title_or_filename or "").strip()
    if not raw:
        return ""
    # Remove .part e extensao de midia conhecida
    if raw.lower().endswith(".part"):
        raw = raw[:-5]
    p = Path(raw)
    if p.suffix.lower() in MEDIA_EXTENSIONS:
        raw = raw[: -len(p.suffix)]
    raw = _DUP_SUFFIX_RE.sub("", raw).strip()
    # Remove acentos e normaliza caixa
    nfkd = unicodedata.normalize("NFKD", raw)
    ascii_like = "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()
    # Unifica 's01 e01' / 's01-e01' -> 's01e01'
    ascii_like = _SEASON_EP_GAP_RE.sub(r"\1\2", ascii_like)
    # Substitui pontuacao/underscores por espaco unico
    ascii_like = ascii_like.replace("_", " ")
    ascii_like = _NORM_SEP_RE.sub(" ", ascii_like)
    return re.sub(r"\s+", " ", ascii_like).strip()


class _WorkerControl:
    def __init__(self) -> None:
        self.pause_event = threading.Event()
        self.cancel_event = threading.Event()
        self.thread: threading.Thread | None = None


class _GlobalSpeedLimiter:
    """Token-bucket global thread-safe (MB/s = 1024*1024 B/s) com bypass zero-overhead quando Ilimitado (0)."""

    def __init__(self, limit_mbs: int = DEFAULT_DOWNLOAD_SPEED_LIMIT_MBS) -> None:
        self._cond = threading.Condition()
        self._limit_mbs: int = 0
        self._rate_bps: float = 0.0
        self._tokens: float = 0.0
        self._last_refill: float = time.monotonic()
        self.set_limit_mbs(limit_mbs)

    @property
    def limit_mbs(self) -> int:
        return self._limit_mbs

    @property
    def rate_bps(self) -> float:
        return self._rate_bps

    def set_limit_mbs(self, limit_mbs: int) -> None:
        clean = max(0, int(limit_mbs))
        with self._cond:
            self._limit_mbs = clean
            self._rate_bps = float(clean * 1024 * 1024) if clean > 0 else 0.0
            self._last_refill = time.monotonic()
            if self._rate_bps > 0.0:
                self._tokens = min(float(CHUNK_SIZE_BYTES), self._rate_bps * 0.1)
            else:
                self._tokens = 0.0
            self._cond.notify_all()

    def wake_all(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def consume(
        self,
        nbytes: int,
        *,
        pause_event: threading.Event,
        cancel_event: threading.Event,
        is_shutting_down: Any,
    ) -> bool:
        """Consome nbytes do balde global. Retorna False se pausado/cancelado/encerrado durante espera."""
        # Bypass direto e completo quando Ilimitado (0): zero lock, zero sleep
        if self._rate_bps <= 0.0 or nbytes <= 0:
            return True

        needed = float(nbytes)
        with self._cond:
            while True:
                if cancel_event.is_set() or pause_event.is_set() or is_shutting_down():
                    return False
                rate = self._rate_bps
                if rate <= 0.0:
                    return True

                now = time.monotonic()
                dt = max(0.0, now - self._last_refill)
                if dt > 0.0:
                    capacity = max(float(CHUNK_SIZE_BYTES), rate * 0.25)
                    self._tokens = min(capacity, self._tokens + dt * rate)
                    self._last_refill = now

                if self._tokens >= needed:
                    self._tokens -= needed
                    return True

                deficit = needed - self._tokens
                wait_secs = min(0.05, max(0.002, deficit / rate))
                self._cond.wait(timeout=wait_secs)


def sanitize_filename(title: str, url: str) -> str:
    """Gera nome de arquivo seguro no Windows preservando extensao de midia valida e bloqueando path traversal."""
    parsed = urlparse(url)
    url_ext = Path(parsed.path).suffix.lower()
    ext = url_ext if url_ext in MEDIA_EXTENSIONS else ".mp4"

    base = _INVALID_WIN_CHARS_RE.sub("_", (title or "video").strip())
    base = sanitize_safe_filename(base, fallback="video", max_len=120)
    if base.lower().endswith(ext):
        return base
    return f"{base}{ext}"


def _unique_destination(folder: Path, filename: str) -> Path:
    safe_name = sanitize_safe_filename(filename, fallback="video.mp4", max_len=132)
    candidate = resolve_safe_path(folder, safe_name)
    if not candidate.exists() and not candidate.with_name(candidate.name + ".part").exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        alt = resolve_safe_path(folder, f"{stem} ({counter}){suffix}")
        if not alt.exists() and not alt.with_name(alt.name + ".part").exists():
            return alt
        counter += 1


def _parse_content_range_total(header_val: str | None) -> int | None:
    if not header_val or "/" not in header_val:
        return None
    total_part = header_val.rsplit("/", 1)[-1].strip()
    if total_part.isdigit():
        return int(total_part)
    return None


class DownloadService:
    """Gerencia fila de downloads assincronos em streaming, pausa/retomada Range e biblioteca local."""

    def __init__(
        self,
        db: Database,
        library_repo: LibraryRepository,
        *,
        http_transport: httpx.BaseTransport | None = None,
        max_concurrent: int | None = None,
        speed_limit_mbs: int | None = None,
    ) -> None:
        self._db = db
        self._library_repo = library_repo
        self._http_transport = http_transport

        if max_concurrent is None:
            saved_conc = self._library_repo.get_setting(
                "download_max_concurrent",
                str(DEFAULT_DOWNLOAD_MAX_CONCURRENT),
            )
            self._max_concurrent = normalize_download_max_concurrent(saved_conc)
        else:
            self._max_concurrent = normalize_download_max_concurrent(max_concurrent)

        if speed_limit_mbs is None:
            saved_speed = self._library_repo.get_setting(
                "download_speed_limit_mbs",
                str(DEFAULT_DOWNLOAD_SPEED_LIMIT_MBS),
            )
            init_speed = normalize_download_speed_limit_mbs(saved_speed)
        else:
            init_speed = normalize_download_speed_limit_mbs(speed_limit_mbs)

        self._speed_limiter = _GlobalSpeedLimiter(init_speed)

        self.tasks_changed = EventSignal()
        self.task_progress = EventSignal()

        self._lock = threading.RLock()
        self._enqueue_lock = threading.Lock()
        self._active_controls: dict[int, _WorkerControl] = {}
        self._runtime_urls: dict[int, str] = {}
        self._live_bytes: dict[int, int] = {}
        self._live_total: dict[int, int] = {}
        self._speeds: dict[int, float] = {}
        self._errors: dict[int, str] = {}
        self._shutting_down = False

        with self._db.transaction() as conn:
            conn.execute("UPDATE downloads SET status = 'paused' WHERE status = 'downloading'")

    def get_max_concurrent(self) -> int:
        with self._lock:
            return int(self._max_concurrent)

    def set_max_concurrent(self, value: int, *, persist: bool = True) -> int:
        try:
            clean = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("Valor inválido para downloads simultâneos.") from exc
        if clean not in ALLOWED_DOWNLOAD_CONCURRENT:
            raise ValueError(
                f"Downloads simultâneos deve ser um dos valores permitidos: {ALLOWED_DOWNLOAD_CONCURRENT}."
            )
        with self._lock:
            self._max_concurrent = clean
        if persist:
            self._library_repo.set_setting("download_max_concurrent", str(clean))
        # Aplica imediatamente: se aumentou o limite ou mudou para Ilimitado (0), dispara itens na fila na hora
        self._schedule_next()
        return clean

    def get_speed_limit_mbs(self) -> int:
        return int(self._speed_limiter.limit_mbs)

    def set_speed_limit_mbs(self, value: int, *, persist: bool = True) -> int:
        try:
            clean = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("Valor inválido para limite de velocidade.") from exc
        if clean not in ALLOWED_DOWNLOAD_SPEED_LIMITS_MBS:
            raise ValueError(
                "Limite de velocidade deve ser 0 (Ilimitado) ou múltiplo de 10 entre 10 e 100 MB/s."
            )
        self._speed_limiter.set_limit_mbs(clean)
        if persist:
            self._library_repo.set_setting("download_speed_limit_mbs", str(clean))
        return clean

    def get_download_settings(self) -> dict[str, int]:
        return {
            "max_concurrent": self.get_max_concurrent(),
            "speed_limit_mbs": self.get_speed_limit_mbs(),
        }

    def get_total_active_speed(self) -> tuple[float, int]:
        with self._lock:
            active_ids = list(self._active_controls.keys())
            total_bps = sum(max(0.0, float(self._speeds.get(tid, 0.0))) for tid in active_ids)
            return (total_bps, len(active_ids))

    def get_downloads_dir(self) -> Path:
        configured = self._library_repo.get_setting("downloads_dir", "").strip()
        return Path(configured) if configured else get_default_downloads_dir()

    def set_downloads_dir(self, path: str | Path) -> Path:
        target = Path(path)
        target.mkdir(parents=True, exist_ok=True)
        self._library_repo.set_setting("downloads_dir", str(target))
        return target

    def list_local_files(self) -> list[LocalMediaFile]:
        folder = self.get_downloads_dir()
        if not folder.exists() or not folder.is_dir():
            return []
        files: list[LocalMediaFile] = []
        for entry in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_file() and entry.suffix.lower() in MEDIA_EXTENSIONS:
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                files.append(LocalMediaFile(name=entry.name, path=entry, size_bytes=size))
        return files

    def count_active_tasks(self) -> int:
        row = self._db.query_one(
            "SELECT COUNT(*) AS cnt FROM downloads WHERE status IN ('downloading', 'queued')"
        )
        return int(row["cnt"]) if row else 0

    def list_tasks(self) -> list[DownloadTask]:
        rows = self._db.query_all("SELECT * FROM downloads ORDER BY id DESC")
        with self._lock:
            out: list[DownloadTask] = []
            for r in rows:
                tid = int(r["id"])
                status = str(r["status"])
                db_bytes = int(r["bytes_downloaded"] or 0)
                db_total = int(r["total_bytes"] or 0)
                if status == "downloading":
                    live_bytes = max(db_bytes, int(self._live_bytes.get(tid, db_bytes)))
                    live_total = max(db_total, int(self._live_total.get(tid, db_total)))
                else:
                    live_bytes = db_bytes
                    live_total = db_total
                out.append(
                    DownloadTask(
                        id=tid,
                        media_item_id=r["media_item_id"],
                        title=r["title"],
                        source_url=r["source_url"],
                        destination_path=r["destination_path"],
                        status=status,
                        bytes_downloaded=live_bytes,
                        total_bytes=live_total,
                        speed_bps=float(self._speeds.get(tid, 0.0)),
                        error_message=self._errors.get(tid),
                        created_at=r["created_at"],
                    )
                )
            return out

    def get_task(self, task_id: int) -> DownloadTask | None:
        row = self._db.query_one("SELECT * FROM downloads WHERE id = ?", (task_id,))
        if not row:
            return None
        with self._lock:
            status = str(row["status"])
            db_bytes = int(row["bytes_downloaded"] or 0)
            db_total = int(row["total_bytes"] or 0)
            if status == "downloading":
                live_bytes = max(db_bytes, int(self._live_bytes.get(task_id, db_bytes)))
                live_total = max(db_total, int(self._live_total.get(task_id, db_total)))
            else:
                live_bytes = db_bytes
                live_total = db_total
            return DownloadTask(
                id=int(row["id"]),
                media_item_id=row["media_item_id"],
                title=row["title"],
                source_url=row["source_url"],
                destination_path=row["destination_path"],
                status=status,
                bytes_downloaded=live_bytes,
                total_bytes=live_total,
                speed_bps=float(self._speeds.get(task_id, 0.0)),
                error_message=self._errors.get(task_id),
                created_at=row["created_at"],
            )

    @staticmethod
    def _task_progress_pct(task: DownloadTask) -> float:
        if task.status == "completed":
            return 100.0
        if task.total_bytes > 0:
            return round(min(100.0, max(0.0, (task.bytes_downloaded / task.total_bytes) * 100.0)), 1)
        return 0.0

    @staticmethod
    def _is_existing_nonempty_file(path: Path) -> bool:
        try:
            return path.exists() and path.is_file() and path.stat().st_size > 0
        except OSError:
            return False

    def _find_existing_download_unlocked(
        self,
        *,
        item_id: int | None,
        title: str,
        sanitized_url: str | None = None,
        dest_filename: str | None = None,
    ) -> EnqueueDownloadResult | None:
        """Verifica duplicidade em camadas: (1) item_id/URL, (2) titulo/arquivo normalizado no DB, (3) arquivo no disco."""
        norm_title = normalize_download_title(title)
        norm_dest_name = normalize_download_title(dest_filename or "")
        dest_low = (dest_filename or "").strip().lower()
        url_clean = (sanitized_url or "").strip()

        tasks = self.list_tasks()
        matched_task: DownloadTask | None = None
        matched_prio = -1

        for t in tasks:
            if t.status not in ACTIVE_OR_DONE_STATUSES:
                continue
            # Para registros 'completed', confirma se o arquivo ainda existe nao vazio no disco
            if t.status == "completed" and not self._is_existing_nonempty_file(Path(t.destination_path)):
                continue

            is_match = False
            # Camada 1: item_id ou URL sanitizada
            if item_id is not None and t.media_item_id is not None and int(t.media_item_id) == int(item_id):
                is_match = True
            elif url_clean and t.source_url and t.source_url.strip() == url_clean:
                is_match = True
            # Camada 2: mesmo nome de destino ou titulo normalizado entre listas diferentes
            elif dest_low and Path(t.destination_path).name.lower() == dest_low:
                is_match = True
            elif norm_title and (
                normalize_download_title(t.title) == norm_title
                or normalize_download_title(Path(t.destination_path).name) == norm_title
            ):
                is_match = True
            elif norm_dest_name and normalize_download_title(Path(t.destination_path).name) == norm_dest_name:
                is_match = True

            if is_match:
                prio = _STATUS_PRIORITY.get(t.status, 0)
                if prio > matched_prio:
                    matched_prio = prio
                    matched_task = t

        if matched_task is not None:
            pct = self._task_progress_pct(matched_task)
            if matched_task.status == "completed":
                msg = "Este arquivo já foi baixado."
            else:
                msg = "Este download já está em andamento."
            return EnqueueDownloadResult(
                task=matched_task,
                already_exists=True,
                status=matched_task.status,
                progress_pct=pct,
                message=msg,
                destination_path=matched_task.destination_path,
            )

        # Camada 3: arquivo final ja existente nao vazio na pasta de downloads
        for lf in self.list_local_files():
            if lf.size_bytes <= 0:
                continue
            lf_low = lf.name.lower()
            lf_norm = normalize_download_title(lf.name)
            if (
                (dest_low and lf_low == dest_low)
                or (norm_title and lf_norm == norm_title)
                or (norm_dest_name and lf_norm == norm_dest_name)
            ):
                return EnqueueDownloadResult(
                    task=None,
                    already_exists=True,
                    status="completed",
                    progress_pct=100.0,
                    message="Este arquivo já foi baixado.",
                    destination_path=str(lf.path),
                )

        return None

    def check_duplicate_for_item(
        self,
        item: MediaItem,
        *,
        resolved_url: str | None = None,
    ) -> EnqueueDownloadResult | None:
        """Verificacao rapida thread-safe antes de disparar rede/redirecionamentos."""
        sanitized_url: str | None = None
        dest_filename: str | None = None
        candidate_url = (resolved_url or item.stream_url or "").strip()
        if candidate_url.lower().startswith(("http://", "https://")):
            sanitized_url, _, _ = extract_credentials_from_url(candidate_url)
            dest_filename = sanitize_filename(item.title, candidate_url)
        else:
            dest_filename = sanitize_filename(item.title, "http://local/video.mp4")

        with self._enqueue_lock:
            return self._find_existing_download_unlocked(
                item_id=item.id,
                title=item.title,
                sanitized_url=sanitized_url,
                dest_filename=dest_filename,
            )

    def get_status_map(self) -> dict[str, Any]:
        """Mapa leve de status para sincronizar botoes de download na UI por item_id, stream_url e titulo normalizado."""
        tasks = self.list_tasks()
        by_item_id: dict[str, dict[str, Any]] = {}
        by_url: dict[str, dict[str, Any]] = {}
        by_title: dict[str, dict[str, Any]] = {}
        active_count = 0

        def _put(bucket: dict[str, dict[str, Any]], key: str, entry: dict[str, Any]) -> None:
            if not key:
                return
            cur = bucket.get(key)
            if cur is None or _STATUS_PRIORITY.get(entry["status"], 0) >= _STATUS_PRIORITY.get(cur["status"], 0):
                bucket[key] = entry

        for t in tasks:
            if t.status not in ACTIVE_OR_DONE_STATUSES:
                continue
            if t.status == "completed" and not self._is_existing_nonempty_file(Path(t.destination_path)):
                continue
            if t.status in {"queued", "downloading"}:
                active_count += 1
            entry = {
                "status": t.status,
                "progress": self._task_progress_pct(t),
                "task_id": t.id,
                "title": t.title,
            }
            if t.media_item_id is not None:
                _put(by_item_id, str(int(t.media_item_id)), entry)
            if t.source_url:
                _put(by_url, t.source_url.strip(), entry)
            norm_t = normalize_download_title(t.title)
            if norm_t:
                _put(by_title, norm_t, entry)
            norm_f = normalize_download_title(Path(t.destination_path).name)
            if norm_f:
                _put(by_title, norm_f, entry)

        for lf in self.list_local_files():
            if lf.size_bytes <= 0:
                continue
            norm_f = normalize_download_title(lf.name)
            if norm_f:
                _put(
                    by_title,
                    norm_f,
                    {
                        "status": "completed",
                        "progress": 100.0,
                        "task_id": None,
                        "title": lf.name,
                    },
                )

        return {
            "active_count": active_count,
            "has_active": active_count > 0,
            "by_item_id": by_item_id,
            "by_url": by_url,
            "by_title": by_title,
        }

    def enqueue_download_checked(
        self,
        item: MediaItem,
        resolved_url: str,
        *,
        source_profile: SourceProfile | None = None,
        password: str | None = None,
        auto_start: bool = True,
    ) -> EnqueueDownloadResult:
        """Enfileira download protegido por lock contra duplo-clique e duplicidade (mesma lista ou listas diferentes)."""
        probe_item = MediaItem(
            id=item.id,
            source_id=item.source_id,
            title=item.title,
            media_type=item.media_type,
            category=item.category,
            stream_url=resolved_url or item.stream_url,
        )
        final_url = resolve_playable_url(probe_item, source_profile, password=password)
        clean_url = validate_http_url(final_url, context="URL de download")

        folder = self.get_downloads_dir()
        folder.mkdir(parents=True, exist_ok=True)
        filename = sanitize_filename(item.title, clean_url)
        sanitized_for_db, _, _ = extract_credentials_from_url(clean_url)

        with self._enqueue_lock:
            existing = self._find_existing_download_unlocked(
                item_id=item.id,
                title=item.title,
                sanitized_url=sanitized_for_db,
                dest_filename=filename,
            )
            if existing is not None:
                return existing

            dest_path = _unique_destination(folder, filename)
            with self._db.transaction() as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO downloads (
                        media_item_id, title, source_url, destination_path,
                        status, bytes_downloaded, total_bytes
                    ) VALUES (?, ?, ?, ?, 'queued', 0, 0)
                    """,
                    (item.id, item.title, sanitized_for_db, str(dest_path)),
                )
                task_id = int(cursor.lastrowid)

            with self._lock:
                self._runtime_urls[task_id] = clean_url
                self._speeds[task_id] = 0.0
                self._errors.pop(task_id, None)

        task = self.get_task(task_id)
        if task is None:
            raise RuntimeError(f"Tarefa de download {task_id} nao encontrada apos insercao.")
        self.tasks_changed.emit()

        if auto_start:
            self._schedule_next()
            task = self.get_task(task_id) or task

        return EnqueueDownloadResult(
            task=task,
            already_exists=False,
            status=task.status,
            progress_pct=self._task_progress_pct(task),
            message=f"Download iniciado: {task.title}",
            destination_path=task.destination_path,
        )

    def enqueue_download(
        self,
        item: MediaItem,
        resolved_url: str,
        *,
        source_profile: SourceProfile | None = None,
        password: str | None = None,
        auto_start: bool = True,
    ) -> DownloadTask:
        res = self.enqueue_download_checked(
            item,
            resolved_url,
            source_profile=source_profile,
            password=password,
            auto_start=auto_start,
        )
        if res.task is not None:
            return res.task
        # Arquivo ja existe no disco sem linha no DB: retorna representacao completed sem duplicar registro
        dest = Path(res.destination_path)
        size = dest.stat().st_size if self._is_existing_nonempty_file(dest) else 0
        return DownloadTask(
            id=None,
            media_item_id=item.id,
            title=item.title,
            source_url=resolved_url or item.stream_url,
            destination_path=res.destination_path,
            status="completed",
            bytes_downloaded=size,
            total_bytes=size,
        )

    def pause_download(self, task_id: int) -> None:
        with self._lock:
            ctrl = self._active_controls.get(task_id)
            if ctrl is not None:
                ctrl.pause_event.set()
                self._speed_limiter.wake_all()
            else:
                self._update_task_db(task_id, status="paused")
                self._speeds[task_id] = 0.0
                self.tasks_changed.emit()

    def resume_download(self, task_id: int, *, resolved_url: str | None = None) -> bool:
        task = self.get_task(task_id)
        if task is None or task.status in {"completed", "downloading"}:
            return False

        with self._lock:
            if resolved_url:
                self._runtime_urls[task_id] = resolved_url
            elif task_id not in self._runtime_urls:
                self._runtime_urls[task_id] = task.source_url
            self._errors.pop(task_id, None)

        self._update_task_db(task_id, status="queued")
        self.tasks_changed.emit()
        self._schedule_next()
        return True

    def cancel_download(self, task_id: int, *, remove_record: bool = False) -> None:
        task = self.get_task(task_id)
        if task is None:
            return

        worker_thread: threading.Thread | None = None
        with self._lock:
            ctrl = self._active_controls.get(task_id)
            if ctrl is not None:
                ctrl.cancel_event.set()
                self._speed_limiter.wake_all()
                worker_thread = ctrl.thread

        if worker_thread is not None and worker_thread is not threading.current_thread():
            worker_thread.join(timeout=3.0)

        self._cleanup_part_file(Path(task.destination_path))

        with self._lock:
            self._speeds.pop(task_id, None)
            self._runtime_urls.pop(task_id, None)
            self._errors.pop(task_id, None)

        if remove_record:
            with self._db.transaction() as conn:
                conn.execute("DELETE FROM downloads WHERE id = ?", (task_id,))
        else:
            self._update_task_db(task_id, status="cancelled", bytes_downloaded=0)

        self.tasks_changed.emit()
        self._schedule_next()

    def delete_downloaded_file(self, file_path: str | Path, *, task_id: int | None = None) -> bool:
        path = Path(file_path)
        removed_file = False
        for target in (path, self._part_path(path)):
            if target.exists() and target.is_file():
                try:
                    target.unlink()
                    removed_file = True
                except OSError as exc:
                    logger.warning("Nao foi possivel excluir arquivo %s: %s", target, exc)

        norm_removed = normalize_download_title(path.name)
        with self._db.transaction() as conn:
            if task_id is not None:
                conn.execute("DELETE FROM downloads WHERE id = ?", (task_id,))
            conn.execute("DELETE FROM downloads WHERE lower(destination_path) = lower(?)", (str(path),))
            if norm_removed:
                # Limpa tambem eventuais registros completed orfaos apontando para o mesmo titulo/arquivo
                rows = conn.execute("SELECT id, destination_path FROM downloads WHERE status = 'completed'").fetchall()
                stale_ids = [
                    int(r["id"])
                    for r in rows
                    if normalize_download_title(Path(str(r["destination_path"])).name) == norm_removed
                ]
                for sid in stale_ids:
                    conn.execute("DELETE FROM downloads WHERE id = ?", (sid,))

        self.tasks_changed.emit()
        return removed_file

    def remove_task_record(self, task_id: int) -> None:
        task = self.get_task(task_id)
        if task is None:
            return
        if task.status == "downloading":
            self.cancel_download(task_id, remove_record=True)
            return
        if task.status in {"paused", "failed", "cancelled", "queued"}:
            self._cleanup_part_file(Path(task.destination_path))
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM downloads WHERE id = ?", (task_id,))
        self.tasks_changed.emit()

    def wait_all(self, timeout_secs: float = 15.0) -> bool:
        deadline = time.monotonic() + timeout_secs
        while time.monotonic() < deadline:
            with self._lock:
                threads = [c.thread for c in self._active_controls.values() if c.thread is not None]
            if not threads:
                return True
            for t in threads:
                t.join(timeout=0.1)
        return False

    def shutdown(self) -> None:
        self._shutting_down = True
        with self._lock:
            controls = list(self._active_controls.values())
            for ctrl in controls:
                ctrl.pause_event.set()
        self._speed_limiter.wake_all()
        for ctrl in controls:
            if ctrl.thread is not None and ctrl.thread.is_alive():
                ctrl.thread.join(timeout=3.0)

    def _schedule_next(self) -> None:
        if self._shutting_down:
            return
        with self._lock:
            limit = int(self._max_concurrent)
            while limit == 0 or len(self._active_controls) < limit:
                rows = self._db.query_all(
                    "SELECT id FROM downloads WHERE status = 'queued' ORDER BY id ASC"
                )
                next_task_id: int | None = None
                for row in rows:
                    cand_id = int(row["id"])
                    if cand_id not in self._active_controls:
                        next_task_id = cand_id
                        break
                if next_task_id is None:
                    break
                ctrl = _WorkerControl()
                self._active_controls[next_task_id] = ctrl
                self._update_task_db(next_task_id, status="downloading")
                thread = threading.Thread(
                    target=self._run_worker,
                    args=(next_task_id, ctrl),
                    name=f"mirmidown-dl-{next_task_id}",
                    daemon=True,
                )
                ctrl.thread = thread
                thread.start()

    def _run_worker(self, task_id: int, ctrl: _WorkerControl) -> None:
        task = self.get_task(task_id)
        if task is None:
            self._finish_worker_slot(task_id)
            return

        dest_path = Path(task.destination_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = self._part_path(dest_path)

        with self._lock:
            url = self._runtime_urls.get(task_id, task.source_url)

        existing_bytes = part_path.stat().st_size if part_path.exists() else 0
        headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        if existing_bytes > 0:
            headers["Range"] = f"bytes={existing_bytes}-"

        downloaded = existing_bytes
        total_bytes = task.total_bytes
        final_status = "completed"
        error_msg: str | None = None

        try:
            timeout = httpx.Timeout(connect=12.0, read=45.0, write=15.0, pool=10.0)
            with httpx.Client(
                timeout=timeout,
                follow_redirects=True,
                max_redirects=10,
                verify=False,
                transport=self._http_transport,
            ) as client:
                with client.stream("GET", url, headers=headers) as resp:
                    if resp.status_code == 416 and existing_bytes > 0:
                        downloaded = existing_bytes
                        total_bytes = existing_bytes
                    elif resp.status_code in {200, 206}:
                        if resp.status_code == 206 and existing_bytes > 0:
                            file_mode = "ab"
                            range_total = _parse_content_range_total(resp.headers.get("content-range"))
                            clen = _safe_int(resp.headers.get("content-length"))
                            if range_total is not None:
                                total_bytes = range_total
                            elif clen is not None:
                                total_bytes = existing_bytes + clen
                        else:
                            file_mode = "wb"
                            downloaded = 0
                            clen = _safe_int(resp.headers.get("content-length"))
                            total_bytes = clen if clen is not None else 0

                        with self._lock:
                            self._live_bytes[task_id] = downloaded
                            self._live_total[task_id] = total_bytes

                        self._update_task_db(
                            task_id,
                            status="downloading",
                            bytes_downloaded=downloaded,
                            total_bytes=total_bytes,
                        )
                        self.task_progress.emit(task_id, downloaded, total_bytes, 0.0, "downloading")

                        accept_ranges = (resp.headers.get("accept-ranges") or "nao-informado").strip()
                        transfer_start = time.monotonic()
                        transfer_bytes = 0
                        last_emit = transfer_start
                        last_db_flush = transfer_start
                        window_start = transfer_start
                        window_bytes = 0

                        with part_path.open(file_mode) as fp:
                            for chunk in resp.iter_bytes(chunk_size=CHUNK_SIZE_BYTES):
                                if ctrl.cancel_event.is_set():
                                    final_status = "cancelled"
                                    break
                                if ctrl.pause_event.is_set() or self._shutting_down:
                                    final_status = "paused"
                                    break
                                if not chunk:
                                    continue

                                fp.write(chunk)
                                n = len(chunk)
                                downloaded += n
                                transfer_bytes += n
                                window_bytes += n

                                # Token-bucket global (bypass instantaneo sem lock/sleep quando Ilimitado = 0)
                                if not self._speed_limiter.consume(
                                    n,
                                    pause_event=ctrl.pause_event,
                                    cancel_event=ctrl.cancel_event,
                                    is_shutting_down=lambda: self._shutting_down,
                                ):
                                    final_status = "cancelled" if ctrl.cancel_event.is_set() else "paused"
                                    break

                                now = time.monotonic()
                                elapsed = now - window_start
                                speed = (window_bytes / elapsed) if elapsed > 0.05 else 0.0
                                with self._lock:
                                    self._live_bytes[task_id] = downloaded
                                    if total_bytes > 0:
                                        self._live_total[task_id] = total_bytes
                                    if speed > 0:
                                        self._speeds[task_id] = speed

                                if now - last_emit >= 0.2:
                                    self.task_progress.emit(
                                        task_id,
                                        downloaded,
                                        total_bytes,
                                        speed,
                                        "downloading",
                                    )
                                    last_emit = now
                                    if elapsed >= 1.5:
                                        window_start = now
                                        window_bytes = 0

                                # Throttle por tempo (~450ms) evitando commit SQLite a cada chunk recebido
                                if now - last_db_flush >= DB_PROGRESS_FLUSH_INTERVAL_SECS:
                                    self._update_task_db(
                                        task_id,
                                        bytes_downloaded=downloaded,
                                        total_bytes=total_bytes,
                                    )
                                    last_db_flush = now

                        total_elapsed = max(0.001, time.monotonic() - transfer_start)
                        avg_mbs = (transfer_bytes / (1024 * 1024)) / total_elapsed
                        logger.info(
                            "Download #%s (%s): %.2f MB em %.2fs (media %.2f MB/s, Accept-Ranges=%s, limite=%s)",
                            task_id,
                            final_status,
                            transfer_bytes / (1024 * 1024),
                            total_elapsed,
                            avg_mbs,
                            accept_ranges,
                            f"{self._speed_limiter.limit_mbs} MB/s" if self._speed_limiter.limit_mbs > 0 else "Ilimitado",
                        )
                    else:
                        final_status = "failed"
                        error_msg = f"Servidor retornou HTTP {resp.status_code} ao baixar arquivo."

        except httpx.TimeoutException:
            final_status = "failed"
            error_msg = "Tempo limite esgotado durante o download."
        except httpx.HTTPError as exc:
            final_status = "failed"
            error_msg = f"Erro de rede no download: {exc}"
        except OSError as exc:
            final_status = "failed"
            error_msg = f"Erro ao gravar arquivo em disco: {exc}"

        if ctrl.cancel_event.is_set():
            final_status = "cancelled"
        elif ctrl.pause_event.is_set() and final_status != "completed":
            final_status = "paused"

        with self._lock:
            self._speeds[task_id] = 0.0
            self._live_bytes.pop(task_id, None)
            self._live_total.pop(task_id, None)
            if error_msg:
                self._errors[task_id] = error_msg
            else:
                self._errors.pop(task_id, None)

        if final_status == "completed":
            try:
                if part_path.exists():
                    part_path.replace(dest_path)
                final_size = dest_path.stat().st_size if dest_path.exists() else downloaded
                total_bytes = max(total_bytes, final_size)
                self._update_task_db(
                    task_id,
                    status="completed",
                    bytes_downloaded=final_size,
                    total_bytes=total_bytes,
                )
                self.task_progress.emit(task_id, final_size, total_bytes, 0.0, "completed")
            except OSError as exc:
                self._errors[task_id] = f"Erro ao finalizar arquivo: {exc}"
                self._update_task_db(task_id, status="failed", bytes_downloaded=downloaded)
                self.task_progress.emit(task_id, downloaded, total_bytes, 0.0, "failed")
        elif final_status == "cancelled":
            self._cleanup_part_file(dest_path)
            self._update_task_db(task_id, status="cancelled", bytes_downloaded=0)
            self.task_progress.emit(task_id, 0, total_bytes, 0.0, "cancelled")
        elif final_status == "paused":
            self._update_task_db(
                task_id,
                status="paused",
                bytes_downloaded=downloaded,
                total_bytes=total_bytes,
            )
            self.task_progress.emit(task_id, downloaded, total_bytes, 0.0, "paused")
        else:
            self._update_task_db(
                task_id,
                status="failed",
                bytes_downloaded=downloaded,
                total_bytes=total_bytes,
            )
            self.task_progress.emit(task_id, downloaded, total_bytes, 0.0, "failed")

        self._finish_worker_slot(task_id)

    def _finish_worker_slot(self, task_id: int) -> None:
        with self._lock:
            self._active_controls.pop(task_id, None)
        self.tasks_changed.emit()
        if not self._shutting_down:
            self._schedule_next()

    def _update_task_db(
        self,
        task_id: int,
        *,
        status: str | None = None,
        bytes_downloaded: int | None = None,
        total_bytes: int | None = None,
    ) -> None:
        sets: list[str] = []
        params: list[object] = []
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        if bytes_downloaded is not None:
            sets.append("bytes_downloaded = ?")
            params.append(max(0, int(bytes_downloaded)))
        if total_bytes is not None:
            sets.append("total_bytes = ?")
            params.append(max(0, int(total_bytes)))
        if not sets:
            return
        params.append(task_id)
        with self._db.transaction() as conn:
            conn.execute(f"UPDATE downloads SET {', '.join(sets)} WHERE id = ?", params)

    @staticmethod
    def _part_path(dest_path: Path) -> Path:
        return dest_path.with_name(dest_path.name + ".part")

    @classmethod
    def _cleanup_part_file(cls, dest_path: Path) -> None:
        part = cls._part_path(dest_path)
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass


def _safe_int(val: str | None) -> int | None:
    if not val:
        return None
    try:
        return int(val.strip())
    except ValueError:
        return None
