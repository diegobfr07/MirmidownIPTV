"""Integracao nativa Win32 (DWM Windows 11 + janela filha nativa assincrona para libmpv sobre WebView2)."""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("mirmidown.win32")

DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1 = 19
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWA_CAPTION_COLOR = 35
DWMWA_TEXT_COLOR = 36

DWMWCP_ROUND = 2
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4

# Dimensoes restauradas (Normal) e minimas da janela principal
DEFAULT_RESTORED_WIDTH = 1360
DEFAULT_RESTORED_HEIGHT = 820
MIN_WINDOW_WIDTH = 1024
MIN_WINDOW_HEIGHT = 640
SIDEBAR_WIDTH_PX = 236
TOPBAR_HEIGHT_PX = 66

# Dimensoes padrao do Mini Player (ancorado no canto inferior direito ao trocar de aba)
MINI_PLAYER_WIDTH = 340
MINI_PLAYER_HEIGHT = 192
MINI_PLAYER_MARGIN = 16
MINI_PLAYER_BAR_HEIGHT = 32

# Dimensoes padrao da janela flutuante Picture-in-Picture (PiP) ao minimizar o app
PIP_VIDEO_WIDTH = 360
PIP_VIDEO_HEIGHT = 202
PIP_BAR_HEIGHT = 32
PIP_MARGIN = 16

WM_NCLBUTTONDOWN = 0x00A1
HTCAPTION = 2

# COLORREF em formato BGR (0x00BBGGRR) — Identidade Roxo & Obsidiana
DWM_CAPTION_COLOR_BGR = 0x0012070B        # #0B0712
DWM_BORDER_COLOR_BGR = 0x00462238         # #382246 (roxo-escuro sutil ao restaurar)
DWM_POPUP_BORDER_COLOR_BGR = 0x007A2D42   # #422D7A (borda 1px roxo-escuro sutil nos popups nativos)
DWM_TEXT_COLOR_BGR = 0x00FFF8FA           # #FAF8FF

# Paleta Roxo & Obsidiana dos menus popup do player (zero azul classico do Windows)
POPUP_BG_RGB = (18, 13, 34)               # #120D22
POPUP_BORDER_RGB = (66, 45, 122)          # #422D7A
POPUP_HOVER_RGB = (35, 24, 68)            # #231844
POPUP_SELECTED_RGB = (54, 34, 108)        # #36226C
POPUP_SELECTED_BORDER_RGB = (139, 92, 246)# #8B5CF6
POPUP_CHECK_RGB = (192, 132, 252)         # #C084FC
POPUP_TOGGLE_GUARD_SECS = 0.450           # 450ms contra reabertura acidental no mesmo botao

WM_SETICON = 0x0080
ICON_SMALL = 0
ICON_BIG = 1
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010


_SHARED_DARK_PURPLE_COLOR_TABLE_CLS: Any = None
_SHARED_PURE_PURPLE_RENDERER_CLS: Any = None


def enable_per_monitor_dpi_awareness() -> str:
    """Ativa Per-Monitor DPI Awareness V2 antes de inicializar WinForms/WebView2 para barra de titulo proporcional."""
    if sys.platform != "win32":
        return "non_windows"
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)):
            return "per_monitor_v2"
    except Exception:
        pass
    try:
        shcore = ctypes.windll.shcore
        hr = shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        if hr in (0, -2147024891):  # S_OK ou E_ACCESSDENIED (ja configurado)
            return "per_monitor_v1"
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
        return "system_aware"
    except Exception:
        return "unavailable"


def compute_restored_window_bounds(
    work_left: int,
    work_top: int,
    work_width: int,
    work_height: int,
    *,
    target_width: int = DEFAULT_RESTORED_WIDTH,
    target_height: int = DEFAULT_RESTORED_HEIGHT,
    min_width: int = MIN_WINDOW_WIDTH,
    min_height: int = MIN_WINDOW_HEIGHT,
) -> tuple[int, int, int, int]:
    """Calcula retangulo restaurado (Normal) centralizado na WorkingArea, sempre menor que a tela maximizada."""
    ww = max(640, int(work_width))
    wh = max(480, int(work_height))

    # Garante margem confortavel em relacao a area util (max ~85% x 86%), preservando 1360x820 em telas >= 1080p
    max_w = max(min(ww - 40, min_width), int(round(ww * 0.85)))
    max_h = max(min(wh - 40, min_height), int(round(wh * 0.86)))

    w = min(int(target_width), max_w)
    h = min(int(target_height), max_h)
    w = max(min(min_width, ww - 24), w)
    h = max(min(min_height, wh - 24), h)

    x = int(work_left) + max(0, (ww - w) // 2)
    y = int(work_top) + max(0, (wh - h) // 2)
    return (x, y, w, h)


def compute_proportional_video_window_bounds(
    work_left: int,
    work_top: int,
    work_width: int,
    work_height: int,
    video_aspect: float,
    *,
    sidebar_width: int = SIDEBAR_WIDTH_PX,
    topbar_height: int = TOPBAR_HEIGHT_PX,
    frame_width: int = 0,
    frame_height: int = 0,
    target_width: int = DEFAULT_RESTORED_WIDTH,
    target_height: int = DEFAULT_RESTORED_HEIGHT,
    min_width: int = MIN_WINDOW_WIDTH,
    min_height: int = MIN_WINDOW_HEIGHT,
) -> tuple[int, int, int, int]:
    """Calcula retangulo restaurado proporcional ao aspect ratio real do video, descontando sidebar/topbar/moldura."""
    ww = max(640, int(work_width))
    wh = max(480, int(work_height))
    ratio = float(video_aspect)
    if not (0.4 <= ratio <= 3.6):
        return compute_restored_window_bounds(
            work_left,
            work_top,
            ww,
            wh,
            target_width=target_width,
            target_height=target_height,
            min_width=min_width,
            min_height=min_height,
        )

    chrome_w = max(0, int(sidebar_width)) + max(0, int(frame_width))
    chrome_h = max(0, int(topbar_height)) + max(0, int(frame_height))

    max_win_w = min(ww, max(min(ww - 24, int(min_width)), int(round(ww * 0.88))))
    max_win_h = min(wh, max(min(wh - 24, int(min_height)), int(round(wh * 0.88))))
    eff_min_w = min(int(min_width), max_win_w)
    eff_min_h = min(int(min_height), max_win_h)

    max_vw = max(1, max_win_w - chrome_w)
    max_vh = max(1, max_win_h - chrome_h)
    min_vw = max(1, eff_min_w - chrome_w)
    min_vh = max(1, eff_min_h - chrome_h)

    pref_vw = max(min_vw, min(max_vw, int(target_width) - chrome_w))
    vw = pref_vw
    vh = max(1, int(round(vw / ratio)))

    if vh > max_vh:
        vh = max_vh
        vw = max(1, int(round(vh * ratio)))
    elif vh < min_vh:
        vh = min_vh
        vw = max(1, int(round(vh * ratio)))

    if vw > max_vw:
        vw = max_vw
        vh = max(min_vh, min(max_vh, int(round(vw / ratio))))
    elif vw < min_vw:
        vw = min_vw
        vh = max(min_vh, min(max_vh, int(round(vw / ratio))))

    w = max(eff_min_w, min(ww, vw + chrome_w))
    h = max(eff_min_h, min(wh, vh + chrome_h))
    x = int(work_left) + max(0, (ww - w) // 2)
    y = int(work_top) + max(0, (wh - h) // 2)
    return (x, y, w, h)


def compute_mini_player_bounds(
    client_w: int,
    client_h: int,
    *,
    width: int = MINI_PLAYER_WIDTH,
    height: int = MINI_PLAYER_HEIGHT,
    margin: int = MINI_PLAYER_MARGIN,
    bar_height: int = MINI_PLAYER_BAR_HEIGHT,
) -> tuple[int, int, int, int]:
    """Calcula retangulo (x, y, w, h) do Mini Player no canto inferior direito mantendo proporcao."""
    cw = max(1, int(round(client_w)))
    ch = max(1, int(round(client_h)))
    m = max(0, int(round(margin)))
    bh = max(0, int(round(bar_height)))
    target_w = max(1, int(round(width)))
    target_h = max(1, int(round(height)))
    ratio = float(target_w) / float(target_h)

    avail_w = max(1, cw - 2 * m)
    avail_h = max(1, ch - 2 * m - bh)

    w = min(target_w, avail_w)
    h = max(1, int(round(w / ratio)))
    if h > min(target_h, avail_h):
        h = min(target_h, avail_h)
        w = max(1, int(round(h * ratio)))

    if w > avail_w:
        w = avail_w
        h = max(1, min(avail_h, int(round(w / ratio))))

    min_w = min(160, avail_w)
    min_h = min(90, avail_h)
    if w < min_w:
        w = min_w
    if h < min_h:
        h = min_h

    x = max(0, cw - w - m)
    y = max(0, ch - h - m)
    return (x, y, w, h)


def compute_pip_window_bounds(
    work_left: int,
    work_top: int,
    work_width: int,
    work_height: int,
    *,
    video_width: int = PIP_VIDEO_WIDTH,
    video_height: int = PIP_VIDEO_HEIGHT,
    bar_height: int = PIP_BAR_HEIGHT,
    margin: int = PIP_MARGIN,
) -> tuple[int, int, int, int]:
    """Calcula retangulo (x, y, w, h) da janela flutuante PiP no canto inferior direito da area util."""
    wl = int(round(work_left))
    wt = int(round(work_top))
    ww = max(1, int(round(work_width)))
    wh = max(1, int(round(work_height)))
    m = max(0, int(round(margin)))
    bh = max(0, int(round(bar_height)))
    vw = max(1, int(round(video_width)))
    vh = max(1, int(round(video_height)))
    ratio = float(vw) / float(vh)

    avail_w = max(1, ww - 2 * m)
    avail_h = max(1, wh - 2 * m)
    avail_vh = max(1, avail_h - bh)

    eff_vw = min(vw, avail_w)
    eff_vh = max(1, int(round(eff_vw / ratio)))
    if eff_vh > min(vh, avail_vh):
        eff_vh = min(vh, avail_vh)
        eff_vw = max(1, int(round(eff_vh * ratio)))

    total_w = max(1, min(avail_w, eff_vw))
    total_h = max(1, min(avail_h, eff_vh + bh))

    x = wl + max(0, ww - total_w - m)
    y = wt + max(0, wh - total_h - m)
    return (x, y, total_w, total_h)


def apply_windows_dwm_chrome(hwnd: int | None) -> dict[str, bool]:
    """Aplica modo escuro (20/19), cantos arredondados (33=2), borda roxo-escuro (#382246) e barra (#0B0712) no HWND."""
    results = {
        "dark_mode": False,
        "corner_preference": False,
        "caption_color": False,
        "border_color": False,
        "text_color": False,
    }
    if sys.platform != "win32" or not hwnd:
        return results

    try:
        dwmapi = ctypes.windll.dwmapi
        fn = dwmapi.DwmSetWindowAttribute
    except Exception:
        return results

    def _set_attr(attr: int, raw_value: int) -> bool:
        try:
            val = ctypes.c_int(raw_value)
            hr = fn(
                ctypes.c_void_p(int(hwnd)),
                ctypes.c_uint(attr),
                ctypes.byref(val),
                ctypes.sizeof(val),
            )
            return hr == 0
        except Exception:
            return False

    results["dark_mode"] = _set_attr(DWMWA_USE_IMMERSIVE_DARK_MODE, 1) or _set_attr(
        DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1, 1
    )
    results["corner_preference"] = _set_attr(DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND)
    results["caption_color"] = _set_attr(DWMWA_CAPTION_COLOR, DWM_CAPTION_COLOR_BGR)
    results["border_color"] = _set_attr(DWMWA_BORDER_COLOR, DWM_BORDER_COLOR_BGR)
    results["text_color"] = _set_attr(DWMWA_TEXT_COLOR, DWM_TEXT_COLOR_BGR)
    return results


def _build_rounded_rect_path(x: int, y: int, width: int, height: int, radius: int) -> Any:
    """Constroi GraphicsPath arredondado (System.Drawing.Drawing2D) com raio seguro."""
    import System.Drawing.Drawing2D as Drawing2D  # type: ignore[import-not-found]

    w = max(2, int(width))
    h = max(2, int(height))
    r = max(1, min(int(radius), w // 2, h // 2))
    d = r * 2
    path = Drawing2D.GraphicsPath()
    path.AddArc(x, y, d, d, 180, 90)
    path.AddArc(x + w - d, y, d, d, 270, 90)
    path.AddArc(x + w - d, y + h - d, d, d, 0, 90)
    path.AddArc(x, y + h - d, d, d, 90, 90)
    path.CloseFigure()
    return path


def apply_popup_rounded_chrome(hwnd: int | None, menu: Any = None, *, radius: int = 12) -> dict[str, bool]:
    """Aplica cantos arredondados DWM (33=2), modo escuro (20/19) e borda roxa (#7C3AED) no ContextMenuStrip."""
    results = {
        "dark_mode": False,
        "corner_preference": False,
        "border_color": False,
        "region_fallback": False,
    }
    if sys.platform != "win32" or not hwnd:
        return results

    try:
        dwmapi = ctypes.windll.dwmapi
        fn = dwmapi.DwmSetWindowAttribute

        def _set_attr(attr: int, raw_value: int) -> bool:
            try:
                val = ctypes.c_int(raw_value)
                hr = fn(
                    ctypes.c_void_p(int(hwnd)),
                    ctypes.c_uint(attr),
                    ctypes.byref(val),
                    ctypes.sizeof(val),
                )
                return hr == 0
            except Exception:
                return False

        results["dark_mode"] = _set_attr(DWMWA_USE_IMMERSIVE_DARK_MODE, 1) or _set_attr(
            DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1, 1
        )
        results["corner_preference"] = _set_attr(DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND)
        results["border_color"] = _set_attr(DWMWA_BORDER_COLOR, DWM_POPUP_BORDER_COLOR_BGR)
    except Exception:
        pass

    # Fallback de regiao arredondada gerenciada (12px) apenas se DWM Windows 11 nao estiver disponivel
    if not results["corner_preference"] and menu is not None:
        try:
            import System.Drawing as Drawing  # type: ignore[import-not-found]

            mw = max(4, int(menu.Width))
            mh = max(4, int(menu.Height))
            path = _build_rounded_rect_path(0, 0, mw, mh, radius)
            try:
                new_rgn = Drawing.Region(path)
                old_rgn = getattr(menu, "Region", None)
                menu.Region = new_rgn
                if old_rgn is not None:
                    try:
                        old_rgn.Dispose()
                    except Exception:
                        pass
                results["region_fallback"] = True
            finally:
                path.Dispose()
        except Exception:
            pass
    return results


def set_window_icon_from_ico(hwnd: int | None, ico_path: Path) -> bool:
    """Aplica o icone .ico na barra de titulo e na barra de tarefas do HWND Win32 via PostMessageW assincrono."""
    if sys.platform != "win32" or not hwnd or not ico_path.exists():
        return False
    try:
        user32 = ctypes.windll.user32
        user32.LoadImageW.restype = ctypes.c_void_p
        hicon_big = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, 48, 48, LR_LOADFROMFILE)
        hicon_small = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
        if hicon_big:
            user32.PostMessageW(ctypes.c_void_p(int(hwnd)), WM_SETICON, ICON_BIG, ctypes.c_void_p(hicon_big))
        if hicon_small:
            user32.PostMessageW(ctypes.c_void_p(int(hwnd)), WM_SETICON, ICON_SMALL, ctypes.c_void_p(hicon_small))
        return bool(hicon_big or hicon_small)
    except Exception as exc:
        logger.warning("Aviso ao aplicar icone na janela Win32: %s", exc)
        return False


def get_webview_hwnd(window: Any) -> int | None:
    """Extrai o HWND nativo de uma janela pywebview no Windows."""
    if sys.platform != "win32" or window is None:
        return None
    try:
        native = getattr(window, "native", None)
        if native is not None:
            handle = getattr(native, "Handle", None)
            if handle is not None:
                val = int(handle.ToInt64())
                if val:
                    return val
    except Exception:
        pass
    try:
        title = getattr(window, "title", "")
        if title:
            hwnd = ctypes.windll.user32.FindWindowW(None, str(title))
            if hwnd:
                return int(hwnd)
    except Exception:
        pass
    return None


class NativeMpvHost:
    """Gerencia painel/janela filha Win32 nativa para o libmpv exclusivamente na thread proprietaria do WinForms.

    - Zero chamadas cross-thread a SetWindowPos ou SetWindowRgn.
    - Deduplicacao de bounds identicos (HWND imovel durante menus e auto-hide).
    - Zero evaluate_js dentro de callbacks WinForms (ponteiro e duplo-clique via estado atomico).
    """

    def __init__(
        self,
        *,
        on_pointer_move: Callable[[], None] | None = None,
        on_double_click: Callable[[], None] | None = None,
    ) -> None:
        self._window: Any = None
        self._native_form: Any = None
        self._webview: Any = None
        self._transparent_webview_mode: bool = False
        self._panel: Any = None
        self._hwnd: int | None = None
        self._visible = False
        self._mini_player_mode: bool = False
        self._mini_dpr: float = 1.0
        self._mini_size_css: tuple[int, int, int] = (MINI_PLAYER_WIDTH, MINI_PLAYER_HEIGHT, MINI_PLAYER_MARGIN)
        # Estado do Picture-in-Picture (PiP) nativo ao minimizar o app
        self._pip_enabled: bool = True
        self._pip_active: bool = False
        self._pip_form: Any = None
        self._pip_bar: Any = None
        self._pip_title: str = "Reproduzindo"
        self._pip_is_live: bool = False
        self._pip_is_paused: bool = False
        self._pip_closed_seq: int = 0
        self._pip_dismissed_while_minimized: bool = False
        self._pre_minimize_window_state: str = "Normal"
        self._pre_pip_mini_mode: bool = False
        self._pre_pip_bounds: tuple[int, int, int, int] = (0, 0, 1, 1)
        self._pip_playback_active_provider: Callable[[], bool] | None = None
        self._pip_metadata_provider: Callable[[], dict[str, Any]] | None = None
        self._on_pip_toggle_pause: Callable[[], bool | None] | None = None
        self._on_pip_close: Callable[[], None] | None = None
        self._pip_form_factory: Callable[[int, int, int, int], Any] | None = None
        self._base_bounds: tuple[int, int, int, int] = (0, 0, 1, 1)
        self._last_applied: tuple[int, int, int, int, bool, bool] | None = None
        self._hud_insets: tuple[int, int] = (0, 0)
        self._ui_dispatch_count: int = 0
        self._window_resize_seq: int = 0
        self._restored_bounds: tuple[int, int, int, int] | None = None
        self._windowed_chrome_insets: tuple[int, int] = (SIDEBAR_WIDTH_PX, TOPBAR_HEIGHT_PX)
        self._last_window_state: str | None = None
        self._applying_auto_fit: bool = False
        self._video_aspect_provider: Callable[[], float | None] | None = None
        self._form_resize_hooked: bool = False
        self._last_pointer_activity_ms: int = 0
        self._last_pointer_pos: tuple[int, int] | None = None
        self._double_click_seq: int = 0
        self._active_popup_menu: Any = None
        self._active_settings_form: Any = None
        self._popup_seq: int = 0
        self._settings_fonts_cache: tuple[Any, Any, Any] | None = None
        self._popup_open: bool = False
        self._active_popup_kind: str | None = None
        self._last_closed_popup_kind: str | None = None
        self._last_closed_popup_ts: float = 0.0
        self._popup_renderer_cache: Any = None
        self._last_popup_request: dict[str, Any] | None = None
        self._on_pointer_move = on_pointer_move
        self._on_double_click = on_double_click
        self._lock = threading.RLock()

    @property
    def wid(self) -> int | None:
        return self._hwnd

    @property
    def is_visible(self) -> bool:
        return self._visible

    @property
    def is_transparent_overlay_active(self) -> bool:
        return self._transparent_webview_mode

    @property
    def is_mini_player_active(self) -> bool:
        return self._mini_player_mode

    @property
    def is_pip_active(self) -> bool:
        return self._pip_active

    @property
    def is_pip_enabled(self) -> bool:
        return self._pip_enabled

    @property
    def pip_closed_seq(self) -> int:
        return self._pip_closed_seq

    def set_pip_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._pip_enabled = bool(enabled)

    def configure_pip(
        self,
        *,
        enabled: bool | None = None,
        is_playback_active: Callable[[], bool] | None = None,
        get_metadata: Callable[[], dict[str, Any]] | None = None,
        on_toggle_pause: Callable[[], bool | None] | None = None,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        with self._lock:
            if enabled is not None:
                self._pip_enabled = bool(enabled)
            if is_playback_active is not None:
                self._pip_playback_active_provider = is_playback_active
            if get_metadata is not None:
                self._pip_metadata_provider = get_metadata
            if on_toggle_pause is not None:
                self._on_pip_toggle_pause = on_toggle_pause
            if on_close is not None:
                self._on_pip_close = on_close

    def update_pip_metadata(
        self,
        *,
        title: str | None = None,
        is_live: bool | None = None,
        is_paused: bool | None = None,
    ) -> None:
        with self._lock:
            if title is not None:
                self._pip_title = str(title).strip() or "Reproduzindo"
            if is_live is not None:
                self._pip_is_live = bool(is_live)
            if is_paused is not None:
                self._pip_is_paused = bool(is_paused)
            bar = self._pip_bar
            active = self._pip_active
        if active and bar is not None and not getattr(bar, "IsDisposed", False):
            def _invalidate() -> None:
                try:
                    if not getattr(bar, "IsDisposed", False):
                        bar.Invalidate()
                except Exception:
                    pass

            self._run_on_owner_thread(_invalidate)

    def _create_pip_form_unlocked(self, x: int, y: int, w: int, h: int) -> tuple[Any, Any]:
        """Cria janela WinForms flutuante sem bordas (TopMost, ShowInTaskbar=False) com barra de 32px arrastavel."""
        if self._pip_form_factory is not None:
            return (self._pip_form_factory(x, y, w, h), None)

        import System.Drawing as Drawing  # type: ignore[import-not-found]
        import System.Drawing.Drawing2D as Drawing2D  # type: ignore[import-not-found]
        import System.Drawing.Text as DrawingText  # type: ignore[import-not-found]
        import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

        pip_form = WinForms.Form()
        pip_form.Text = "Mirmidown IPTV — PiP"
        pip_form.FormBorderStyle = getattr(WinForms.FormBorderStyle, "None")
        pip_form.TopMost = True
        pip_form.ShowInTaskbar = False
        pip_form.StartPosition = WinForms.FormStartPosition.Manual
        pip_form.BackColor = Drawing.Color.FromArgb(12, 10, 20)
        pip_form.Bounds = Drawing.Rectangle(int(x), int(y), int(w), int(h))

        bar = WinForms.Panel()
        bar.SetBounds(0, 0, int(w), PIP_BAR_HEIGHT)
        bar.TabStop = False

        btn_size = 24
        btn_gap = 2
        right_pad = 6
        btn_top = (PIP_BAR_HEIGHT - btn_size) // 2
        close_rect = (int(w) - right_pad - btn_size, btn_top, btn_size, btn_size)
        expand_rect = (close_rect[0] - btn_gap - btn_size, btn_top, btn_size, btn_size)
        hide_rect = (expand_rect[0] - btn_gap - btn_size, btn_top, btn_size, btn_size)
        play_rect = (hide_rect[0] - btn_gap - btn_size, btn_top, btn_size, btn_size)
        btn_rects = {"play": play_rect, "hide": hide_rect, "expand": expand_rect, "close": close_rect}
        hover_box: dict[str, str | None] = {"key": None}

        def _hit_btn(px: int, py: int) -> str | None:
            for key, (bx, by, bw, bh) in btn_rects.items():
                if bx <= px <= bx + bw and by <= py <= by + bh:
                    return key
            return None

        def _on_paint(_s: Any, e: Any) -> None:
            g = e.Graphics
            g.SmoothingMode = Drawing2D.SmoothingMode.AntiAlias
            g.TextRenderingHint = DrawingText.TextRenderingHint.ClearTypeGridFit
            rect = Drawing.Rectangle(0, 0, max(1, int(bar.Width)), PIP_BAR_HEIGHT)
            grad = Drawing2D.LinearGradientBrush(
                rect,
                Drawing.Color.FromArgb(27, 20, 46),
                Drawing.Color.FromArgb(19, 14, 34),
                90.0,
            )
            try:
                g.FillRectangle(grad, rect)
            finally:
                grad.Dispose()

            with self._lock:
                title = self._pip_title or "Reproduzindo"
                is_live = bool(self._pip_is_live)
                is_paused = bool(self._pip_is_paused)

            tx = 10
            if is_live:
                dot_brush = Drawing.SolidBrush(Drawing.Color.FromArgb(239, 68, 68))
                try:
                    g.FillEllipse(dot_brush, tx, (PIP_BAR_HEIGHT - 7) // 2, 7, 7)
                finally:
                    dot_brush.Dispose()
                tx += 13

            max_tw = max(20, play_rect[0] - tx - 8)
            font = Drawing.Font("Segoe UI", 9.0, Drawing.FontStyle.Bold)
            fg = Drawing.SolidBrush(Drawing.Color.FromArgb(243, 240, 255))
            fmt = Drawing.StringFormat()
            fmt.Trimming = Drawing.StringTrimming.EllipsisCharacter
            fmt.LineAlignment = Drawing.StringAlignment.Center
            fmt.FormatFlags = Drawing.StringFormatFlags.NoWrap
            try:
                g.DrawString(title, font, fg, Drawing.RectangleF(float(tx), 0.0, float(max_tw), float(PIP_BAR_HEIGHT)), fmt)
            finally:
                fmt.Dispose()
                fg.Dispose()
                font.Dispose()

            hov_key = hover_box["key"]
            for key, (bx, by, bw, bh) in btn_rects.items():
                if hov_key == key:
                    hov_color = (
                        Drawing.Color.FromArgb(85, 239, 68, 68)
                        if key == "close"
                        else Drawing.Color.FromArgb(65, 139, 92, 246)
                    )
                    hb = Drawing.SolidBrush(hov_color)
                    try:
                        path = _build_rounded_rect_path(bx, by, bw, bh, 5)
                        try:
                            g.FillPath(hb, path)
                        finally:
                            path.Dispose()
                    finally:
                        hb.Dispose()

                ico_color = Drawing.Color.FromArgb(254, 202, 202) if (key == "close" and hov_key == key) else Drawing.Color.FromArgb(232, 226, 255)
                pen = Drawing.Pen(ico_color, 1.6)
                pen.StartCap = Drawing2D.LineCap.Round
                pen.EndCap = Drawing2D.LineCap.Round
                brush = Drawing.SolidBrush(ico_color)
                try:
                    cx = bx + bw // 2
                    cy = by + bh // 2
                    if key == "play":
                        if is_paused:
                            pts = [
                                Drawing.PointF(float(cx - 3), float(cy - 5)),
                                Drawing.PointF(float(cx + 5), float(cy)),
                                Drawing.PointF(float(cx - 3), float(cy + 5)),
                            ]
                            g.FillPolygon(brush, pts)
                        else:
                            g.FillRectangle(brush, cx - 4, cy - 5, 3, 10)
                            g.FillRectangle(brush, cx + 1, cy - 5, 3, 10)
                    elif key == "hide":
                        # Traco discreto (—) para ocultar o PiP mantendo audio/stream em segundo plano
                        g.DrawLine(pen, cx - 5, cy + 1, cx + 5, cy + 1)
                    elif key == "expand":
                        # Setas diagonais para expandir de volta ao app
                        g.DrawLine(pen, cx + 1, cy - 1, cx + 5, cy - 5)
                        g.DrawLine(pen, cx + 2, cy - 5, cx + 5, cy - 5)
                        g.DrawLine(pen, cx + 5, cy - 5, cx + 5, cy - 2)
                        g.DrawLine(pen, cx - 1, cy + 1, cx - 5, cy + 5)
                        g.DrawLine(pen, cx - 5, cy + 2, cx - 5, cy + 5)
                        g.DrawLine(pen, cx - 5, cy + 5, cx - 2, cy + 5)
                    elif key == "close":
                        g.DrawLine(pen, cx - 4, cy - 4, cx + 4, cy + 4)
                        g.DrawLine(pen, cx + 4, cy - 4, cx - 4, cy + 4)
                finally:
                    brush.Dispose()
                    pen.Dispose()

        def _on_mouse_move(_s: Any, e: Any) -> None:
            hit = _hit_btn(int(e.X), int(e.Y))
            if hit != hover_box["key"]:
                hover_box["key"] = hit
                bar.Cursor = WinForms.Cursors.Hand if hit else WinForms.Cursors.SizeAll
                bar.Invalidate()

        def _on_mouse_leave(_s: Any, _e: Any) -> None:
            if hover_box["key"] is not None:
                hover_box["key"] = None
                bar.Invalidate()

        def _on_mouse_down(_s: Any, e: Any) -> None:
            if getattr(e, "Button", None) != WinForms.MouseButtons.Left:
                return
            hit = _hit_btn(int(e.X), int(e.Y))
            if hit == "play":
                self.trigger_pip_play_pause()
                return
            if hit == "hide":
                self.trigger_pip_hide()
                return
            if hit == "expand":
                self.trigger_pip_expand()
                return
            if hit == "close":
                self.trigger_pip_close()
                return
            # Arraste nativo da janela PiP pela barra superior
            if sys.platform == "win32":
                try:
                    handle = getattr(pip_form, "Handle", None)
                    if handle is not None:
                        user32 = ctypes.windll.user32
                        user32.ReleaseCapture()
                        user32.SendMessageW(ctypes.c_void_p(int(handle.ToInt64())), WM_NCLBUTTONDOWN, HTCAPTION, 0)
                except Exception:
                    pass

        def _on_dbl_click(_s: Any, e: Any) -> None:
            if _hit_btn(int(getattr(e, "X", -1)), int(getattr(e, "Y", -1))) is None:
                self.trigger_pip_expand()

        def _on_form_closing(_s: Any, _e: Any) -> None:
            # Garante devolucao segura do Panel antes do Dispose caso fechado externamente
            if self._pip_active:
                with self._lock:
                    self._pip_dismissed_while_minimized = True
                self._exit_pip_unlocked(restore_main_window=False, stop_playback=False)

        bar.Paint += _on_paint
        bar.MouseMove += _on_mouse_move
        bar.MouseLeave += _on_mouse_leave
        bar.MouseDown += _on_mouse_down
        bar.DoubleClick += _on_dbl_click
        pip_form.Controls.Add(bar)
        pip_form.FormClosing += _on_form_closing
        return (pip_form, bar)

    def _enter_pip_unlocked(self, form: Any, panel: Any) -> bool:
        if self._pip_active or not self._pip_enabled:
            return False
        if form is None or panel is None or getattr(form, "IsDisposed", False) or getattr(panel, "IsDisposed", False):
            return False
        provider = self._pip_playback_active_provider
        if provider is not None:
            try:
                is_playing = bool(provider())
            except Exception:
                is_playing = False
        else:
            is_playing = bool(self._visible)
        if not is_playing:
            return False

        meta_provider = self._pip_metadata_provider
        if meta_provider is not None:
            try:
                meta = meta_provider() or {}
                if meta.get("title"):
                    self._pip_title = str(meta["title"]).strip() or "Reproduzindo"
                if "is_live" in meta:
                    self._pip_is_live = bool(meta["is_live"])
                if "is_paused" in meta:
                    self._pip_is_paused = bool(meta["is_paused"])
            except Exception:
                pass

        work_area = self._get_form_work_area(form) or (0, 0, 1920, 1040)
        wl, wt, ww, wh = work_area
        px, py, pw, ph = compute_pip_window_bounds(wl, wt, ww, wh)

        with self._lock:
            self._pre_pip_mini_mode = bool(self._mini_player_mode)
            self._pre_pip_bounds = self._base_bounds

        try:
            pip_form, pip_bar = self._create_pip_form_unlocked(px, py, pw, ph)
            if hasattr(form, "Controls") and hasattr(form.Controls, "Remove"):
                form.Controls.Remove(panel)
            if hasattr(pip_form, "Controls") and hasattr(pip_form.Controls, "Add"):
                pip_form.Controls.Add(panel)

            vid_h = max(1, int(ph) - PIP_BAR_HEIGHT)
            panel.SetBounds(0, PIP_BAR_HEIGHT, int(pw), vid_h)
            self._apply_panel_region_unlocked(panel, int(pw), vid_h, 0, 0)
            panel.Visible = True
            panel.BringToFront()

            with self._lock:
                self._pip_form = pip_form
                self._pip_bar = pip_bar
                self._pip_active = True
                self._pip_dismissed_while_minimized = False
                self._last_applied = None

            pip_form.Show()
            try:
                handle = getattr(pip_form, "Handle", None)
                if handle is not None:
                    apply_popup_rounded_chrome(int(handle.ToInt64()), pip_form, radius=10)
            except Exception:
                pass
            return True
        except Exception as exc:
            logger.warning("Aviso ao ativar janela Picture-in-Picture (PiP): %s", exc)
            with self._lock:
                self._pip_active = False
                self._pip_form = None
                self._pip_bar = None
            try:
                if hasattr(form, "Controls") and hasattr(form.Controls, "Add"):
                    form.Controls.Add(panel)
            except Exception:
                pass
            return False

    def _exit_pip_unlocked(self, *, restore_main_window: bool = False, stop_playback: bool = False) -> bool:
        with self._lock:
            pip_form = self._pip_form
            was_active = self._pip_active
            form = self._native_form
            panel = self._panel
            saved_bounds = self._pre_pip_bounds
            saved_mini = self._pre_pip_mini_mode
            saved_ws = self._pre_minimize_window_state
            self._pip_active = False
            self._pip_form = None
            self._pip_bar = None
            self._last_applied = None

        if not was_active and pip_form is None:
            return False

        # Ordem critica: devolve Panel ao Form principal ANTES de fechar/descartar pip_form (preserva HWND libmpv)
        if pip_form is not None and panel is not None:
            try:
                if hasattr(pip_form, "Controls") and hasattr(pip_form.Controls, "Remove"):
                    pip_form.Controls.Remove(panel)
            except Exception:
                pass
        if form is not None and panel is not None and not getattr(form, "IsDisposed", False) and not getattr(panel, "IsDisposed", False):
            try:
                if hasattr(form, "Controls") and hasattr(form.Controls, "Add"):
                    form.Controls.Add(panel)
            except Exception:
                pass

        if pip_form is not None:
            try:
                if not getattr(pip_form, "IsDisposed", False):
                    pip_form.Close()
                    pip_form.Dispose()
            except Exception:
                pass

        if stop_playback:
            if panel is not None and not getattr(panel, "IsDisposed", False):
                try:
                    self._apply_panel_region_unlocked(panel, 1, 1, 0, 0)
                    panel.Visible = False
                    if self._transparent_webview_mode:
                        self._ensure_transparent_overlay_unlocked(panel)
                except Exception:
                    pass
            with self._lock:
                self._mini_player_mode = False
                self._visible = False
                self._pip_closed_seq += 1
                close_cb = self._on_pip_close
            if close_cb is not None:
                try:
                    close_cb()
                except Exception as exc:
                    logger.debug("Aviso ao encerrar reproducao ao fechar PiP: %s", exc)
            return True

        if restore_main_window and form is not None and not getattr(form, "IsDisposed", False):
            try:
                target_ws_name = "Maximized" if saved_ws == "Maximized" else "Normal"
                try:
                    import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

                    form.WindowState = (
                        WinForms.FormWindowState.Maximized
                        if target_ws_name == "Maximized"
                        else WinForms.FormWindowState.Normal
                    )
                except Exception:
                    form.WindowState = target_ws_name
                self._last_window_state = target_ws_name
                if hasattr(form, "Activate"):
                    form.Activate()
            except Exception as exc:
                logger.debug("Aviso ao restaurar janela principal ao expandir PiP: %s", exc)

        if panel is not None and not getattr(panel, "IsDisposed", False):
            ix, iy, iw, ih = saved_bounds
            try:
                panel.SetBounds(int(ix), int(iy), max(1, int(iw)), max(1, int(ih)))
                self._apply_panel_region_unlocked(panel, max(1, int(iw)), max(1, int(ih)), 0, 0)
                panel.Visible = True
                with self._lock:
                    self._visible = True
                    self._mini_player_mode = saved_mini
                if saved_mini:
                    panel.BringToFront()
                elif self._transparent_webview_mode:
                    self._ensure_transparent_overlay_unlocked(panel)
                else:
                    panel.BringToFront()
            except Exception as exc:
                logger.debug("Aviso ao restaurar painel libmpv ao sair do PiP: %s", exc)

        self._window_resize_seq += 1
        return True

    def enter_pip(self) -> bool:
        """Ativa a janela flutuante PiP na thread proprietaria WinForms."""
        result = {"ok": False}

        def _do() -> None:
            result["ok"] = self._enter_pip_unlocked(self._native_form, self._panel)

        self._run_on_owner_thread(_do)
        return result["ok"]

    def exit_pip(self, *, restore_main_window: bool = False, stop_playback: bool = False) -> bool:
        """Fecha a janela flutuante PiP devolvendo o libmpv ao Form principal."""
        with self._lock:
            if not self._pip_active and self._pip_form is None:
                return False
        result = {"ok": False}

        def _do() -> None:
            result["ok"] = self._exit_pip_unlocked(
                restore_main_window=restore_main_window,
                stop_playback=stop_playback,
            )

        self._run_on_owner_thread(_do)
        return result["ok"]

    def trigger_pip_play_pause(self) -> bool | None:
        cb = self._on_pip_toggle_pause
        paused: bool | None = None
        if cb is not None:
            try:
                paused = cb()
            except Exception:
                paused = None
        if paused is None:
            with self._lock:
                paused = not self._pip_is_paused
        self.update_pip_metadata(is_paused=bool(paused))
        return bool(paused)

    def trigger_pip_hide(self) -> bool:
        """Oculta a janela PiP devolvendo o Panel ao Form principal minimizado sem pausar nem parar a reproducao."""
        with self._lock:
            self._pip_dismissed_while_minimized = True
        return self.exit_pip(restore_main_window=False, stop_playback=False)

    def trigger_pip_expand(self) -> bool:
        with self._lock:
            self._pip_dismissed_while_minimized = False
        return self.exit_pip(restore_main_window=True, stop_playback=False)

    def trigger_pip_close(self) -> bool:
        with self._lock:
            self._pip_dismissed_while_minimized = True
        return self.exit_pip(restore_main_window=False, stop_playback=True)

    @staticmethod
    def _resolve_webview_control(native_form: Any) -> Any:
        """Localiza o controle Microsoft.Web.WebView2.WinForms.WebView2 na Form do pywebview."""
        if native_form is None:
            return None
        direct = getattr(native_form, "webview", None)
        if direct is not None and hasattr(direct, "DefaultBackgroundColor"):
            return direct
        browser = getattr(native_form, "browser", None)
        if browser is not None:
            bwv = getattr(browser, "webview", None)
            if bwv is not None and hasattr(bwv, "DefaultBackgroundColor"):
                return bwv
        try:
            for ctrl in native_form.Controls:
                if hasattr(ctrl, "DefaultBackgroundColor") and "WebView2" in type(ctrl).__name__:
                    return ctrl
        except Exception:
            pass
        return None

    @property
    def effective_bounds(self) -> tuple[int, int, int, int]:
        return self._base_bounds

    @property
    def ui_dispatch_count(self) -> int:
        return self._ui_dispatch_count

    @property
    def is_popup_open(self) -> bool:
        return self._popup_open

    @property
    def last_popup_request(self) -> dict[str, Any] | None:
        return self._last_popup_request

    @property
    def last_pointer_activity_ms(self) -> int:
        return self._last_pointer_activity_ms

    @property
    def double_click_seq(self) -> int:
        return self._double_click_seq

    @property
    def window_resize_seq(self) -> int:
        return self._window_resize_seq

    @property
    def restored_bounds(self) -> tuple[int, int, int, int] | None:
        return self._restored_bounds

    def set_video_aspect_provider(self, provider: Callable[[], float | None] | None) -> None:
        """Define callback somente-leitura para obter o aspect ratio real do video em reproducao."""
        self._video_aspect_provider = provider

    @staticmethod
    def _read_window_state_name(form: Any) -> str:
        raw = getattr(form, "WindowState", None)
        if raw is None:
            return ""
        text = str(raw).strip()
        if "." in text:
            text = text.rsplit(".", 1)[-1]
        return text

    @staticmethod
    def _get_form_work_area(form: Any) -> tuple[int, int, int, int] | None:
        wa = getattr(form, "WorkingArea", None)
        if wa is not None:
            try:
                return (int(wa.Left), int(wa.Top), int(wa.Width), int(wa.Height))
            except Exception:
                pass
        try:
            import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

            screen = None
            try:
                screen = WinForms.Screen.FromControl(form)
            except Exception:
                screen = None
            if screen is None:
                screen = WinForms.Screen.PrimaryScreen
            swa = screen.WorkingArea
            return (int(swa.Left), int(swa.Top), int(swa.Width), int(swa.Height))
        except Exception:
            return None

    def _apply_proportional_restore_bounds_unlocked(self, form: Any) -> tuple[int, int, int, int] | None:
        """Ajusta a janela na transicao Maximized -> Normal para eliminar barras pretas ao redor do video."""
        provider = self._video_aspect_provider
        if provider is None:
            return None
        try:
            aspect = provider()
        except Exception:
            return None
        if aspect is None or not (0.4 <= float(aspect) <= 3.6):
            return None

        work_area = self._get_form_work_area(form)
        if work_area is None:
            return None
        wl, wt, ww, wh = work_area

        cs = getattr(form, "ClientSize", None)
        frame_w = 0
        frame_h = 0
        if cs is not None:
            try:
                if hasattr(form, "Width"):
                    frame_w = max(0, int(form.Width) - int(cs.Width))
                if hasattr(form, "Height"):
                    frame_h = max(0, int(form.Height) - int(cs.Height))
            except Exception:
                frame_w, frame_h = 0, 0

        with self._lock:
            sidebar_w, topbar_h = self._windowed_chrome_insets

        rx, ry, rw, rh = compute_proportional_video_window_bounds(
            wl,
            wt,
            ww,
            wh,
            float(aspect),
            sidebar_width=sidebar_w,
            topbar_height=topbar_h,
            frame_width=frame_w,
            frame_height=frame_h,
        )

        self._applying_auto_fit = True
        try:
            try:
                import System.Drawing as Drawing  # type: ignore[import-not-found]

                form.Bounds = Drawing.Rectangle(rx, ry, rw, rh)
            except Exception:
                form.Bounds = (rx, ry, rw, rh)
            self._restored_bounds = (rx, ry, rw, rh)
            return self._restored_bounds
        except Exception as exc:
            logger.debug("Aviso ao aplicar auto-ajuste proporcional da janela ao restaurar: %s", exc)
            return None
        finally:
            self._applying_auto_fit = False

    def _ensure_transparent_overlay_unlocked(self, panel: Any) -> None:
        """Mantem WebView2 transparente na frente e painel libmpv atras na thread proprietaria WinForms."""
        panel.SendToBack()
        webview_ctrl = self._webview
        if webview_ctrl is None and self._native_form is not None:
            webview_ctrl = self._resolve_webview_control(self._native_form)
            if webview_ctrl is not None and not getattr(webview_ctrl, "IsDisposed", False):
                self._webview = webview_ctrl
        if webview_ctrl is not None and not getattr(webview_ctrl, "IsDisposed", False):
            try:
                import System.Drawing as Drawing  # type: ignore[import-not-found]

                webview_ctrl.DefaultBackgroundColor = Drawing.Color.Transparent
            except Exception:
                pass
            webview_ctrl.BringToFront()

    def sync_after_fullscreen_toggle(self, is_fullscreen: bool) -> None:
        """Ressincroniza bounds, visibilidade, Z-order e transparencia WebView2 apos alternar tela cheia."""
        self._window_resize_seq += 1
        if self._popup_open:
            self.close_native_popup_menu()
        native_form = self._native_form
        if native_form is None:
            return

        fs_active = bool(is_fullscreen)

        def _sync_fs() -> None:
            form = self._native_form
            panel = self._panel
            if form is None or getattr(form, "IsDisposed", False):
                return
            cur_ws = self._read_window_state_name(form)
            if cur_ws:
                self._last_window_state = cur_ws
            if not fs_active:
                try:
                    handle = getattr(form, "Handle", None)
                    if handle is not None:
                        apply_windows_dwm_chrome(int(handle.ToInt64()))
                except Exception:
                    pass
            if panel is None or getattr(panel, "IsDisposed", False):
                return
            with self._lock:
                visible = self._visible
                ix, iy, iw, ih = self._base_bounds
                itop, ibottom = self._hud_insets
            if not visible:
                return
            try:
                cs = getattr(form, "ClientSize", None)
                if cs is not None:
                    cw = max(1, int(cs.Width))
                    ch = max(1, int(cs.Height))
                    if fs_active:
                        panel.SetBounds(0, 0, cw, ch)
                        with self._lock:
                            self._base_bounds = (0, 0, cw, ch)
                            self._last_applied = (0, 0, cw, ch, True, False)
                        iw, ih = cw, ch
                if self._transparent_webview_mode:
                    self._apply_panel_region_unlocked(panel, iw, ih, 0, 0)
                    if not panel.Visible:
                        panel.Visible = True
                    self._ensure_transparent_overlay_unlocked(panel)
                else:
                    self._apply_panel_region_unlocked(panel, iw, ih, itop if fs_active else 0, ibottom if fs_active else 0)
                    if not panel.Visible:
                        panel.Visible = True
                    panel.BringToFront()
            except Exception as exc:
                logger.debug("Aviso ao sincronizar painel libmpv apos toggle_fullscreen: %s", exc)

        self._run_on_owner_thread(_sync_fs)

    def notify_window_resized(self) -> None:
        """Registra redimensionamento/transicao Maximizar<->Restaurar e sincroniza painel na thread UI."""
        self._window_resize_seq += 1
        if self._popup_open:
            self.close_native_popup_menu()
        native_form = self._native_form
        if native_form is None:
            return

        def _sync_after_resize() -> None:
            form = self._native_form
            panel = self._panel
            if form is None or getattr(form, "IsDisposed", False):
                return
            is_fs = bool(getattr(form, "is_fullscreen", False))
            cur_ws = self._read_window_state_name(form)
            prev_ws = self._last_window_state
            if cur_ws == "Minimized":
                if prev_ws in ("Normal", "Maximized"):
                    self._pre_minimize_window_state = prev_ws
                    self._pip_dismissed_while_minimized = False
                self._last_window_state = cur_ws
                if not self._pip_active and self._pip_enabled and not self._pip_dismissed_while_minimized:
                    self._enter_pip_unlocked(form, panel)
                return
            self._pip_dismissed_while_minimized = False
            if cur_ws and cur_ws != "Minimized" and self._pip_active:
                self._last_window_state = cur_ws
                self._exit_pip_unlocked(restore_main_window=False, stop_playback=False)
                return
            if cur_ws:
                self._last_window_state = cur_ws
            if not is_fs:
                try:
                    handle = getattr(form, "Handle", None)
                    if handle is not None:
                        apply_windows_dwm_chrome(int(handle.ToInt64()))
                except Exception:
                    pass
            if panel is None or getattr(panel, "IsDisposed", False):
                return
            with self._lock:
                visible = self._visible
                mini_mode = self._mini_player_mode
                ix, iy, iw, ih = self._base_bounds
                itop, ibottom = self._hud_insets
            if not visible:
                return
            if mini_mode:
                try:
                    cs = getattr(form, "ClientSize", None)
                    if cs is not None:
                        cw = max(1, int(cs.Width))
                        ch = max(1, int(cs.Height))
                        scale = max(0.5, float(self._mini_dpr or 1.0))
                        mx, my, mw, mh = compute_mini_player_bounds(
                            cw,
                            ch,
                            width=int(round(MINI_PLAYER_WIDTH * scale)),
                            height=int(round(MINI_PLAYER_HEIGHT * scale)),
                            margin=int(round(MINI_PLAYER_MARGIN * scale)),
                            bar_height=int(round(MINI_PLAYER_BAR_HEIGHT * scale)),
                        )
                        panel.SetBounds(mx, my, mw, mh)
                        with self._lock:
                            self._base_bounds = (mx, my, mw, mh)
                            self._last_applied = (mx, my, mw, mh, True, True)
                        self._apply_panel_region_unlocked(panel, mw, mh, 0, 0)
                    if not panel.Visible:
                        panel.Visible = True
                    panel.BringToFront()
                except Exception as exc:
                    logger.debug("Aviso ao reposicionar Mini Player apos resize da Form: %s", exc)
                return
            if (
                not is_fs
                and not self._applying_auto_fit
                and prev_ws == "Maximized"
                and cur_ws == "Normal"
                and self._video_aspect_provider is not None
            ):
                self._apply_proportional_restore_bounds_unlocked(form)
            try:
                cs = getattr(form, "ClientSize", None)
                if cs is not None:
                    cw = max(1, int(cs.Width))
                    ch = max(1, int(cs.Height))
                    # Se o video ocupa a janela toda (fullscreen), ajusta imediatamente ao novo ClientSize
                    if is_fs or (ix == 0 and iy == 0 and (itop > 0 or ibottom > 0 or (iw >= cw - 8 and ih >= ch - 8))):
                        panel.SetBounds(0, 0, cw, ch)
                        with self._lock:
                            self._base_bounds = (0, 0, cw, ch)
                            self._last_applied = (0, 0, cw, ch, True, False)
                        if self._transparent_webview_mode:
                            self._apply_panel_region_unlocked(panel, cw, ch, 0, 0)
                        else:
                            self._apply_panel_region_unlocked(panel, cw, ch, itop, ibottom)
                    else:
                        clamped_w = max(1, min(iw, max(1, cw - ix)))
                        clamped_h = max(1, min(ih, max(1, ch - iy)))
                        if clamped_w != iw or clamped_h != ih:
                            panel.SetBounds(ix, iy, clamped_w, clamped_h)
                            with self._lock:
                                self._base_bounds = (ix, iy, clamped_w, clamped_h)
                                self._last_applied = (ix, iy, clamped_w, clamped_h, True, False)
                        if self._transparent_webview_mode:
                            self._apply_panel_region_unlocked(panel, clamped_w, clamped_h, 0, 0)
                if not panel.Visible:
                    panel.Visible = True
                if self._transparent_webview_mode:
                    self._ensure_transparent_overlay_unlocked(panel)
                else:
                    panel.BringToFront()
            except Exception as exc:
                logger.debug("Aviso ao sincronizar painel libmpv apos resize da Form: %s", exc)

        self._run_on_owner_thread(_sync_after_resize)

    def configure_window_bounds_and_state(
        self,
        native_form: Any,
        *,
        start_maximized: bool = True,
    ) -> tuple[int, int, int, int] | None:
        """Define Bounds restaurados (1360x820 centralizado) ANTES de maximizar para Restaurar/Maximizar nativo."""
        try:
            import System.Drawing as Drawing  # type: ignore[import-not-found]
            import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

            native_form.MinimumSize = Drawing.Size(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)
            native_form.StartPosition = WinForms.FormStartPosition.Manual

            screen = None
            try:
                screen = WinForms.Screen.FromControl(native_form)
            except Exception:
                screen = None
            if screen is None:
                screen = WinForms.Screen.PrimaryScreen
            wa = screen.WorkingArea

            rx, ry, rw, rh = compute_restored_window_bounds(wa.Left, wa.Top, wa.Width, wa.Height)
            self._restored_bounds = (rx, ry, rw, rh)

            # Define primeiro o retangulo restaurado em estado Normal para gravar rcNormalPosition no Win32
            native_form.WindowState = WinForms.FormWindowState.Normal
            native_form.Bounds = Drawing.Rectangle(rx, ry, rw, rh)
            if start_maximized:
                native_form.WindowState = WinForms.FormWindowState.Maximized
            self._last_window_state = "Maximized" if start_maximized else "Normal"

            try:
                handle = getattr(native_form, "Handle", None)
                if handle is not None:
                    apply_windows_dwm_chrome(int(handle.ToInt64()))
            except Exception:
                pass
            logger.info(
                "Geometria da janela configurada (restaurada=%sx%s em %s,%s; maximizada=%s)",
                rw,
                rh,
                rx,
                ry,
                start_maximized,
            )
            return self._restored_bounds
        except Exception as exc:
            logger.warning("Aviso ao configurar geometria inicial da janela WinForms: %s", exc)
            return None

    def record_pointer_move(self, x: int | None = None, y: int | None = None) -> None:
        """Registra movimentacao do ponteiro em memoria (O(1), sem evaluate_js nem bloqueio WinForms)."""
        if x is not None and y is not None:
            pos = (int(x), int(y))
            if pos == self._last_pointer_pos:
                return
            self._last_pointer_pos = pos
        self._last_pointer_activity_ms = int(time.monotonic() * 1000)
        if self._on_pointer_move is not None:
            try:
                self._on_pointer_move()
            except Exception:
                pass

    def record_double_click(self) -> None:
        """Registra duplo-clique sobre o video via contador atomico (zero evaluate_js na thread WinForms)."""
        self._double_click_seq += 1
        if self._on_double_click is not None:
            try:
                self._on_double_click()
            except Exception:
                pass

    def attach(self, window: Any, ico_path: Path | None = None, *, start_maximized: bool = True) -> int | None:
        """Anexa o host nativo a janela pywebview (WinForms/WebView2), configura bounds/maximizar e DWM Windows 11."""
        self._window = window
        if sys.platform != "win32" or window is None:
            return None

        parent_hwnd = get_webview_hwnd(window)
        if parent_hwnd:
            apply_windows_dwm_chrome(parent_hwnd)
            if ico_path is not None:
                set_window_icon_from_ico(parent_hwnd, ico_path)

        native_form = getattr(window, "native", None)
        if native_form is None:
            return None
        self._native_form = native_form

        created_evt = threading.Event()

        def _create_panel() -> None:
            try:
                import System.Drawing as Drawing  # type: ignore[import-not-found]
                import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

                if ico_path is not None and ico_path.exists():
                    try:
                        native_form.Icon = Drawing.Icon(str(ico_path))
                    except Exception:
                        pass

                self.configure_window_bounds_and_state(native_form, start_maximized=start_maximized)

                if not self._form_resize_hooked:
                    def _handle_form_resize(_s: Any, _e: Any) -> None:
                        self.notify_window_resized()

                    native_form.Resize += _handle_form_resize
                    native_form.SizeChanged += _handle_form_resize
                    native_form.ClientSizeChanged += _handle_form_resize
                    self._form_resize_hooked = True

                panel = WinForms.Panel()
                panel.BackColor = Drawing.Color.Black
                panel.Visible = False
                panel.SetBounds(0, 0, 1, 1)
                panel.TabStop = False

                def _handle_mouse_move(_s: Any, e: Any) -> None:
                    self.record_pointer_move(getattr(e, "X", None), getattr(e, "Y", None))

                def _handle_double_click(_s: Any, _e: Any) -> None:
                    self.record_double_click()

                panel.MouseMove += _handle_mouse_move
                panel.DoubleClick += _handle_double_click

                native_form.Controls.Add(panel)
                webview_ctrl = self._resolve_webview_control(native_form)
                if webview_ctrl is not None and not getattr(webview_ctrl, "IsDisposed", False):
                    try:
                        webview_ctrl.DefaultBackgroundColor = Drawing.Color.Transparent
                        self._webview = webview_ctrl
                        self._transparent_webview_mode = True
                        panel.SendToBack()
                        webview_ctrl.BringToFront()
                        logger.info("Modo WebView2 transparente sobre libmpv ativado (HUD e menu 100% HTML 60fps)")
                    except Exception as exc:
                        self._transparent_webview_mode = False
                        panel.BringToFront()
                        logger.warning("Fallback para painel libmpv em primeiro plano: %s", exc)
                else:
                    self._transparent_webview_mode = False
                    panel.BringToFront()
                hwnd_val = int(panel.Handle.ToInt64())
                self._panel = panel
                self._hwnd = hwnd_val
                logger.info("Host nativo Win32 para libmpv criado (wid=%s)", hwnd_val)
            except Exception as exc:
                logger.warning("Nao foi possivel criar painel nativo Win32 para libmpv: %s", exc)
            finally:
                created_evt.set()

        try:
            import System  # type: ignore[import-not-found]

            if getattr(native_form, "InvokeRequired", False):
                native_form.BeginInvoke(System.Action(_create_panel))
            else:
                _create_panel()
            created_evt.wait(timeout=3.0)
        except Exception as exc:
            logger.warning("Aviso ao invocar criacao de painel Win32: %s", exc)
        return self._hwnd

    def _run_on_owner_thread(self, fn: Callable[[], None]) -> bool:
        """Despacha operacao WinForms exclusivamente para a thread proprietaria da janela via BeginInvoke."""
        native_form = self._native_form
        if native_form is None:
            return False
        if getattr(native_form, "IsDisposed", False):
            return False
        try:
            if getattr(native_form, "InvokeRequired", False):
                import System  # type: ignore[import-not-found]

                native_form.BeginInvoke(System.Action(fn))
            else:
                fn()
            return True
        except Exception as exc:
            logger.debug("Aviso ao despachar acao na thread proprietaria WinForms: %s", exc)
            return False

    @property
    def hud_overlay_insets(self) -> tuple[int, int]:
        return self._hud_insets

    def _apply_panel_region_unlocked(self, panel: Any, iw: int, ih: int, top_px: int, bottom_px: int) -> None:
        """Aplica regiao de recorte WinForms apenas na thread proprietaria (sem SetBounds e sem SetWindowRgn)."""
        old_rgn = getattr(panel, "Region", None)
        try:
            if top_px <= 0 and bottom_px <= 0:
                if old_rgn is not None:
                    panel.Region = None
                    try:
                        old_rgn.Dispose()
                    except Exception:
                        pass
                return
            import System.Drawing as Drawing  # type: ignore[import-not-found]

            vis_top = max(0, min(int(ih) - 1, int(top_px)))
            vis_h = max(1, int(ih) - vis_top - max(0, int(bottom_px)))
            new_rgn = Drawing.Region(Drawing.Rectangle(0, vis_top, max(1, int(iw)), vis_h))
            panel.Region = new_rgn
            if old_rgn is not None:
                try:
                    old_rgn.Dispose()
                except Exception:
                    pass
        except Exception as exc:
            logger.debug("Aviso ao atualizar regiao de sobreposicao HUD do painel: %s", exc)

    def set_hud_overlay_insets(self, top_px: float, bottom_px: float) -> None:
        """Expoe as barras flutuantes do HUD em tela cheia sem redimensionar nem chamar SetBounds no HWND."""
        itop = max(0, int(round(top_px)))
        ibottom = max(0, int(round(bottom_px)))
        target_insets = (itop, ibottom)
        with self._lock:
            if self._hud_insets == target_insets:
                return
            self._hud_insets = target_insets
            _ix, _iy, iw, ih = self._base_bounds
            visible = self._visible

        if self._panel is None or self._native_form is None or not visible:
            return
        if self._transparent_webview_mode:
            return

        def _apply_region() -> None:
            panel = self._panel
            if panel is None or getattr(panel, "IsDisposed", False):
                return
            self._apply_panel_region_unlocked(panel, iw, ih, itop, ibottom)

        self._run_on_owner_thread(_apply_region)

    def _apply_bounds_on_owner_thread(self, ix: int, iy: int, iw: int, ih: int, visible: bool) -> None:
        """Atualiza bounds/visibilidade do Panel do libmpv exclusivamente na thread UI do WinForms."""
        if self._panel is None or self._native_form is None:
            return

        with self._lock:
            itop, ibottom = self._hud_insets
            mini_mode = self._mini_player_mode

        def _apply() -> None:
            panel = self._panel
            if panel is None or getattr(panel, "IsDisposed", False):
                return
            try:
                if visible:
                    panel.SetBounds(int(ix), int(iy), int(iw), int(ih))
                    if mini_mode:
                        self._apply_panel_region_unlocked(panel, int(iw), int(ih), 0, 0)
                        if not panel.Visible:
                            panel.Visible = True
                        panel.BringToFront()
                    elif self._transparent_webview_mode:
                        self._apply_panel_region_unlocked(panel, int(iw), int(ih), 0, 0)
                        if not panel.Visible:
                            panel.Visible = True
                        self._ensure_transparent_overlay_unlocked(panel)
                    else:
                        self._apply_panel_region_unlocked(panel, int(iw), int(ih), itop, ibottom)
                        if not panel.Visible:
                            panel.Visible = True
                        panel.BringToFront()
                else:
                    self._apply_panel_region_unlocked(panel, int(iw), int(ih), 0, 0)
                    if panel.Visible:
                        panel.Visible = False
                    if self._transparent_webview_mode:
                        self._ensure_transparent_overlay_unlocked(panel)
            except Exception as exc:
                logger.debug("Aviso ao aplicar bounds do painel libmpv na thread UI: %s", exc)

        self._ui_dispatch_count += 1
        self._run_on_owner_thread(_apply)

    def set_mini_player(
        self,
        enabled: bool,
        x: float | None = None,
        y: float | None = None,
        width: float | None = None,
        height: float | None = None,
        dpr: float = 1.0,
    ) -> None:
        """Ativa/desativa o Mini Player flutuante (BringToFront acima do WebView2) e restaura Z-order ao sair."""
        scale = max(0.5, float(dpr or 1.0))
        if enabled:
            self.close_native_popup_menu()
            if x is not None and y is not None and width is not None and height is not None and width > 2 and height > 2:
                ix = max(0, int(round(float(x) * scale)))
                iy = max(0, int(round(float(y) * scale)))
                iw = max(1, int(round(float(width) * scale)))
                ih = max(1, int(round(float(height) * scale)))
            else:
                cw, ch = 1280, 720
                form = self._native_form
                if form is not None:
                    cs = getattr(form, "ClientSize", None)
                    if cs is not None:
                        try:
                            cw = max(1, int(cs.Width))
                            ch = max(1, int(cs.Height))
                        except Exception:
                            pass
                ix, iy, iw, ih = compute_mini_player_bounds(
                    cw,
                    ch,
                    width=int(round(MINI_PLAYER_WIDTH * scale)),
                    height=int(round(MINI_PLAYER_HEIGHT * scale)),
                    margin=int(round(MINI_PLAYER_MARGIN * scale)),
                    bar_height=int(round(MINI_PLAYER_BAR_HEIGHT * scale)),
                )
            with self._lock:
                if self._pip_active:
                    self._pre_pip_mini_mode = True
                    self._pre_pip_bounds = (ix, iy, iw, ih)
                    self._base_bounds = (ix, iy, iw, ih)
                    self._visible = True
                    return
                self._mini_player_mode = True
                self._mini_dpr = scale
                self._hud_insets = (0, 0)
                self._base_bounds = (ix, iy, iw, ih)
                self._visible = True
                self._last_applied = (ix, iy, iw, ih, True, True)
            self._apply_bounds_on_owner_thread(ix, iy, iw, ih, True)
            return

        with self._lock:
            was_mini = self._mini_player_mode
            self._mini_player_mode = False
            self._last_applied = None

        if was_mini and self._panel is not None and self._native_form is not None and self._transparent_webview_mode:
            def _restore_zorder() -> None:
                panel = self._panel
                if panel is None or getattr(panel, "IsDisposed", False):
                    return
                try:
                    self._ensure_transparent_overlay_unlocked(panel)
                except Exception as exc:
                    logger.debug("Aviso ao restaurar Z-order ao sair do Mini Player: %s", exc)

            self._run_on_owner_thread(_restore_zorder)

    def set_viewport(self, x: float, y: float, width: float, height: float, *, visible: bool) -> None:
        """Posiciona e exibe/oculta o host nativo na thread proprietaria com deduplicacao de bounds identicos."""
        ix = max(0, int(round(x)))
        iy = max(0, int(round(y)))
        iw = max(1, int(round(width)))
        ih = max(1, int(round(height)))
        eff_visible = bool(visible) and iw > 2 and ih > 2
        target = (ix, iy, iw, ih, eff_visible, False)

        with self._lock:
            if self._pip_active and eff_visible:
                self._pre_pip_mini_mode = False
                self._pre_pip_bounds = (ix, iy, iw, ih)
                self._base_bounds = (ix, iy, iw, ih)
                self._visible = True
                return
            self._mini_player_mode = False
            self._base_bounds = (ix, iy, iw, ih)
            self._visible = eff_visible
            if eff_visible and ix > 0:
                self._windowed_chrome_insets = (ix, iy)
            if self._last_applied == target:
                return
            self._last_applied = target

        self._apply_bounds_on_owner_thread(ix, iy, iw, ih, eff_visible)

    def _get_purple_menu_renderer(self) -> Any:
        """Cria e reutiliza o renderer WinForms Roxo & Obsidiana (#120D22 / #422D7A / #231844 / #36226C / #C084FC)."""
        global _SHARED_DARK_PURPLE_COLOR_TABLE_CLS, _SHARED_PURE_PURPLE_RENDERER_CLS
        if self._popup_renderer_cache is not None:
            return self._popup_renderer_cache
        import System.Drawing as Drawing  # type: ignore[import-not-found]
        import System.Drawing.Drawing2D as Drawing2D  # type: ignore[import-not-found]
        import System.Drawing.Text as DrawingText  # type: ignore[import-not-found]
        import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

        bg_dark = Drawing.Color.FromArgb(*POPUP_BG_RGB)            # #120D22
        bg_hover = Drawing.Color.FromArgb(*POPUP_HOVER_RGB)        # #231844
        bg_checked = Drawing.Color.FromArgb(*POPUP_SELECTED_RGB)   # #36226C
        border_outer = Drawing.Color.FromArgb(*POPUP_BORDER_RGB)   # #422D7A
        border_hover = Drawing.Color.FromArgb(*POPUP_SELECTED_BORDER_RGB)  # #8B5CF6
        check_lilac = Drawing.Color.FromArgb(*POPUP_CHECK_RGB)     # #C084FC
        text_normal = Drawing.Color.FromArgb(228, 222, 247)        # #E4DEF7
        text_hover = Drawing.Color.FromArgb(245, 243, 255)         # #F5F3FF
        text_checked = Drawing.Color.FromArgb(255, 255, 255)       # #FFFFFF

        if _SHARED_DARK_PURPLE_COLOR_TABLE_CLS is None:
            class DarkPurpleColorTable(WinForms.ProfessionalColorTable):
                __namespace__ = "MirmidownWinFormsTheme"

                @property
                def ToolStripDropDownBackground(self) -> Any:
                    return bg_dark

                @property
                def ToolStripBorder(self) -> Any:
                    return border_outer

                @property
                def MenuBorder(self) -> Any:
                    return border_outer

                @property
                def MenuItemBorder(self) -> Any:
                    return border_hover

                @property
                def MenuItemSelected(self) -> Any:
                    return bg_hover

                @property
                def MenuItemSelectedGradientBegin(self) -> Any:
                    return bg_hover

                @property
                def MenuItemSelectedGradientEnd(self) -> Any:
                    return bg_hover

                @property
                def ImageMarginGradientBegin(self) -> Any:
                    return bg_dark

                @property
                def ImageMarginGradientMiddle(self) -> Any:
                    return bg_dark

                @property
                def ImageMarginGradientEnd(self) -> Any:
                    return bg_dark

                @property
                def CheckBackground(self) -> Any:
                    return bg_checked

                @property
                def CheckSelectedBackground(self) -> Any:
                    return bg_hover

                @property
                def CheckPressedBackground(self) -> Any:
                    return bg_checked

                @property
                def ButtonSelectedBorder(self) -> Any:
                    return border_hover

                @property
                def ButtonCheckedHighlight(self) -> Any:
                    return bg_checked

                @property
                def ButtonCheckedHighlightBorder(self) -> Any:
                    return border_outer

                @property
                def ButtonCheckedGradientBegin(self) -> Any:
                    return bg_checked

                @property
                def ButtonCheckedGradientMiddle(self) -> Any:
                    return bg_checked

                @property
                def ButtonCheckedGradientEnd(self) -> Any:
                    return bg_checked

                @property
                def ButtonSelectedHighlight(self) -> Any:
                    return bg_hover

                @property
                def ButtonSelectedHighlightBorder(self) -> Any:
                    return border_hover

                @property
                def ButtonPressedBorder(self) -> Any:
                    return border_hover

                @property
                def ButtonPressedHighlight(self) -> Any:
                    return bg_checked

                @property
                def ButtonPressedHighlightBorder(self) -> Any:
                    return border_hover

                @property
                def SeparatorDark(self) -> Any:
                    return border_outer

                @property
                def SeparatorLight(self) -> Any:
                    return bg_dark

            _SHARED_DARK_PURPLE_COLOR_TABLE_CLS = DarkPurpleColorTable

        if _SHARED_PURE_PURPLE_RENDERER_CLS is None:
            class PurePurpleMenuRenderer(WinForms.ToolStripRenderer):
                """Renderer 100% owner-drawn sobre ToolStripRenderer (zero pintura azul/cinza do Windows)."""

                __namespace__ = "MirmidownWinFormsTheme"

                def __init__(self, ct: Any) -> None:
                    super().__init__()
                    self._ct = ct
                    self.RoundedEdges = False

                @property
                def ColorTable(self) -> Any:
                    return self._ct

                def OnRenderItemCheck(self, e: Any) -> None:
                    # No-op puro: impede qualquer checkbox/borda "C" azul do WinForms
                    return

                def OnRenderImageMargin(self, e: Any) -> None:
                    # No-op puro: zero margem esquerda padrao do Windows
                    return

            _SHARED_PURE_PURPLE_RENDERER_CLS = PurePurpleMenuRenderer

        color_table = _SHARED_DARK_PURPLE_COLOR_TABLE_CLS()
        color_table.UseSystemColors = False
        renderer = _SHARED_PURE_PURPLE_RENDERER_CLS(color_table)

        def _is_entry_selected(item: Any) -> bool:
            tag = getattr(item, "Tag", None)
            if isinstance(tag, dict):
                return bool(tag.get("selected", False))
            return False

        def _entry_label(item: Any) -> str:
            tag = getattr(item, "Tag", None)
            if isinstance(tag, dict) and "label" in tag:
                return str(tag["label"])
            return str(getattr(item, "Text", "") or "")

        def _on_render_bg(_s: Any, e: Any) -> None:
            e.Graphics.TextRenderingHint = DrawingText.TextRenderingHint.AntiAliasGridFit
            brush = Drawing.SolidBrush(bg_dark)
            try:
                e.Graphics.FillRectangle(brush, e.AffectedBounds)
            finally:
                brush.Dispose()

        def _on_render_image_margin(_s: Any, _e: Any) -> None:
            # No-op puro: ShowImageMargin=False e zero pintura de margem
            return

        def _on_render_border(_s: Any, e: Any) -> None:
            # Borda externa 1px arredondada (radius 12px) em #422D7A — zero linha azul ou cinza do Windows
            bounds = e.AffectedBounds
            w = max(2, int(bounds.Width) - 1)
            h = max(2, int(bounds.Height) - 1)
            g = e.Graphics
            prev_mode = g.SmoothingMode
            g.SmoothingMode = Drawing2D.SmoothingMode.AntiAlias
            path = _build_rounded_rect_path(0, 0, w, h, 12)
            pen = Drawing.Pen(border_outer, 1.0)
            try:
                g.DrawPath(pen, path)
            finally:
                pen.Dispose()
                path.Dispose()
                g.SmoothingMode = prev_mode

        def _on_render_item_bg(_s: Any, e: Any) -> None:
            item = e.Item
            w = max(1, int(item.Width))
            h = max(1, int(item.Height))
            full_rect = Drawing.Rectangle(0, 0, w, h)
            is_hovered = bool(getattr(item, "Selected", False))
            is_checked = _is_entry_selected(item)

            g = e.Graphics
            base_brush = Drawing.SolidBrush(bg_dark)
            try:
                g.FillRectangle(base_brush, full_rect)
            finally:
                base_brush.Dispose()

            if is_checked or is_hovered:
                # Selecionado: pilula #36226C + borda 1px #8B5CF6; hover puro: pilula #231844 sem visto
                fill_color = (
                    Drawing.Color.FromArgb(64, 41, 126)
                    if (is_checked and is_hovered)
                    else (bg_checked if is_checked else bg_hover)
                )
                prev_mode = g.SmoothingMode
                g.SmoothingMode = Drawing2D.SmoothingMode.AntiAlias
                path = _build_rounded_rect_path(
                    6,
                    2,
                    max(10, w - 13),
                    max(10, h - 5),
                    8,
                )
                brush = Drawing.SolidBrush(fill_color)
                try:
                    g.FillPath(brush, path)
                    if is_checked:
                        pen = Drawing.Pen(border_hover, 1.0)
                        try:
                            g.DrawPath(pen, path)
                        finally:
                            pen.Dispose()
                finally:
                    brush.Dispose()
                    path.Dispose()
                    g.SmoothingMode = prev_mode

            if is_checked:
                # Unico visto vetorial ("V") destacado e nitido (2.2px, anti-aliased, #C084FC), sem caixa nem borda azul
                prev_mode = g.SmoothingMode
                g.SmoothingMode = Drawing2D.SmoothingMode.AntiAlias
                cy = h / 2.0
                pen = Drawing.Pen(check_lilac, 2.2)
                try:
                    pen.StartCap = Drawing2D.LineCap.Round
                    pen.EndCap = Drawing2D.LineCap.Round
                    pen.LineJoin = Drawing2D.LineJoin.Round
                    p1 = Drawing.PointF(16.0, float(cy + 0.5))
                    p2 = Drawing.PointF(20.0, float(cy + 4.2))
                    p3 = Drawing.PointF(26.5, float(cy - 3.8))
                    g.DrawLines(pen, [p1, p2, p3])
                finally:
                    pen.Dispose()
                    g.SmoothingMode = prev_mode

            # Desenho direto do texto (DisplayStyle=None evita pintura duplicada do WinForms)
            lbl = _entry_label(item)
            if lbl:
                prev_hint = g.TextRenderingHint
                g.TextRenderingHint = DrawingText.TextRenderingHint.AntiAliasGridFit
                txt_color = text_checked if is_checked else (text_hover if is_hovered else text_normal)
                txt_brush = Drawing.SolidBrush(txt_color)
                sf = Drawing.StringFormat()
                sf.Alignment = Drawing.StringAlignment.Near
                sf.LineAlignment = Drawing.StringAlignment.Center
                sf.Trimming = Drawing.StringTrimming.EllipsisCharacter
                sf.FormatFlags = Drawing.StringFormatFlags.NoWrap
                try:
                    text_rect = Drawing.RectangleF(36.0, 0.0, float(max(24, w - 48)), float(h))
                    g.DrawString(lbl, item.Font, txt_brush, text_rect, sf)
                finally:
                    sf.Dispose()
                    txt_brush.Dispose()
                    g.TextRenderingHint = prev_hint

        def _on_render_item_check(_s: Any, _e: Any) -> None:
            # No-op puro: visto desenhado exclusivamente em _on_render_item_bg
            return

        def _on_render_item_text(_s: Any, e: Any) -> None:
            e.Graphics.TextRenderingHint = DrawingText.TextRenderingHint.AntiAliasGridFit
            item = e.Item
            if _is_entry_selected(item):
                e.TextColor = text_checked
            elif bool(getattr(item, "Selected", False)):
                e.TextColor = text_hover
            else:
                e.TextColor = text_normal

        renderer.RenderToolStripBackground += _on_render_bg
        renderer.RenderImageMargin += _on_render_image_margin
        renderer.RenderToolStripBorder += _on_render_border
        renderer.RenderMenuItemBackground += _on_render_item_bg
        renderer.RenderItemCheck += _on_render_item_check
        renderer.RenderItemText += _on_render_item_text

        self._popup_renderer_cache = renderer
        return renderer

    @property
    def active_popup_kind(self) -> str | None:
        return self._active_popup_kind if self._popup_open else None

    def should_suppress_reopen(self, kind: str, *, now_mono: float | None = None) -> bool:
        """Retorna True se o seletor ja esta aberto ou foi fechado ha menos de 280ms (toggle real no mesmo botao)."""
        norm = str(kind or "").strip().lower()
        if not norm:
            return False
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            if self._popup_open and self._active_popup_kind == norm:
                return True
            if (
                self._last_closed_popup_kind == norm
                and (now - self._last_closed_popup_ts) < POPUP_TOGGLE_GUARD_SECS
            ):
                return True
            return False

    def clear_popup_closed_guard(self) -> None:
        with self._lock:
            self._last_closed_popup_kind = None
            self._last_closed_popup_ts = 0.0

    def record_popup_closed(self, kind: str | None = None, *, now_mono: float | None = None) -> None:
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            closed_k = (str(kind).strip().lower() if kind else self._active_popup_kind)
            self._popup_open = False
            self._active_popup_kind = None
            if closed_k:
                self._last_closed_popup_kind = closed_k
                self._last_closed_popup_ts = now

    def _build_native_popup_menu(
        self,
        items: list[dict[str, Any]],
        *,
        on_select: Callable[[Any], None] | None = None,
    ) -> tuple[Any, int, int]:
        """Constroi ContextMenuStrip 100% owner-drawn sem ShowCheckMargin/ShowImageMargin e sem item.Checked=True."""
        import System.Drawing as Drawing  # type: ignore[import-not-found]
        import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

        menu = WinForms.ContextMenuStrip()
        menu.Renderer = self._get_purple_menu_renderer()
        menu.BackColor = Drawing.Color.FromArgb(*POPUP_BG_RGB)  # #120D22
        menu.ForeColor = Drawing.Color.FromArgb(245, 243, 255)  # #F5F3FF
        menu.ShowImageMargin = False
        menu.ShowCheckMargin = False
        menu.AutoSize = False
        menu.DropShadowEnabled = True
        menu.Padding = WinForms.Padding(0, 6, 0, 6)
        font_regular = Drawing.Font("Segoe UI", 13.0, Drawing.FontStyle.Regular, Drawing.GraphicsUnit.Pixel)
        font_selected = Drawing.Font("Segoe UI", 13.0, Drawing.FontStyle.Bold, Drawing.GraphicsUnit.Pixel)
        menu.Font = font_regular

        max_label_w = 132
        for entry in items:
            lbl = str(entry.get("label", ""))
            try:
                measured = int(WinForms.TextRenderer.MeasureText(lbl, font_selected).Width)
                if measured > max_label_w:
                    max_label_w = measured
            except Exception:
                pass
        item_width = max(204, min(320, max_label_w + 68))
        display_none = getattr(WinForms.ToolStripItemDisplayStyle, "None")

        for entry in items:
            label = str(entry.get("label", ""))
            val = entry.get("value")
            selected = bool(entry.get("selected", False))

            mi = WinForms.ToolStripMenuItem(label)
            # NUNCA define Checked=True: estado selecionado fica exclusivamente em Tag para zero checkbox azul do Windows
            mi.Checked = False
            mi.DisplayStyle = display_none
            mi.Tag = {"selected": selected, "label": label, "value": val}
            mi.AutoSize = False
            mi.Size = Drawing.Size(item_width, 36)
            mi.BackColor = Drawing.Color.FromArgb(*POPUP_BG_RGB)
            mi.ForeColor = Drawing.Color.FromArgb(255, 255, 255) if selected else Drawing.Color.FromArgb(228, 222, 247)
            mi.Font = font_selected if selected else font_regular
            mi.Padding = WinForms.Padding(14, 8, 14, 8)

            if on_select is not None:
                cb = on_select

                def _make_click(chosen_val: Any) -> Callable[[Any, Any], None]:
                    def _on_click(_s: Any, _e: Any) -> None:
                        try:
                            cb(chosen_val)
                        except Exception as exc:
                            logger.debug("Aviso ao aplicar selecao do popup nativo: %s", exc)

                    return _on_click

                mi.Click += _make_click(val)

            menu.Items.Add(mi)

        menu_w = item_width + 2
        menu_h = max(36, len(items) * 36) + 14
        menu.Size = Drawing.Size(menu_w, menu_h)
        return menu, menu_w, menu_h

    def show_native_popup_menu(
        self,
        items: list[dict[str, Any]],
        *,
        kind: str | None = None,
        client_x: float | None = None,
        client_y: float | None = None,
        anchor_right_x: float | None = None,
        screen_x: float | None = None,
        screen_y: float | None = None,
        on_select: Callable[[Any], None] | None = None,
        on_closed: Callable[[], None] | None = None,
    ) -> bool:
        """Abre popup nativo Roxo & Obsidiana arredondado 8px acima e alinhado a direita do botao sem mexer no HWND."""
        norm_kind = str(kind or "").strip().lower() or None
        req = {
            "kind": norm_kind,
            "items": list(items),
            "client_x": client_x,
            "client_y": client_y,
            "anchor_right_x": anchor_right_x,
            "screen_x": screen_x,
            "screen_y": screen_y,
        }
        self._last_popup_request = req

        if sys.platform != "win32" or self._native_form is None:
            return False

        with self._lock:
            self._popup_seq += 1
            req_seq = self._popup_seq

        def _open_menu() -> None:
            with self._lock:
                if self._popup_seq != req_seq:
                    return
            native_form = self._native_form
            if native_form is None or getattr(native_form, "IsDisposed", False):
                return
            try:
                import System.Drawing as Drawing  # type: ignore[import-not-found]
                import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

                # Fecha popup anterior se aberto (troca suave entre seletores diferentes)
                if self._active_popup_menu is not None:
                    prev_menu = self._active_popup_menu
                    self._active_popup_menu = None
                    try:
                        prev_menu.Close()
                        prev_menu.Dispose()
                    except Exception:
                        pass

                menu, menu_w, menu_h = self._build_native_popup_menu(items, on_select=on_select)

                def _on_menu_opened(_s: Any, _e: Any) -> None:
                    try:
                        handle = getattr(menu, "Handle", None)
                        if handle is not None:
                            apply_popup_rounded_chrome(int(handle.ToInt64()), menu, radius=12)
                    except Exception:
                        pass

                def _on_menu_closed(_s: Any, _e: Any) -> None:
                    is_current = self._active_popup_menu is menu
                    if is_current:
                        self._active_popup_menu = None
                        self.record_popup_closed(norm_kind)
                    if on_closed is not None:
                        try:
                            on_closed()
                        except Exception:
                            pass

                menu.Opened += _on_menu_opened
                menu.Closed += _on_menu_closed

                # Calcula posicao 8px acima do botao, alinhada a borda direita e protegida contra corte na tela
                if client_x is not None and client_y is not None:
                    ref_x = anchor_right_x if anchor_right_x is not None else (client_x + menu_w)
                    pt_anchor = native_form.PointToScreen(
                        Drawing.Point(int(round(ref_x)), int(round(client_y)))
                    )
                    popup_x = int(pt_anchor.X) - menu_w
                    popup_y = int(pt_anchor.Y) - menu_h
                else:
                    popup_x = int(round(screen_x or 0.0))
                    popup_y = int(round(screen_y or 0.0)) - menu_h

                try:
                    screen_bounds = WinForms.Screen.FromPoint(Drawing.Point(popup_x + menu_w // 2, max(0, popup_y + menu_h))).Bounds
                    margin = 8
                    max_x = int(screen_bounds.Right) - menu_w - margin
                    min_x = int(screen_bounds.Left) + margin
                    max_y = int(screen_bounds.Bottom) - menu_h - margin
                    min_y = int(screen_bounds.Top) + margin
                    popup_x = max(min_x, min(popup_x, max_x))
                    popup_y = max(min_y, min(popup_y, max_y))
                except Exception:
                    pass

                with self._lock:
                    self._active_popup_menu = menu
                    self._popup_open = True
                    self._active_popup_kind = norm_kind
                    self._last_closed_popup_kind = None
                    self._last_closed_popup_ts = 0.0
                menu.Show(Drawing.Point(int(popup_x), int(popup_y)))
            except Exception as exc:
                self.record_popup_closed(norm_kind)
                logger.warning("Aviso ao exibir popup nativo do player: %s", exc)

        return self._run_on_owner_thread(_open_menu)

    def show_native_settings_menu(
        self,
        sections: list[dict[str, Any]],
        *,
        kind: str = "settings",
        client_x: float | None = None,
        client_y: float | None = None,
        anchor_right_x: float | None = None,
        screen_x: float | None = None,
        screen_y: float | None = None,
        on_select: Callable[[str, Any], None] | None = None,
        on_closed: Callable[[], None] | None = None,
    ) -> bool:
        """Abre painel flutuante nativo translucido (estilo YouTube, 2 niveis) acima da engrenagem sem mover o HWND."""
        norm_kind = str(kind or "settings").strip().lower() or "settings"
        req = {
            "kind": norm_kind,
            "sections": list(sections),
            "client_x": client_x,
            "client_y": client_y,
            "anchor_right_x": anchor_right_x,
            "screen_x": screen_x,
            "screen_y": screen_y,
        }
        self._last_popup_request = req

        if sys.platform != "win32" or self._native_form is None:
            return False

        with self._lock:
            self._popup_seq += 1
            req_seq = self._popup_seq

        def _open_settings_overlay() -> None:
            with self._lock:
                if self._popup_seq != req_seq:
                    return
            native_form = self._native_form
            if native_form is None or getattr(native_form, "IsDisposed", False):
                return
            form: Any = None
            try:
                import System.Drawing as Drawing  # type: ignore[import-not-found]
                import System.Drawing.Drawing2D as Drawing2D  # type: ignore[import-not-found]
                import System.Drawing.Text as DrawingText  # type: ignore[import-not-found]
                import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

                # Fecha qualquer menu ou overlay anterior
                if self._active_popup_menu is not None:
                    prev_menu = self._active_popup_menu
                    self._active_popup_menu = None
                    try:
                        prev_menu.Close()
                        prev_menu.Dispose()
                    except Exception:
                        pass
                if self._active_settings_form is not None:
                    prev_form = self._active_settings_form
                    self._active_settings_form = None
                    try:
                        prev_form.Close()
                        prev_form.Dispose()
                    except Exception:
                        pass

                bg_color = Drawing.Color.FromArgb(*POPUP_BG_RGB)                 # #120D22
                hover_color = Drawing.Color.FromArgb(*POPUP_HOVER_RGB)           # #231844
                selected_color = Drawing.Color.FromArgb(*POPUP_SELECTED_RGB)     # #36226C
                border_color = Drawing.Color.FromArgb(*POPUP_BORDER_RGB)         # #422D7A
                sel_border_color = Drawing.Color.FromArgb(*POPUP_SELECTED_BORDER_RGB)  # #8B5CF6
                check_color = Drawing.Color.FromArgb(*POPUP_CHECK_RGB)           # #C084FC
                text_primary = Drawing.Color.FromArgb(245, 243, 255)             # #F5F3FF
                text_secondary = Drawing.Color.FromArgb(182, 173, 206)           # #B6ADCE
                divider_color = Drawing.Color.FromArgb(52, 38, 92)

                if self._settings_fonts_cache is None:
                    self._settings_fonts_cache = (
                        Drawing.Font("Segoe UI", 13.0, Drawing.FontStyle.Bold, Drawing.GraphicsUnit.Pixel),
                        Drawing.Font("Segoe UI", 13.0, Drawing.FontStyle.Regular, Drawing.GraphicsUnit.Pixel),
                        Drawing.Font("Segoe UI", 12.0, Drawing.FontStyle.Regular, Drawing.GraphicsUnit.Pixel),
                    )
                font_title, font_regular, font_value = self._settings_fonts_cache

                menu_w = 276
                row_h = 40
                header_h = 40
                pad_v = 8
                max_visible_items = 7

                # Ponto ancora inferior-direito em coordenadas de tela (8px acima da engrenagem)
                if client_x is not None and client_y is not None:
                    ref_x = anchor_right_x if anchor_right_x is not None else (client_x + menu_w)
                    pt_anchor = native_form.PointToScreen(
                        Drawing.Point(int(round(ref_x)), int(round(client_y)))
                    )
                    anchor_right_screen = int(pt_anchor.X)
                    anchor_bottom_screen = int(pt_anchor.Y)
                else:
                    anchor_right_screen = int(round(screen_x or 0.0))
                    anchor_bottom_screen = int(round(screen_y or 0.0))

                form = WinForms.Form()
                form.FormBorderStyle = getattr(WinForms.FormBorderStyle, "None")
                form.ShowInTaskbar = False
                form.StartPosition = WinForms.FormStartPosition.Manual
                form.BackColor = bg_color
                form.ForeColor = text_primary
                form.Opacity = 0.93
                form.KeyPreview = True
                form.TopMost = False
                try:
                    form.Owner = native_form
                except Exception:
                    pass

                state_box: dict[str, Any] = {
                    "view": "main",
                    "section": None,
                    "hovered_idx": -1,
                    "scroll_offset": 0,
                    "closed_fired": False,
                    "closing": False,
                }

                def _compute_height() -> int:
                    if state_box["view"] == "main":
                        return max(row_h, len(sections) * row_h) + pad_v * 2
                    sec = state_box["section"] or {}
                    n_items = len(sec.get("items") or [])
                    vis_n = max(1, min(max_visible_items, n_items))
                    return header_h + 1 + vis_n * row_h + pad_v * 2

                def _position_and_resize() -> None:
                    h = _compute_height()
                    px = anchor_right_screen - menu_w
                    py = anchor_bottom_screen - h
                    try:
                        sb = WinForms.Screen.FromPoint(
                            Drawing.Point(px + menu_w // 2, anchor_bottom_screen)
                        ).Bounds
                        margin = 8
                        px = max(int(sb.Left) + margin, min(px, int(sb.Right) - menu_w - margin))
                        py = max(int(sb.Top) + margin, min(py, int(sb.Bottom) - h - margin))
                    except Exception:
                        pass
                    form.Size = Drawing.Size(menu_w, h)
                    form.Location = Drawing.Point(int(px), int(py))
                    try:
                        handle = getattr(form, "Handle", None)
                        if handle is not None:
                            apply_popup_rounded_chrome(int(handle.ToInt64()), form, radius=12)
                    except Exception:
                        pass

                def _fire_closed_once() -> None:
                    if state_box["closed_fired"]:
                        return
                    state_box["closed_fired"] = True
                    is_current = self._active_settings_form is form
                    if is_current:
                        self._active_settings_form = None
                        self.record_popup_closed(norm_kind)
                        if on_closed is not None:
                            try:
                                on_closed()
                            except Exception:
                                pass

                def _close_overlay() -> None:
                    if state_box["closing"]:
                        return
                    state_box["closing"] = True
                    _fire_closed_once()
                    try:
                        if not getattr(form, "IsDisposed", False):
                            form.Close()
                            form.Dispose()
                    except Exception:
                        pass

                def _row_rects() -> list[tuple[int, int, int]]:
                    """Retorna lista de (idx, y_top, y_bottom) clicaveis na tela atual."""
                    rows: list[tuple[int, int, int]] = []
                    if state_box["view"] == "main":
                        y = pad_v
                        for idx in range(len(sections)):
                            rows.append((idx, y, y + row_h))
                            y += row_h
                    else:
                        # -100 representa o cabecalho "< Voltar"
                        rows.append((-100, pad_v, pad_v + header_h))
                        sec = state_box["section"] or {}
                        items_list = sec.get("items") or []
                        start = max(0, int(state_box["scroll_offset"]))
                        vis = items_list[start : start + max_visible_items]
                        y = pad_v + header_h + 1
                        for local_i in range(len(vis)):
                            rows.append((start + local_i, y, y + row_h))
                            y += row_h
                    return rows

                def _on_paint(_s: Any, e: Any) -> None:
                    g = e.Graphics
                    g.SmoothingMode = Drawing2D.SmoothingMode.AntiAlias
                    g.TextRenderingHint = DrawingText.TextRenderingHint.AntiAliasGridFit

                    w = int(form.ClientSize.Width)
                    h = int(form.ClientSize.Height)
                    bg_b = Drawing.SolidBrush(bg_color)
                    try:
                        g.FillRectangle(bg_b, Drawing.Rectangle(0, 0, w, h))
                    finally:
                        bg_b.Dispose()

                    # Borda externa arredondada 1px
                    bpath = _build_rounded_rect_path(0, 0, max(2, w - 1), max(2, h - 1), 12)
                    bpen = Drawing.Pen(border_color, 1.0)
                    try:
                        g.DrawPath(bpen, bpath)
                    finally:
                        bpen.Dispose()
                        bpath.Dispose()

                    sf_left = Drawing.StringFormat()
                    sf_left.Alignment = Drawing.StringAlignment.Near
                    sf_left.LineAlignment = Drawing.StringAlignment.Center
                    sf_left.Trimming = Drawing.StringTrimming.EllipsisCharacter
                    sf_left.FormatFlags = Drawing.StringFormatFlags.NoWrap

                    sf_right = Drawing.StringFormat()
                    sf_right.Alignment = Drawing.StringAlignment.Far
                    sf_right.LineAlignment = Drawing.StringAlignment.Center
                    sf_right.Trimming = Drawing.StringTrimming.EllipsisCharacter
                    sf_right.FormatFlags = Drawing.StringFormatFlags.NoWrap

                    try:
                        if state_box["view"] == "main":
                            y = pad_v
                            for idx, sec in enumerate(sections):
                                is_hov = state_box["hovered_idx"] == idx
                                if is_hov:
                                    rpath = _build_rounded_rect_path(6, y + 2, max(10, w - 13), row_h - 4, 8)
                                    hbrush = Drawing.SolidBrush(hover_color)
                                    try:
                                        g.FillPath(hbrush, rpath)
                                    finally:
                                        hbrush.Dispose()
                                        rpath.Dispose()

                                lbl = str(sec.get("label", ""))
                                cur = str(sec.get("current_label", ""))
                                tb1 = Drawing.SolidBrush(text_primary)
                                tb2 = Drawing.SolidBrush(text_secondary)
                                cpen = Drawing.Pen(text_secondary, 1.6)
                                cpen.StartCap = Drawing2D.LineCap.Round
                                cpen.EndCap = Drawing2D.LineCap.Round
                                try:
                                    g.DrawString(lbl, font_title if is_hov else font_regular, tb1, Drawing.RectangleF(16.0, float(y), 104.0, float(row_h)), sf_left)
                                    g.DrawString(cur, font_value, tb2, Drawing.RectangleF(118.0, float(y), float(w - 148), float(row_h)), sf_right)
                                    cy = y + row_h / 2.0
                                    cx = float(w - 18)
                                    g.DrawLines(cpen, [Drawing.PointF(cx - 3.5, cy - 4.5), Drawing.PointF(cx + 1.0, cy), Drawing.PointF(cx - 3.5, cy + 4.5)])
                                finally:
                                    cpen.Dispose()
                                    tb2.Dispose()
                                    tb1.Dispose()
                                y += row_h
                        else:
                            sec = state_box["section"] or {}
                            y = pad_v
                            is_hdr_hov = state_box["hovered_idx"] == -100
                            if is_hdr_hov:
                                rpath = _build_rounded_rect_path(6, y + 2, max(10, w - 13), header_h - 4, 8)
                                hbrush = Drawing.SolidBrush(hover_color)
                                try:
                                    g.FillPath(hbrush, rpath)
                                finally:
                                    hbrush.Dispose()
                                    rpath.Dispose()

                            # Seta "<" vetorial + titulo da secao
                            bpen2 = Drawing.Pen(text_primary, 1.8)
                            bpen2.StartCap = Drawing2D.LineCap.Round
                            bpen2.EndCap = Drawing2D.LineCap.Round
                            tb_hdr = Drawing.SolidBrush(text_primary)
                            dpen = Drawing.Pen(divider_color, 1.0)
                            try:
                                cy = y + header_h / 2.0
                                g.DrawLines(bpen2, [Drawing.PointF(21.0, cy - 4.5), Drawing.PointF(16.0, cy), Drawing.PointF(21.0, cy + 4.5)])
                                g.DrawString(str(sec.get("label", "")), font_title, tb_hdr, Drawing.RectangleF(32.0, float(y), float(w - 44), float(header_h)), sf_left)
                                g.DrawLine(dpen, 10, y + header_h, w - 10, y + header_h)
                            finally:
                                dpen.Dispose()
                                tb_hdr.Dispose()
                                bpen2.Dispose()

                            items_list = sec.get("items") or []
                            start = max(0, int(state_box["scroll_offset"]))
                            vis = items_list[start : start + max_visible_items]
                            y = pad_v + header_h + 1
                            for local_i, entry in enumerate(vis):
                                real_i = start + local_i
                                is_hov = state_box["hovered_idx"] == real_i
                                is_sel = bool(entry.get("selected", False))
                                if is_sel or is_hov:
                                    fill_c = Drawing.Color.FromArgb(64, 41, 126) if (is_sel and is_hov) else (selected_color if is_sel else hover_color)
                                    rpath = _build_rounded_rect_path(6, y + 2, max(10, w - 13), row_h - 4, 8)
                                    fbrush = Drawing.SolidBrush(fill_c)
                                    try:
                                        g.FillPath(fbrush, rpath)
                                        if is_sel:
                                            spen = Drawing.Pen(sel_border_color, 1.0)
                                            try:
                                                g.DrawPath(spen, rpath)
                                            finally:
                                                spen.Dispose()
                                    finally:
                                        fbrush.Dispose()
                                        rpath.Dispose()

                                if is_sel:
                                    cy = y + row_h / 2.0
                                    ckpen = Drawing.Pen(check_color, 2.2)
                                    ckpen.StartCap = Drawing2D.LineCap.Round
                                    ckpen.EndCap = Drawing2D.LineCap.Round
                                    ckpen.LineJoin = Drawing2D.LineJoin.Round
                                    try:
                                        g.DrawLines(ckpen, [Drawing.PointF(16.0, cy + 0.5), Drawing.PointF(20.0, cy + 4.2), Drawing.PointF(26.5, cy - 3.8)])
                                    finally:
                                        ckpen.Dispose()

                                lbl = str(entry.get("label", ""))
                                tb = Drawing.SolidBrush(text_primary if (is_sel or is_hov) else text_secondary)
                                try:
                                    g.DrawString(lbl, font_title if is_sel else font_regular, tb, Drawing.RectangleF(36.0, float(y), float(w - 48), float(row_h)), sf_left)
                                finally:
                                    tb.Dispose()
                                y += row_h
                    finally:
                        sf_left.Dispose()
                        sf_right.Dispose()

                def _hit_test(my: int) -> int:
                    for idx, y0, y1 in _row_rects():
                        if y0 <= my < y1:
                            return idx
                    return -1

                def _on_mouse_move(_s: Any, e: Any) -> None:
                    hit = _hit_test(int(getattr(e, "Y", -1)))
                    if hit != state_box["hovered_idx"]:
                        state_box["hovered_idx"] = hit
                        form.Cursor = WinForms.Cursors.Hand if hit != -1 else WinForms.Cursors.Default
                        form.Invalidate()

                def _on_mouse_leave(_s: Any, _e: Any) -> None:
                    if state_box["hovered_idx"] != -1:
                        state_box["hovered_idx"] = -1
                        form.Invalidate()

                def _on_mouse_down(_s: Any, e: Any) -> None:
                    if getattr(e, "Button", None) != WinForms.MouseButtons.Left:
                        return
                    hit = _hit_test(int(getattr(e, "Y", -1)))
                    if hit == -1:
                        return
                    if state_box["view"] == "main":
                        if 0 <= hit < len(sections):
                            state_box["view"] = "sub"
                            state_box["section"] = sections[hit]
                            state_box["hovered_idx"] = -1
                            state_box["scroll_offset"] = 0
                            _position_and_resize()
                            form.Invalidate()
                    else:
                        if hit == -100:
                            state_box["view"] = "main"
                            state_box["section"] = None
                            state_box["hovered_idx"] = -1
                            state_box["scroll_offset"] = 0
                            _position_and_resize()
                            form.Invalidate()
                            return
                        sec = state_box["section"] or {}
                        items_list = sec.get("items") or []
                        if 0 <= hit < len(items_list):
                            chosen = items_list[hit]
                            sec_key = str(sec.get("key") or "")
                            val = chosen.get("value")
                            _close_overlay()
                            if on_select is not None:
                                try:
                                    on_select(sec_key, val)
                                except Exception as exc:
                                    logger.debug("Aviso ao aplicar selecao do menu de configuracoes: %s", exc)

                def _on_mouse_wheel(_s: Any, e: Any) -> None:
                    if state_box["view"] != "sub":
                        return
                    sec = state_box["section"] or {}
                    total = len(sec.get("items") or [])
                    max_off = max(0, total - max_visible_items)
                    if max_off <= 0:
                        return
                    delta = int(getattr(e, "Delta", 0))
                    step = -1 if delta > 0 else 1
                    nxt = max(0, min(max_off, int(state_box["scroll_offset"]) + step))
                    if nxt != state_box["scroll_offset"]:
                        state_box["scroll_offset"] = nxt
                        form.Invalidate()

                def _on_key_down(_s: Any, e: Any) -> None:
                    if getattr(e, "KeyCode", None) == WinForms.Keys.Escape:
                        if state_box["view"] == "sub":
                            state_box["view"] = "main"
                            state_box["section"] = None
                            state_box["hovered_idx"] = -1
                            _position_and_resize()
                            form.Invalidate()
                        else:
                            _close_overlay()

                def _on_deactivate(_s: Any, _e: Any) -> None:
                    _close_overlay()

                def _on_form_closed(_s: Any, _e: Any) -> None:
                    _fire_closed_once()

                form.Paint += _on_paint
                form.MouseMove += _on_mouse_move
                form.MouseLeave += _on_mouse_leave
                form.MouseDown += _on_mouse_down
                form.MouseWheel += _on_mouse_wheel
                form.KeyDown += _on_key_down
                form.Deactivate += _on_deactivate
                form.FormClosed += _on_form_closed

                _position_and_resize()
                with self._lock:
                    self._active_settings_form = form
                    self._popup_open = True
                    self._active_popup_kind = norm_kind
                    self._last_closed_popup_kind = None
                    self._last_closed_popup_ts = 0.0
                form.Show()
                form.Activate()
                try:
                    handle = getattr(form, "Handle", None)
                    if handle is not None:
                        apply_popup_rounded_chrome(int(handle.ToInt64()), form, radius=12)
                except Exception:
                    pass
            except Exception as exc:
                if form is not None:
                    try:
                        if not getattr(form, "IsDisposed", False):
                            form.Dispose()
                    except Exception:
                        pass
                self.record_popup_closed(norm_kind)
                logger.warning("Aviso ao exibir menu nativo translucido do player: %s", exc)

        return self._run_on_owner_thread(_open_settings_overlay)

    def close_native_popup_menu(self) -> None:
        with self._lock:
            self._popup_seq += 1
            menu = self._active_popup_menu
            settings_form = self._active_settings_form
            cur_kind = self._active_popup_kind
            self._active_popup_menu = None
            self._active_settings_form = None
            self._popup_open = False
            self._active_popup_kind = None
            if cur_kind:
                self._last_closed_popup_kind = cur_kind
                self._last_closed_popup_ts = time.monotonic()
        if menu is None and settings_form is None:
            return

        def _close() -> None:
            if menu is not None:
                try:
                    menu.Close()
                    menu.Dispose()
                except Exception:
                    pass
            if settings_form is not None:
                try:
                    settings_form.Close()
                    settings_form.Dispose()
                except Exception:
                    pass

        self._run_on_owner_thread(_close)

    def hide(self) -> None:
        self.close_native_popup_menu()
        self.exit_pip(restore_main_window=False, stop_playback=False)
        with self._lock:
            self._hud_insets = (0, 0)
            self._mini_player_mode = False
        self.set_viewport(0, 0, 1, 1, visible=False)
