"""Ponto de entrada do Mirmidown IPTV 2.0 — Arquitetura Hibrida PyWebView (WebView2) + HTML5/CSS3/JS + libmpv."""

from __future__ import annotations

import atexit
import ctypes
import locale
import logging
import sys
import threading

from app.core.config import APP_NAME, APP_VERSION, build_app_paths, configure_mpv_dll_search_path
from app.core.credentials import WindowsCredentialStore
from app.core.database import Database
from app.core.logging_config import setup_logging
from app.desktop.api_bridge import ApiBridge
from app.desktop.local_server import LocalAssetServer
from app.desktop.win32_host import (
    DEFAULT_RESTORED_HEIGHT,
    DEFAULT_RESTORED_WIDTH,
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    NativeMpvHost,
    apply_windows_dwm_chrome,
    enable_per_monitor_dpi_awareness,
    get_webview_hwnd,
    set_window_icon_from_ico,
)
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache

APP_WINDOW_TITLE = f"{APP_NAME} 2.0"


def _close_pyinstaller_splash() -> None:
    try:
        import pyi_splash  # type: ignore[import-not-found]

        pyi_splash.close()
    except Exception:
        pass


def _configure_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MirmidownIPTV.2.Desktop.App")
    except Exception:
        pass


def _configure_c_numeric_locale() -> None:
    """libmpv exige LC_NUMERIC='C' para conversoes decimais seguras."""
    try:
        locale.setlocale(locale.LC_NUMERIC, "C")
    except locale.Error:
        pass


def main() -> int:
    dpi_mode = enable_per_monitor_dpi_awareness()
    _configure_c_numeric_locale()
    _configure_windows_app_id()

    paths = build_app_paths()
    setup_logging(paths.log_dir)
    logger = logging.getLogger("mirmidown.main")
    logger.info("Iniciando %s v%s (dados em %s, dpi=%s)", APP_WINDOW_TITLE, APP_VERSION, paths.data_dir, dpi_mode)

    dll_path = configure_mpv_dll_search_path(paths.mpv_dll_dir)
    logger.info("libmpv localizado em: %s", dll_path or "busca padrao do sistema")

    db = Database(paths.db_path)
    db.initialize()

    source_repo = SourceRepository(db)
    media_repo = MediaRepository(db)
    library_repo = LibraryRepository(db)
    credentials = WindowsCredentialStore()
    source_manager = SourceManager(source_repo, media_repo, credentials)
    media_service = MediaService(media_repo, library_repo)
    download_service = DownloadService(db, library_repo)
    image_cache = ImageCache(paths.image_cache_dir)

    web_dir = paths.project_root / "web"
    server = LocalAssetServer(web_dir=web_dir, assets_dir=paths.assets_dir, image_cache=image_cache)
    base_url = server.start()

    bridge_holder: list[ApiBridge] = []

    mpv_host = NativeMpvHost(
        on_pointer_move=lambda: bridge_holder[0].notify_pointer_move_from_video() if bridge_holder else None,
        on_double_click=lambda: bridge_holder[0].notify_double_click_from_video() if bridge_holder else None,
    )

    bridge = ApiBridge(
        paths=paths,
        source_manager=source_manager,
        media_service=media_service,
        download_service=download_service,
        image_cache=image_cache,
        headless_player=False,
        mpv_host=mpv_host,
    )
    bridge_holder.append(bridge)

    import webview

    window = webview.create_window(
        APP_WINDOW_TITLE,
        url=base_url,
        js_api=bridge,
        width=DEFAULT_RESTORED_WIDTH,
        height=DEFAULT_RESTORED_HEIGHT,
        min_size=(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT),
        background_color="#07050A",
        text_select=False,
    )

    bound_evt = threading.Event()

    def _bind_once() -> None:
        if bound_evt.is_set():
            return
        bound_evt.set()
        try:
            _close_pyinstaller_splash()
            hwnd = get_webview_hwnd(window)
            if hwnd:
                apply_windows_dwm_chrome(hwnd)
                set_window_icon_from_ico(hwnd, paths.assets_dir / "mirmidown.ico")
            bridge.bind_window(window)
            logger.info("Janela hibrida vinculada com sucesso (libmpv=%s)", bridge.engine.mpv_version if bridge.engine else "n/a")
        except Exception as exc:
            logger.exception("Erro ao vincular janela hibrida: %s", exc)

    def _on_shown() -> None:
        _bind_once()

    def _on_loaded() -> None:
        _bind_once()

    def _cleanup_resources() -> None:
        _close_pyinstaller_splash()
        try:
            bridge.shutdown()
        finally:
            server.stop()
            db.close()

    atexit.register(_cleanup_resources)

    def _on_closed() -> None:
        logger.info("Encerrando %s...", APP_WINDOW_TITLE)
        _cleanup_resources()

    window.events.shown += _on_shown
    window.events.loaded += _on_loaded
    window.events.closed += _on_closed

    storage_dir = paths.data_dir / "webview2_profile"
    storage_dir.mkdir(parents=True, exist_ok=True)

    try:
        webview.start(
            gui="edgechromium",
            debug=False,
            private_mode=False,
            storage_path=str(storage_dir),
        )
    finally:
        _cleanup_resources()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
