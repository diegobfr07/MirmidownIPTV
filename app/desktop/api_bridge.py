"""Ponte Python <-> JavaScript (js_api do pywebview) para o Mirmidown IPTV."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from app.core.config import (
    ALLOWED_DOWNLOAD_CONCURRENT,
    ALLOWED_DOWNLOAD_SPEED_LIMITS_MBS,
    APP_NAME,
    APP_VERSION,
    DEFAULT_BUFFER_SECS,
    DEFAULT_TIMESHIFT_MAX_DISK_MB,
    AppPaths,
    normalize_buffer_secs,
    normalize_timeshift_minutes,
    timeshift_disk_mb_to_minutes,
    timeshift_minutes_to_disk_mb,
)
from app.core.security import is_safe_http_url, is_safe_local_media_path
from app.core.credentials import (
    format_clean_server_url,
    get_custom_source_nickname,
    get_preferred_source_label,
    get_technical_profile_label,
)
from app.desktop.local_server import decode_thumb_token, encode_thumb_url
from app.desktop.win32_host import POPUP_TOGGLE_GUARD_SECS, NativeMpvHost
from app.models.entities import (
    HistoryEntry,
    MediaItem,
    MediaType,
    ParsedSourceCandidate,
    SeriesSummary,
    SourceProfile,
    SourceType,
)
from app.repositories.media_repo import format_episode_code
from app.services.booster_service import BoosterService
from app.services.download_service import DownloadService, normalize_download_title
from app.services.media_service import MediaService
from app.services.metadata_service import MetadataService
from app.services.network_telemetry_service import NetworkTelemetryService
from app.services.playback_service import PlaybackEngine, resolve_vod_redirect_url
from app.services.playlist_analyzer import PlaylistAnalysisResult, PlaylistAnalyzer
from app.services.source_manager import SourceManager
from app.services.thumb_cache_service import ThumbCacheService
from app.services.txt_importer import deduplicate_candidates
from app.utils.image_cache import ImageCache
from app.utils.ram_watchdog import RamWatchdog

logger = logging.getLogger("mirmidown.api")

ASPECT_MENU_OPTIONS: tuple[tuple[str, str], ...] = (
    ("auto", "Automático"),
    ("16:9", "16:9 Widescreen"),
    ("4:3", "4:3 Clássico"),
    ("21:9", "21:9 Cinema"),
    ("stretch", "Preencher tela"),
)


def _serialize_source(src: SourceProfile) -> dict[str, Any]:
    tech = get_technical_profile_label(src.url_or_path, src.username)
    custom = get_custom_source_nickname(src.name, src.url_or_path, src.username)
    preferred = get_preferred_source_label(src.name, src.url_or_path, src.username)
    clean_server = (
        format_clean_server_url(src.url_or_path)
        if src.source_type != SourceType.M3U_FILE
        else src.url_or_path
    )
    return {
        "id": src.id,
        "name": src.name,
        "custom_nickname": custom,
        "preferred_name": preferred,
        "technical_profile": tech,
        "source_type": src.source_type.value,
        "server": clean_server,
        "url_or_path": src.url_or_path,
        "username": src.username or "",
        "epg_url": src.epg_url or "",
        "is_active": bool(src.is_active),
        "last_status": src.last_status or "",
        "last_status_message": src.last_status_message or "",
        "item_count": int(src.item_count or 0),
        "live_count": int(src.live_count or 0),
        "movie_count": int(src.movie_count or 0),
        "series_count": int(src.series_count or 0),
        "detected_format": src.detected_format or "",
        "country_code": (src.country_code or "UNKNOWN").upper(),
        "is_brazilian": bool(src.is_brazilian),
        "analysis_status": src.analysis_status or "",
        "analysis_message": src.analysis_message or "",
        "analyzed_at": src.analyzed_at or "",
        "active_connections": src.active_connections,
        "max_connections": src.max_connections,
        "expires_at": src.expires_at or "",
        "allow_insecure_tls": bool(getattr(src, "allow_insecure_tls", True)),
    }


def _serialize_item(item: MediaItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "source_id": item.source_id,
        "title": item.title,
        "media_type": item.media_type.value,
        "category": item.category,
        "logo_url": item.logo_url or "",
        "thumb_url": encode_thumb_url(item.logo_url) or "",
        "series_title": item.series_title or "",
        "season_number": item.season_number,
        "episode_number": item.episode_number,
        "year": item.year,
        "is_favorite": bool(item.is_favorite),
    }


def _serialize_series(series: SeriesSummary) -> dict[str, Any]:
    return {
        "source_id": series.source_id,
        "series_title": series.series_title,
        "category": series.category,
        "season_count": int(series.season_count),
        "episode_count": int(series.episode_count),
        "poster_url": series.poster_url or "",
        "thumb_url": encode_thumb_url(series.poster_url) or "",
    }


def _serialize_history(entry: HistoryEntry) -> dict[str, Any]:
    pct = (
        int(min(100, max(0, (entry.position_seconds / entry.duration_seconds) * 100)))
        if entry.duration_seconds > 0
        else 100
    )
    return {
        "id": entry.id,
        "media_item_id": entry.media_item_id,
        "source_id": entry.source_id,
        "title": entry.title,
        "media_type": entry.media_type.value,
        "category": entry.category,
        "logo_url": entry.logo_url or "",
        "thumb_url": encode_thumb_url(entry.logo_url) or "",
        "position_seconds": float(entry.position_seconds),
        "duration_seconds": float(entry.duration_seconds),
        "progress_pct": pct,
        "watched_at": entry.watched_at or "",
    }


class ApiBridge:
    """API Python segura exposta via pywebview js_api com integracao total ao SQLite, ImageCache e libmpv."""

    def __init__(
        self,
        *,
        paths: AppPaths,
        source_manager: SourceManager,
        media_service: MediaService,
        download_service: DownloadService,
        image_cache: ImageCache,
        headless_player: bool = False,
        mpv_host: NativeMpvHost | None = None,
        auto_start_telemetry: bool | None = None,
    ) -> None:
        self._paths = paths
        self._source_manager = source_manager
        self._media_service = media_service
        self._download_service = download_service
        self._image_cache = image_cache
        self._headless_player = headless_player
        self._auto_start_telemetry = (
            (not headless_player) if auto_start_telemetry is None else bool(auto_start_telemetry)
        )
        self._mpv_host = mpv_host or NativeMpvHost()
        self._mpv_host.set_video_aspect_provider(self._get_active_video_aspect_ratio)
        self._mpv_host.configure_pip(
            enabled=media_service.get_all_settings().get("pip_on_minimize", "1") != "0",
            is_playback_active=self._is_playback_active_for_pip,
            get_metadata=self._get_pip_metadata,
            on_toggle_pause=self._handle_pip_toggle_pause,
            on_close=self._handle_pip_close,
        )
        self._window: Any = None
        self._is_fullscreen = False
        self._catalog_revision = 1
        self._cleaned_up = False
        self._lock = threading.RLock()

        self._engine: PlaybackEngine | None = None
        self._metadata_service = MetadataService(
            media_service._media_repo,
            source_manager,
        )
        self._booster_service = BoosterService()
        self._telemetry_service = NetworkTelemetryService(db=media_service._library_repo._db)
        self._thumb_cache = ThumbCacheService(
            cache_dir=paths.data_dir / "thumbs_cache",
            media_repo=media_service._media_repo,
            is_playback_active=self._is_video_playing_for_thumb_throttle,
            http_transport=getattr(image_cache, "_http_transport", None),
        )
        self._image_cache.attach_ssd_cache(self._thumb_cache)
        self._playlist_analyzer = PlaylistAnalyzer(
            source_repo=source_manager._source_repo,
            media_repo=media_service._media_repo,
            get_source_password=source_manager.get_source_password,
            is_playback_active=self._is_video_playing_for_thumb_throttle,
            is_busy_cb=self._is_sync_or_batch_running,
            on_source_analyzed=self._on_playlist_analyzed,
            max_workers=3,
            http_transport=getattr(source_manager, "_http_transport", None),
        )
        self._current_item: MediaItem | None = None
        self._current_is_live = False
        self._current_aspect = "auto"
        self._last_history_save = 0.0
        self._last_pointer_activity_ms: int = 0
        self._double_click_seq: int = 0
        self._active_menu_kind: str | None = None
        self._last_closed_menu_kind: str | None = None
        self._last_closed_menu_ts: float = 0.0

        # Worker dedicado para persistencia assincrona de historico e debounce de volume (fora da thread mpv)
        self._persist_cond = threading.Condition()
        self._pending_history: OrderedDict[tuple[int, int | None, str], tuple[MediaItem, float, float]] = OrderedDict()
        self._pending_volume_value: int | None = None
        self._pending_volume_due: float = 0.0
        self._volume_debounce_secs: float = 0.35
        self._persist_force_flush = False
        self._persist_in_progress = False
        self._persist_stop = False
        self._persist_thread = threading.Thread(
            target=self._persistence_worker_loop,
            name="mirmidown2-history-writer",
            daemon=True,
        )
        self._persist_thread.start()

        self._sync_state: dict[str, Any] = {
            "running": False,
            "source_id": None,
            "source_name": "",
            "ok": None,
            "message": "",
            "item_count": 0,
        }
        self._pending_sync_source_id: int | None = None
        self._batch_cancel_event = threading.Event()
        self._batch_state: dict[str, Any] = {
            "running": False,
            "done": 0,
            "tested": 0,
            "total": 0,
            "approved": 0,
            "failed": 0,
            "current_host": "",
            "first_activated_id": None,
            "first_activated_label": "",
            "cancel_requested": False,
            "finished": False,
            "message": "",
            "result": None,
        }
        self._boot_state: dict[str, Any] = {
            "running": False,
            "done": False,
            "skipped": False,
            "stage": 0,
            "progress": 0,
            "label": "Preparando ambiente portátil...",
            "detail": "",
            "db_ready": False,
            "tabs_ready": False,
            "thumbs_done": 0,
            "thumbs_total": 0,
            "thumbs_cached": 0,
            "background_queued": 0,
        }
        self._preloaded_bundle: dict[str, Any] | None = None
        self._ram_watchdog = RamWatchdog(on_trim=self.trim_idle_caches)
        if not headless_player:
            self._ram_watchdog.start()

        if headless_player:
            self._init_playback_engine(wid=None)

        if self._auto_start_telemetry:
            with contextlib.suppress(Exception):
                self._sync_telemetry_for_active_source(panel_visible=False)

    def trim_idle_caches(self) -> dict[str, int]:
        """Libera caches ociosos em RAM sob pressao de memoria sem interromper reproducao ativa."""
        trimmed_thumbs = 0
        with contextlib.suppress(Exception):
            trimmed_thumbs = self._image_cache.trim_memory_cache(keep_ratio=0.25)
        cleared_bundle = 0
        with self._lock:
            if self._preloaded_bundle is not None:
                self._preloaded_bundle = None
                cleared_bundle = 1
        return {"trimmed_thumbs": trimmed_thumbs, "cleared_bundle": cleared_bundle}

    def bind_window(self, window: Any) -> None:
        """Vincula a janela pywebview, aplica DWM/icone e inicializa o libmpv no host Win32."""
        self._window = window
        ico_path = self._paths.assets_dir / "mirmidown.ico"
        wid = self._mpv_host.attach(window, ico_path=ico_path)
        self._init_playback_engine(wid=wid)

    def _init_playback_engine(self, wid: int | None) -> None:
        if self._engine is not None:
            return
        settings = self._media_service.get_all_settings()
        hwdec = settings.get("hwdec", "auto-safe")
        self._current_aspect = settings.get("default_aspect_ratio", "auto")
        volume = self._safe_int(settings.get("volume", "80"), 80)
        reconnect = self._safe_int(settings.get("reconnect_max_attempts", "3"), 3)
        cache_secs = normalize_buffer_secs(settings.get("cache_secs", str(DEFAULT_BUFFER_SECS)))
        ts_enabled = settings.get("timeshift_enabled", "1") != "0"
        ts_disk_mb = self._safe_int(
            settings.get("timeshift_max_disk_mb", str(DEFAULT_TIMESHIFT_MAX_DISK_MB)),
            DEFAULT_TIMESHIFT_MAX_DISK_MB,
        )
        ts_minutes = timeshift_disk_mb_to_minutes(ts_disk_mb)

        engine = PlaybackEngine(
            wid=wid,
            hwdec=hwdec,
            cache_secs=cache_secs,
            max_reconnect_attempts=reconnect,
            timeshift_cache_dir=self._paths.timeshift_cache_dir,
            timeshift_enabled=ts_enabled,
            timeshift_max_disk_mb=ts_disk_mb,
            timeshift_max_minutes=ts_minutes,
            headless=self._headless_player,
        )
        engine.set_volume(volume)
        engine.set_aspect_ratio(self._current_aspect)
        engine.position_changed.connect(self._on_playback_position)
        self._engine = engine

    @property
    def engine(self) -> PlaybackEngine | None:
        return self._engine

    def _persistence_worker_loop(self) -> None:
        """Executa gravacoes de historico e debounce de volume no SQLite fora da thread de eventos do libmpv."""
        while True:
            history_entry: tuple[MediaItem, float, float] | None = None
            volume_to_save: int | None = None
            with self._persist_cond:
                while True:
                    now = time.monotonic()
                    vol_ready = (
                        self._pending_volume_value is not None
                        and (self._persist_stop or self._persist_force_flush or now >= self._pending_volume_due)
                    )
                    if self._pending_history:
                        _, history_entry = self._pending_history.popitem(last=False)
                        self._persist_in_progress = True
                        break
                    if vol_ready:
                        volume_to_save = self._pending_volume_value
                        self._pending_volume_value = None
                        self._pending_volume_due = 0.0
                        self._persist_in_progress = True
                        break
                    if self._persist_stop:
                        return
                    wait_secs = 0.5
                    if self._pending_volume_value is not None:
                        wait_secs = max(0.01, min(0.5, self._pending_volume_due - now))
                    self._persist_cond.wait(timeout=wait_secs)

            try:
                if history_entry is not None:
                    item, pos, dur = history_entry
                    self._media_service.record_playback(
                        item,
                        position_seconds=pos,
                        duration_seconds=dur,
                    )
                elif volume_to_save is not None:
                    self._media_service.set_setting("volume", str(volume_to_save))
            except Exception as exc:
                logger.debug("Aviso ao persistir dados em segundo plano: %s", exc)
            finally:
                with self._persist_cond:
                    self._persist_in_progress = False
                    if not self._pending_history and self._pending_volume_value is None:
                        self._persist_force_flush = False
                        self._persist_cond.notify_all()

    def _schedule_volume_persist(self, volume: int) -> None:
        clamped = max(0, min(100, int(volume)))
        with self._persist_cond:
            if self._persist_stop:
                return
            self._pending_volume_value = clamped
            self._pending_volume_due = time.monotonic() + self._volume_debounce_secs
            self._persist_cond.notify_all()

    def _enqueue_history_save(self, item: MediaItem, position_seconds: float, duration_seconds: float) -> None:
        if item.source_id <= 0:
            return
        key = (int(item.source_id), item.id, item.title)
        with self._persist_cond:
            if self._persist_stop:
                return
            self._pending_history[key] = (item, float(position_seconds), float(duration_seconds))
            self._pending_history.move_to_end(key)
            self._persist_cond.notify_all()

    def flush_persistence(self, timeout: float = 3.0) -> bool:
        """Aguarda a drenagem completa da fila de persistencia (historico + volume pendente) no SQLite."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        with self._persist_cond:
            self._persist_force_flush = True
            self._persist_cond.notify_all()
            while self._pending_history or self._pending_volume_value is not None or self._persist_in_progress:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._persist_cond.wait(timeout=min(0.1, remaining))
            return True

    def _on_playback_position(self, pos: float, dur: float) -> None:
        """Callback da thread de eventos do libmpv: apenas enfileira/coalesce em RAM (zero SQLite aqui)."""
        now = time.monotonic()
        item = self._current_item
        if item is not None and item.source_id > 0 and now - self._last_history_save >= 5.0:
            self._last_history_save = now
            self._enqueue_history_save(item, pos, dur)

    def notify_pointer_move_from_video(self) -> None:
        """Atualiza timestamp atomico em memoria (nunca chama evaluate_js na thread UI WinForms)."""
        self._last_pointer_activity_ms = int(time.monotonic() * 1000)

    def notify_double_click_from_video(self) -> None:
        """Incrementa contador atomico de duplo-clique lido no polling (zero reentrancia WinForms)."""
        self._double_click_seq += 1

    def _bump_revision(self) -> int:
        self._catalog_revision += 1
        self._media_service.invalidate_cache()
        self._preloaded_bundle = None
        return self._catalog_revision

    def _build_preloaded_bundle_for_source(self, source_id: int) -> dict[str, Any]:
        """Serializa os 4 caches principais em RAM (Inicio, TV ao vivo, Filmes e Series) para troca instantanea."""
        home_payload = self.get_home_data()
        live_cats = self.get_categories("live")
        live_items = self.get_live_channels("Todas", "", 300)
        movies_cats = self.get_categories("movie")
        movies_items = self.get_movies("Todas", "", 240)
        series_cats = self.get_categories("series")
        series_items = self.get_series("Todas", "", 200)
        bundle = {
            "revision": self._catalog_revision,
            "source_id": source_id,
            "home": home_payload,
            "live": {"categories": live_cats, "items": live_items},
            "movies": {"categories": movies_cats, "items": movies_items},
            "series": {"categories": series_cats, "items": series_items},
        }
        self._preloaded_bundle = bundle
        return bundle

    def run_heavy_boot_preload(
        self,
        *,
        priority_thumb_timeout_secs: float = 5.5,
        priority_per_tab: int = 36,
    ) -> dict[str, Any]:
        """Executa o pipeline completo de aquecimento na abertura (Etapa 1 DB -> Etapa 2 4 abas RAM -> Etapa 3 miniaturas)."""
        sources = self._source_manager.list_sources()
        active = self._source_manager.get_active_source()

        # Sem fonte cadastrada: pula etapas 2 e 3 imediatamente sem espera
        if not sources or active is None or active.id is None:
            with self._lock:
                self._boot_state = {
                    "running": False,
                    "done": True,
                    "skipped": True,
                    "stage": 3,
                    "progress": 100,
                    "label": "Pronto para configurar suas fontes IPTV",
                    "detail": "Nenhuma fonte cadastrada — abrindo diretamente.",
                    "db_ready": True,
                    "tabs_ready": False,
                    "thumbs_done": 0,
                    "thumbs_total": 0,
                    "thumbs_cached": 0,
                    "background_queued": 0,
                }
            return dict(self._boot_state)

        sid = active.id

        # Etapa 1: Banco, indices compostos, PRAGMA cache_size/mmap_size e credenciais
        with self._lock:
            self._boot_state.update(
                {
                    "running": True,
                    "done": False,
                    "skipped": False,
                    "stage": 1,
                    "progress": 12,
                    "label": "Etapa 1/3 — Validando banco SQLite, índices e credenciais...",
                    "detail": "Aquecendo cache de páginas em memória (PRAGMA cache_size / mmap_size)...",
                }
            )
        try:
            db = getattr(self._media_service._media_repo, "_db", None)
            if db is not None and hasattr(db, "optimize_for_read_performance"):
                db.optimize_for_read_performance()
            _ = self._media_service.get_all_settings()
            _ = self._source_manager.get_source_password(active)
        except Exception as exc:
            logger.warning("Aviso na Etapa 1 do pre-carregamento: %s", exc)

        with self._lock:
            self._boot_state.update(
                {
                    "db_ready": True,
                    "stage": 2,
                    "progress": 30,
                    "label": "Etapa 2/3 — Pré-montando Início, TV ao vivo, Filmes e Séries em RAM...",
                    "detail": "Carregando categorias, contagens e grades iniciais das 4 abas principais...",
                }
            )

        # Etapa 2: Pre-montagem completa das 4 abas principais em RAM
        sections = self._media_service.prewarm_all_sections(sid)
        self._build_preloaded_bundle_for_source(sid)

        with self._lock:
            self._boot_state.update(
                {
                    "tabs_ready": True,
                    "stage": 3,
                    "progress": 62,
                    "label": "Etapa 3/3 — Pré-baixando miniaturas prioritárias em paralelo...",
                    "detail": "Carregando capas do Início e primeiros lotes de TV, Filmes e Séries...",
                }
            )

        # Etapa 3: Pre-download paralelo do lote prioritario de miniaturas + enfileiramento background
        priority_targets = self._media_service.collect_thumbnail_preload_targets(
            sid,
            live_limit=priority_per_tab,
            movie_limit=priority_per_tab,
            series_limit=priority_per_tab,
            prewarmed=sections,
        )

        def _on_thumb_progress(done_cnt: int, total_cnt: int) -> None:
            ratio = (done_cnt / total_cnt) if total_cnt > 0 else 1.0
            pct = min(98, 62 + int(round(ratio * 34)))
            with self._lock:
                self._boot_state["progress"] = pct
                self._boot_state["thumbs_done"] = done_cnt
                self._boot_state["thumbs_total"] = total_cnt
                self._boot_state["detail"] = f"Miniaturas prioritárias em cache: {done_cnt}/{total_cnt}"

        thumb_res = self._image_cache.preload_batch(
            priority_targets,
            timeout_secs=priority_thumb_timeout_secs,
            on_progress=_on_thumb_progress,
        )

        # Continua o restante do catalogo em segundo plano (acumulativo em SSD + LRU) sem travar o app
        bg_targets = self._media_service.collect_thumbnail_preload_targets(
            sid,
            live_limit=120,
            movie_limit=120,
            series_limit=120,
            prewarmed=sections,
        )
        bg_queued = self._image_cache.enqueue_background_urls(bg_targets)
        priority_urls = [t[0] for t in bg_targets if t and t[0]]
        self._thumb_cache.start_progressive_preload(sid, priority_urls=priority_urls)

        # Pre-aquece sinopses dos destaques da Home e inicia analise automatica de playlists em segundo plano
        if not self._headless_player:
            with contextlib.suppress(Exception):
                home_data = self._media_service.get_home_data(sid, use_cache=True)
                home_vods: list[MediaItem] = []
                if home_data.featured_item is not None and home_data.featured_item.media_type != MediaType.LIVE:
                    home_vods.append(home_data.featured_item)
                home_vods.extend(home_data.movies_preview[:3])
                self._metadata_service.prewarm_home_synopses(home_vods, max_items=4)
            with contextlib.suppress(Exception):
                self._playlist_analyzer.start_background_analysis(include_zero_counts=True)

        with self._lock:
            self._boot_state.update(
                {
                    "running": False,
                    "done": True,
                    "skipped": False,
                    "stage": 3,
                    "progress": 100,
                    "label": "Catálogo e miniaturas prontos!",
                    "detail": (
                        f"4 abas em RAM · {thumb_res['cached']}/{thumb_res['requested']} miniaturas prontas"
                        + (f" · +{bg_queued} em segundo plano" if bg_queued else "")
                    ),
                    "thumbs_done": int(thumb_res["completed"]),
                    "thumbs_total": int(thumb_res["requested"]),
                    "thumbs_cached": int(thumb_res["cached"]),
                    "background_queued": int(bg_queued),
                }
            )
            return dict(self._boot_state)

    def start_boot_preload(self) -> dict[str, Any]:
        """Dispara o pipeline pesado de abertura em thread dedicada e retorna o estado inicial."""
        with self._lock:
            if self._boot_state["running"]:
                return dict(self._boot_state)
            if self._boot_state["done"] and self._preloaded_bundle is not None:
                return dict(self._boot_state)
            self._boot_state.update(
                {
                    "running": True,
                    "done": False,
                    "skipped": False,
                    "stage": 1,
                    "progress": 5,
                    "label": "Etapa 1/3 — Preparando banco de dados e índices...",
                    "detail": "Inicializando ambiente...",
                }
            )

        threading.Thread(
            target=self.run_heavy_boot_preload,
            name="mirmidown2-boot-preload",
            daemon=True,
        ).start()
        return self.get_boot_preload_status()

    def get_boot_preload_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._boot_state)

    def get_preloaded_catalog_bundle(self) -> dict[str, Any] | None:
        if self._preloaded_bundle is not None and self._preloaded_bundle.get("revision") == self._catalog_revision:
            return self._preloaded_bundle
        active = self._source_manager.get_active_source()
        if active is None or active.id is None:
            return None
        return self._build_preloaded_bundle_for_source(active.id)

    def start_background_prewarm(self) -> dict[str, Any]:
        """Pre-aquece categorias, lotes iniciais e fila de miniaturas da fonte ativa em segundo plano."""
        active = self._source_manager.get_active_source()
        if active is None or active.id is None or active.item_count <= 0:
            return {"queued_thumbs": 0, "active_source_id": None}

        sid = active.id

        def _worker() -> None:
            with contextlib.suppress(Exception):
                sections = self._media_service.prewarm_all_sections(sid)
                self._build_preloaded_bundle_for_source(sid)
                targets = self._media_service.collect_thumbnail_preload_targets(
                    sid,
                    live_limit=120,
                    movie_limit=120,
                    series_limit=120,
                    prewarmed=sections,
                )
                self._image_cache.enqueue_background_urls(targets)
                self._thumb_cache.start_progressive_preload(
                    sid,
                    priority_urls=[t[0] for t in targets if t and t[0]],
                )

        threading.Thread(target=_worker, name="mirmidown2-prewarm", daemon=True).start()
        initial_targets = self._media_service.collect_thumbnail_preload_targets(
            sid,
            live_limit=36,
            movie_limit=36,
            series_limit=36,
        )
        queued = self._image_cache.enqueue_background_urls(initial_targets)
        return {"queued_thumbs": queued, "active_source_id": sid}

    # --- Bootstrap ---

    def get_bootstrap(self) -> dict[str, Any]:
        sources = self._source_manager.list_sources()
        active = self._source_manager.get_active_source()
        mpv_ver = self._engine.mpv_version if self._engine else "inicializando"
        tasks = self._download_service.list_tasks()
        active_dl = sum(1 for t in tasks if t.status in {"downloading", "queued"})
        return {
            "app_name": APP_NAME,
            "version": APP_VERSION,
            "revision": self._catalog_revision,
            "mpv_version": mpv_ver,
            "db_path": str(self._paths.db_path),
            "sources": [_serialize_source(s) for s in sources],
            "active_source": _serialize_source(active) if active else None,
            "has_active_source": bool(active is not None and active.id is not None),
            "downloads_active_count": active_dl,
            "downloads_total_count": len(tasks),
            "sync_state": self.get_sync_status(),
            "batch_state": self.get_batch_import_status(),
            "analysis_state": self.get_playlist_analysis_status(),
            "auto_boost_on_startup": self._media_service.get_all_settings().get("auto_boost_on_startup", "0") == "1",
            "pip_on_minimize": self._media_service.get_all_settings().get("pip_on_minimize", "1") != "0",
        }

    def _is_sync_or_batch_running(self) -> bool:
        with self._lock:
            return bool(self._sync_state.get("running") or self._batch_state.get("running"))

    def _on_playlist_analyzed(self, _profile: SourceProfile, _res: PlaylistAnalysisResult) -> None:
        self._bump_revision()

    def start_playlist_analysis(
        self,
        force_all: bool = False,
        include_zero_counts: bool = True,
    ) -> dict[str, Any]:
        """Dispara analise em segundo plano de playlists aprovadas (pendentes ou todas)."""
        st = self._playlist_analyzer.start_background_analysis(
            include_zero_counts=bool(include_zero_counts),
            force_all=bool(force_all),
        )
        st["revision"] = self._catalog_revision
        return st

    def get_playlist_analysis_status(self) -> dict[str, Any]:
        st = self._playlist_analyzer.get_status()
        st["revision"] = self._catalog_revision
        return st

    def pause_playlist_analysis(self) -> dict[str, Any]:
        st = self._playlist_analyzer.pause()
        st["revision"] = self._catalog_revision
        return st

    def resume_playlist_analysis(self) -> dict[str, Any]:
        st = self._playlist_analyzer.resume()
        st["revision"] = self._catalog_revision
        return st

    def analyze_source(self, source_id: int, force_remote: bool = True) -> dict[str, Any]:
        """Analisa imediatamente uma playlist especifica sem reproduzir video."""
        res = self._playlist_analyzer.analyze_source(int(source_id), force_remote=bool(force_remote), persist=True)
        src = self._source_manager.get_source(int(source_id))
        return {
            "ok": bool(res.ok),
            "status": res.status,
            "message": res.message,
            "source": _serialize_source(src) if src is not None else None,
            "revision": self._catalog_revision,
        }

    def _is_video_playing_for_thumb_throttle(self) -> bool:
        """Retorna True enquanto um stream de video estiver em reproducao ativa (pausa pre-carga de capas)."""
        engine = self._engine
        if engine is None:
            return False
        snap = engine.get_cached_state()
        st = str(snap.get("state") or "stopped").lower()
        paused = bool(snap.get("paused", False))
        return st in {"playing", "loading", "buffering", "reconnecting"} and not paused

    def demote_thumbnails(self) -> dict[str, int]:
        return {"moved": self._image_cache.demote_pending_to_background()}

    def prefetch_thumbs(self, urls: list[str] | None) -> dict[str, int]:
        """Enfileira URLs (ou /thumb?u=<token>) dos proximos cards no scroll com alta prioridade no SSD."""
        if not urls:
            return {"queued": 0}
        resolved: list[str] = []
        for raw in urls[:80]:
            s = str(raw or "").strip()
            if not s:
                continue
            if s.startswith("/thumb?u="):
                dec = decode_thumb_token(s[len("/thumb?u=") :].split("&", 1)[0])
                if dec:
                    resolved.append(dec)
            elif s.startswith(("http://", "https://")):
                resolved.append(s)
        active = self._source_manager.get_active_source()
        sid = active.id if active is not None else None
        queued = self._thumb_cache.prefetch_thumbs(resolved, source_id=sid)
        return {"queued": int(queued)}

    def get_thumb_cache_stats(self) -> dict[str, Any]:
        active = self._source_manager.get_active_source()
        sid = active.id if active is not None else None
        return self._thumb_cache.get_stats(source_id=sid)

    def get_or_fetch_media_synopsis(
        self,
        item_id: int,
        series_title: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Busca sinopse/metadados do SQLite ou sob demanda (Xtream -> Wikipedia PT-BR) e persiste."""
        return self._metadata_service.get_or_fetch_media_synopsis(
            int(item_id),
            series_title=series_title,
            force_refresh=bool(force_refresh),
        )

    def get_or_fetch_series_synopsis(
        self,
        source_id: int,
        series_title: str,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Busca sinopse/metadados da serie (Xtream -> Wikipedia PT-BR) com cache permanente no SQLite."""
        return self._metadata_service.get_or_fetch_series_synopsis(
            int(source_id),
            str(series_title),
            force_refresh=bool(force_refresh),
        )

    # --- Fontes ---

    def list_sources(self) -> list[dict[str, Any]]:
        return [_serialize_source(s) for s in self._source_manager.list_sources()]

    def set_active_source(self, source_id: int) -> dict[str, Any]:
        src = self._source_manager.set_active_source(int(source_id))
        if src is None:
            return {"ok": False, "message": "Fonte não encontrada."}
        self._bump_revision()
        self.start_background_prewarm()
        self._sync_telemetry_for_active_source()
        return {"ok": True, "source": _serialize_source(src), "revision": self._catalog_revision}

    def switch_next_valid_source(self) -> dict[str, Any]:
        switched = self._source_manager.switch_to_next_valid_source()
        if switched is None:
            return {"ok": False, "message": "Nenhuma outra fonte válida cadastrada."}
        self._bump_revision()
        needs_sync = switched.item_count == 0 and switched.id is not None
        if not needs_sync:
            self.start_background_prewarm()
        self._sync_telemetry_for_active_source()
        return {
            "ok": True,
            "source": _serialize_source(switched),
            "needs_sync": needs_sync,
            "revision": self._catalog_revision,
        }

    def create_source(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            stype = SourceType(str(payload.get("source_type", "m3u_url")))
            activate = bool(payload.get("activate", True))
            created = self._source_manager.create_source(
                name=str(payload.get("name", "")).strip() or "Nova Fonte",
                source_type=stype,
                url_or_path=str(payload.get("url_or_path", "")),
                username=str(payload.get("username") or "").strip() or None,
                password=str(payload.get("password") or "") or None,
                epg_url=str(payload.get("epg_url") or "").strip() or None,
                activate=activate,
                allow_insecure_tls=bool(payload.get("allow_insecure_tls", True)),
            )
            self._bump_revision()
            if activate:
                self._sync_telemetry_for_active_source()
            return {"ok": True, "source": _serialize_source(created), "revision": self._catalog_revision}
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}

    def update_source(self, source_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            stype = SourceType(str(payload.get("source_type", "m3u_url")))
            updated = self._source_manager.update_source(
                int(source_id),
                name=str(payload.get("name", "")),
                source_type=stype,
                url_or_path=str(payload.get("url_or_path", "")),
                username=str(payload.get("username") or "").strip() or None,
                password=str(payload.get("password") or "") or None,
                clear_password=bool(payload.get("clear_password", False)),
                epg_url=str(payload.get("epg_url") or "").strip() or None,
                allow_insecure_tls=(
                    bool(payload["allow_insecure_tls"])
                    if "allow_insecure_tls" in payload and payload["allow_insecure_tls"] is not None
                    else None
                ),
            )
            self._bump_revision()
            return {"ok": True, "source": _serialize_source(updated), "revision": self._catalog_revision}
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}

    def rename_source(self, source_id: int, new_name: str) -> dict[str, Any]:
        try:
            updated = self._source_manager.rename_source(int(source_id), str(new_name))
            return {"ok": True, "source": _serialize_source(updated)}
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}

    def delete_sources(self, source_ids: list[int]) -> dict[str, Any]:
        ids = [int(i) for i in (source_ids or [])]
        if ids:
            self._telemetry_service.delete_source_stats(ids)
        removed = self._source_manager.delete_sources(ids)
        self._bump_revision()
        self._sync_telemetry_for_active_source()
        return {"ok": True, "removed": removed, "revision": self._catalog_revision}

    def clean_error_sources(self) -> dict[str, Any]:
        removed = self._source_manager.delete_error_or_inactive_sources()
        self._bump_revision()
        self._sync_telemetry_for_active_source()
        return {"ok": True, "removed": removed, "revision": self._catalog_revision}

    def _is_player_idle_for_source_promotion(self) -> bool:
        """Retorna True se o usuario nao estiver assistindo midia ativa no player (seguro promover lista BR)."""
        engine = self._engine
        if engine is None:
            return True
        st = str(engine.get_cached_state().get("state") or "stopped").lower()
        return st in {"stopped", "idle", "error", ""}

    def activate_and_sync_source(self, source_id: int, *, queue_if_busy: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._sync_state["running"]:
                if queue_if_busy:
                    self._pending_sync_source_id = int(source_id)
                    return {
                        "ok": True,
                        "queued": True,
                        "source_id": int(source_id),
                        "sync_state": self.get_sync_status(),
                    }
                return {"ok": False, "message": "Já existe uma sincronização em andamento."}
            src = self._source_manager.get_source(int(source_id))
            if src is None:
                return {"ok": False, "message": "Fonte não encontrada."}
            label = get_preferred_source_label(src.name, src.url_or_path, src.username)
            self._sync_state = {
                "running": True,
                "source_id": int(source_id),
                "source_name": label,
                "ok": None,
                "message": f"Ativando, validando e sincronizando '{label}'...",
                "item_count": 0,
            }

        def _worker() -> None:
            next_queued_id: int | None = None
            try:
                res = self._source_manager.activate_validate_and_sync(int(source_id))
                self._bump_revision()
                if res.ok:
                    if int(res.item_count or 0) > 0 and not self._cleaned_up:
                        with contextlib.suppress(Exception):
                            sections = self._media_service.prewarm_all_sections(int(source_id))
                            self._build_preloaded_bundle_for_source(int(source_id))
                            priority_targets = self._media_service.collect_thumbnail_preload_targets(
                                int(source_id),
                                live_limit=18,
                                movie_limit=18,
                                series_limit=18,
                                prewarmed=sections,
                            )
                            if priority_targets:
                                with self._lock:
                                    self._sync_state["message"] = "Pré-carregando miniaturas principais em cache..."

                                def _on_sync_thumb_progress(done_cnt: int, total_cnt: int) -> None:
                                    with self._lock:
                                        self._sync_state["message"] = (
                                            f"Pré-carregando miniaturas principais ({done_cnt}/{total_cnt})..."
                                        )

                                self._image_cache.preload_batch(
                                    priority_targets,
                                    timeout_secs=3.5,
                                    on_progress=_on_sync_thumb_progress,
                                )
                    self.start_background_prewarm()
                    if not self._cleaned_up:
                        self._sync_telemetry_for_active_source()
                with self._lock:
                    self._sync_state = {
                        "running": False,
                        "source_id": int(source_id),
                        "source_name": label,
                        "ok": bool(res.ok),
                        "message": res.message,
                        "item_count": int(res.item_count),
                        "revision": self._catalog_revision,
                    }
                    if not self._cleaned_up and self._pending_sync_source_id is not None:
                        next_queued_id = self._pending_sync_source_id
                        self._pending_sync_source_id = None
            except Exception as exc:
                with self._lock:
                    self._sync_state = {
                        "running": False,
                        "source_id": int(source_id),
                        "source_name": label,
                        "ok": False,
                        "message": str(exc),
                        "item_count": 0,
                    }
                    if not self._cleaned_up and self._pending_sync_source_id is not None:
                        next_queued_id = self._pending_sync_source_id
                        self._pending_sync_source_id = None

            if next_queued_id is not None and next_queued_id != int(source_id) and not self._cleaned_up:
                self.activate_and_sync_source(next_queued_id)

        threading.Thread(target=_worker, name="mirmidown2-sync", daemon=True).start()
        return {
            "ok": True,
            "started": True,
            "source_id": int(source_id),
            "sync_state": self.get_sync_status(),
        }

    def get_sync_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._sync_state)

    def preview_pasted_text(self, raw_text: str) -> dict[str, Any]:
        preview = self._source_manager.preview_pasted_text(raw_text or "")
        return {
            "detected_format": preview.detected_format,
            "warnings": preview.warnings,
            "candidates": [
                {
                    "name": c.name,
                    "source_type": c.source_type.value,
                    "url_or_path": c.url_or_path,
                    "username": c.username or "",
                    "password": c.password or "",
                    "epg_url": c.epg_url or "",
                }
                for c in preview.candidates
            ],
        }

    def preview_import_file(self) -> dict[str, Any]:
        if self._window is None:
            return {"cancelled": True}
        try:
            import webview

            selected = self._window.create_file_dialog(
                webview.FileDialog.OPEN,
                allow_multiple=False,
                file_types=("Fontes IPTV (*.txt;*.m3u;*.m3u8)", "Todos os arquivos (*.*)"),
            )
            if not selected:
                return {"cancelled": True}
            path = selected[0] if isinstance(selected, (list, tuple)) else str(selected)
            preview = self._source_manager.preview_file(path)
            return {
                "cancelled": False,
                "file_path": str(path),
                "detected_format": preview.detected_format,
                "warnings": preview.warnings,
                "candidates": [
                    {
                        "name": c.name,
                        "source_type": c.source_type.value,
                        "url_or_path": c.url_or_path,
                        "username": c.username or "",
                        "password": c.password or "",
                        "epg_url": c.epg_url or "",
                    }
                    for c in preview.candidates
                ],
            }
        except Exception as exc:
            return {"cancelled": True, "error": str(exc)}

    def import_candidates(self, raw_candidates: list[dict[str, Any]], activate_first: bool = True) -> dict[str, Any]:
        cands = self._parse_candidates(raw_candidates)
        if not cands:
            return {"ok": False, "message": "Nenhuma fonte selecionada."}
        created = self._source_manager.import_candidates(cands, activate_first=activate_first)
        self._bump_revision()
        return {
            "ok": True,
            "count": len(created),
            "sources": [_serialize_source(s) for s in created],
            "revision": self._catalog_revision,
        }

    def _start_batch_triage_worker(
        self,
        cands: list[ParsedSourceCandidate],
        *,
        max_approved: int | None = None,
        max_workers: int = 12,
        timeout_secs: float = 5.0,
    ) -> dict[str, Any]:
        cands = deduplicate_candidates([c for c in cands if c.selected])
        if not cands:
            return {"ok": False, "message": "Nenhuma fonte válida detectada para triagem."}
        with self._lock:
            if self._batch_state["running"]:
                return {"ok": False, "message": "Já existe uma validação em lote em andamento."}
            self._batch_cancel_event.clear()
            self._batch_state = {
                "running": True,
                "done": 0,
                "tested": 0,
                "total": len(cands),
                "approved": 0,
                "failed": 0,
                "current_host": "",
                "first_activated_id": None,
                "first_activated_label": "",
                "cancel_requested": False,
                "finished": False,
                "revision": self._catalog_revision,
                "message": f"Validando 0/{len(cands)} listas...",
                "result": None,
            }

        def _on_approved(profile: SourceProfile, _val_res: Any, did_activate: bool) -> None:
            self._bump_revision()
            label = get_preferred_source_label(profile.name, profile.url_or_path, profile.username)
            if did_activate and profile.id is not None:
                with self._lock:
                    self._batch_state["first_activated_id"] = profile.id
                    self._batch_state["first_activated_label"] = label
                    self._batch_state["revision"] = self._catalog_revision
                # Dispara sincronizacao completa da 1a lista valida (ou lista BR promovida) em paralelo
                self.activate_and_sync_source(profile.id, queue_if_busy=True)

        def _on_progress(info: dict[str, Any]) -> None:
            tested = int(info.get("tested", 0))
            total = int(info.get("total", len(cands)))
            approved = int(info.get("approved", 0))
            failed = int(info.get("failed", 0))
            host = str(info.get("current_host", ""))
            with self._lock:
                self._batch_state["done"] = tested
                self._batch_state["tested"] = tested
                self._batch_state["total"] = total
                self._batch_state["approved"] = approved
                self._batch_state["failed"] = failed
                self._batch_state["current_host"] = host
                if info.get("first_activated_id") is not None:
                    self._batch_state["first_activated_id"] = info.get("first_activated_id")
                if info.get("first_activated_label"):
                    self._batch_state["first_activated_label"] = str(info.get("first_activated_label"))
                self._batch_state["cancel_requested"] = self._batch_cancel_event.is_set()
                self._batch_state["revision"] = self._catalog_revision
                self._batch_state["message"] = (
                    f"Testadas {tested}/{total} · {approved} aprovadas · {failed} reprovadas"
                )

        def _worker() -> None:
            try:
                res = self._source_manager.triage_and_stream_import(
                    cands,
                    max_workers=max_workers,
                    timeout_secs=timeout_secs,
                    max_approved=max_approved,
                    cancel_event=self._batch_cancel_event,
                    on_progress=_on_progress,
                    on_approved=_on_approved,
                    can_promote_brazilian=self._is_player_idle_for_source_promotion,
                )
                self._bump_revision()
                approved_n = len(res.saved_sources)
                failed_n = max(0, res.total_tested - approved_n)
                cancelled = self._batch_cancel_event.is_set()
                first_lbl = (
                    get_preferred_source_label(
                        res.activated_source.name,
                        res.activated_source.url_or_path,
                        res.activated_source.username,
                    )
                    if res.activated_source is not None
                    else ""
                )
                summary_prefix = "Validação interrompida" if cancelled else "Validação concluída"
                summary_msg = f"{summary_prefix}: {approved_n} listas aprovadas e {failed_n} reprovadas."
                with self._lock:
                    self._batch_state = {
                        "running": False,
                        "done": res.total_tested,
                        "tested": res.total_tested,
                        "total": len(cands),
                        "approved": approved_n,
                        "failed": failed_n,
                        "current_host": "",
                        "first_activated_id": res.activated_source.id
                        if res.activated_source is not None
                        else self._batch_state.get("first_activated_id"),
                        "first_activated_label": first_lbl or self._batch_state.get("first_activated_label", ""),
                        "cancel_requested": cancelled,
                        "finished": True,
                        "revision": self._catalog_revision,
                        "message": summary_msg,
                        "result": {
                            "saved_count": approved_n,
                            "failed_count": failed_n,
                            "cancelled": cancelled,
                            "activated_source": _serialize_source(res.activated_source)
                            if res.activated_source
                            else None,
                            "revision": self._catalog_revision,
                        },
                    }
                if approved_n > 0 and not self._cleaned_up and not self._headless_player:
                    with contextlib.suppress(Exception):
                        self._playlist_analyzer.start_background_analysis(include_zero_counts=True)
            except Exception as exc:
                with self._lock:
                    self._batch_state.update(
                        {
                            "running": False,
                            "finished": True,
                            "current_host": "",
                            "message": f"Erro na validação em lote: {exc}",
                            "result": {"error": str(exc)},
                        }
                    )

        threading.Thread(target=_worker, name="mirmidown2-batch-triage", daemon=True).start()
        return {
            "ok": True,
            "started": True,
            "total": len(cands),
            "status": self.get_batch_import_status(),
        }

    def import_sources_file(
        self,
        file_path: str | None = None,
        max_workers: int = 12,
        timeout_secs: float = 5.0,
    ) -> dict[str, Any]:
        """Seleciona (ou recebe) arquivo .txt/.m3u/.m3u8 e inicia triagem paralela em memoria sem Pendentes."""
        chosen_path = (file_path or "").strip()
        if not chosen_path:
            if self._window is None:
                return {"ok": False, "cancelled": True}
            try:
                import webview

                selected = self._window.create_file_dialog(
                    webview.FileDialog.OPEN,
                    allow_multiple=False,
                    file_types=("Fontes IPTV (*.txt;*.m3u;*.m3u8)", "Todos os arquivos (*.*)"),
                )
                if not selected:
                    return {"ok": False, "cancelled": True}
                chosen_path = selected[0] if isinstance(selected, (list, tuple)) else str(selected)
            except Exception as exc:
                return {"ok": False, "cancelled": True, "message": str(exc)}

        try:
            preview = self._source_manager.preview_file(chosen_path)
        except Exception as exc:
            return {"ok": False, "message": f"Erro ao ler arquivo: {exc}"}

        if not preview.candidates:
            return {
                "ok": False,
                "message": "Nenhuma URL ou credencial IPTV reconhecida no arquivo selecionado.",
                "warnings": preview.warnings,
            }

        started = self._start_batch_triage_worker(
            preview.candidates,
            max_approved=None,
            max_workers=max_workers,
            timeout_secs=timeout_secs,
        )
        started["detected_format"] = preview.detected_format
        started["file_path"] = str(chosen_path)
        return started

    def import_sources_text(
        self,
        raw_text: str,
        max_workers: int = 12,
        timeout_secs: float = 5.0,
    ) -> dict[str, Any]:
        """Extrai candidatos de texto colado em memoria e inicia triagem paralela sem criar Pendentes."""
        preview = self._source_manager.preview_pasted_text(raw_text or "")
        if not preview.candidates:
            return {
                "ok": False,
                "message": "Nenhuma URL M3U ou credencial Xtream válida encontrada no texto colado.",
                "warnings": preview.warnings,
            }
        started = self._start_batch_triage_worker(
            preview.candidates,
            max_approved=None,
            max_workers=max_workers,
            timeout_secs=timeout_secs,
        )
        started["detected_format"] = preview.detected_format
        return started

    def batch_test_and_import(self, raw_candidates: list[dict[str, Any]], max_approved: int | None = None) -> dict[str, Any]:
        cands = self._parse_candidates(raw_candidates)
        return self._start_batch_triage_worker(cands, max_approved=max_approved)

    def get_batch_import_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._batch_state)

    def get_batch_status(self) -> dict[str, Any]:
        return self.get_batch_import_status()

    def cancel_batch_import(self) -> dict[str, Any]:
        self._batch_cancel_event.set()
        with self._lock:
            self._batch_state["cancel_requested"] = True
            if self._batch_state["running"]:
                self._batch_state["message"] = "Interrompendo validação em lote..."
        return {"ok": True, "status": self.get_batch_import_status()}

    def export_valid_sources(self, target_path: str | None = None) -> dict[str, Any]:
        valid = [s for s in self._source_manager.list_sources() if (s.last_status or "").lower() == "ok"]
        if not valid:
            return {"ok": False, "message": "Não há fontes válidas/aprovadas cadastradas para exportar."}

        out_path = target_path
        if not out_path:
            if self._window is None:
                return {"ok": False, "message": "Caminho de exportação não informado."}
            try:
                import webview

                chosen = self._window.create_file_dialog(
                    webview.FileDialog.SAVE,
                    save_filename="fontes_aprovadas.txt",
                    file_types=("Arquivos de texto (*.txt)",),
                )
                if not chosen:
                    return {"ok": False, "cancelled": True}
                out_path = chosen[0] if isinstance(chosen, (list, tuple)) else str(chosen)
            except Exception as exc:
                return {"ok": False, "message": str(exc)}

        try:
            count = self._source_manager.export_valid_sources_to_txt(out_path)
            return {"ok": True, "count": count, "path": str(out_path)}
        except (OSError, ValueError) as exc:
            return {"ok": False, "message": str(exc)}

    @staticmethod
    def _parse_candidates(raw_list: list[dict[str, Any]]) -> list[ParsedSourceCandidate]:
        out: list[ParsedSourceCandidate] = []
        for entry in raw_list or []:
            try:
                stype = SourceType(str(entry.get("source_type", "m3u_url")))
            except ValueError:
                stype = SourceType.M3U_URL
            url = str(entry.get("url_or_path", "")).strip()
            if not url:
                continue
            out.append(
                ParsedSourceCandidate(
                    name=str(entry.get("name", "")).strip() or "Fonte IPTV",
                    source_type=stype,
                    url_or_path=url,
                    username=str(entry.get("username") or "").strip() or None,
                    password=str(entry.get("password") or "") or None,
                    epg_url=str(entry.get("epg_url") or "").strip() or None,
                )
            )
        return out

    # --- Catalogo ---

    def get_home_data(self) -> dict[str, Any]:
        active = self._source_manager.get_active_source()
        source_id = active.id if active else None
        data = self._media_service.get_home_data(source_id, use_cache=True)
        return {
            "active_source": _serialize_source(active) if active else None,
            "featured": _serialize_item(data.featured_item) if data.featured_item else None,
            "continue_watching": [_serialize_history(h) for h in data.continue_watching],
            "favorites": [_serialize_item(i) for i in data.favorites],
            "live_preview": [_serialize_item(i) for i in data.live_preview],
            "movies_preview": [_serialize_item(i) for i in data.movies_preview],
            "series_preview": [_serialize_series(s) for s in data.series_preview],
            "counts": {
                "live": int(data.counts.get(MediaType.LIVE, 0)),
                "movie": int(data.counts.get(MediaType.MOVIE, 0)),
                "series": int(data.counts.get(MediaType.SERIES, 0)),
            },
        }

    def get_categories(self, media_type: str) -> list[dict[str, Any]]:
        active = self._source_manager.get_active_source()
        if active is None or active.id is None:
            return []
        mtype = MediaType(media_type)
        cached = self._media_service.get_cached_section(active.id, mtype)
        cats = cached.categories if cached is not None else self._media_service.get_categories(active.id, mtype)
        total = sum(cnt for _, cnt in cats)
        out = [{"name": "Todas", "count": total}]
        out.extend({"name": name, "count": cnt} for name, cnt in cats)
        return out

    def get_live_channels(
        self,
        category: str = "Todas",
        search: str = "",
        limit: int = 300,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        active = self._source_manager.get_active_source()
        if active is None or active.id is None:
            return []
        off = max(0, int(offset or 0))
        if off == 0 and category == "Todas" and not (search or "").strip():
            cached = self._media_service.get_cached_section(active.id, MediaType.LIVE)
            if cached is not None:
                return [_serialize_item(i) for i in cached.initial_items[:limit]]
        items = self._media_service.get_live_channels(
            active.id, category=category, search=search, limit=limit, offset=off
        )
        return [_serialize_item(i) for i in items]

    def get_movies(
        self,
        category: str = "Todas",
        search: str = "",
        limit: int = 240,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        active = self._source_manager.get_active_source()
        if active is None or active.id is None:
            return []
        off = max(0, int(offset or 0))
        if off == 0 and category == "Todas" and not (search or "").strip():
            cached = self._media_service.get_cached_section(active.id, MediaType.MOVIE)
            if cached is not None:
                return [_serialize_item(i) for i in cached.initial_items[:limit]]
        items = self._media_service.get_movies(
            active.id, category=category, search=search, limit=limit, offset=off
        )
        return [_serialize_item(i) for i in items]

    def get_series(
        self,
        category: str = "Todas",
        search: str = "",
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        active = self._source_manager.get_active_source()
        if active is None or active.id is None:
            return []
        off = max(0, int(offset or 0))
        if off == 0 and category == "Todas" and not (search or "").strip():
            cached = self._media_service.get_cached_section(active.id, MediaType.SERIES)
            if cached is not None:
                return [_serialize_series(s) for s in cached.initial_items[:limit]]
        items = self._media_service.get_series(
            active.id, category=category, search=search, limit=limit, offset=off
        )
        return [_serialize_series(s) for s in items]

    def get_item_detail(self, item_id: int) -> dict[str, Any] | None:
        item = self._media_service.get_item(int(item_id))
        if item is None:
            return None
        resume = self._media_service.get_resume_position(item.id)
        data = _serialize_item(item)
        data["resume_seconds"] = float(resume)
        data["normalized_title"] = normalize_download_title(item.title)
        return data

    def get_series_detail(self, source_id: int, series_title: str) -> dict[str, Any]:
        seasons = self._media_service.get_series_seasons(int(source_id), str(series_title))
        out_seasons: list[dict[str, Any]] = []
        poster_url = ""
        category = ""
        for season_num, episodes in seasons.items():
            eps_out: list[dict[str, Any]] = []
            for ep in episodes:
                if not poster_url and ep.logo_url:
                    poster_url = ep.logo_url
                if not category and ep.category:
                    category = ep.category
                ep_dict = _serialize_item(ep)
                ep_dict["resume_seconds"] = float(self._media_service.get_resume_position(ep.id))
                ep_dict["normalized_title"] = normalize_download_title(ep.title)
                eps_out.append(ep_dict)
            out_seasons.append({"season": int(season_num), "episodes": eps_out})
        return {
            "source_id": int(source_id),
            "series_title": series_title,
            "category": category or "Séries",
            "thumb_url": encode_thumb_url(poster_url) or "",
            "seasons": out_seasons,
        }

    def get_next_series_episode(self, item_id: int) -> dict[str, Any] | None:
        """Localiza o proximo episodio da mesma serie (incluindo virada de temporada); retorna None no fim ou nao-serie."""
        try:
            nxt = self._media_service.get_next_series_episode(int(item_id))
        except (TypeError, ValueError):
            return None
        if nxt is None:
            return None
        serialized = _serialize_item(nxt)
        serialized["episode_code"] = format_episode_code(nxt.season_number, nxt.episode_number, nxt.title)
        return serialized

    def search_global(self, query: str) -> dict[str, list[dict[str, Any]]]:
        q = (query or "").strip()
        if not q:
            return {"live": [], "movie": [], "series": []}
        active = self._source_manager.get_active_source()
        grouped = self._media_service.search_global_grouped(q, source_id=active.id if active else None)
        series_serialized: list[dict[str, Any]] = []
        for s in grouped["series"]:
            poster = str(s.get("poster_url") or "")
            series_serialized.append(
                {
                    "source_id": int(s["source_id"]),
                    "media_type": MediaType.SERIES.value,
                    "series_title": str(s["series_title"]),
                    "title": str(s["series_title"]),
                    "category": str(s.get("category") or "Séries"),
                    "season_count": int(s.get("season_count") or 0),
                    "episode_count": int(s.get("episode_count") or 0),
                    "poster_url": poster,
                    "thumb_url": encode_thumb_url(poster) or "",
                    "matched_season": s.get("matched_season"),
                    "matched_episode": s.get("matched_episode"),
                }
            )
        return {
            "live": [_serialize_item(i) for i in grouped["live"]],
            "movie": [_serialize_item(i) for i in grouped["movie"]],
            "series": series_serialized,
        }

    # --- Favoritos e Historico ---

    def toggle_favorite(self, item_id: int) -> dict[str, Any]:
        new_state = self._media_service.toggle_favorite(int(item_id))
        return {"ok": True, "item_id": int(item_id), "is_favorite": bool(new_state)}

    def get_favorites(self) -> list[dict[str, Any]]:
        active = self._source_manager.get_active_source()
        favs = self._media_service.list_favorites(source_id=active.id if active else None)
        return [_serialize_item(i) for i in favs]

    def get_history(self) -> list[dict[str, Any]]:
        active = self._source_manager.get_active_source()
        entries = self._media_service.list_history(source_id=active.id if active else None)
        return [_serialize_history(e) for e in entries]

    def remove_history_entry(self, history_id: int) -> dict[str, Any]:
        self._media_service.remove_history_entry(int(history_id))
        return {"ok": True}

    def clear_history(self) -> dict[str, Any]:
        self._media_service.clear_history()
        return {"ok": True}

    # --- Downloads VOD ---

    @staticmethod
    def _serialize_download_task(t: Any) -> dict[str, Any]:
        speed_bps = float(t.speed_bps or 0.0)
        b_dl = int(t.bytes_downloaded or 0)
        b_tot = int(t.total_bytes or 0)
        if t.status == "completed":
            pct = 100.0
        elif b_tot > 0:
            pct = min(100.0, max(0.0, (b_dl / b_tot) * 100.0))
        else:
            pct = 0.0
        return {
            "id": t.id,
            "media_item_id": t.media_item_id,
            "title": t.title,
            "destination_path": t.destination_path,
            "status": t.status,
            "bytes_downloaded": b_dl,
            "total_bytes": b_tot,
            "progress_pct": round(pct, 1),
            "speed_bps": speed_bps,
            "speed_mbps": round(speed_bps / (1024 * 1024), 2),
            "error_message": t.error_message or "",
        }

    def get_download_settings(self) -> dict[str, Any]:
        """Retorna configuracoes atuais de concorrencia e limite de velocidade de downloads."""
        cfg = self._download_service.get_download_settings()
        return {
            "ok": True,
            "max_concurrent": int(cfg["max_concurrent"]),
            "speed_limit_mbs": int(cfg["speed_limit_mbs"]),
        }

    def save_download_settings(self, max_concurrent: Any, speed_limit_mbs: Any) -> dict[str, Any]:
        """Valida, persiste no SQLite e aplica em tempo real concorrencia e limite global de downloads."""
        if isinstance(max_concurrent, bool) or isinstance(speed_limit_mbs, bool):
            return {"ok": False, "message": "Valores inválidos para configurações de download."}
        try:
            mc = int(max_concurrent)
            sl = int(speed_limit_mbs)
        except (TypeError, ValueError):
            return {"ok": False, "message": "Valores numéricos inválidos para configurações de download."}
        if mc not in ALLOWED_DOWNLOAD_CONCURRENT:
            return {
                "ok": False,
                "message": "Downloads simultâneos deve ser 1, 2, 3, 4, 5 ou 0 (Ilimitado).",
            }
        if sl not in ALLOWED_DOWNLOAD_SPEED_LIMITS_MBS:
            return {
                "ok": False,
                "message": "Limite de velocidade deve ser 0 (Ilimitado) ou inteiro entre 1 e 100 MB/s.",
            }
        applied_mc = self._download_service.set_max_concurrent(mc, persist=True)
        applied_sl = self._download_service.set_speed_limit_mbs(sl, persist=True)
        return {
            "ok": True,
            "max_concurrent": applied_mc,
            "speed_limit_mbs": applied_sl,
        }

    def get_downloads(self) -> dict[str, Any]:
        tasks = self._download_service.list_tasks()
        local_files = self._download_service.list_local_files()
        active_count = sum(1 for t in tasks if t.status in {"downloading", "queued"})
        total_speed_bps, downloading_count = self._download_service.get_total_active_speed()
        if downloading_count == 0:
            downloading_count = sum(1 for t in tasks if t.status == "downloading")
        if total_speed_bps <= 0.0:
            total_speed_bps = sum(
                max(0.0, float(t.speed_bps or 0.0)) for t in tasks if t.status == "downloading"
            )
        return {
            "downloads_dir": str(self._download_service.get_downloads_dir()),
            "active_count": active_count,
            "downloading_count": downloading_count,
            "total_speed_bps": float(total_speed_bps),
            "total_speed_mbps": round(total_speed_bps / (1024 * 1024), 2),
            "total_count": len(tasks),
            "download_settings": self._download_service.get_download_settings(),
            "tasks": [self._serialize_download_task(t) for t in tasks],
            "local_files": [
                {"name": f.name, "path": str(f.path), "size_bytes": int(f.size_bytes)}
                for f in local_files
            ],
        }

    def get_download_status_map(self) -> dict[str, Any]:
        """Mapa leve de status de downloads por item_id, stream_url e titulo normalizado para a UI."""
        return self._download_service.get_status_map()

    def start_download(self, item_id: int) -> dict[str, Any]:
        """Resolve credenciais + redirecionamentos CDN, bloqueia duplicidade e inicia o download VOD em streaming."""
        item = self._media_service.get_item(int(item_id))
        if item is None:
            return {"ok": False, "message": "Item não encontrado."}
        if item.media_type == MediaType.LIVE:
            return {"ok": False, "message": "Downloads são suportados apenas para Filmes e Séries (VOD)."}

        source = self._source_manager.get_source(item.source_id) if item.source_id > 0 else None
        password = self._source_manager.get_source_password(source) if source is not None else None
        resolved_url = self._source_manager.resolve_playable_url(item, source)
        if not resolved_url:
            return {"ok": False, "message": "URL de download vazia."}

        # Pre-verificacao rapida de duplicidade antes de gastar rede resolvendo redirecionamento CDN
        pre_dup = self._download_service.check_duplicate_for_item(item, resolved_url=resolved_url)
        if pre_dup is not None and pre_dup.already_exists:
            all_tasks = self._download_service.list_tasks()
            active_count = sum(1 for t in all_tasks if t.status in {"downloading", "queued"})
            return {
                "ok": False,
                "already_exists": True,
                "task_id": pre_dup.task.id if pre_dup.task is not None else None,
                "title": pre_dup.task.title if pre_dup.task is not None else item.title,
                "status": pre_dup.status,
                "progress_pct": pre_dup.progress_pct,
                "message": pre_dup.message,
                "downloads_dir": str(self._download_service.get_downloads_dir()),
                "active_count": active_count,
                "total_count": len(all_tasks),
                "task": self._serialize_download_task(pre_dup.task) if pre_dup.task is not None else None,
            }

        final_url = resolved_url
        if final_url.lower().startswith(("http://", "https://")):
            transport = getattr(self._download_service, "_http_transport", None)
            if not self._headless_player or transport is not None:
                final_url = resolve_vod_redirect_url(
                    final_url,
                    timeout=6.0,
                    transport=transport,
                )

        try:
            enq = self._download_service.enqueue_download_checked(
                item,
                final_url,
                source_profile=source,
                password=password,
                auto_start=True,
            )
            all_tasks = self._download_service.list_tasks()
            active_count = sum(1 for t in all_tasks if t.status in {"downloading", "queued"})
            if enq.already_exists:
                return {
                    "ok": False,
                    "already_exists": True,
                    "task_id": enq.task.id if enq.task is not None else None,
                    "title": enq.task.title if enq.task is not None else item.title,
                    "status": enq.status,
                    "progress_pct": enq.progress_pct,
                    "message": enq.message,
                    "downloads_dir": str(self._download_service.get_downloads_dir()),
                    "active_count": active_count,
                    "total_count": len(all_tasks),
                    "task": self._serialize_download_task(enq.task) if enq.task is not None else None,
                }

            task = enq.task
            if task is None:
                raise RuntimeError("Tarefa de download ausente apos enfileiramento.")
            fresh = self._download_service.get_task(task.id) or task
            return {
                "ok": True,
                "already_exists": False,
                "task_id": fresh.id,
                "title": fresh.title,
                "status": fresh.status,
                "progress_pct": enq.progress_pct,
                "downloads_dir": str(self._download_service.get_downloads_dir()),
                "active_count": active_count,
                "total_count": len(all_tasks),
                "task": self._serialize_download_task(fresh),
            }
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}

    def enqueue_download(self, item_id: int) -> dict[str, Any]:
        return self.start_download(item_id)

    def pause_download(self, task_id: int) -> dict[str, Any]:
        self._download_service.pause_download(int(task_id))
        return {"ok": True}

    def resume_download(self, task_id: int) -> dict[str, Any]:
        task = self._download_service.get_task(int(task_id))
        resolved_url: str | None = None
        if task is not None and task.media_item_id is not None:
            item = self._media_service.get_item(task.media_item_id)
            if item is not None:
                source = self._source_manager.get_source(item.source_id) if item.source_id > 0 else None
                resolved_url = self._source_manager.resolve_playable_url(item, source)
        ok = self._download_service.resume_download(int(task_id), resolved_url=resolved_url)
        return {"ok": ok}

    def cancel_download(self, task_id: int) -> dict[str, Any]:
        self._download_service.cancel_download(int(task_id))
        return {"ok": True}

    def delete_download(self, task_id: int) -> dict[str, Any]:
        task = self._download_service.get_task(int(task_id))
        if task is not None and task.status == "completed":
            self._download_service.delete_downloaded_file(task.destination_path, task_id=task.id)
        else:
            self._download_service.remove_task_record(int(task_id))
        return {"ok": True}

    def delete_local_file(self, file_path: str) -> dict[str, Any]:
        removed = self._download_service.delete_downloaded_file(file_path)
        return {"ok": removed}

    def choose_downloads_dir(self) -> dict[str, Any]:
        if self._window is None:
            return {"ok": False, "cancelled": True}
        try:
            import webview

            selected = self._window.create_file_dialog(webview.FileDialog.FOLDER)
            if not selected:
                return {"ok": False, "cancelled": True}
            folder = selected[0] if isinstance(selected, (list, tuple)) else str(selected)
            saved = self._download_service.set_downloads_dir(folder)
            return {"ok": True, "path": str(saved)}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    def open_downloads_dir(self) -> dict[str, Any]:
        folder = self._download_service.get_downloads_dir()
        folder.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform == "win32":
                os.startfile(str(folder))  # type: ignore[attr-defined]
            else:
                opener = shutil.which("xdg-open")
                if not opener:
                    return {"ok": False, "message": "Utilitário xdg-open não encontrado."}
                subprocess.Popen([opener, str(folder)])
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    # --- Configuracoes ---

    def get_settings(self) -> dict[str, Any]:
        s = self._media_service.get_all_settings()
        ts_disk_mb = self._safe_int(
            s.get("timeshift_max_disk_mb", str(DEFAULT_TIMESHIFT_MAX_DISK_MB)),
            DEFAULT_TIMESHIFT_MAX_DISK_MB,
        )
        ts_minutes = timeshift_disk_mb_to_minutes(ts_disk_mb)
        return {
            "hwdec": s.get("hwdec", "auto-safe"),
            "default_aspect_ratio": s.get("default_aspect_ratio", "auto"),
            "volume": self._safe_int(s.get("volume", "80"), 80),
            "reconnect_max_attempts": self._safe_int(s.get("reconnect_max_attempts", "3"), 3),
            "cache_secs": normalize_buffer_secs(s.get("cache_secs", str(DEFAULT_BUFFER_SECS))),
            "timeshift_enabled": s.get("timeshift_enabled", "1") != "0",
            "timeshift_max_disk_mb": ts_disk_mb,
            "timeshift_max_minutes": ts_minutes,
            "downloads_dir": str(self._download_service.get_downloads_dir()),
            "auto_boost_on_startup": s.get("auto_boost_on_startup", "0") == "1",
            "pip_on_minimize": s.get("pip_on_minimize", "1") != "0",
            "mpv_version": self._engine.mpv_version if self._engine else "indisponivel",
            "db_path": str(self._paths.db_path),
        }

    def save_settings(self, prefs: dict[str, Any]) -> dict[str, Any]:
        hwdec = str(prefs.get("hwdec", "auto-safe"))
        aspect = str(prefs.get("default_aspect_ratio", "auto"))
        reconnect = max(0, min(10, self._safe_int(str(prefs.get("reconnect_max_attempts", 3)), 3)))
        cache_secs = normalize_buffer_secs(prefs.get("cache_secs", DEFAULT_BUFFER_SECS))
        ts_enabled = bool(prefs.get("timeshift_enabled", True))
        if prefs.get("timeshift_max_disk_mb") is not None:
            ts_disk_mb = max(
                256,
                min(16384, self._safe_int(str(prefs.get("timeshift_max_disk_mb")), DEFAULT_TIMESHIFT_MAX_DISK_MB)),
            )
            ts_minutes = (
                normalize_timeshift_minutes(prefs.get("timeshift_max_minutes"))
                if prefs.get("timeshift_max_minutes") is not None
                else timeshift_disk_mb_to_minutes(ts_disk_mb)
            )
        elif prefs.get("timeshift_max_minutes") is not None:
            ts_minutes = normalize_timeshift_minutes(prefs.get("timeshift_max_minutes"))
            ts_disk_mb = timeshift_minutes_to_disk_mb(ts_minutes)
        else:
            ts_minutes = normalize_timeshift_minutes(120)
            ts_disk_mb = DEFAULT_TIMESHIFT_MAX_DISK_MB

        self._media_service.set_setting("hwdec", hwdec)
        self._media_service.set_setting("default_aspect_ratio", aspect)
        self._media_service.set_setting("reconnect_max_attempts", str(reconnect))
        self._media_service.set_setting("cache_secs", str(cache_secs))
        self._media_service.set_setting("timeshift_enabled", "1" if ts_enabled else "0")
        self._media_service.set_setting("timeshift_max_disk_mb", str(ts_disk_mb))
        self._media_service.set_setting("timeshift_max_minutes", str(ts_minutes))

        if "auto_boost_on_startup" in prefs:
            self._media_service.set_setting(
                "auto_boost_on_startup",
                "1" if bool(prefs.get("auto_boost_on_startup")) else "0",
            )
        if "pip_on_minimize" in prefs:
            pip_enabled = bool(prefs.get("pip_on_minimize"))
            self._media_service.set_setting("pip_on_minimize", "1" if pip_enabled else "0")
            self._mpv_host.set_pip_enabled(pip_enabled)

        if prefs.get("downloads_dir"):
            self._download_service.set_downloads_dir(str(prefs["downloads_dir"]))

        self._current_aspect = aspect
        if self._engine is not None:
            self._engine.set_hwdec(hwdec)
            self._engine.set_aspect_ratio(aspect)
            self._engine.set_max_reconnect_attempts(reconnect)
            self._engine.set_cache_secs(cache_secs)
            self._engine.configure_timeshift(
                enabled=ts_enabled,
                max_disk_mb=ts_disk_mb,
                max_minutes=ts_minutes,
            )

        return {"ok": True, "settings": self.get_settings()}

    def clear_image_cache(self) -> dict[str, Any]:
        removed = self._image_cache.clear_cache()
        return {"ok": True, "removed": removed}

    def factory_reset(self) -> dict[str, Any]:
        """Restauracao completa de fabrica: para midia/downloads, limpa banco/caches e restaura padroes."""
        # 1. Para reproducao ativa, fecha PiP, tela cheia e popups nativos
        with contextlib.suppress(Exception):
            self._mpv_host.exit_pip(restore_main_window=False, stop_playback=False)
        with contextlib.suppress(Exception):
            self.stop_playback()

        # 2. Cancela triagem em lote, pausa analisador e para telemetria em segundo plano
        self._batch_cancel_event.set()
        with contextlib.suppress(Exception):
            self._telemetry_service.stop(flush=False)
        with contextlib.suppress(Exception):
            self._playlist_analyzer.pause()

        # 3. Limpa fila assincrona de historico/volume pendentes
        with self._persist_cond:
            self._pending_history.clear()
            self._pending_volume_value = None

        # 4. Cancela e remove todos os registros de downloads ativos/na fila/historico
        for task in list(self._download_service.list_tasks()):
            if task.id is not None:
                with contextlib.suppress(Exception):
                    self._download_service.cancel_download(int(task.id), remove_record=True)

        # 5. Remove fontes IPTV e credenciais associadas
        with contextlib.suppress(Exception):
            existing_ids = [int(s.id) for s in self._source_manager.list_sources() if s.id is not None]
            if existing_ids:
                self._source_manager.delete_sources(existing_ids)

        # 6. Limpa todas as tabelas de dados do usuario no SQLite
        db = self._media_service._library_repo._db
        with db.transaction() as conn:
            for tbl in (
                "favorites",
                "playback_history",
                "epg_programs",
                "media_items",
                "sources",
                "source_telemetry_stats",
                "downloads",
                "media_metadata_cache",
                "app_settings",
            ):
                conn.execute(f"DELETE FROM {tbl}")

        # 7. Restaura configuracoes padrao (compativel com instalacao e modo portatil)
        default_dl_dir = self._paths.default_downloads_dir
        self._download_service.set_downloads_dir(default_dl_dir)
        self._download_service.set_max_concurrent(0, persist=True)
        self._download_service.set_speed_limit_mbs(0, persist=True)
        self.save_settings({
            "hwdec": "auto-safe",
            "default_aspect_ratio": "auto",
            "reconnect_max_attempts": 3,
            "cache_secs": DEFAULT_BUFFER_SECS,
            "timeshift_enabled": True,
            "timeshift_max_disk_mb": DEFAULT_TIMESHIFT_MAX_DISK_MB,
            "timeshift_max_minutes": 120,
            "auto_boost_on_startup": False,
            "pip_on_minimize": True,
            "downloads_dir": str(default_dl_dir),
        })
        self._media_service.set_setting("volume", "80")

        # 8. Limpa caches de miniaturas (RAM + disco) e cache de timeshift
        with contextlib.suppress(Exception):
            self._image_cache.clear_cache()
        for cache_dir in (self._paths.data_dir / "thumbs_cache", self._paths.timeshift_cache_dir):
            if cache_dir.exists():
                for child in list(cache_dir.rglob("*")):
                    if child.is_file():
                        try:
                            child.unlink(missing_ok=True)
                        except OSError:
                            pass

        # 8b. Limpa/trunca logs com seguranca lidando com lock do FileHandler no Windows (M-06)
        log_dir = self._paths.log_dir
        if log_dir.exists():
            resolved_log_dir = log_dir.resolve()
            seen_handlers: set[int] = set()
            for candidate_logger in (logging.getLogger("mirmidown"), logging.getLogger()):
                for handler in list(candidate_logger.handlers):
                    if id(handler) in seen_handlers:
                        continue
                    seen_handlers.add(id(handler))
                    if isinstance(handler, logging.FileHandler):
                        try:
                            base_path = Path(handler.baseFilename).resolve()
                            if not base_path.is_relative_to(resolved_log_dir):
                                continue
                        except Exception as exc:
                            logger.debug("Aviso ao resolver baseFilename de log handler: %s", exc)
                            continue
                        handler.acquire()
                        try:
                            handler.flush()
                            handler.close()
                        except Exception as exc:
                            logger.debug("Aviso ao fechar log handler durante factory_reset: %s", exc)
                        finally:
                            handler.release()
            for child in list(log_dir.glob("*.log*")):
                if not child.is_file():
                    continue
                if child.name.lower() == "mirmidown_iptv.log":
                    try:
                        child.write_bytes(b"")
                    except OSError:
                        try:
                            with child.open("r+b") as fh:
                                fh.truncate(0)
                        except OSError:
                            pass
                else:
                    try:
                        child.unlink(missing_ok=True)
                    except OSError:
                        try:
                            with child.open("r+b") as fh:
                                fh.truncate(0)
                        except OSError:
                            pass

        # 9. Reseta estado em memoria da ApiBridge e incrementa revisao
        with self._lock:
            self._preloaded_bundle = None
            self._pending_sync_source_id = None
            self._sync_state = {
                "running": False,
                "source_id": None,
                "source_name": "",
                "ok": None,
                "message": "",
                "item_count": 0,
            }
        self._bump_revision()

        return {
            "ok": True,
            "revision": self._catalog_revision,
            "settings": self.get_settings(),
            "download_settings": self._download_service.get_download_settings(),
            "message": "Restauração de fábrica concluída.",
        }

    # --- Player libmpv + Viewport Nativo ---

    def play_item(self, item_id: int, resume_position: float | None = None) -> dict[str, Any]:
        item = self._media_service.get_item(int(item_id))
        if item is None:
            return {"ok": False, "message": "Mídia não encontrada no catálogo."}
        source = self._source_manager.get_source(item.source_id) if item.source_id > 0 else None
        resolved_url = self._source_manager.resolve_playable_url(item, source)
        if not resolved_url:
            return {"ok": False, "message": "URL de reprodução vazia."}
        if not is_safe_http_url(resolved_url):
            return {"ok": False, "message": "URL de reprodução bloqueada por segurança (apenas http:// ou https://)."}

        is_live = item.media_type == MediaType.LIVE
        if resume_position is None:
            resume = 0.0 if is_live else self._media_service.get_resume_position(item.id)
        else:
            resume = 0.0 if is_live else float(resume_position)

        self.close_native_player_menu(clear_guard=True)
        self._current_item = item
        self._current_is_live = is_live
        self._last_history_save = time.monotonic()

        if self._engine is None:
            self._init_playback_engine(wid=self._mpv_host.wid)
        if self._engine is None:
            raise RuntimeError("Motor libmpv indisponivel.")

        vlc_opts = item.extra_metadata.get("vlc_opts") if isinstance(item.extra_metadata, dict) else None
        self._engine.play(
            resolved_url,
            start_position=resume,
            is_live=is_live,
            vlc_opts=vlc_opts if isinstance(vlc_opts, dict) else None,
        )
        self._mpv_host.update_pip_metadata(title=item.title, is_live=is_live, is_paused=False)
        if item.source_id > 0:
            self._media_service.record_playback(item, position_seconds=resume, duration_seconds=0.0)
        return {
            "ok": True,
            "item": _serialize_item(item),
            "is_live": is_live,
            "resume_position": resume,
        }

    def play_local_file(self, file_path: str, title: str | None = None) -> dict[str, Any]:
        if not is_safe_local_media_path(file_path, require_exists=True):
            return {"ok": False, "message": "Arquivo local não encontrado ou formato não permitido."}
        p = Path(file_path).resolve()
        item = MediaItem(
            id=None,
            source_id=0,
            title=title or p.stem,
            media_type=MediaType.MOVIE,
            category="Baixados",
            stream_url=str(p),
        )
        self.close_native_player_menu(clear_guard=True)
        self._current_item = item
        self._current_is_live = False
        if self._engine is None:
            self._init_playback_engine(wid=self._mpv_host.wid)
        if self._engine is None:
            raise RuntimeError("Motor libmpv indisponivel.")
        self._engine.play(str(p), is_live=False, allow_local_file=True)
        self._mpv_host.update_pip_metadata(title=item.title, is_live=False, is_paused=False)
        return {"ok": True, "item": _serialize_item(item), "is_live": False}

    def stop_playback(self) -> dict[str, Any]:
        self.close_native_player_menu(clear_guard=True)
        self._mpv_host.exit_pip(restore_main_window=False, stop_playback=False)
        if self._engine is not None:
            if self._current_item is not None and self._current_item.source_id > 0:
                self._enqueue_history_save(
                    self._current_item,
                    self._engine.current_position,
                    self._engine.current_duration,
                )
            self._engine.stop()
        self._mpv_host.set_mini_player(False)
        self._mpv_host.hide()
        self._current_item = None
        self._current_is_live = False
        if self._is_fullscreen:
            self.toggle_fullscreen(False)
        return {"ok": True}

    def toggle_pause(self) -> dict[str, Any]:
        if self._engine is not None:
            self._engine.toggle_pause()
            paused = bool(self._engine.is_paused())
            self._mpv_host.update_pip_metadata(is_paused=paused)
            return {"ok": True, "paused": paused}
        return {"ok": False, "paused": False}

    def _is_playback_active_for_pip(self) -> bool:
        if self._current_item is None:
            return False
        if self._mpv_host.is_visible:
            return True
        if self._engine is None:
            return False
        st = str(self._engine.get_cached_state().get("state") or "stopped").lower()
        return st not in {"stopped", "idle", "error", ""}

    def _get_pip_metadata(self) -> dict[str, Any]:
        item = self._current_item
        paused = False
        if self._engine is not None:
            try:
                paused = bool(self._engine.is_paused())
            except Exception:
                paused = False
        return {
            "title": (item.title if item is not None else "Reproduzindo") or "Reproduzindo",
            "is_live": bool(self._current_is_live),
            "is_paused": paused,
        }

    def _handle_pip_toggle_pause(self) -> bool | None:
        res = self.toggle_pause()
        if res.get("ok"):
            return bool(res.get("paused", False))
        return None

    def _handle_pip_close(self) -> None:
        self.stop_playback()

    def seek(self, seconds: float) -> dict[str, Any]:
        if self._engine is not None:
            self._engine.seek(float(seconds))
        return {"ok": True}

    def seek_relative(self, delta_seconds: float) -> dict[str, Any]:
        if self._engine is None:
            return {"ok": False, "seekable": False, "position": 0.0}
        target = self._engine.seek_relative(float(delta_seconds))
        if target is None:
            return {
                "ok": False,
                "seekable": False,
                "position": float(self._engine.current_position),
            }
        return {"ok": True, "seekable": True, "position": float(target)}

    def seek_timeshift(self, seconds: float) -> dict[str, Any]:
        if self._engine is not None:
            self._engine.seek_timeshift(float(seconds))
        return {"ok": True}

    def seek_live_edge(self, target_seconds: float | None = None) -> dict[str, Any]:
        if self._engine is not None:
            self._engine.seek_live_edge(target_seconds=target_seconds)
        return {"ok": True}

    def seek_to_live(self, target_seconds: float | None = None) -> dict[str, Any]:
        """Alias semantico para retorno imediato a ponta ao vivo (preservando o buffer de protecao)."""
        return self.seek_live_edge(target_seconds=target_seconds)

    def set_volume(self, volume: int) -> dict[str, Any]:
        clamped = max(0, min(100, int(volume)))
        if self._engine is not None:
            self._engine.set_volume(clamped)
            self._schedule_volume_persist(clamped)
        return {"ok": True, "volume": clamped}

    def toggle_mute(self) -> dict[str, Any]:
        if self._engine is not None:
            new_mute = not self._engine.is_muted()
            self._engine.set_mute(new_mute)
            return {"ok": True, "muted": new_mute}
        return {"ok": False, "muted": False}

    def set_audio_track(self, track_id: int) -> dict[str, Any]:
        if self._engine is not None:
            self._engine.set_audio_track(int(track_id))
        return {"ok": True}

    def set_subtitle_track(self, track_id: Any) -> dict[str, Any]:
        if self._engine is not None:
            val: int | str = "no" if str(track_id) == "no" else int(track_id)
            self._engine.set_subtitle_track(val)
        return {"ok": True}

    def set_aspect_ratio(self, mode: str) -> dict[str, Any]:
        self._current_aspect = str(mode or "auto")
        if self._engine is not None:
            self._engine.set_aspect_ratio(self._current_aspect)
        return {"ok": True, "aspect": self._current_aspect}

    def _get_active_video_aspect_ratio(self) -> float | None:
        """Retorna o aspect ratio efetivo do video em reproducao (override explicito ou dwidth/dheight do libmpv)."""
        if self._engine is None or not self._mpv_host.is_visible or self._mpv_host.is_mini_player_active:
            return None
        snap = self._engine.get_cached_state()
        aspect_mode = str(snap.get("aspect") or self._current_aspect or "auto").strip().lower()
        explicit_map = {
            "16:9": 16.0 / 9.0,
            "4:3": 4.0 / 3.0,
            "21:9": 21.0 / 9.0,
        }
        if aspect_mode in explicit_map:
            return explicit_map[aspect_mode]
        vw = int(snap.get("video_width") or 0)
        vh = int(snap.get("video_height") or 0)
        if vw > 0 and vh > 0:
            ratio = float(vw) / float(vh)
            if 0.4 <= ratio <= 3.6:
                return ratio
        return None

    def set_video_viewport(
        self,
        x: float,
        y: float,
        width: float,
        height: float,
        visible: bool = True,
        dpr: float = 1.0,
    ) -> dict[str, Any]:
        scale = max(0.5, float(dpr or 1.0))
        self._mpv_host.set_viewport(x * scale, y * scale, width * scale, height * scale, visible=bool(visible))
        return {"ok": True}

    def set_mini_player_mode(
        self,
        enabled: bool,
        x: float | None = None,
        y: float | None = None,
        width: float | None = None,
        height: float | None = None,
        dpr: float = 1.0,
    ) -> dict[str, Any]:
        """Ativa/desativa o Mini Player no canto inferior direito sem parar a reproducao."""
        en = bool(enabled)
        self.close_native_player_menu(clear_guard=True)
        if en and self._is_fullscreen:
            self.toggle_fullscreen(False)
        self._mpv_host.set_mini_player(en, x=x, y=y, width=width, height=height, dpr=dpr)
        return {"ok": True, "mini_player": en}

    def set_fullscreen_hud_insets(self, top_px: float = 0.0, bottom_px: float = 0.0, dpr: float = 1.0) -> dict[str, Any]:
        """Atualiza apenas o recorte de sobreposicao do HUD em tela cheia sem alterar SetBounds do HWND."""
        scale = max(0.5, float(dpr or 1.0))
        self._mpv_host.set_hud_overlay_insets(max(0.0, float(top_px)) * scale, max(0.0, float(bottom_px)) * scale)
        return {"ok": True}

    def toggle_fullscreen(self, force: bool | None = None) -> dict[str, Any]:
        self.close_native_player_menu(clear_guard=True)
        target = (not self._is_fullscreen) if force is None else bool(force)
        if target != self._is_fullscreen and self._window is not None:
            with contextlib.suppress(Exception):
                self._window.toggle_fullscreen()
                self._is_fullscreen = target
                self._mpv_host.sync_after_fullscreen_toggle(self._is_fullscreen)
        return {"ok": True, "fullscreen": self._is_fullscreen}

    def get_player_menu_options(self) -> dict[str, Any]:
        """Retorna instantaneamente faixas de audio, legendas e proporcao a partir do cache em RAM (zero deadlock)."""
        if self._engine is None:
            return {"tracks": [], "aid": "auto", "sid": "no", "aspect": self._current_aspect}
        snap = self._engine.get_cached_state()
        return {
            "tracks": snap["tracks"],
            "aid": snap["aid"],
            "sid": snap["sid"],
            "aspect": snap["aspect"] or self._current_aspect,
        }

    @staticmethod
    def _normalize_menu_kind(kind: str | None) -> str:
        raw = str(kind or "").strip().lower()
        if raw in {"settings", "gear", "config", "engrenagem"}:
            return "settings"
        if raw in {"sub", "subtitle", "subtitles", "legenda"}:
            return "subtitle"
        if raw in {"audio", "áudio"}:
            return "audio"
        if raw in {"aspect", "ratio", "proporcao", "proporção"}:
            return "aspect"
        return raw

    def _build_player_settings_sections(self, opts: dict[str, Any]) -> list[dict[str, Any]]:
        """Constroi as 3 secoes do menu unificado estilo YouTube: Legenda, Audio e Proporcao."""
        tracks = opts.get("tracks") or []

        # 1. Legenda
        sub_tracks = [t for t in tracks if t.get("track_type") == "sub"]
        any_sub_sel = any(bool(t.get("selected", False)) for t in sub_tracks)
        sub_items: list[dict[str, Any]] = [{"label": "Desativada", "value": "no", "selected": not any_sub_sel}]
        sub_current = "Desativada"
        for tr in sub_tracks:
            lbl = str(tr.get("label") or f"Legenda {tr.get('track_id')}")
            sel = bool(tr.get("selected", False))
            if sel:
                sub_current = lbl
            sub_items.append({"label": lbl, "value": int(tr["track_id"]), "selected": sel})

        # 2. Audio
        audio_tracks = [t for t in tracks if t.get("track_type") == "audio"]
        audio_items: list[dict[str, Any]] = []
        audio_current = "Padrão"
        if not audio_tracks:
            audio_items.append({"label": "Padrão", "value": None, "selected": True})
        else:
            audio_current = str(audio_tracks[0].get("label") or f"Faixa {audio_tracks[0].get('track_id')}")
            for tr in audio_tracks:
                lbl = str(tr.get("label") or f"Faixa {tr.get('track_id')}")
                sel = bool(tr.get("selected", False))
                if sel:
                    audio_current = lbl
                audio_items.append({"label": lbl, "value": int(tr["track_id"]), "selected": sel})

        # 3. Proporcao
        cur_aspect = str(opts.get("aspect") or self._current_aspect or "auto")
        aspect_items: list[dict[str, Any]] = []
        aspect_current = ASPECT_MENU_OPTIONS[0][1]
        for mode_val, lbl in ASPECT_MENU_OPTIONS:
            sel = cur_aspect == mode_val
            if sel:
                aspect_current = lbl
            aspect_items.append({"label": lbl, "value": mode_val, "selected": sel})

        return [
            {"key": "subtitle", "label": "Legenda", "current_label": sub_current, "items": sub_items},
            {"key": "audio", "label": "Áudio", "current_label": audio_current, "items": audio_items},
            {"key": "aspect", "label": "Proporção", "current_label": aspect_current, "items": aspect_items},
        ]

    def close_native_player_menu(self, kind: str | None = None, *, clear_guard: bool = False) -> dict[str, Any]:
        """Fecha o popup nativo do player imediatamente na thread WinForms e zera active_popup_kind de forma sincrona."""
        now = time.monotonic()
        with self._lock:
            norm = self._normalize_menu_kind(kind) if kind else self._active_menu_kind
            self._active_menu_kind = None
            if clear_guard:
                self._last_closed_menu_kind = None
                self._last_closed_menu_ts = 0.0
            elif norm:
                self._last_closed_menu_kind = norm
                self._last_closed_menu_ts = now
        self._mpv_host.close_native_popup_menu()
        if clear_guard:
            self._mpv_host.clear_popup_closed_guard()
        return {"ok": True, "active_kind": None, "closed": True}

    def open_native_player_menu(
        self,
        kind: str,
        screen_x: float = 0.0,
        screen_y: float = 0.0,
        client_x: float | None = None,
        client_y: float | None = None,
        dpr: float = 1.0,
        client_right_x: float | None = None,
    ) -> dict[str, Any]:
        """Abre ou alterna (toggle real) o popup nativo Roxo & Obsidiana acima do botao para Audio, Legenda ou Proporcao."""
        clean_kind = self._normalize_menu_kind(kind)
        opts = self.get_player_menu_options()
        tracks = opts.get("tracks") or []
        items: list[dict[str, Any]] = []

        if clean_kind == "audio":
            audio_tracks = [t for t in tracks if t.get("track_type") == "audio"]
            if not audio_tracks:
                items.append({"label": "Padrão", "value": None, "selected": True})
            else:
                for tr in audio_tracks:
                    items.append(
                        {
                            "label": str(tr.get("label") or f"Faixa {tr.get('track_id')}"),
                            "value": int(tr["track_id"]),
                            "selected": bool(tr.get("selected", False)),
                        }
                    )

            def _on_select(val: Any) -> None:
                if val is not None:
                    self.set_audio_track(int(val))
                self.notify_pointer_move_from_video()

        elif clean_kind == "subtitle":
            sub_tracks = [t for t in tracks if t.get("track_type") == "sub"]
            any_sel = any(bool(t.get("selected", False)) for t in sub_tracks)
            items.append({"label": "Desativada", "value": "no", "selected": not any_sel})
            for tr in sub_tracks:
                items.append(
                    {
                        "label": str(tr.get("label") or f"Legenda {tr.get('track_id')}"),
                        "value": int(tr["track_id"]),
                        "selected": bool(tr.get("selected", False)),
                    }
                )

            def _on_select(val: Any) -> None:
                self.set_subtitle_track(val)
                self.notify_pointer_move_from_video()

        elif clean_kind == "aspect":
            cur_aspect = str(opts.get("aspect") or self._current_aspect or "auto")
            for mode_val, label in ASPECT_MENU_OPTIONS:
                items.append({"label": label, "value": mode_val, "selected": cur_aspect == mode_val})

            def _on_select(val: Any) -> None:
                self.set_aspect_ratio(str(val or "auto"))
                self.notify_pointer_move_from_video()

        elif clean_kind == "settings":
            sections = self._build_player_settings_sections(opts)

            def _on_settings_select(section_key: str, val: Any) -> None:
                norm_sec = self._normalize_menu_kind(section_key)
                if norm_sec == "audio":
                    if val is not None:
                        self.set_audio_track(int(val))
                elif norm_sec == "subtitle":
                    self.set_subtitle_track(val)
                elif norm_sec == "aspect":
                    self.set_aspect_ratio(str(val or "auto"))
                self.notify_pointer_move_from_video()

        else:
            return {"ok": False, "native": False, "opened": False, "active_kind": None, "message": f"Menu desconhecido: {clean_kind}"}

        # Toggle real: se o mesmo seletor ja esta aberto OU acabou de fechar (< 450ms), mantem fechado!
        now = time.monotonic()
        with self._lock:
            is_same_open = (self._active_menu_kind == clean_kind) or (self._mpv_host.active_popup_kind == clean_kind)
            within_guard = (
                self._last_closed_menu_kind == clean_kind
                and (now - self._last_closed_menu_ts) < POPUP_TOGGLE_GUARD_SECS
            ) or self._mpv_host.should_suppress_reopen(clean_kind, now_mono=now)

            if is_same_open or within_guard:
                self._active_menu_kind = None
                self._last_closed_menu_kind = None
                self._last_closed_menu_ts = 0.0
                should_toggle_close = True
            else:
                should_toggle_close = False

        if should_toggle_close:
            self._mpv_host.close_native_popup_menu()
            self._mpv_host.clear_popup_closed_guard()
            return {
                "ok": True,
                "native": True,
                "opened": False,
                "closed": True,
                "toggled_closed": True,
                "active_kind": None,
                "kind": clean_kind,
                "items": items,
            }

        scale = max(0.5, float(dpr or 1.0))
        cx = (float(client_x) * scale) if client_x is not None else None
        cy = (float(client_y) * scale) if client_y is not None else None
        crx = (float(client_right_x) * scale) if client_right_x is not None else None

        def _on_closed() -> None:
            closed_ts = time.monotonic()
            with self._lock:
                if self._active_menu_kind == clean_kind:
                    self._active_menu_kind = None
                    self._last_closed_menu_kind = clean_kind
                    self._last_closed_menu_ts = closed_ts
            self.notify_pointer_move_from_video()

        if clean_kind == "settings":
            if self._mpv_host.is_transparent_overlay_active:
                with self._lock:
                    self._active_menu_kind = None
                return {
                    "ok": True,
                    "native": False,
                    "opened": False,
                    "closed": False,
                    "toggled_closed": False,
                    "use_html_overlay": True,
                    "active_kind": None,
                    "kind": clean_kind,
                    "items": items,
                    "sections": sections,
                }
            shown = self._mpv_host.show_native_settings_menu(
                sections,
                kind=clean_kind,
                client_x=cx,
                client_y=cy,
                anchor_right_x=crx,
                screen_x=float(screen_x),
                screen_y=float(screen_y),
                on_select=_on_settings_select,
                on_closed=_on_closed,
            )
        else:
            try:
                shown = self._mpv_host.show_native_popup_menu(
                    items,
                    kind=clean_kind,
                    client_x=cx,
                    client_y=cy,
                    anchor_right_x=crx,
                    screen_x=float(screen_x),
                    screen_y=float(screen_y),
                    on_select=_on_select,
                    on_closed=_on_closed,
                )
            except TypeError:
                shown = self._mpv_host.show_native_popup_menu(
                    items,
                    client_x=cx,
                    client_y=cy,
                    screen_x=float(screen_x),
                    screen_y=float(screen_y),
                    on_select=_on_select,
                    on_closed=_on_closed,
                )
        with self._lock:
            if shown:
                self._active_menu_kind = clean_kind
                self._last_closed_menu_kind = None
                self._last_closed_menu_ts = 0.0
            else:
                self._active_menu_kind = None

        payload: dict[str, Any] = {
            "ok": True,
            "native": bool(shown),
            "opened": bool(shown),
            "closed": False,
            "toggled_closed": False,
            "active_kind": self._active_menu_kind,
            "kind": clean_kind,
            "items": items,
        }
        if clean_kind == "settings":
            payload["sections"] = sections
        return payload

    def get_player_state(self) -> dict[str, Any]:
        pointer_ms = max(self._last_pointer_activity_ms, self._mpv_host.last_pointer_activity_ms)
        dbl_seq = max(self._double_click_seq, self._mpv_host.double_click_seq)
        win_resize_seq = self._mpv_host.window_resize_seq
        popup_open = bool(self._mpv_host.is_popup_open)
        active_menu_kind = self._mpv_host.active_popup_kind if popup_open else None
        if self._engine is None:
            return {
                "state": "stopped",
                "core_idle": True,
                "is_live": False,
                "seekable": False,
                "timeshift_enabled": False,
                "position": 0.0,
                "duration": 0.0,
                "time_remaining": None,
                "eof_reached": False,
                "stop_reason": "",
                "video_width": 0,
                "video_height": 0,
                "video_resolution": "",
                "tracks": [],
                "last_pointer_activity_ms": pointer_ms,
                "double_click_seq": dbl_seq,
                "window_resize_seq": win_resize_seq,
                "native_popup_open": popup_open,
                "active_menu_kind": active_menu_kind,
                "transparent_overlay": bool(self._mpv_host.is_transparent_overlay_active),
                "mini_player": bool(self._mpv_host.is_mini_player_active),
                "pip_active": bool(self._mpv_host.is_pip_active),
                "pip_closed_seq": int(self._mpv_host.pip_closed_seq),
            }
        snap = self._engine.get_cached_state()
        snap["is_live"] = self._current_is_live
        snap["aspect"] = snap.get("aspect") or self._current_aspect
        snap["fullscreen"] = self._is_fullscreen
        snap["item"] = _serialize_item(self._current_item) if self._current_item else None
        snap["last_pointer_activity_ms"] = pointer_ms
        snap["double_click_seq"] = dbl_seq
        snap["window_resize_seq"] = win_resize_seq
        snap["native_popup_open"] = popup_open
        snap["active_menu_kind"] = active_menu_kind
        snap["transparent_overlay"] = bool(self._mpv_host.is_transparent_overlay_active)
        snap["mini_player"] = bool(self._mpv_host.is_mini_player_active)
        snap["pip_active"] = bool(self._mpv_host.is_pip_active)
        snap["pip_closed_seq"] = int(self._mpv_host.pip_closed_seq)
        return snap

    def get_playback_state(self) -> dict[str, Any]:
        return self.get_player_state()

    # ------------------------------------------------------------------
    # Aba Booster (otimizacao segura de RAM, bloatwares, VPN opcional e DNS IPTV)
    # ------------------------------------------------------------------
    def booster_scan(self, include_vpns: bool = False) -> dict[str, Any]:
        return self._booster_service.scan(include_vpns=bool(include_vpns))

    def booster_activate(self, include_vpns: bool = False) -> dict[str, Any]:
        return self._booster_service.run_boost(include_vpns=bool(include_vpns))

    def booster_get_dns_status(self) -> dict[str, Any]:
        return self._booster_service.get_dns_status()

    def booster_benchmark_dns(self) -> dict[str, Any]:
        return self._booster_service.benchmark_dns()

    def booster_apply_dns(self, preset_id: str) -> dict[str, Any]:
        return self._booster_service.apply_dns(str(preset_id or ""))

    # ------------------------------------------------------------------
    # Telemetria de Conexao IPTV (continua em segundo plano + persistida por fonte)
    # ------------------------------------------------------------------
    def _sync_telemetry_for_active_source(
        self,
        *,
        panel_visible: bool | None = None,
        force_start: bool = False,
    ) -> dict[str, Any] | None:
        if self._cleaned_up:
            return None
        src = self._source_manager.get_active_source()
        if src is not None and src.id is not None:
            if not (force_start or self._auto_start_telemetry or self._telemetry_service.is_running):
                return None
            return self._telemetry_service.start(
                src.url_or_path,
                src.name,
                source_id=int(src.id),
                panel_visible=panel_visible,
            )
        if self._telemetry_service.is_running:
            self._telemetry_service.stop(flush=True)
        return None

    def telemetry_start(self) -> dict[str, Any]:
        src = self._source_manager.get_active_source()
        if src is not None and src.id is not None:
            return self._telemetry_service.start(
                src.url_or_path,
                src.name,
                source_id=int(src.id),
                panel_visible=True,
            )
        return self._telemetry_service.start(None, "", source_id=None, panel_visible=True)

    def telemetry_set_panel_visible(self, visible: bool) -> dict[str, Any]:
        return self._telemetry_service.set_panel_visible(bool(visible))

    def telemetry_stop(self) -> dict[str, Any]:
        return self._telemetry_service.stop(flush=True)

    def telemetry_snapshot(self, window_secs: int = 60) -> dict[str, Any]:
        return self._telemetry_service.get_snapshot(window_secs=int(window_secs or 60))

    def telemetry_reset(self) -> dict[str, Any]:
        return self._telemetry_service.reset_stats()

    def telemetry_trace_route(self, force: bool = False) -> dict[str, Any]:
        src = self._source_manager.get_active_source()
        return self._telemetry_service.trace_route(
            force=bool(force),
            url_or_path=src.url_or_path if src is not None else None,
            source_name=src.name if src is not None else "",
        )

    def shutdown(self) -> None:
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._batch_cancel_event.set()
        with contextlib.suppress(Exception):
            if self._engine is not None:
                if self._current_item is not None and self._current_item.source_id > 0:
                    self._enqueue_history_save(
                        self._current_item,
                        self._engine.current_position,
                        self._engine.current_duration,
                    )
                self._schedule_volume_persist(self._engine.get_volume())
        # Flush garantido da fila de historico antes de encerrar a thread de persistencia
        self.flush_persistence(timeout=3.0)
        with self._persist_cond:
            self._persist_stop = True
            self._persist_cond.notify_all()
        if self._persist_thread.is_alive():
            self._persist_thread.join(timeout=2.0)

        self._ram_watchdog.stop()
        self._telemetry_service.stop(flush=True)
        self._mpv_host.exit_pip(restore_main_window=False, stop_playback=False)
        self._mpv_host.set_mini_player(False)
        self._mpv_host.hide()
        self._playlist_analyzer.shutdown()
        self._thumb_cache.shutdown()
        self._image_cache.shutdown(1500)
        self._download_service.shutdown()
        if self._engine is not None:
            self._engine.shutdown()

    @staticmethod
    def _safe_int(raw: str, default: int) -> int:
        try:
            return int(raw)
        except (TypeError, ValueError):
            return default
