"""Motor de reproducao multimidia integrado baseado em MPV/libmpv (Python puro) com cache assincrono zero-deadlock."""

from __future__ import annotations

import locale
import logging
import math
import shutil
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

import httpx

from app.core.config import (
    DEFAULT_BUFFER_SECS,
    DEFAULT_TIMESHIFT_MAX_DISK_MB as CONFIG_DEFAULT_TIMESHIFT_MAX_DISK_MB,
    DEFAULT_TIMESHIFT_MINUTES,
    USER_AGENT,
    configure_mpv_dll_search_path,
    normalize_buffer_secs,
    normalize_timeshift_minutes,
)
from app.core.logging_config import sanitize_log_text
from app.core.security import is_safe_http_url, is_safe_local_media_path
from app.utils.event_signal import EventSignal

logger = logging.getLogger("mirmidown.playback")

IPTV_DEFAULT_USER_AGENT = USER_AGENT
MAX_TIMESHIFT_SECONDS = 2 * 60 * 60  # 120 minutos (2 horas)
DEFAULT_TIMESHIFT_MAX_DISK_MB = CONFIG_DEFAULT_TIMESHIFT_MAX_DISK_MB  # 8192 MB (2h padrao)
TIMESHIFT_FREE_DISK_RESERVE_MB = 1024  # Margem de seguranca de 1 GB livre no volume
DEMUXER_MAX_BYTES_CAP = 256 * 1024 * 1024  # 256 MiB teto de RAM do buffer a frente no libmpv
DEMUXER_MAX_BACK_BYTES_CAP = 256 * 1024 * 1024  # 256 MiB teto de RAM do buffer atras no libmpv


def resolve_vod_redirect_url(
    url: str,
    *,
    user_agent: str = USER_AGENT,
    referrer: str | None = None,
    timeout: float = 8.0,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """Resolve redirecionamentos HTTP (301/302/307/308) para entregar a URL final de VOD diretamente ao libmpv/downloader."""
    clean_url = (url or "").strip()
    if not clean_url.lower().startswith(("http://", "https://")):
        return clean_url

    headers: dict[str, str] = {
        "User-Agent": user_agent or USER_AGENT,
        "Range": "bytes=0-1",
    }
    if referrer:
        headers["Referer"] = referrer

    client_kwargs: dict[str, Any] = {
        "follow_redirects": True,
        "verify": False,
        "timeout": httpx.Timeout(connect=4.0, read=timeout, write=4.0, pool=4.0),
        "headers": headers,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    try:
        with httpx.Client(**client_kwargs) as client:
            with client.stream("GET", clean_url) as resp:
                final_url = str(resp.url)
                if final_url.lower().startswith(("http://", "https://")):
                    return final_url
    except Exception as exc:
        logger.info("Aviso ao resolver redirecionamento VOD (%s): %s", sanitize_log_text(clean_url), exc)
    return clean_url


@dataclass(frozen=True)
class TrackInfo:
    track_id: int
    track_type: str  # "audio" | "sub"
    label: str
    lang: str = ""
    selected: bool = False


def load_mpv_module() -> Any:
    """Prepara locale e caminho da libmpv-2.dll antes de importar python-mpv."""
    try:
        locale.setlocale(locale.LC_NUMERIC, "C")
    except locale.Error:
        pass
    configure_mpv_dll_search_path()
    import mpv  # type: ignore[import-untyped]

    return mpv


@dataclass(frozen=True)
class _PlayerCommand:
    kind: str
    fn: Callable[[Any], None]
    session_id: int | None = None
    coalesce_key: str | None = None


def format_video_resolution_label(width: int, height: int) -> str:
    """Formata a resolucao real detectada em selo compacto (4K, 1080p, 720p, 480p, SD)."""
    w = max(0, int(width or 0))
    h = max(0, int(height or 0))
    if h <= 0 and w <= 0:
        return ""
    if h >= 2160:
        return "4K"
    if h >= 1080:
        return "1080p"
    if h >= 720:
        return "720p"
    if h >= 480:
        return "480p"
    return "SD"


def select_highest_quality_video_track(track_list: list[dict[str, Any]]) -> int | None:
    """Seleciona a faixa de video de maior area (demux-w * demux-h) e maior demux-bitrate entre multiplas faixas."""
    video_tracks: list[dict[str, Any]] = []
    for entry in track_list:
        if not isinstance(entry, dict):
            continue
        if entry.get("type") != "video" or entry.get("albumart"):
            continue
        if entry.get("id") is None:
            continue
        video_tracks.append(entry)

    if len(video_tracks) < 2:
        return None

    def _score(entry: dict[str, Any]) -> tuple[int, int, int, int]:
        try:
            w = max(0, int(entry.get("demux-w") or entry.get("w") or 0))
        except (TypeError, ValueError):
            w = 0
        try:
            h = max(0, int(entry.get("demux-h") or entry.get("h") or 0))
        except (TypeError, ValueError):
            h = 0
        try:
            br = max(0, int(entry.get("demux-bitrate") or entry.get("hls-bitrate") or 0))
        except (TypeError, ValueError):
            br = 0
        try:
            tid = int(entry.get("id") or 0)
        except (TypeError, ValueError):
            tid = 0
        return (w * h, br, h, -tid)

    best = max(video_tracks, key=_score)
    if bool(best.get("selected", False)):
        return None
    best_score = _score(best)
    if best_score[0] <= 0 and best_score[1] <= 0:
        return None
    return int(best["id"])


class PlaybackEngine:
    """Encapsula libmpv com cache assincrono em memoria (zero consultas sincronas na thread da UI), Timeshift 2h e VOD seguro."""

    def __init__(
        self,
        *,
        wid: int | None = None,
        hwdec: str = "auto-safe",
        cache_secs: int = DEFAULT_BUFFER_SECS,
        max_reconnect_attempts: int = 3,
        timeshift_cache_dir: Path | None = None,
        timeshift_enabled: bool = True,
        timeshift_max_disk_mb: int = DEFAULT_TIMESHIFT_MAX_DISK_MB,
        timeshift_max_minutes: int = DEFAULT_TIMESHIFT_MINUTES,
        headless: bool = False,
        use_async_queue: bool | None = None,
        http_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._wid = wid
        self._hwdec = hwdec or "auto-safe"
        self._cache_secs = normalize_buffer_secs(cache_secs)
        self._max_reconnect_attempts = max(0, int(max_reconnect_attempts))
        self._timeshift_cache_dir = Path(timeshift_cache_dir) if timeshift_cache_dir else None
        self._timeshift_enabled = bool(timeshift_enabled)
        self._timeshift_max_disk_mb = max(256, min(32768, int(timeshift_max_disk_mb)))
        self._timeshift_max_minutes = normalize_timeshift_minutes(timeshift_max_minutes)
        self._timeshift_max_seconds = self._timeshift_max_minutes * 60
        self._active_timeshift_session_dir: Path | None = None
        self._timeshift_generation: int = 0
        self._headless = headless
        self._use_async_queue = (not headless) if use_async_queue is None else bool(use_async_queue)
        self._http_transport = http_transport

        self.state_changed = EventSignal()
        self.position_changed = EventSignal()
        self.timeshift_changed = EventSignal()
        self.tracks_changed = EventSignal()
        self.error_occurred = EventSignal()
        self.reconnecting = EventSignal()
        self.playback_ended = EventSignal()

        self._lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._mpv: Any = None
        self._available = False
        self._init_error: str | None = None
        self._shutting_down = False
        self._stopping_intentionally = False

        # Cache 100% em memoria atualizado assincronamente pelos observadores do libmpv
        self._state = "stopped"
        self._cached_mpv_version = "indisponivel"
        self._cached_paused = False
        self._cached_muted = False
        self._cached_volume = 80
        self._cached_core_idle = True
        self._cached_aid: Any = "auto"
        self._cached_sid: Any = "no"
        self._cached_aspect = "auto"
        self._video_width: int = 0
        self._video_height: int = 0
        self._manual_vid_selected: bool = False
        self._auto_selected_vid: int | None = None
        self._eof_reached = False
        self._stop_reason = ""

        self._current_url: str | None = None
        self._current_is_live = False
        self._current_media_kind = "vod"
        self._current_user_agent = USER_AGENT
        self._current_referrer: str | None = None
        self._play_session_id = 0
        self._vod_redirect_resolved = False
        self._current_position = 0.0
        self._current_duration = 0.0
        self._time_remaining: float | None = None
        self._seekable: bool | None = None
        self._timeshift_start = 0.0
        self._timeshift_end = 0.0
        self._timeshift_demuxer_seekable = False
        self._pending_seek: float | None = None
        self._reconnect_attempt = 0
        self._recent_mpv_errors: deque[str] = deque(maxlen=6)
        self._tracks: list[TrackInfo] = []
        self._last_error_msg: str | None = None
        self._reconnect_timer: threading.Timer | None = None

        # Fila serializada com coalescencia e descarte de comandos obsoletos por session_id
        self._cmd_cond = threading.Condition()
        self._cmd_deque: deque[_PlayerCommand] = deque()
        self._cmd_running = False
        self._cmd_stop = False
        self._coalesced_commands = 0
        self._dropped_stale_commands = 0
        self._cmd_thread = threading.Thread(
            target=self._cmd_worker_loop,
            name="mirmidown2-mpv-cmd",
            daemon=True,
        )
        self._cmd_thread.start()

        # Worker dedicado e serializado para limpeza segura de cache Timeshift (zero I/O ou sleep na API)
        self._ts_cleanup_cond = threading.Condition()
        self._ts_cleanup_queue: deque[tuple[Path | None, int]] = deque()
        self._ts_cleanup_running = False
        self._ts_cleanup_stop = False
        self._ts_cleanup_thread = threading.Thread(
            target=self._ts_cleanup_worker_loop,
            name="mirmidown2-ts-cleaner",
            daemon=True,
        )
        self._ts_cleanup_thread.start()

        self.schedule_timeshift_cleanup()
        self._initialize_mpv()

    def _cmd_worker_loop(self) -> None:
        while True:
            cmd: _PlayerCommand | None = None
            with self._cmd_cond:
                while not self._cmd_stop and not self._cmd_deque:
                    self._cmd_cond.wait(timeout=0.5)
                if self._cmd_deque:
                    cmd = self._cmd_deque.popleft()
                    self._cmd_running = True
                elif self._cmd_stop:
                    return

            if cmd is None:
                continue
            try:
                if self._shutting_down:
                    continue
                if cmd.session_id is not None:
                    with self._state_lock:
                        cur_sid = self._play_session_id
                    if cmd.session_id != cur_sid:
                        with self._cmd_cond:
                            self._dropped_stale_commands += 1
                        continue
                player = self._mpv
                if player is None:
                    continue
                cmd.fn(player)
            except Exception as exc:
                logger.debug("Aviso ao executar comando assincrono (%s) no libmpv: %s", cmd.kind, exc)
            finally:
                with self._cmd_cond:
                    self._cmd_running = False
                    if not self._cmd_deque:
                        self._cmd_cond.notify_all()

    def _enqueue_mpv(
        self,
        fn: Callable[[Any], None],
        *,
        kind: str = "generic",
        coalesce_key: str | None = None,
        session_id: int | None = None,
        drop_stale_before: int | None = None,
    ) -> None:
        if self._shutting_down:
            return
        if not self._use_async_queue:
            player = self._mpv
            if player is not None:
                try:
                    fn(player)
                except Exception as exc:
                    logger.debug("Aviso em comando sincrono mpv (%s): %s", kind, exc)
            return
        new_cmd = _PlayerCommand(kind=kind, fn=fn, session_id=session_id, coalesce_key=coalesce_key)
        with self._cmd_cond:
            if self._cmd_stop:
                return
            if drop_stale_before is not None and self._cmd_deque:
                kept: deque[_PlayerCommand] = deque()
                for c in self._cmd_deque:
                    if c.session_id is not None and c.session_id < drop_stale_before:
                        self._dropped_stale_commands += 1
                    else:
                        kept.append(c)
                self._cmd_deque = kept
            if coalesce_key is not None and self._cmd_deque:
                kept = deque()
                for c in self._cmd_deque:
                    if c.coalesce_key == coalesce_key:
                        self._coalesced_commands += 1
                    else:
                        kept.append(c)
                self._cmd_deque = kept
            self._cmd_deque.append(new_cmd)
            self._cmd_cond.notify_all()

    @property
    def coalesced_commands(self) -> int:
        with self._cmd_cond:
            return self._coalesced_commands

    @property
    def dropped_stale_commands(self) -> int:
        with self._cmd_cond:
            return self._dropped_stale_commands

    def flush_commands(self, timeout: float = 1.5) -> bool:
        """Aguarda a conclusao de comandos enfileirados (util em testes automatizados)."""
        deadline = time.monotonic() + max(0.05, timeout)
        with self._cmd_cond:
            while self._cmd_deque or self._cmd_running:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cmd_cond.wait(timeout=min(0.05, remaining))
            return True

    @property
    def is_available(self) -> bool:
        return self._available

    @property
    def init_error(self) -> str | None:
        return self._init_error

    @property
    def state(self) -> str:
        with self._state_lock:
            return self._state

    @property
    def core_idle(self) -> bool:
        with self._state_lock:
            return self._cached_core_idle

    @property
    def tracks(self) -> list[TrackInfo]:
        with self._state_lock:
            return list(self._tracks)

    @property
    def last_error(self) -> str | None:
        with self._state_lock:
            return self._last_error_msg

    @property
    def mpv_version(self) -> str:
        with self._state_lock:
            return self._cached_mpv_version

    @property
    def current_position(self) -> float:
        with self._state_lock:
            return self._current_position

    @property
    def current_duration(self) -> float:
        with self._state_lock:
            return self._effective_duration_locked()

    @property
    def seekable(self) -> bool:
        with self._state_lock:
            return self._is_seekable_locked()

    @property
    def timeshift_range(self) -> tuple[float, float, float]:
        with self._state_lock:
            return (self._timeshift_start, self._current_position, self._timeshift_end)

    @property
    def active_timeshift_session_dir(self) -> Path | None:
        with self._state_lock:
            return self._active_timeshift_session_dir

    @staticmethod
    def _classify_media_kind(url: str, *, is_live: bool) -> str:
        clean = (url or "").strip()
        low = clean.lower()
        path_no_query = low.split("?", 1)[0]
        if path_no_query.endswith(".m3u8") or ".m3u8" in path_no_query:
            return "hls"
        if is_live:
            return "live"
        if not low.startswith(("http://", "https://", "rtmp://", "rtsp://", "udp://", "mms://")):
            return "local"
        return "vod"

    def get_cached_state(self) -> dict[str, Any]:
        """Retorna snapshot completo e seguro em copia imutavel 100% da RAM (zero chamadas sincronas ao libmpv)."""
        with self._state_lock:
            tracks_copy = [asdict(t) for t in self._tracks]
            eff_dur = self._effective_duration_locked()
            rem = (
                float(self._time_remaining)
                if (self._time_remaining is not None and math.isfinite(self._time_remaining))
                else None
            )
            return {
                "state": self._state,
                "core_idle": self._cached_core_idle,
                "is_live": self._current_is_live,
                "media_kind": self._current_media_kind,
                "seekable": self._is_seekable_locked(),
                "mpv_seekable": self._seekable,
                "timeshift_enabled": bool(self._timeshift_enabled),
                "session_id": int(self._play_session_id),
                "paused": self._cached_paused,
                "muted": self._cached_muted,
                "volume": int(self._cached_volume),
                "aid": self._cached_aid,
                "sid": self._cached_sid,
                "aspect": self._cached_aspect,
                "position": float(self._current_position),
                "duration": float(eff_dur),
                "time_remaining": rem,
                "timeshift_start": float(self._timeshift_start),
                "timeshift_end": float(self._timeshift_end),
                "eof_reached": bool(self._eof_reached),
                "stop_reason": str(self._stop_reason),
                "error": self._last_error_msg or "",
                "video_width": int(self._video_width),
                "video_height": int(self._video_height),
                "video_resolution": format_video_resolution_label(self._video_width, self._video_height),
                "tracks": tracks_copy,
            }

    def get_playback_state(self) -> dict[str, Any]:
        return self.get_cached_state()

    def _set_state(self, new_state: str) -> None:
        changed = False
        with self._state_lock:
            if self._state != new_state:
                self._state = new_state
                changed = True
        if changed:
            self.state_changed.emit(new_state)

    def _cancel_reconnect_timer(self) -> None:
        with self._lock:
            if self._reconnect_timer is not None:
                self._reconnect_timer.cancel()
                self._reconnect_timer = None

    def _initialize_mpv(self) -> None:
        try:
            mpv_mod = load_mpv_module()
            kwargs: dict[str, Any] = {
                "ytdl": False,
                "load_scripts": False,
                "osc": False,
                "osd_level": 0,
                "input_default_bindings": False,
                "input_vo_keyboard": False,
                "keep_open": False,
                "cache": "yes",
                "demuxer_max_bytes": DEMUXER_MAX_BYTES_CAP,
                "demuxer_max_back_bytes": DEMUXER_MAX_BACK_BYTES_CAP,
                "demuxer_readahead_secs": 1 if self._cache_secs == 0 else self._cache_secs,
                "cache_pause_initial": False if self._cache_secs == 0 else True,
                "cache_pause_wait": 0 if self._cache_secs == 0 else 1,
                "network_timeout": 15,
                "user_agent": IPTV_DEFAULT_USER_AGENT,
                "tls_verify": False,
                "stream_lavf_o": "reconnect=1,reconnect_streamed=1,reconnect_delay_max=5",
                "hls_bitrate": "max",
                "sub_use_margins": False,
                "sub_ass_force_margins": False,
                "sub_margin_y": 28,
                "log_handler": self._on_mpv_log,
                "loglevel": "warn",
            }
            if self._headless:
                kwargs["vo"] = "null"
                kwargs["ao"] = "null"
            else:
                kwargs["vo"] = "gpu"
                kwargs["hwdec"] = self._hwdec
                if self._wid is not None:
                    kwargs["wid"] = str(int(self._wid))

            player = mpv_mod.MPV(**kwargs)
            self._mpv = player
            self._available = True
            try:
                self._cached_mpv_version = str(player.mpv_version)
            except Exception:
                self._cached_mpv_version = "desconhecida"

            player.observe_property("pause", self._on_pause_changed)
            player.observe_property("mute", self._on_mute_changed)
            player.observe_property("volume", self._on_volume_changed)
            player.observe_property("paused-for-cache", self._on_buffering_changed)
            player.observe_property("time-pos", self._on_time_pos)
            player.observe_property("duration", self._on_duration)
            player.observe_property("time-remaining", self._on_time_remaining)
            player.observe_property("seekable", self._on_seekable)
            player.observe_property("demuxer-cache-state", self._on_demuxer_cache_state)
            player.observe_property("track-list", self._on_track_list)
            player.observe_property("video-params", self._on_video_params)
            player.observe_property("aid", self._on_aid_changed)
            player.observe_property("sid", self._on_sid_changed)
            player.observe_property("video-aspect-override", self._on_aspect_changed)
            player.observe_property("core-idle", self._on_core_idle)
            player.event_callback("file-loaded")(self._on_file_loaded)
            player.event_callback("playback-restart")(self._on_playback_restart)
            player.event_callback("end-file")(self._on_end_file)
            logger.info("Motor libmpv inicializado (%s, hwdec=%s, wid=%s)", self._cached_mpv_version, self._hwdec, self._wid)
        except Exception as exc:
            self._available = False
            self._init_error = (
                "Nao foi possivel inicializar o reprodutor libmpv. "
                f"Verifique se libs/mpv/libmpv-2.dll esta presente. Detalhe: {exc}"
            )
            logger.error("%s", self._init_error)

    def configure_timeshift(
        self,
        *,
        enabled: bool | None = None,
        max_disk_mb: int | None = None,
        max_minutes: int | None = None,
        cache_dir: Path | None = None,
    ) -> None:
        if enabled is not None:
            self._timeshift_enabled = bool(enabled)
        if max_disk_mb is not None:
            self._timeshift_max_disk_mb = max(256, min(32768, int(max_disk_mb)))
        if max_minutes is not None:
            self._timeshift_max_minutes = normalize_timeshift_minutes(max_minutes)
            self._timeshift_max_seconds = self._timeshift_max_minutes * 60
        if cache_dir is not None:
            self._timeshift_cache_dir = Path(cache_dir)

    def set_cache_secs(self, seconds: int) -> None:
        """Atualiza o preset de buffer em memoria (0, 10, 30 ou 60s) sem reiniciar o libmpv."""
        normalized = normalize_buffer_secs(seconds)
        with self._state_lock:
            self._cache_secs = normalized

        def _do(player: Any) -> None:
            try:
                if normalized == 0:
                    player["cache-pause-initial"] = False
                    player["cache-pause-wait"] = 0
                    player["demuxer-readahead-secs"] = 1
                else:
                    player["cache-pause-initial"] = True
                    player["cache-pause-wait"] = 1
                    player["demuxer-readahead-secs"] = float(normalized)
            except Exception as exc:
                logger.debug("Aviso ao aplicar cache_secs=%s ao libmpv: %s", normalized, exc)

        self._enqueue_mpv(_do, kind="cache_secs", coalesce_key="cache_secs")

    def _apply_stream_cache_profile(self, player: Any, *, is_live: bool) -> None:
        """Ativa cache em disco exclusivamente para TV ao vivo (Timeshift 2h); VOD usa apenas buffer em RAM."""
        try:
            cache_secs = self._cache_secs
            if is_live and self._timeshift_enabled and self._timeshift_cache_dir is not None:
                self._timeshift_cache_dir.mkdir(parents=True, exist_ok=True)
                session_dir = self._timeshift_cache_dir / f"live_{uuid.uuid4().hex[:10]}"
                session_dir.mkdir(parents=True, exist_ok=True)
                with self._state_lock:
                    self._timeshift_generation += 1
                    self._active_timeshift_session_dir = session_dir

                # Protecao automatica de espaco livre: respeita teto proporcional e reserva 1 GB livre no disco
                effective_disk_mb = self._timeshift_max_disk_mb
                try:
                    free_mb = int(shutil.disk_usage(self._timeshift_cache_dir).free // (1024 * 1024))
                    safe_free_mb = max(256, free_mb - TIMESHIFT_FREE_DISK_RESERVE_MB)
                    effective_disk_mb = min(effective_disk_mb, safe_free_mb)
                except OSError:
                    pass
                total_bytes = effective_disk_mb * 1024 * 1024
                back_bytes = min(DEMUXER_MAX_BACK_BYTES_CAP, max(64 * 1024 * 1024, int(total_bytes * 0.85)))
                fwd_bytes = min(DEMUXER_MAX_BYTES_CAP, max(32 * 1024 * 1024, int(total_bytes * 0.15)))

                player["cache"] = "yes"
                player["cache-on-disk"] = True
                player["demuxer-cache-dir"] = str(session_dir)
                player["demuxer-max-back-bytes"] = back_bytes
                player["demuxer-max-bytes"] = fwd_bytes
                player["cache-secs"] = float(self._timeshift_max_seconds)
                if cache_secs == 0:
                    player["cache-pause-initial"] = False
                    player["cache-pause-wait"] = 0
                    player["demuxer-readahead-secs"] = 1
                else:
                    player["cache-pause-initial"] = True
                    player["cache-pause-wait"] = 1
                    player["demuxer-readahead-secs"] = float(cache_secs)
                self.schedule_timeshift_cleanup(keep_dir=session_dir)
            else:
                with self._state_lock:
                    self._timeshift_generation += 1
                    self._active_timeshift_session_dir = None
                player["cache"] = "yes"
                player["cache-on-disk"] = False
                player["demuxer-cache-dir"] = ""
                player["demuxer-max-back-bytes"] = min(DEMUXER_MAX_BACK_BYTES_CAP, 32 * 1024 * 1024)
                player["demuxer-max-bytes"] = min(DEMUXER_MAX_BYTES_CAP, 64 * 1024 * 1024)
                if cache_secs == 0:
                    player["cache-pause-initial"] = False
                    player["cache-pause-wait"] = 0
                    player["demuxer-readahead-secs"] = 1
                    player["cache-secs"] = 10.0
                else:
                    player["cache-pause-initial"] = True
                    player["cache-pause-wait"] = 1
                    player["demuxer-readahead-secs"] = float(cache_secs)
                    player["cache-secs"] = float(max(30, cache_secs * 2))
                self.schedule_timeshift_cleanup(keep_dir=None)
        except Exception as exc:
            logger.warning("Aviso ao configurar cache/timeshift do libmpv: %s", exc)

    def _ts_cleanup_worker_loop(self) -> None:
        """Executa limpeza de pastas antigas de Timeshift de forma serializada protegendo a sessao ativa."""
        while True:
            job: tuple[Path | None, int] | None = None
            with self._ts_cleanup_cond:
                while not self._ts_cleanup_stop and not self._ts_cleanup_queue:
                    self._ts_cleanup_cond.wait(timeout=0.5)
                if self._ts_cleanup_queue:
                    job = self._ts_cleanup_queue.popleft()
                    self._ts_cleanup_running = True
                elif self._ts_cleanup_stop:
                    return

            if job is not None:
                keep_dir, _gen = job
                try:
                    self.cleanup_timeshift_cache(keep_dir=keep_dir)
                except Exception as exc:
                    logger.debug("Aviso na limpeza assincrona de Timeshift: %s", exc)
                finally:
                    with self._ts_cleanup_cond:
                        self._ts_cleanup_running = False
                        if not self._ts_cleanup_queue:
                            self._ts_cleanup_cond.notify_all()

    def schedule_timeshift_cleanup(self, *, keep_dir: Path | None = None) -> None:
        """Agenda limpeza assincrona do Timeshift sem bloquear threads da API/eventos (zero time.sleep)."""
        if self._timeshift_cache_dir is None:
            return
        with self._state_lock:
            gen = self._timeshift_generation
            effective_keep = keep_dir if keep_dir is not None else self._active_timeshift_session_dir
        with self._ts_cleanup_cond:
            if self._ts_cleanup_stop:
                return
            # Mantem fila enxuta: substitui agendamentos anteriores preservando o token mais recente
            self._ts_cleanup_queue.clear()
            self._ts_cleanup_queue.append((effective_keep, gen))
            self._ts_cleanup_cond.notify_all()

    def flush_timeshift_cleanup(self, timeout: float = 1.5) -> bool:
        """Aguarda a drenagem da fila de limpeza de Timeshift (util em testes deterministas)."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        with self._ts_cleanup_cond:
            while self._ts_cleanup_queue or self._ts_cleanup_running:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._ts_cleanup_cond.wait(timeout=min(0.05, remaining))
            return True

    def cleanup_timeshift_cache(self, *, keep_dir: Path | None = None) -> int:
        """Remove diretorios obsoletos de Timeshift sem time.sleep e sem jamais tocar na sessao ativa."""
        base = self._timeshift_cache_dir
        if base is None or not base.exists():
            return 0
        removed = 0
        try:
            entries = list(base.iterdir())
        except OSError:
            return 0
        for entry in entries:
            with self._state_lock:
                active_dir = self._active_timeshift_session_dir
            protected = [p for p in (keep_dir, active_dir) if p is not None]
            try:
                entry_resolved = entry.resolve()
                if any(entry_resolved == p.resolve() for p in protected):
                    continue
            except OSError:
                continue
            try:
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
                removed += 1
            except OSError:
                # Arquivo ainda em uso por outra sessao: sera coletado na proxima rodada sem sleep bloqueante
                continue
        return removed

    def _on_mpv_log(self, loglevel: str, component: str, message: str) -> None:
        msg = sanitize_log_text((message or "").strip())
        if not msg:
            return
        if loglevel in {"fatal", "error"}:
            with self._state_lock:
                self._recent_mpv_errors.append(f"[{component}] {msg}")
            logger.warning("mpv[%s]: %s", component, msg)
        elif loglevel == "warn" and any(
            token in msg.lower() for token in ("http", "401", "403", "404", "500", "tls", "ssl", "failed", "timeout")
        ):
            with self._state_lock:
                self._recent_mpv_errors.append(f"[{component}] {msg}")
            logger.info("mpv[%s]: %s", component, msg)

    def _on_pause_changed(self, _name: str, value: Any) -> None:
        if self._shutting_down or value is None:
            return
        new_state: str | None = None
        with self._state_lock:
            self._cached_paused = bool(value)
            if self._current_url:
                new_state = "paused" if self._cached_paused else "playing"
        if new_state is not None:
            self._set_state(new_state)

    def _on_mute_changed(self, _name: str, value: Any) -> None:
        if self._shutting_down or value is None:
            return
        with self._state_lock:
            self._cached_muted = bool(value)

    def _on_volume_changed(self, _name: str, value: Any) -> None:
        if self._shutting_down or value is None:
            return
        try:
            vol = max(0, min(100, int(round(float(value)))))
            with self._state_lock:
                self._cached_volume = vol
        except (TypeError, ValueError):
            pass

    def _on_aid_changed(self, _name: str, value: Any) -> None:
        if self._shutting_down or value is None:
            return
        with self._state_lock:
            self._cached_aid = value
            self._refresh_selected_flags_in_cache_locked()

    def _on_sid_changed(self, _name: str, value: Any) -> None:
        if self._shutting_down or value is None:
            return
        with self._state_lock:
            self._cached_sid = value
            self._refresh_selected_flags_in_cache_locked()

    def _on_aspect_changed(self, _name: str, value: Any) -> None:
        if self._shutting_down or value is None:
            return
        val = str(value).strip()
        with self._state_lock:
            if val in {"16:9", "4:3", "21:9"}:
                self._cached_aspect = val
            elif val in {"-1", "-1.000000", "no", ""}:
                if self._cached_aspect not in {"fill", "stretch"}:
                    self._cached_aspect = "auto"

    def _refresh_selected_flags_in_cache_locked(self) -> None:
        if not self._tracks:
            return
        updated: list[TrackInfo] = []
        for tr in self._tracks:
            if tr.track_type == "audio" and isinstance(self._cached_aid, int):
                sel = tr.track_id == self._cached_aid
            elif tr.track_type == "sub":
                if self._cached_sid in (False, "no", None):
                    sel = False
                elif isinstance(self._cached_sid, int):
                    sel = tr.track_id == self._cached_sid
                else:
                    sel = tr.selected
            else:
                sel = tr.selected
            updated.append(
                TrackInfo(
                    track_id=tr.track_id,
                    track_type=tr.track_type,
                    label=tr.label,
                    lang=tr.lang,
                    selected=sel,
                )
            )
        self._tracks = updated

    def _on_buffering_changed(self, _name: str, value: Any) -> None:
        if self._shutting_down or value is None:
            return
        new_state: str | None = None
        with self._state_lock:
            if bool(value):
                new_state = "buffering"
            elif self._current_url:
                new_state = "paused" if self._cached_paused else "playing"
        if new_state is not None:
            self._set_state(new_state)

    def _on_core_idle(self, _name: str, value: Any) -> None:
        if self._shutting_down or value is None:
            return
        new_state: str | None = None
        with self._state_lock:
            self._cached_core_idle = bool(value)
            if not self._cached_core_idle and self._current_url:
                self._reconnect_attempt = 0
                self._last_error_msg = None
                new_state = "paused" if self._cached_paused else "playing"
        if new_state is not None:
            self._set_state(new_state)

    def _on_playback_restart(self, _event: Any) -> None:
        """Disparado pelo libmpv no primeiro quadro decodificado: limpa imediatamente 'Conectando ao stream...'."""
        if self._shutting_down:
            return
        new_state: str | None = None
        with self._state_lock:
            if not self._current_url:
                return
            self._cached_core_idle = False
            self._reconnect_attempt = 0
            self._last_error_msg = None
            new_state = "paused" if self._cached_paused else "playing"
        if new_state is not None:
            self._set_state(new_state)

    def _on_time_pos(self, _name: str, value: Any) -> None:
        if self._shutting_down or value is None:
            return
        pos = self._sanitize_non_negative_float(value)
        if pos is None:
            return
        new_state: str | None = None
        emit_ts: tuple[float, float, float] | None = None
        with self._state_lock:
            self._current_position = pos
            dur = self._effective_duration_locked()
            if pos > 0.0 and self._current_url and self._state in {"loading", "connecting", "buffering"}:
                self._cached_core_idle = False
                self._last_error_msg = None
                new_state = "paused" if self._cached_paused else "playing"
            if self._current_is_live:
                if self._current_position > self._timeshift_end:
                    self._timeshift_end = self._current_position
                if self._timeshift_end > 0:
                    min_start = max(self._timeshift_start, self._timeshift_end - self._timeshift_max_seconds)
                    emit_ts = (min_start, self._current_position, self._timeshift_end)
        if new_state is not None:
            self._set_state(new_state)
        self.position_changed.emit(pos, dur)
        if emit_ts is not None:
            self.timeshift_changed.emit(*emit_ts)

    def _on_duration(self, _name: str, value: Any) -> None:
        if self._shutting_down:
            return
        if value is None:
            with self._state_lock:
                self._current_duration = 0.0
                pos = self._current_position
                eff_dur = self._effective_duration_locked()
            self.position_changed.emit(pos, eff_dur)
            return
        dur = self._sanitize_non_negative_float(value)
        if dur is None:
            return
        with self._state_lock:
            self._current_duration = dur
            pos = self._current_position
            eff_dur = self._effective_duration_locked()
        self.position_changed.emit(pos, eff_dur)

    def _on_time_remaining(self, _name: str, value: Any) -> None:
        if self._shutting_down:
            return
        rem = self._sanitize_non_negative_float(value)
        emit_pair: tuple[float, float] | None = None
        with self._state_lock:
            self._time_remaining = rem
            if self._current_duration <= 0.0 and rem is not None and rem > 0.0 and self._seekable is True:
                eff_dur = self._effective_duration_locked()
                if eff_dur > 0.0:
                    emit_pair = (self._current_position, eff_dur)
        if emit_pair is not None:
            self.position_changed.emit(*emit_pair)

    def _on_seekable(self, _name: str, value: Any) -> None:
        if self._shutting_down:
            return
        with self._state_lock:
            self._seekable = None if value is None else bool(value)

    def _on_demuxer_cache_state(self, _name: str, value: Any) -> None:
        if self._shutting_down or not isinstance(value, dict):
            return
        ranges = value.get("seekable-ranges")
        if not isinstance(ranges, list) or not ranges:
            return
        starts: list[float] = []
        ends: list[float] = []
        for rng in ranges:
            if isinstance(rng, dict) and "start" in rng and "end" in rng:
                try:
                    starts.append(float(rng["start"]))
                    ends.append(float(rng["end"]))
                except (TypeError, ValueError):
                    continue
        if not starts or not ends:
            return

        buf_end = max(ends)
        raw_start = min(starts)
        buf_start = max(raw_start, buf_end - self._timeshift_max_seconds)
        with self._state_lock:
            if not self._current_is_live:
                return
            self._timeshift_start = buf_start
            self._timeshift_end = buf_end
            if self._timeshift_enabled and (buf_end - buf_start) >= 5.0:
                self._timeshift_demuxer_seekable = True
            cur = self._current_position if self._current_position > 0 else buf_end
        self.timeshift_changed.emit(buf_start, cur, buf_end)

    def _on_video_params(self, _name: str, value: Any) -> None:
        if self._shutting_down:
            return
        if not isinstance(value, dict):
            return
        try:
            w = max(0, int(value.get("w") or value.get("dw") or 0))
            h = max(0, int(value.get("h") or value.get("dh") or 0))
        except (TypeError, ValueError):
            return
        if w > 0 and h > 0:
            with self._state_lock:
                self._video_width = w
                self._video_height = h

    def _on_track_list(self, _name: str, value: Any) -> None:
        if self._shutting_down or not isinstance(value, list):
            return
        tracks: list[TrackInfo] = []
        new_aid: int | None = None
        new_sid: int | None = None
        sel_vid_w = 0
        sel_vid_h = 0
        for entry in value:
            if not isinstance(entry, dict):
                continue
            ttype = entry.get("type")
            if ttype == "video" and not entry.get("albumart"):
                if bool(entry.get("selected", False)):
                    try:
                        vw = max(0, int(entry.get("demux-w") or entry.get("w") or 0))
                        vh = max(0, int(entry.get("demux-h") or entry.get("h") or 0))
                        if vw > 0 and vh > 0:
                            sel_vid_w, sel_vid_h = vw, vh
                    except (TypeError, ValueError):
                        pass
                continue
            if ttype not in {"audio", "sub"}:
                continue
            tid = entry.get("id")
            if tid is None:
                continue
            lang = str(entry.get("lang") or "").strip()
            title = str(entry.get("title") or "").strip()
            codec = str(entry.get("codec") or "").strip()
            parts = [p for p in (title, lang.upper() if lang else "", codec) if p]
            label = " · ".join(parts) if parts else f"Faixa {tid}"
            selected = bool(entry.get("selected", False))
            if selected and ttype == "audio":
                new_aid = int(tid)
            elif selected and ttype == "sub":
                new_sid = int(tid)
            tracks.append(
                TrackInfo(
                    track_id=int(tid),
                    track_type=str(ttype),
                    label=label,
                    lang=lang,
                    selected=selected,
                )
            )

        best_vid_to_select: int | None = None
        cur_sid = 0
        with self._state_lock:
            if new_aid is not None:
                self._cached_aid = new_aid
            if new_sid is not None:
                self._cached_sid = new_sid
            if sel_vid_w > 0 and sel_vid_h > 0:
                self._video_width = sel_vid_w
                self._video_height = sel_vid_h
            self._tracks = tracks
            if not self._manual_vid_selected:
                candidate = select_highest_quality_video_track(value)
                if candidate is not None and candidate != self._auto_selected_vid:
                    self._auto_selected_vid = candidate
                    best_vid_to_select = candidate
                    cur_sid = self._play_session_id

        if best_vid_to_select is not None:
            chosen_vid = best_vid_to_select

            def _do_select_vid(player: Any) -> None:
                try:
                    player.vid = chosen_vid
                except Exception as exc:
                    logger.debug("Aviso ao selecionar faixa de video maxima (%s): %s", chosen_vid, exc)

            self._enqueue_mpv(_do_select_vid, kind="vid", coalesce_key="vid", session_id=cur_sid)

        self.tracks_changed.emit(list(tracks))

    def _on_file_loaded(self, _event: Any) -> None:
        if self._shutting_down:
            return
        target_seek: float | None = None
        with self._state_lock:
            self._reconnect_attempt = 0
            self._last_error_msg = None
            self._cached_core_idle = False
            if self._pending_seek and self._pending_seek > 5.0 and not self._current_is_live:
                target_seek = self._pending_seek
                self._pending_seek = None
            new_state = "paused" if self._cached_paused else "playing"
        if target_seek is not None:
            self.seek(target_seek)
        self._set_state(new_state)

    def _on_end_file(self, event: Any) -> None:
        if self._shutting_down:
            return
        with self._state_lock:
            event_sid = self._play_session_id
        reason = "unknown"
        error_detail = ""
        try:
            data = getattr(event, "data", None)
            if isinstance(data, dict):
                reason = str(data.get("reason", "unknown"))
                err = data.get("file_error")
                if err:
                    error_detail = str(err)
            elif data is not None:
                raw_reason = getattr(data, "reason", None)
                reason_map = {0: "eof", 2: "stop", 3: "quit", 4: "error", 5: "redirect"}
                reason = reason_map.get(raw_reason, str(raw_reason))
                err = getattr(data, "error", 0)
                if err:
                    error_detail = f"codigo {err}"
        except Exception:
            pass
        threading.Thread(
            target=self._handle_end_file,
            args=(reason, error_detail, event_sid),
            daemon=True,
        ).start()

    def _handle_end_file(self, reason: str, error_detail: str, session_id: int | None = None) -> None:
        if self._shutting_down:
            return
        with self._state_lock:
            if session_id is not None and session_id != self._play_session_id:
                return
            stopping = self._stopping_intentionally
            is_live = self._current_is_live
            cur_url = self._current_url
            if stopping or reason in {"stop", "quit"}:
                self._stopping_intentionally = False
                self._cached_core_idle = True
                self._eof_reached = False
                self._stop_reason = "stop" if (stopping or reason == "stop") else reason
                action = "stopped_quiet"
            elif reason == "error" or (reason == "eof" and is_live and cur_url):
                if self._reconnect_attempt < self._max_reconnect_attempts and cur_url:
                    self._reconnect_attempt += 1
                    attempt = self._reconnect_attempt
                    max_att = self._max_reconnect_attempts
                    self._eof_reached = False
                    self._stop_reason = "reconnecting"
                    action = "reconnect"
                else:
                    recent_diag = " | ".join(self._recent_mpv_errors) if self._recent_mpv_errors else ""
                    last_err_tok = self._recent_mpv_errors[-1] if self._recent_mpv_errors else ""
                    msg = "Não foi possível reproduzir este fluxo no momento."
                    if last_err_tok:
                        msg += f" Motivo: {last_err_tok}"
                    elif error_detail:
                        msg += f" ({error_detail})"
                    self._last_error_msg = msg
                    self._cached_core_idle = True
                    self._eof_reached = False
                    self._stop_reason = "error"
                    action = "error"
            else:
                self._cached_core_idle = True
                self._eof_reached = reason == "eof" and not is_live
                self._stop_reason = str(reason or "eof")
                action = "ended"

        if session_id is not None:
            with self._state_lock:
                if self._shutting_down or session_id != self._play_session_id:
                    return

        if action == "stopped_quiet":
            self._set_state("stopped")
            return
        if action == "reconnect":
            delay_secs = 2.0 * (2 ** (attempt - 1))
            self.reconnecting.emit(attempt, max_att)
            self._set_state("reconnecting")
            self._cancel_reconnect_timer()
            if session_id is not None:
                with self._state_lock:
                    if self._shutting_down or session_id != self._play_session_id:
                        return
            timer = threading.Timer(delay_secs, self._execute_reconnect)
            timer.daemon = True
            with self._lock:
                self._reconnect_timer = timer
            timer.start()
            return
        if action == "error":
            safe_url = sanitize_log_text(cur_url or "")
            logger.error(
                "Falha ao reproduzir stream (%s) detalhe=%s motivo_mpv=%s",
                safe_url,
                error_detail or reason,
                recent_diag or "sem detalhes adicionais",
            )
            self._set_state("error")
            self.error_occurred.emit(msg)
            return

        self._set_state("stopped")
        self.playback_ended.emit()

    def _execute_reconnect(self) -> None:
        if self._shutting_down:
            return
        with self._state_lock:
            cur_url = self._current_url
            if not cur_url:
                return
            session_id = self._play_session_id
            is_live = self._current_is_live
            need_resolve = (
                not is_live
                and not self._vod_redirect_resolved
                and cur_url.lower().startswith(("http://", "https://"))
            )
            if need_resolve:
                self._vod_redirect_resolved = True
            ua = self._current_user_agent
            ref = self._current_referrer

        url_to_play = cur_url
        if need_resolve:
            final_url = resolve_vod_redirect_url(
                cur_url,
                user_agent=ua,
                referrer=ref,
                transport=self._http_transport,
            )
            with self._state_lock:
                if self._shutting_down or session_id != self._play_session_id:
                    return
                if final_url and final_url != cur_url:
                    logger.info(
                        "Redirecionamento VOD resolvido: %s -> %s",
                        sanitize_log_text(cur_url),
                        sanitize_log_text(final_url),
                    )
                    self._current_url = final_url
                    url_to_play = final_url

        def _do(player: Any) -> None:
            if not is_live:
                self._apply_stream_cache_profile(player, is_live=False)
            try:
                player["hls-bitrate"] = "max"
            except Exception:
                pass
            player.pause = False
            player.play(url_to_play)

        self._enqueue_mpv(_do, kind="reconnect", session_id=session_id)

    def play(
        self,
        url: str,
        *,
        start_position: float = 0.0,
        is_live: bool = False,
        vlc_opts: dict[str, str] | None = None,
        allow_local_file: bool = False,
    ) -> None:
        if not self._available or self._mpv is None:
            msg = self._init_error or "Motor de reproducao indisponivel."
            with self._state_lock:
                self._last_error_msg = msg
            self._set_state("error")
            self.error_occurred.emit(msg)
            return

        clean_url = (url or "").strip()
        if not clean_url:
            msg = "URL de reproducao vazia."
            with self._state_lock:
                self._last_error_msg = msg
            self._set_state("error")
            self.error_occurred.emit(msg)
            return

        url_allowed = is_safe_http_url(clean_url)
        if not url_allowed:
            # Permite arquivo local de midia somente quando nao e URI com esquema bloqueado (ex.: file://, lua://, avdevice://)
            if allow_local_file or ("://" not in clean_url):
                url_allowed = is_safe_local_media_path(clean_url, require_exists=False)
        if not url_allowed:
            msg = "Protocolo de mídia bloqueado por segurança. Utilize apenas URLs http:// ou https://."
            logger.warning("Reproducao bloqueada por seguranca: %s", sanitize_log_text(clean_url))
            with self._state_lock:
                self._last_error_msg = msg
            self._set_state("error")
            self.error_occurred.emit(msg)
            return

        self._cancel_reconnect_timer()

        with self._state_lock:
            self._play_session_id += 1
            new_sid = self._play_session_id
            self._timeshift_generation += 1
            self._vod_redirect_resolved = False
            self._reconnect_attempt = 0
            self._recent_mpv_errors.clear()
            self._tracks = []
            self._last_error_msg = None
            self._stopping_intentionally = False
            self._eof_reached = False
            self._stop_reason = ""
            self._current_url = clean_url
            self._current_is_live = is_live
            self._current_media_kind = self._classify_media_kind(clean_url, is_live=is_live)
            self._current_user_agent = USER_AGENT
            self._current_referrer = None
            self._current_position = 0.0
            self._current_duration = 0.0
            self._time_remaining = None
            self._seekable = None
            self._timeshift_start = 0.0
            self._timeshift_end = 0.0
            self._timeshift_demuxer_seekable = False
            self._cached_paused = False
            self._cached_core_idle = True
            self._video_width = 0
            self._video_height = 0
            self._manual_vid_selected = False
            self._auto_selected_vid = None
            self._pending_seek = start_position if (start_position > 5.0 and not is_live) else None

        opts_copy = dict(vlc_opts) if vlc_opts else None
        self._set_state("loading")

        def _do_play(player: Any) -> None:
            self._apply_stream_cache_profile(player, is_live=is_live)
            try:
                player["hls-bitrate"] = "max"
            except Exception:
                pass
            try:
                ua = (opts_copy.get("http-user-agent") if opts_copy else None) or IPTV_DEFAULT_USER_AGENT
                with self._state_lock:
                    self._current_user_agent = ua
                player.user_agent = ua
                ref = opts_copy.get("http-referrer") if opts_copy else None
                with self._state_lock:
                    self._current_referrer = ref
                if ref:
                    player.referrer = ref
                elif hasattr(player, "referrer"):
                    player.referrer = ""
            except Exception:
                pass
            try:
                player.pause = False
                player.play(clean_url)
            except Exception as exc:
                logger.error("Erro ao iniciar reproducao no MPV: %s", exc)
                err_msg = f"Falha ao abrir midia: {exc}"
                with self._state_lock:
                    self._last_error_msg = err_msg
                self._set_state("error")
                self.error_occurred.emit(err_msg)

        self._enqueue_mpv(_do_play, kind="play", session_id=new_sid, drop_stale_before=new_sid)

    def stop(self) -> None:
        self._cancel_reconnect_timer()
        with self._state_lock:
            self._play_session_id += 1
            stop_sid = self._play_session_id
            self._vod_redirect_resolved = False
            self._stopping_intentionally = True
            self._eof_reached = False
            self._stop_reason = "stop"
            self._recent_mpv_errors.clear()
            self._current_url = None
            self._video_width = 0
            self._video_height = 0
            self._manual_vid_selected = False
            self._auto_selected_vid = None
            self._current_position = 0.0
            self._current_duration = 0.0
            self._time_remaining = None
            self._seekable = None
            self._timeshift_start = 0.0
            self._timeshift_end = 0.0
            self._timeshift_demuxer_seekable = False
            self._tracks = []
            self._cached_paused = False
            self._cached_core_idle = True

        def _do_stop(player: Any) -> None:
            try:
                if hasattr(player, "stop"):
                    player.stop()
                else:
                    player.command("stop")
            except Exception:
                pass
            with self._state_lock:
                self._timeshift_generation += 1
                self._active_timeshift_session_dir = None
            self.schedule_timeshift_cleanup(keep_dir=None)

        self._enqueue_mpv(_do_stop, kind="stop", session_id=stop_sid, drop_stale_before=stop_sid)
        self._set_state("stopped")

    def toggle_pause(self) -> None:
        new_state: str | None = None
        with self._state_lock:
            new_paused = not self._cached_paused
            self._cached_paused = new_paused
            sid = self._play_session_id
            if self._current_url:
                new_state = "paused" if new_paused else "playing"
        if new_state is not None:
            self._set_state(new_state)

        def _do(player: Any) -> None:
            player.pause = new_paused

        self._enqueue_mpv(_do, kind="pause", coalesce_key="pause", session_id=sid)

    def is_paused(self) -> bool:
        with self._state_lock:
            return self._cached_paused

    @staticmethod
    def _sanitize_non_negative_float(value: Any) -> float | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(num) or num < 0.0:
            return None
        return num

    def _effective_duration_locked(self) -> float:
        """Retorna duracao efetiva confiavel sob _state_lock (com fallback via time-remaining)."""
        if self._current_duration > 0.0 and math.isfinite(self._current_duration):
            return self._current_duration
        if (
            not self._current_is_live
            and self._seekable is True
            and self._time_remaining is not None
            and self._time_remaining > 0.0
            and math.isfinite(self._time_remaining)
        ):
            pos = max(0.0, self._current_position) if math.isfinite(self._current_position) else 0.0
            return pos + self._time_remaining
        return 0.0

    def _is_seekable_locked(self) -> bool:
        """Determina se a midia atual aceita seek com seguranca sob _state_lock."""
        if not self._current_url:
            return False
        if self._current_is_live:
            if not self._timeshift_enabled:
                return False
            span = max(0.0, self._timeshift_end - self._timeshift_start)
            if span < 5.0:
                return False
            if self._timeshift_demuxer_seekable:
                return True
            return self._seekable is not False
        if self._seekable is False:
            return False
        if self._current_media_kind == "hls":
            # HLS respeita explicitamente seekable e duracao reportados pelo demuxer
            if self._seekable is None:
                return self._effective_duration_locked() > 0.0
            return bool(self._seekable) and self._effective_duration_locked() > 0.0
        if self._seekable is True:
            return True
        return self._effective_duration_locked() > 0.0

    def seek(self, seconds: float) -> None:
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or not math.isfinite(float(seconds)):
            return
        target = max(0.0, float(seconds))
        with self._state_lock:
            if self._current_is_live:
                if not self._is_seekable_locked():
                    return
                min_pos = max(self._timeshift_start, self._timeshift_end - self._timeshift_max_seconds)
                max_pos = max(min_pos, self._timeshift_end)
                target = max(min_pos, min(max_pos, target))
            else:
                if self._seekable is False:
                    return
                eff_dur = self._effective_duration_locked()
                if eff_dur > 0.0:
                    target = min(eff_dur, target)
            self._current_position = target
            self._eof_reached = False
            self._stop_reason = ""
            sid = self._play_session_id

        def _do(player: Any) -> None:
            player.seek(target, reference="absolute")

        self._enqueue_mpv(_do, kind="seek", coalesce_key="seek", session_id=sid)

    def seek_relative(self, delta_seconds: float) -> float | None:
        """Executa salto relativo seguro (-10s/+10s) respeitando limites da midia e session_id."""
        if (
            not isinstance(delta_seconds, (int, float))
            or isinstance(delta_seconds, bool)
            or not math.isfinite(float(delta_seconds))
        ):
            return None
        delta = float(delta_seconds)
        with self._state_lock:
            if not self._is_seekable_locked():
                return None
            if self._current_is_live:
                min_pos = max(self._timeshift_start, self._timeshift_end - self._timeshift_max_seconds)
                max_pos = max(min_pos, self._timeshift_end)
                base_pos = self._current_position if self._current_position > 0.0 else max_pos
                target = max(min_pos, min(max_pos, base_pos + delta))
            else:
                eff_dur = self._effective_duration_locked()
                base_pos = max(0.0, self._current_position) if math.isfinite(self._current_position) else 0.0
                target = max(0.0, base_pos + delta)
                if eff_dur > 0.0:
                    target = min(eff_dur, target)
            self._current_position = target
            self._eof_reached = False
            self._stop_reason = ""
            sid = self._play_session_id

        def _do(player: Any) -> None:
            player.seek(target, reference="absolute")

        self._enqueue_mpv(_do, kind="seek", coalesce_key="seek", session_id=sid)
        return target

    def seek_timeshift(self, target_seconds: float) -> None:
        with self._state_lock:
            is_live = self._current_is_live
            if is_live and not self._is_seekable_locked():
                return
            ts_start = self._timeshift_start
            ts_end = self._timeshift_end
        if not is_live:
            self.seek(target_seconds)
            return
        min_pos = max(ts_start, ts_end - self._timeshift_max_seconds)
        max_pos = max(min_pos, ts_end)
        clamped = max(min_pos, min(max_pos, float(target_seconds)))
        self.seek(clamped)

    def seek_live_edge(self, target_seconds: float | None = None) -> None:
        with self._state_lock:
            if not self._is_seekable_locked():
                return
            self._cached_paused = False
            ts_start = self._timeshift_start
            ts_end = self._timeshift_end
            sid = self._play_session_id

        anchor_target: float | None = None
        if target_seconds is not None:
            try:
                parsed = float(target_seconds)
                if parsed > 0:
                    anchor_target = parsed
            except (TypeError, ValueError):
                anchor_target = None

        def _do(player: Any) -> None:
            try:
                if anchor_target is not None and ts_end > 2.0:
                    # Salta exatamente para a ancora ao vivo preservando o buffer de protecao a frente
                    max_safe = max(ts_start, ts_end - 1.0)
                    target = max(ts_start, min(max_safe, anchor_target))
                    player.seek(target, reference="absolute")
                elif ts_end > 2.0:
                    target = max(ts_start, ts_end - 1.0)
                    player.seek(target, reference="absolute")
                else:
                    player.seek(100, reference="absolute-percent")
                player.pause = False
            except Exception as exc:
                logger.warning("Aviso ao saltar para ponta ao vivo: %s", exc)

        self._enqueue_mpv(_do, kind="seek", coalesce_key="seek", session_id=sid)

    def set_volume(self, volume: int) -> None:
        clamped = max(0, min(100, int(volume)))
        with self._state_lock:
            self._cached_volume = clamped

        def _do(player: Any) -> None:
            player.volume = clamped

        self._enqueue_mpv(_do, kind="volume", coalesce_key="volume")

    def get_volume(self) -> int:
        with self._state_lock:
            return self._cached_volume

    def set_mute(self, muted: bool) -> None:
        val = bool(muted)
        with self._state_lock:
            self._cached_muted = val

        def _do(player: Any) -> None:
            player.mute = val

        self._enqueue_mpv(_do, kind="mute", coalesce_key="mute")

    def is_muted(self) -> bool:
        with self._state_lock:
            return self._cached_muted

    def _apply_subtitle_margins_to_player(self, player: Any) -> None:
        """Garante legendas dentro da area visivel do quadro mesmo em modo Preencher tela (panscan=1.0)."""
        for prop, val in (
            ("sub-use-margins", False),
            ("sub-ass-force-margins", False),
            ("sub-margin-y", 28),
        ):
            try:
                player[prop] = val
            except Exception:
                pass

    def set_aspect_ratio(self, mode: str) -> None:
        clean_mode = str(mode or "auto")
        with self._state_lock:
            self._cached_aspect = clean_mode

        def _do(player: Any) -> None:
            try:
                self._apply_subtitle_margins_to_player(player)
                if clean_mode in {"fill", "stretch"}:
                    player["video-aspect-override"] = "-1"
                    player.panscan = 1.0
                elif clean_mode in {"16:9", "4:3", "21:9"}:
                    player.panscan = 0.0
                    player["video-aspect-override"] = clean_mode
                else:
                    player.panscan = 0.0
                    player["video-aspect-override"] = "-1"
            except Exception as exc:
                logger.warning("Falha ao ajustar proporcao (%s): %s", clean_mode, exc)

        self._enqueue_mpv(_do, kind="aspect", coalesce_key="aspect")

    def set_hwdec(self, mode: str) -> None:
        self._hwdec = mode or "auto-safe"
        if self._headless:
            return
        target = self._hwdec

        def _do(player: Any) -> None:
            try:
                player.hwdec = target
            except Exception as exc:
                logger.warning("Falha ao ajustar hwdec (%s): %s", target, exc)

        self._enqueue_mpv(_do, kind="hwdec", coalesce_key="hwdec")

    def set_max_reconnect_attempts(self, attempts: int) -> None:
        self._max_reconnect_attempts = max(0, min(10, int(attempts)))

    def set_audio_track(self, track_id: int) -> None:
        tid = int(track_id)
        with self._state_lock:
            self._cached_aid = tid
            sid = self._play_session_id
            self._refresh_selected_flags_in_cache_locked()

        def _do(player: Any) -> None:
            try:
                player.aid = tid
            except Exception as exc:
                logger.warning("Falha ao selecionar faixa de audio %s: %s", tid, exc)

        self._enqueue_mpv(_do, kind="aid", coalesce_key="aid", session_id=sid)

    def set_subtitle_track(self, track_id: int | str) -> None:
        val: int | str = "no" if str(track_id) == "no" else int(track_id)
        with self._state_lock:
            self._cached_sid = val
            sid = self._play_session_id
            self._refresh_selected_flags_in_cache_locked()

        def _do(player: Any) -> None:
            try:
                player.sid = val
            except Exception as exc:
                logger.warning("Falha ao selecionar legenda %s: %s", val, exc)

        self._enqueue_mpv(_do, kind="sid", coalesce_key="sid", session_id=sid)

    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        with self._state_lock:
            self._stopping_intentionally = True
        self._cancel_reconnect_timer()
        with self._cmd_cond:
            self._cmd_stop = True
            self._cmd_deque.clear()
            self._cmd_cond.notify_all()
        if self._cmd_thread.is_alive():
            self._cmd_thread.join(timeout=1.5)
        with self._ts_cleanup_cond:
            self._ts_cleanup_stop = True
            self._ts_cleanup_queue.clear()
            self._ts_cleanup_cond.notify_all()
        if self._ts_cleanup_thread.is_alive():
            self._ts_cleanup_thread.join(timeout=1.5)

        with self._lock:
            player = self._mpv
            self._mpv = None
            self._available = False
        if player is not None:
            try:
                player.terminate()
                logger.info("Motor libmpv encerrado com seguranca.")
            except Exception as exc:
                logger.warning("Aviso ao encerrar libmpv: %s", exc)
        with self._state_lock:
            self._active_timeshift_session_dir = None
        self.cleanup_timeshift_cache()


# Alias semantico para compatibilidade
PlaybackService = PlaybackEngine
