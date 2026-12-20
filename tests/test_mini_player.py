"""Testes unitarios e E2E (Edge headless) do Mini Player ao trocar de aba."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.desktop.win32_host import (
    MINI_PLAYER_BAR_HEIGHT,
    MINI_PLAYER_HEIGHT,
    MINI_PLAYER_MARGIN,
    MINI_PLAYER_WIDTH,
    NativeMpvHost,
    compute_mini_player_bounds,
)
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _FakeControl:
    def __init__(self, name: str, calls: list[str]) -> None:
        self._name = name
        self._calls = calls
        self.Visible = False
        self.IsDisposed = False
        self.Region = None
        self.Bounds = (0, 0, 1, 1)
        self.DefaultBackgroundColor = None

    def SetBounds(self, x: int, y: int, w: int, h: int) -> None:
        self.Bounds = (int(x), int(y), int(w), int(h))
        self._calls.append(f"{self._name}.SetBounds({x},{y},{w},{h})")

    def BringToFront(self) -> None:
        self._calls.append(f"{self._name}.BringToFront")

    def SendToBack(self) -> None:
        self._calls.append(f"{self._name}.SendToBack")


class _FakeForm:
    def __init__(self, client_w: int, client_h: int) -> None:
        self.IsDisposed = False
        self.InvokeRequired = False
        self.is_fullscreen = False
        self.WindowState = "Normal"
        self.ClientSize = SimpleNamespace(Width=client_w, Height=client_h)
        self.Width = client_w + 16
        self.Height = client_h + 39
        self.Bounds = (0, 0, self.Width, self.Height)
        self.WorkingArea = SimpleNamespace(Left=0, Top=0, Width=1920, Height=1040)


def _make_bridge(tmp_path: Path, host: NativeMpvHost) -> tuple[Database, ApiBridge]:
    db_path = tmp_path / "data" / "app.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = Database(db_path)
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    sm = SourceManager(srepo, mrepo, MemoryCredentialStore())
    ms = MediaService(mrepo, lrepo)
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    ds = DownloadService(db, lrepo)
    ic = ImageCache(tmp_path / "data" / "thumbs")
    paths = AppPaths(
        project_root=PROJECT_ROOT,
        data_dir=tmp_path / "data",
        db_path=db_path,
        log_dir=tmp_path / "logs",
        image_cache_dir=tmp_path / "data" / "thumbs",
        timeshift_cache_dir=tmp_path / "timeshift",
        default_downloads_dir=dl_dir,
        assets_dir=PROJECT_ROOT / "assets",
        mpv_dll_dir=PROJECT_ROOT / "libs" / "mpv",
    )
    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=ds,
        image_cache=ic,
        headless_player=True,
        mpv_host=host,
    )
    return db, bridge


def test_compute_mini_player_bounds_geometry() -> None:
    x, y, w, h = compute_mini_player_bounds(1280, 720)
    assert (w, h) == (MINI_PLAYER_WIDTH, MINI_PLAYER_HEIGHT)
    assert x == 1280 - MINI_PLAYER_WIDTH - MINI_PLAYER_MARGIN
    assert y == 720 - MINI_PLAYER_HEIGHT - MINI_PLAYER_MARGIN
    assert (x, y, w, h) == (924, 512, 340, 192)

    # HiDPI 1.5x
    hx, hy, hw, hh = compute_mini_player_bounds(
        1920,
        1080,
        width=int(round(MINI_PLAYER_WIDTH * 1.5)),
        height=int(round(MINI_PLAYER_HEIGHT * 1.5)),
        margin=int(round(MINI_PLAYER_MARGIN * 1.5)),
        bar_height=int(round(MINI_PLAYER_BAR_HEIGHT * 1.5)),
    )
    assert (hw, hh) == (510, 288)
    assert hx == 1920 - 510 - 24
    assert hy == 1080 - 288 - 24

    # Janela muito pequena: mantem proporcao sem coordenadas negativas
    sx, sy, sw, sh = compute_mini_player_bounds(300, 200)
    assert sx >= 0 and sy >= 0
    assert sw <= 300 - 2 * MINI_PLAYER_MARGIN
    assert sh <= 200 - 2 * MINI_PLAYER_MARGIN - MINI_PLAYER_BAR_HEIGHT
    assert abs((sw / sh) - (MINI_PLAYER_WIDTH / MINI_PLAYER_HEIGHT)) < 0.08


def test_win32_host_mini_player_zorder_and_resize() -> None:
    calls: list[str] = []
    host = NativeMpvHost()
    form = _FakeForm(1280, 720)
    panel = _FakeControl("panel", calls)
    webview = _FakeControl("webview", calls)
    host._native_form = form
    host._panel = panel
    host._webview = webview
    host._transparent_webview_mode = True
    aspect_provider_calls = 0

    def _aspect() -> float | None:
        nonlocal aspect_provider_calls
        aspect_provider_calls += 1
        return 16.0 / 9.0

    host._video_aspect_provider = _aspect

    # 1. Modo normal transparente: panel atras, webview na frente
    host.set_viewport(236, 66, 1044, 654, visible=True)
    assert not host.is_mini_player_active
    assert panel.Visible is True
    assert "panel.SendToBack" in calls
    assert "webview.BringToFront" in calls

    # 2. Entrar em Mini Player: panel sobe para BringToFront acima do WebView2
    calls.clear()
    host.set_mini_player(True, x=924, y=512, width=340, height=192, dpr=1.0)
    assert host.is_mini_player_active is True
    assert panel.Visible is True
    assert panel.Bounds == (924, 512, 340, 192)
    assert "panel.BringToFront" in calls
    assert "panel.SendToBack" not in calls

    # 3. Redimensionamento / restaurar janela em Mini Player: reancora no novo canto inferior direito
    #    e NAO aciona auto-ajuste proporcional da janela principal
    calls.clear()
    form.WindowState = "Maximized"
    host._last_window_state = "Maximized"
    form.WindowState = "Normal"
    form.ClientSize = SimpleNamespace(Width=1000, Height=600)
    host.notify_window_resized()
    assert aspect_provider_calls == 0
    assert panel.Bounds == compute_mini_player_bounds(1000, 600)
    assert "panel.BringToFront" in calls

    # 4. Sair do Mini Player (expandir): restaura imediatamente Z-order transparente
    calls.clear()
    host.set_mini_player(False)
    assert host.is_mini_player_active is False
    assert "panel.SendToBack" in calls
    assert "webview.BringToFront" in calls

    # 5. set_viewport normal mantem Z-order transparente intacto
    calls.clear()
    host.set_viewport(236, 66, 764, 534, visible=True)
    assert host.is_mini_player_active is False
    assert "panel.SendToBack" in calls
    assert "webview.BringToFront" in calls

    # 6. hide() desativa mini player e oculta o painel
    host.set_mini_player(True)
    assert host.is_mini_player_active is True
    host.hide()
    assert host.is_mini_player_active is False
    assert panel.Visible is False


def test_api_bridge_mini_player_lifecycle_and_factory_reset(tmp_path: Path) -> None:
    calls: list[str] = []
    host = NativeMpvHost()
    form = _FakeForm(1280, 720)
    panel = _FakeControl("panel", calls)
    webview = _FakeControl("webview", calls)
    host._native_form = form
    host._panel = panel
    host._webview = webview
    host._transparent_webview_mode = True

    db, bridge = _make_bridge(tmp_path, host)
    fake_win = MagicMock()
    try:
        bridge._window = fake_win
        # Simula tela cheia ativa antes de entrar no Mini Player
        bridge._is_fullscreen = True
        res = bridge.set_mini_player_mode(True, x=924, y=512, width=340, height=192, dpr=1.0)
        assert res == {"ok": True, "mini_player": True}
        assert bridge._is_fullscreen is False
        assert host.is_mini_player_active is True
        assert bridge.get_player_state()["mini_player"] is True

        # Aspect provider retorna None em modo Mini Player (sem sobrescrever _engine real para shutdown limpo)
        orig_get_cached = bridge._engine.get_cached_state
        bridge._engine.get_cached_state = lambda: {  # type: ignore[method-assign]
            "state": "playing",
            "aspect": "auto",
            "video_width": 1920,
            "video_height": 1080,
            "tracks": [],
            "aid": "auto",
            "sid": "no",
        }
        try:
            assert bridge._get_active_video_aspect_ratio() is None
        finally:
            bridge._engine.get_cached_state = orig_get_cached  # type: ignore[method-assign]

        # stop_playback desliga Mini Player e oculta host
        bridge.stop_playback()
        assert host.is_mini_player_active is False
        assert panel.Visible is False

        # factory_reset encerra Mini Player com seguranca
        bridge.set_mini_player_mode(True, x=924, y=512, width=340, height=192, dpr=1.0)
        assert host.is_mini_player_active is True
        reset_res = bridge.factory_reset()
        assert reset_res["ok"] is True
        assert host.is_mini_player_active is False
        assert panel.Visible is False
    finally:
        bridge.shutdown()
        db.close()


def test_mini_player_ui_flow_in_edge_headless() -> None:
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    assert edge_bin is not None, "Microsoft Edge nao encontrado para verificacao headless real."

    html = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    theme_css = (PROJECT_ROOT / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    comp_css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    icons_js = (PROJECT_ROOT / "web" / "js" / "icons.js").read_text(encoding="utf-8")
    player_js = (PROJECT_ROOT / "web" / "js" / "player.js").read_text(encoding="utf-8")
    app_js = (PROJECT_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")

    # Garante fallback seguro para testes antigos e contrato de busca preservado
    assert "enterMiniPlayer" in app_js
    assert "closePlayer(false)" in app_js

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html)
    inlined = inlined.replace("/assets/logo_mirmidown.png", (PROJECT_ROOT / "assets" / "logo_mirmidown.png").as_uri())
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{comp_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)

    probe = (
        "<script>"
        + """
      window.requestAnimationFrame = (cb) => setTimeout(() => cb(performance.now()), 16);
      const apiCalls = {
        playItem: [],
        stopPlayback: 0,
        togglePause: 0,
        miniCalls: [],
        viewportCalls: [],
        fsCalls: [],
      };
      let pausedState = false;
      let fsState = false;
      const sampleLive = { id: 42, title: "Globo HD Brasilia Ao Vivo Muito Longo", media_type: "live", is_favorite: false };
      const sampleMovie = { id: 99, title: "Filme Novo 4K", media_type: "movie", is_favorite: false };
      window.pywebview = {
        api: {
          bootstrap: async () => ({
            revision: 1,
            active_source: { id: 1, name: "Lista Teste", url_or_path: "http://iptv.local", is_active: true, status: "valid" },
            sources: [],
            settings: { auto_boost_on_startup: false, buffer_seconds: 30, timeshift_minutes: 60 },
            download_settings: { max_concurrent: 0, speed_limit_mb: 0 },
            home: { continue_watching: [], live: [sampleLive], movie: [sampleMovie], series: [], counts: { live: 1, movie: 1, series: 0 } },
          }),
          get_sync_status: async () => ({ running: false, ok: true, source_id: 1, item_count: 2 }),
          get_batch_import_status: async () => ({ running: false }),
          get_catalog_counts: async () => ({ live: 1, movie: 1, series: 0 }),
          get_catalog_view: async () => ({ categories: [], items: [], total: 0 }),
          get_series_catalog: async () => ({ categories: [], items: [], total: 0 }),
          get_my_list: async () => [],
          get_downloads: async () => ({ items: [], settings: {} }),
          get_sources: async () => [],
          get_settings: async () => ({ auto_boost_on_startup: false, buffer_seconds: 30, timeshift_minutes: 60 }),
          get_download_settings: async () => ({ max_concurrent: 0, speed_limit_mb: 0 }),
          get_source_analysis_status: async () => ({ running: false }),
          demote_thumbnails: async () => ({ ok: true }),
          booster_scan: async () => ({ ram: { used_mb: 2048, total_mb: 8192, percent: 25 }, bloatware: [], vpns: [], reclaimable_mb: 0 }),
          booster_get_dns_status: async () => ({ current_preset: "dhcp", current_servers: [], presets: [] }),
          telemetry_stop: async () => ({ ok: true }),
          play_item: async (id) => {
            apiCalls.playItem.push(Number(id));
            pausedState = false;
            const item = Number(id) === 42 ? sampleLive : sampleMovie;
            return { ok: true, is_live: item.media_type === "live", item };
          },
          stop_playback: async () => {
            apiCalls.stopPlayback += 1;
            return { ok: true };
          },
          toggle_pause: async () => {
            apiCalls.togglePause += 1;
            pausedState = !pausedState;
            return { ok: true, paused: pausedState };
          },
          toggle_fullscreen: async (force) => {
            fsState = force === undefined || force === null ? !fsState : Boolean(force);
            apiCalls.fsCalls.push(fsState);
            return { ok: true, fullscreen: fsState };
          },
          set_video_viewport: async (x, y, w, h, vis, dpr) => {
            apiCalls.viewportCalls.push({ x: Math.round(x), y: Math.round(y), w: Math.round(w), h: Math.round(h), vis, dpr });
            return { ok: true };
          },
          set_fullscreen_hud_insets: async () => ({ ok: true }),
          set_mini_player_mode: async (enabled, x, y, w, h, dpr) => {
            apiCalls.miniCalls.push({ enabled: Boolean(enabled), x, y, w, h, dpr });
            return { ok: true, mini_player: Boolean(enabled) };
          },
          open_native_player_menu: async () => ({ ok: true, native: false, opened: false, toggled_closed: false, use_html_overlay: true }),
          close_native_player_menu: async () => ({ ok: true, closed: true }),
          get_player_menu_options: async () => ({ tracks: [], aspect: "auto" }),
          get_player_state: async () => ({
            state: "playing",
            core_idle: false,
            is_live: true,
            seekable: false,
            position: 10,
            duration: 0,
            paused: pausedState,
            muted: false,
            volume: 80,
            fullscreen: fsState,
            transparent_overlay: true,
            tracks: [],
            aspect: "auto",
            native_popup_open: false,
            active_menu_kind: null,
          }),
        },
      };
    """
        + "</script><script>"
        + icons_js
        + "</script><script>"
        + (PROJECT_ROOT / "web" / "js" / "api.js").read_text(encoding="utf-8")
        + "</script><script>"
        + player_js
        + "</script><script>"
        + app_js
        + "</script><script>"
        + """
      const wait = (ms) => new Promise((r) => setTimeout(r, ms));
      window.addEventListener("load", async () => {
        try {
          await wait(120);
          window.dispatchEvent(new Event("pywebviewready"));
          await wait(250);

          const shell = document.getElementById("mini-player-shell");
          const bar = document.getElementById("mini-player-bar");
          const slot = document.getElementById("mini-player-video-slot");
          const liveDot = document.getElementById("mini-player-live-dot");
          const miniTitle = document.getElementById("mini-player-title");
          const playBtn = document.getElementById("mini-player-play-btn");
          const expandBtn = document.getElementById("mini-player-expand-btn");
          const closeBtn = document.getElementById("mini-player-close-btn");

          // 1. Abre canal ao vivo no player grande
          await window.MirmidownPlayer.openItem(42, "live");
          await wait(120);
          const s1 = {
            playerActive: document.body.classList.contains("player-active"),
            viewPlayerActive: document.getElementById("view-player").classList.contains("active"),
            miniHidden: shell.classList.contains("hidden"),
            isMini: window.MirmidownPlayer.isMiniMode(),
          };

          // 2. Clica na aba Filmes -> entra em Mini Player sem stop_playback
          document.querySelector('.nav-btn[data-section="movies"]').click();
          await wait(150);
          // 2b. Clica em outra aba (Booster) -> continua em Mini Player sem stop_playback
          document.querySelector('.nav-btn[data-section="booster"]').click();
          await wait(150);
          const barRect = bar.getBoundingClientRect();
          const slotRect = slot.getBoundingClientRect();
          const shellRect = shell.getBoundingClientRect();
          const s2 = {
            miniHidden: shell.classList.contains("hidden"),
            isMini: window.MirmidownPlayer.isMiniMode(),
            isActive: window.MirmidownPlayer.isActive(),
            playerActiveBody: document.body.classList.contains("player-active"),
            boosterActive: document.getElementById("view-booster").classList.contains("active"),
            stopCount: apiCalls.stopPlayback,
            barHeight: Math.round(barRect.height),
            slotWidth: Math.round(slotRect.width),
            slotHeight: Math.round(slotRect.height),
            rightMargin: Math.round(window.innerWidth - shellRect.right),
            bottomMargin: Math.round(window.innerHeight - shellRect.bottom),
            liveDotVisible: !liveDot.classList.contains("hidden"),
            titleText: miniTitle.textContent,
            miniEnterCall: apiCalls.miniCalls.some((c) => c.enabled === true),
          };

          // 3. Play/Pause no Mini Player
          playBtn.click();
          await wait(100);
          const s3 = {
            togglePauseCount: apiCalls.togglePause,
            playBtnLabel: playBtn.getAttribute("aria-label"),
          };

          // 4. Expandir -> volta pro player grande sem stop_playback
          expandBtn.click();
          await wait(150);
          const s4 = {
            miniHidden: shell.classList.contains("hidden"),
            isMini: window.MirmidownPlayer.isMiniMode(),
            isActive: window.MirmidownPlayer.isActive(),
            playerActiveBody: document.body.classList.contains("player-active"),
            viewPlayerActive: document.getElementById("view-player").classList.contains("active"),
            stopCount: apiCalls.stopPlayback,
            miniExitCall: apiCalls.miniCalls.some((c) => c.enabled === false),
          };

          // 5. Reentra no Mini Player e abre outro item -> substitui e volta ao player grande
          document.querySelector('.nav-btn[data-section="movies"]').click();
          await wait(120);
          await window.MirmidownPlayer.openItem(99, "movies");
          await wait(120);
          const s5 = {
            miniHidden: shell.classList.contains("hidden"),
            isMini: window.MirmidownPlayer.isMiniMode(),
            viewPlayerActive: document.getElementById("view-player").classList.contains("active"),
            playItemIds: apiCalls.playItem.slice(),
          };

          // 6. Reentra no Mini Player e clica em Fechar (X) -> chama stop_playback e oculta
          document.querySelector('.nav-btn[data-section="home"]').click();
          await wait(120);
          closeBtn.click();
          await wait(120);
          const s6 = {
            miniHidden: shell.classList.contains("hidden"),
            isMini: window.MirmidownPlayer.isMiniMode(),
            isActive: window.MirmidownPlayer.isActive(),
            stopCount: apiCalls.stopPlayback,
          };

          const pre = document.createElement("pre");
          pre.id = "probe-result";
          pre.textContent = JSON.stringify({ s1, s2, s3, s4, s5, s6 });
          document.body.appendChild(pre);
        } catch (err) {
          const pre = document.createElement("pre");
          pre.id = "probe-result";
          pre.textContent = JSON.stringify({ error: String(err && err.stack || err) });
          document.body.appendChild(pre);
        }
      });
    """
        + "</script>"
    )
    inlined = inlined.replace("</body>", f"{probe}</body>")

    out_html = PROJECT_ROOT / ".pytest_cache" / "mini_player_probe.html"
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(inlined, encoding="utf-8")

    proc = subprocess.run(
        [
            str(edge_bin),
            "--headless=new",
            "--disable-gpu",
            "--allow-file-access-from-files",
            "--window-size=1280,720",
            "--virtual-time-budget=5000",
            "--dump-dom",
            out_html.as_uri(),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=True,
    )
    m = re.search(r'<pre id="probe-result">(.*?)</pre>', proc.stdout, re.DOTALL)
    assert m is not None, f"Probe nao retornou resultado. stderr={proc.stderr[-400:]}"
    raw_json = m.group(1).replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    data = json.loads(raw_json)
    assert "error" not in data, f"Erro JS no Edge headless: {data.get('error')}"

    assert data["s1"] == {
        "playerActive": True,
        "viewPlayerActive": True,
        "miniHidden": True,
        "isMini": False,
    }
    s2 = data["s2"]
    assert s2["miniHidden"] is False
    assert s2["isMini"] is True
    assert s2["isActive"] is True
    assert s2["playerActiveBody"] is False
    assert s2["boosterActive"] is True
    assert s2["stopCount"] == 0
    assert s2["barHeight"] == 32
    assert s2["slotWidth"] == 340
    assert s2["slotHeight"] == 192
    assert s2["rightMargin"] == 16
    assert s2["bottomMargin"] == 16
    assert s2["liveDotVisible"] is True
    assert "Globo HD" in s2["titleText"]
    assert s2["miniEnterCall"] is True

    assert data["s3"]["togglePauseCount"] == 1
    assert data["s3"]["playBtnLabel"] == "Reproduzir"

    assert data["s4"] == {
        "miniHidden": True,
        "isMini": False,
        "isActive": True,
        "playerActiveBody": True,
        "viewPlayerActive": True,
        "stopCount": 0,
        "miniExitCall": True,
    }

    assert data["s5"]["miniHidden"] is True
    assert data["s5"]["isMini"] is False
    assert data["s5"]["viewPlayerActive"] is True
    assert data["s5"]["playItemIds"] == [42, 99]

    assert data["s6"] == {
        "miniHidden": True,
        "isMini": False,
        "isActive": False,
        "stopCount": 1,
    }
