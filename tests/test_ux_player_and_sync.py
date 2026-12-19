"""Testes automatizados das correcoes de UX do Player e Sincronizacao de Fontes (Mirmidown IPTV 2.0):
1. Feedback visual em tempo real (syncing amarelo/spin, active verde, error vermelho) e persistencia entre abas.
2. Tela cheia 100vw x 100vh com HUD flutuante sobreposto sem chamar SetBounds no auto-hide.
3. Proporcao 'Preencher tela' (panscan=1.0) com sub-use-margins=no / sub-ass-force-margins=no / sub-margin-y=28.
4. Refinamento visual do menu popup nativo WinForms (sem faixa branca, borda 1px roxa, checkmark #C084FC).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.desktop.win32_host import NativeMpvHost
from app.models.entities import SourceType
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.playback_service import PlaybackEngine
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _FakeMpvForAspect:
    def __init__(self) -> None:
        self.props: dict[str, Any] = {}
        self.panscan: float = 0.0

    def __setitem__(self, key: str, value: Any) -> None:
        self.props[key] = value

    def __getitem__(self, key: str) -> Any:
        return self.props[key]

    def terminate(self) -> None:
        pass


class _FakePanel:
    def __init__(self) -> None:
        self.IsDisposed = False
        self.Visible = False
        self.Region: Any = None
        self.bounds_history: list[tuple[int, int, int, int]] = []

    def SetBounds(self, x: int, y: int, w: int, h: int) -> None:
        self.bounds_history.append((x, y, w, h))

    def BringToFront(self) -> None:
        pass


class _FakeForm:
    def __init__(self) -> None:
        self.IsDisposed = False
        self.InvokeRequired = False

    def BeginInvoke(self, action: Any) -> None:
        action()


def _make_bridge(tmp_path: Path, mpv_host: NativeMpvHost | None = None) -> tuple[ApiBridge, Database]:
    data_dir = tmp_path / "data"
    dl_dir = tmp_path / "downloads"
    paths = AppPaths(
        project_root=PROJECT_ROOT,
        data_dir=data_dir,
        db_path=data_dir / "mirmidown_iptv.db",
        log_dir=data_dir / "logs",
        image_cache_dir=data_dir / "cache" / "images",
        timeshift_cache_dir=data_dir / "timeshift_cache",
        mpv_dll_dir=PROJECT_ROOT / "libs" / "mpv",
        assets_dir=PROJECT_ROOT / "assets",
        default_downloads_dir=dl_dir,
    )
    for d in (paths.data_dir, paths.log_dir, paths.image_cache_dir, paths.timeshift_cache_dir, dl_dir):
        d.mkdir(parents=True, exist_ok=True)

    db = Database(paths.db_path)
    db.initialize()
    sr = SourceRepository(db)
    mr = MediaRepository(db)
    lr = LibraryRepository(db)
    sm = SourceManager(sr, mr, MemoryCredentialStore())
    ms = MediaService(mr, lr)
    dl = DownloadService(db, lr)
    ic = ImageCache(paths.image_cache_dir)

    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=dl,
        image_cache=ic,
        headless_player=True,
        mpv_host=mpv_host,
    )
    return bridge, db


def test_aspect_ratio_fill_keeps_subtitles_inside_frame_and_auto_restores_native() -> None:
    engine = PlaybackEngine(headless=True)
    fake_mpv = _FakeMpvForAspect()
    try:
        # 1. Inicializacao do libmpv real ja deve conter sub-use-margins=False e sub-margin-y=28
        if engine._available and engine._mpv is not None:
            assert engine._mpv["sub-use-margins"] is False
            assert int(engine._mpv["sub-margin-y"]) == 28

        # 2. Alternancia para Preencher tela (stretch/fill) aplica panscan=1.0 e protege legendas
        real_mpv = engine._mpv
        engine._mpv = fake_mpv
        try:
            engine.set_aspect_ratio("stretch")
            assert engine.flush_commands(timeout=2.0) is True
            assert fake_mpv.panscan == 1.0
            assert fake_mpv.props["video-aspect-override"] == "-1"
            assert fake_mpv.props["sub-use-margins"] is False
            assert fake_mpv.props["sub-ass-force-margins"] is False
            assert fake_mpv.props["sub-margin-y"] == 28

            # 3. Retorno para Automatico restaura proporcao nativa sem panscan e mantem protecao de legendas
            engine.set_aspect_ratio("auto")
            assert engine.flush_commands(timeout=2.0) is True
            assert fake_mpv.panscan == 0.0
            assert fake_mpv.props["video-aspect-override"] == "-1"
            assert fake_mpv.props["sub-use-margins"] is False
            assert fake_mpv.props["sub-margin-y"] == 28
        finally:
            engine._mpv = real_mpv
    finally:
        engine.shutdown()


def test_fullscreen_css_js_100vw_100vh_and_hud_overlay_without_setbounds(tmp_path: Path) -> None:
    css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    player_js = (PROJECT_ROOT / "web" / "js" / "player.js").read_text(encoding="utf-8")

    # 1. Regras CSS de tela cheia: video 100vw x 100vh (z-index: 1) e HUD flutuante transparente sobreposto (z-index: 20)
    assert "#view-player.is-fullscreen #video-viewport" in css
    assert "width: 100vw;" in css
    assert "height: 100vh;" in css
    assert "#view-player.is-fullscreen #player-header" in css
    assert "#view-player.is-fullscreen #player-controls" in css
    assert "rgba(8, 5, 16, 0.88)" in css
    assert "transparent 100%" in css

    # 2. player.js aplica classe is-fullscreen e atualiza sobreposicao do HUD sem alterar bounds no auto-hide
    assert 'els.view.classList.toggle("is-fullscreen", state.isFullscreen)' in player_js
    assert "set_fullscreen_hud_insets" in player_js

    # 3. NativeMpvHost alterna insets de sobreposicao do HUD em tela cheia SEM chamar SetBounds
    host = NativeMpvHost()
    fake_form = _FakeForm()
    fake_panel = _FakePanel()
    host._native_form = fake_form
    host._panel = fake_panel

    bridge, db = _make_bridge(tmp_path, mpv_host=host)
    try:
        bridge.set_video_viewport(0, 0, 1920, 1080, True, 1.0)
        assert host.effective_bounds == (0, 0, 1920, 1080)
        assert len(fake_panel.bounds_history) == 1
        assert host.ui_dispatch_count == 1

        # HUD visivel em tela cheia -> aplica insets sem chamar SetBounds
        bridge.set_fullscreen_hud_insets(56, 108, 1.0)
        assert host.hud_overlay_insets == (56, 108)
        assert len(fake_panel.bounds_history) == 1
        assert host.ui_dispatch_count == 1

        # Auto-hide oculta HUD -> limpa insets (0, 0) sem chamar SetBounds
        bridge.set_fullscreen_hud_insets(0, 0, 1.0)
        assert host.hud_overlay_insets == (0, 0)
        assert len(fake_panel.bounds_history) == 1
        assert host.ui_dispatch_count == 1
    finally:
        bridge.shutdown()
        db.close()


def test_settings_sync_visual_states_and_bootstrap_sync_persistence(tmp_path: Path) -> None:
    css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    app_js = (PROJECT_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")
    icons_js = (PROJECT_ROOT / "web" / "js" / "icons.js").read_text(encoding="utf-8")

    # 1. CSS dos 3 estados: amarelo syncing com animate-spin, verde active/in-use, vermelho error
    assert "@keyframes spin" in css
    assert ".animate-spin" in css
    assert ".status-badge.syncing" in css
    assert "#F59E0B" in css
    assert ".action-cell-btn.syncing" in css
    assert "#22C55E" in css
    assert ".action-cell-btn.in-use" in css
    assert "#EF4444" in css
    assert ".action-cell-btn.error" in css
    assert "alert:" in icons_js

    # 2. JS implementa feedback imediato, bloqueio de cliques duplicados e persistencia ao voltar para Configuracoes
    assert "Sincronizando..." in app_js
    assert "Sincronizando" in app_js
    assert "Em uso" in app_js
    assert "Ativa" in app_js
    assert "getSourceRowVisualState" in app_js
    assert "updateSettingsSyncUI" in app_js
    assert "attachSyncPolling" in app_js
    assert "get_sync_status" in app_js

    # 3. ApiBridge expoe sync_state no get_bootstrap e source_id no activate_and_sync_source
    bridge, db = _make_bridge(tmp_path)
    try:
        m3u_file = tmp_path / "sample.m3u"
        m3u_file.write_text("#EXTM3U\n#EXTINF:-1,Canal Teste\nhttp://127.0.0.1:1/live.ts\n", encoding="utf-8")
        created = bridge.create_source(
            {
                "name": "Lista Teste Sync",
                "source_type": SourceType.M3U_FILE.value,
                "url_or_path": str(m3u_file),
                "activate": False,
            }
        )
        assert created["ok"] is True
        sid = int(created["source"]["id"])

        boot_before = bridge.get_bootstrap()
        assert "sync_state" in boot_before
        assert boot_before["sync_state"]["running"] is False

        started = bridge.activate_and_sync_source(sid)
        assert started["ok"] is True
        assert started["source_id"] == sid
        assert "sync_state" in started

        deadline = time.monotonic() + 5.0
        st = bridge.get_sync_status()
        while st.get("running") and time.monotonic() < deadline:
            time.sleep(0.05)
            st = bridge.get_sync_status()
        assert st["running"] is False
        assert st["ok"] is True
        assert st["source_id"] == sid
    finally:
        bridge.shutdown()
        db.close()


def test_native_winforms_popup_menu_dark_refinement() -> None:
    from app.desktop.win32_host import DWM_POPUP_BORDER_COLOR_BGR, apply_popup_rounded_chrome

    win32_src = (PROJECT_ROOT / "app" / "desktop" / "win32_host.py").read_text(encoding="utf-8")
    assert "class DarkPurpleColorTable(" in win32_src
    assert "UseSystemColors = False" in win32_src
    assert "RenderImageMargin" in win32_src
    assert "RenderToolStripBorder" in win32_src
    assert "RenderMenuItemBackground" in win32_src
    assert "RenderItemCheck" in win32_src
    assert "ButtonSelectedBorder" in win32_src
    assert "ButtonCheckedHighlight" in win32_src
    assert "apply_popup_rounded_chrome(" in win32_src
    assert "_build_rounded_rect_path(" in win32_src
    assert "menu.Opened +=" in win32_src
    assert "Drawing.Size(item_width, 36)" in win32_src
    assert "Padding(14, 8, 14, 8)" in win32_src
    assert 'Font("Segoe UI", 13.0' in win32_src
    assert DWM_POPUP_BORDER_COLOR_BGR == 0x007A2D42
    assert apply_popup_rounded_chrome(None) == {
        "dark_mode": False,
        "corner_preference": False,
        "border_color": False,
        "region_fallback": False,
    }

    if sys.platform == "win32":
        import clr  # type: ignore[import-not-found]

        clr.AddReference("System.Windows.Forms")
        clr.AddReference("System.Drawing")
        host = NativeMpvHost()
        renderer = host._get_purple_menu_renderer()
        assert renderer is not None
        assert renderer.RoundedEdges is False
        ct = renderer.ColorTable
        # Garante zero quadrado/borda azul padrao do Windows no item marcado (selecionado #36226C + acento #A855F7)
        assert (ct.CheckBackground.R, ct.CheckBackground.G, ct.CheckBackground.B) == (54, 34, 108)
        assert (ct.CheckSelectedBackground.R, ct.CheckSelectedBackground.G, ct.CheckSelectedBackground.B) == (35, 24, 68)
        assert (ct.CheckPressedBackground.R, ct.CheckPressedBackground.G, ct.CheckPressedBackground.B) == (54, 34, 108)
        assert (ct.ButtonSelectedBorder.R, ct.ButtonSelectedBorder.G, ct.ButtonSelectedBorder.B) == (139, 92, 246)
        assert (ct.ButtonCheckedHighlight.R, ct.ButtonCheckedHighlight.G, ct.ButtonCheckedHighlight.B) == (54, 34, 108)


def test_topbar_clean_and_contextual_search_per_tab() -> None:
    html = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    app_js = (PROJECT_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # 1. Controles redundantes removidos da #topbar; indicador minimalista preservado na sidebar; busca sem botao lateral
    assert "topbar-source-controls" not in html
    assert 'id="source-dropdown"' not in html
    assert 'id="btn-next-source"' not in html
    assert 'id="btn-quick-sync"' not in html
    assert 'id="active-source-card"' in html
    assert 'id="global-search-form"' in html
    assert 'placeholder="Buscar"' in html
    topbar_html = html[html.index('id="topbar"') : html.index("</header>")]
    assert 'type="submit"' not in topbar_html

    # Nenhum listener orfao em app.js para controles removidos da topbar
    assert "source-dropdown-trigger" not in app_js
    assert "btn-next-source" not in app_js
    assert "btn-quick-sync" not in app_js

    # 2. Barra superior unificada e contextual por aba (visivel em todas as abas nao-player)
    assert ".topbar.topbar-hidden" in css
    assert ".search-form.hidden" in css
    assert "TOPBAR_SEARCH_PLACEHOLDERS" in app_js
    assert "function updateTopbarSearchContext(section)" in app_js
    assert 'live: "Buscar canais..."' in app_js
    assert 'movies: "Buscar filmes..."' in app_js
    assert 'series: "Buscar séries..."' in app_js
    assert 'my_list: "Buscar favoritos..."' in app_js
    assert 'downloads: "Buscar downloads..."' in app_js
    assert 'lists: "Buscar listas..."' in app_js
    assert "function filterDownloadsLocally(" in app_js
    assert 'if (sec === "downloads")' in app_js
    assert 'if (sec === "lists")' in app_js
    assert 'if (sec === "my_list")' in app_js
    # Busca a partir do player fecha o player antes de pesquisar o catalogo IPTV
    run_search_idx = app_js.index("async function runGlobalSearch(")
    run_search_body = app_js[run_search_idx : run_search_idx + 450]
    assert "closePlayer(false)" in run_search_body


def test_window_restored_bounds_dpi_dwm_and_resize_sync(tmp_path: Path) -> None:
    from app.desktop.win32_host import (
        DEFAULT_RESTORED_HEIGHT,
        DEFAULT_RESTORED_WIDTH,
        DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
        DWM_BORDER_COLOR_BGR,
        DWMWCP_ROUND,
        DWMWA_BORDER_COLOR,
        DWMWA_USE_IMMERSIVE_DARK_MODE,
        DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1,
        DWMWA_WINDOW_CORNER_PREFERENCE,
        MIN_WINDOW_HEIGHT,
        MIN_WINDOW_WIDTH,
        compute_restored_window_bounds,
    )

    # 1. Tamanho restaurado 1360x820 centralizado em 1080p (WorkingArea 1920x1032)
    rx, ry, rw, rh = compute_restored_window_bounds(0, 0, 1920, 1032)
    assert (rw, rh) == (DEFAULT_RESTORED_WIDTH, DEFAULT_RESTORED_HEIGHT) == (1360, 820)
    assert (rx, ry) == (280, 106)

    # 2. Monitor secundario com offset preserva centralizacao exata
    rx2, ry2, rw2, rh2 = compute_restored_window_bounds(1920, 0, 2560, 1400)
    assert (rw2, rh2) == (1360, 820)
    assert (rx2, ry2) == (1920 + (2560 - 1360) // 2, (1400 - 820) // 2)

    # 3. Monitor compacto (1366x728) ainda reduz abaixo da tela maximizada e centraliza
    rx3, ry3, rw3, rh3 = compute_restored_window_bounds(0, 0, 1366, 728)
    assert rw3 < 1366 and rh3 < 728
    assert rx3 > 0 and ry3 > 0
    assert (MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT) == (1024, 640)

    # 4. DPI Per-Monitor V2 antes de webview em app/main.py + atributos DWM Windows 11
    assert DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == -4
    assert DWMWA_USE_IMMERSIVE_DARK_MODE == 20
    assert DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1 == 19
    assert DWMWA_WINDOW_CORNER_PREFERENCE == 33
    assert DWMWCP_ROUND == 2
    assert DWMWA_BORDER_COLOR == 34
    assert DWM_BORDER_COLOR_BGR == 0x00462238

    main_src = (PROJECT_ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert main_src.index("enable_per_monitor_dpi_awareness()") < main_src.index("import webview")

    win32_src = (PROJECT_ROOT / "app" / "desktop" / "win32_host.py").read_text(encoding="utf-8")
    assert "native_form.Resize +=" in win32_src
    assert "native_form.SizeChanged +=" in win32_src
    assert "native_form.ClientSizeChanged +=" in win32_src

    css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    assert "border-top: none;" in css

    # 5. notify_window_resized incrementa window_resize_seq exposto em get_player_state()
    host = NativeMpvHost()
    host._native_form = _FakeForm()
    host._panel = _FakePanel()
    bridge, db = _make_bridge(tmp_path, mpv_host=host)
    try:
        assert bridge.get_player_state()["window_resize_seq"] == 0
        host.notify_window_resized()
        assert bridge.get_player_state()["window_resize_seq"] == 1
    finally:
        bridge.shutdown()
        db.close()


def test_home_live_hero_clean_continue_watching_and_play_pause_responsiveness() -> None:
    app_js = (PROJECT_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")
    player_js = (PROJECT_ROOT / "web" / "js" / "player.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # 1. Hero Banner: Ver detalhes apenas para Filmes/Series; tag ULTIMO VISUALIZADO; sem barra de progresso em live
    assert "ÚLTIMO VISUALIZADO" in app_js
    assert "const detailBtnHtml = !isLiveFeat" in app_js
    assert 'const progressHtml = !isLiveHist' in app_js
    assert 'isLiveHist ? "Assistir" : "Retomar"' in app_js

    # 2. Botao Pausar/Reproduzir com largura fixa e sem reescrita redundante de innerHTML no polling
    assert "#player-play-pause-btn," in css
    assert "#player-toggle-btn {" in css
    assert "min-width: 40px;" in css
    assert "const PAUSE_GUARD_MS = 400;" in player_js
    assert "function renderPlayPauseButton(paused, force = false)" in player_js
    assert "if (!force && state.renderedPausedState === isPaused) return;" in player_js
    assert "async function togglePlayPauseOptimistic()" in player_js
    # Polling usa renderPlayPauseButton em vez de atribuir els.playPauseBtn.innerHTML diretamente
    poll_idx = player_js.index("async function pollPlayerState()")
    start_poll_idx = player_js.index("function startPolling()")
    poll_body = player_js[poll_idx:start_poll_idx]
    assert "els.playPauseBtn.innerHTML" not in poll_body
    assert "renderPlayPauseButton(state.isPaused)" in poll_body



