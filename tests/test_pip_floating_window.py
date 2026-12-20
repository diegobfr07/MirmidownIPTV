"""Testes unitarios e E2E (Edge headless) da janela flutuante Picture-in-Picture (PiP) ao minimizar."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.desktop.win32_host import (
    PIP_BAR_HEIGHT,
    PIP_MARGIN,
    PIP_VIDEO_HEIGHT,
    PIP_VIDEO_WIDTH,
    NativeMpvHost,
    compute_pip_window_bounds,
)
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _FakeControls:
    def __init__(self, owner: str, events: list[str]) -> None:
        self._owner = owner
        self._events = events
        self.items: list[object] = []

    def Add(self, ctrl: object) -> None:
        if ctrl not in self.items:
            self.items.append(ctrl)
        self._events.append(f"{self._owner}.Controls.Add")

    def Remove(self, ctrl: object) -> None:
        if ctrl in self.items:
            self.items.remove(ctrl)
        self._events.append(f"{self._owner}.Controls.Remove")


class _FakeControl:
    def __init__(self, name: str, events: list[str]) -> None:
        self._name = name
        self._events = events
        self.Visible = False
        self.IsDisposed = False
        self.Region = None
        self.Bounds = (0, 0, 1, 1)
        self.DefaultBackgroundColor = None

    def SetBounds(self, x: int, y: int, w: int, h: int) -> None:
        self.Bounds = (int(x), int(y), int(w), int(h))
        self._events.append(f"{self._name}.SetBounds({x},{y},{w},{h})")

    def BringToFront(self) -> None:
        self._events.append(f"{self._name}.BringToFront")

    def SendToBack(self) -> None:
        self._events.append(f"{self._name}.SendToBack")


class _FakeMainForm:
    def __init__(self, events: list[str]) -> None:
        self._events = events
        self.IsDisposed = False
        self.InvokeRequired = False
        self.is_fullscreen = False
        self.WindowState = "Maximized"
        self.ClientSize = SimpleNamespace(Width=1920, Height=1040)
        self.Width = 1920
        self.Height = 1040
        self.WorkingArea = SimpleNamespace(Left=0, Top=0, Width=1920, Height=1040)
        self.Controls = _FakeControls("main", events)

    def Activate(self) -> None:
        self._events.append("main.Activate")


class _FakePipForm:
    def __init__(self, x: int, y: int, w: int, h: int, events: list[str]) -> None:
        self._events = events
        self.Bounds = (x, y, w, h)
        self.TopMost = True
        self.ShowInTaskbar = False
        self.IsDisposed = False
        self.Shown = False
        self.Controls = _FakeControls("pip", events)

    def Show(self) -> None:
        self.Shown = True
        self._events.append("pip.Show")

    def Close(self) -> None:
        self._events.append("pip.Close")

    def Dispose(self) -> None:
        self.IsDisposed = True
        self._events.append("pip.Dispose")


def _make_bridge(tmp_path: Path, host: NativeMpvHost) -> tuple[Database, ApiBridge]:
    db_path = tmp_path / "pip_test.db"
    db = Database(db_path)
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    sm = SourceManager(srepo, mrepo, MemoryCredentialStore())
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo)
    ic = ImageCache(tmp_path / "thumbs")
    paths = AppPaths(
        project_root=PROJECT_ROOT,
        data_dir=tmp_path,
        db_path=db_path,
        log_dir=tmp_path / "logs",
        image_cache_dir=tmp_path / "thumbs",
        timeshift_cache_dir=tmp_path / "timeshift",
        default_downloads_dir=tmp_path / "downloads",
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
        auto_start_telemetry=False,
    )
    return db, bridge


def test_compute_pip_window_bounds_bottom_right_and_clamp() -> None:
    x, y, w, h = compute_pip_window_bounds(0, 0, 1920, 1040)
    assert (w, h) == (PIP_VIDEO_WIDTH, PIP_VIDEO_HEIGHT + PIP_BAR_HEIGHT)
    assert x == 1920 - PIP_VIDEO_WIDTH - PIP_MARGIN
    assert y == 1040 - (PIP_VIDEO_HEIGHT + PIP_BAR_HEIGHT) - PIP_MARGIN
    assert (x, y, w, h) == (1544, 790, 360, 234)

    # Monitor secundario com offset
    mx, my, mw, mh = compute_pip_window_bounds(1920, 40, 1280, 720)
    assert mw == PIP_VIDEO_WIDTH and mh == PIP_VIDEO_HEIGHT + PIP_BAR_HEIGHT
    assert mx == 1920 + 1280 - mw - PIP_MARGIN
    assert my == 40 + 720 - mh - PIP_MARGIN

    # Tela muito pequena: nao ultrapassa area util e preserva coordenadas validas
    sx, sy, sw, sh = compute_pip_window_bounds(0, 0, 280, 200)
    assert sx >= 0 and sy >= 0
    assert sw <= 280 - 2 * PIP_MARGIN
    assert sh <= 200 - 2 * PIP_MARGIN


def test_pip_activate_on_minimize_restore_expand_close_and_disabled() -> None:
    events: list[str] = []
    created_pips: list[_FakePipForm] = []
    host = NativeMpvHost()
    main_form = _FakeMainForm(events)
    panel = _FakeControl("panel", events)
    webview = _FakeControl("webview", events)
    main_form.Controls.Add(panel)

    host._native_form = main_form
    host._panel = panel
    host._webview = webview
    host._transparent_webview_mode = True
    host._last_window_state = "Maximized"

    playback_active = {"on": True}
    paused_state = {"paused": False}
    close_calls = {"count": 0}

    host._pip_form_factory = lambda x, y, w, h: (created_pips.append(_FakePipForm(x, y, w, h, events)) or created_pips[-1])
    host.configure_pip(
        enabled=True,
        is_playback_active=lambda: playback_active["on"],
        get_metadata=lambda: {"title": "Globo HD", "is_live": True, "is_paused": paused_state["paused"]},
        on_toggle_pause=lambda: (paused_state.__setitem__("paused", not paused_state["paused"]) or paused_state["paused"]),
        on_close=lambda: close_calls.__setitem__("count", close_calls["count"] + 1),
    )

    host.set_viewport(236, 66, 1684, 974, visible=True)

    # 1. Minimizar com reproducao ativa -> abre janela PiP e reparenta panel
    events.clear()
    main_form.WindowState = "Minimized"
    host.notify_window_resized()
    assert host.is_pip_active is True
    assert len(created_pips) == 1
    pip1 = created_pips[0]
    assert pip1.Shown is True
    assert pip1.TopMost is True
    assert pip1.ShowInTaskbar is False
    assert pip1.Bounds == (1544, 790, 360, 234)
    assert panel in pip1.Controls.items
    assert panel not in main_form.Controls.items
    assert panel.Bounds == (0, PIP_BAR_HEIGHT, PIP_VIDEO_WIDTH, PIP_VIDEO_HEIGHT)
    assert panel.Visible is True
    assert panel.IsDisposed is False

    # 2. Play/Pause no PiP
    res_p = host.trigger_pip_play_pause()
    assert res_p is True
    assert paused_state["paused"] is True

    # 3. Restaurar janela pela barra de tarefas -> devolve panel ANTES de descartar pip_form e restaura z-order
    events.clear()
    main_form.WindowState = "Maximized"
    host.notify_window_resized()
    assert host.is_pip_active is False
    assert panel in main_form.Controls.items
    assert pip1.IsDisposed is True
    assert events.index("main.Controls.Add") < events.index("pip.Dispose")
    assert "panel.SendToBack" in events
    assert "webview.BringToFront" in events

    # 4. Minimizar novamente e clicar Expandir -> restaura WindowState e traz janela principal
    events.clear()
    main_form.WindowState = "Minimized"
    host.notify_window_resized()
    assert host.is_pip_active is True
    host.trigger_pip_expand()
    assert host.is_pip_active is False
    assert main_form.WindowState == "Maximized"
    assert "main.Activate" in events
    assert panel in main_form.Controls.items
    assert "panel.SendToBack" in events

    # 5. Minimizar novamente e clicar Fechar (X) -> para reproducao e oculta panel sem disposed
    events.clear()
    main_form.WindowState = "Minimized"
    host.notify_window_resized()
    assert host.is_pip_active is True
    seq_before = host.pip_closed_seq
    host.trigger_pip_close()
    assert host.is_pip_active is False
    assert panel in main_form.Controls.items
    assert panel.Visible is False
    assert close_calls["count"] == 1
    assert host.pip_closed_seq == seq_before + 1

    # 6. Nao ativa quando pip_on_minimize=False
    pips_before = len(created_pips)
    host.set_pip_enabled(False)
    main_form.WindowState = "Maximized"
    host.notify_window_resized()
    main_form.WindowState = "Minimized"
    host.notify_window_resized()
    assert host.is_pip_active is False
    assert len(created_pips) == pips_before

    # 7. Nao ativa quando nao ha midia tocando
    host.set_pip_enabled(True)
    playback_active["on"] = False
    main_form.WindowState = "Maximized"
    host.notify_window_resized()
    main_form.WindowState = "Minimized"
    host.notify_window_resized()
    assert host.is_pip_active is False
    assert len(created_pips) == pips_before


def test_pip_hide_to_background_keeps_playback_and_restores_without_stop(tmp_path: Path) -> None:
    events: list[str] = []
    created_pips: list[_FakePipForm] = []
    host = NativeMpvHost()
    main_form = _FakeMainForm(events)
    panel = _FakeControl("panel", events)
    webview = _FakeControl("webview", events)
    main_form.Controls.Add(panel)

    host._native_form = main_form
    host._panel = panel
    host._webview = webview
    host._transparent_webview_mode = True
    host._last_window_state = "Maximized"

    paused_state = {"paused": False, "toggles": 0}
    close_calls = {"count": 0}

    host._pip_form_factory = lambda x, y, w, h: (
        created_pips.append(_FakePipForm(x, y, w, h, events)) or created_pips[-1]
    )
    host.configure_pip(
        enabled=True,
        is_playback_active=lambda: True,
        get_metadata=lambda: {"title": "Canal AO VIVO", "is_live": True, "is_paused": paused_state["paused"]},
        on_toggle_pause=lambda: (
            paused_state.__setitem__("toggles", paused_state["toggles"] + 1)
            or paused_state.__setitem__("paused", not paused_state["paused"])
            or paused_state["paused"]
        ),
        on_close=lambda: close_calls.__setitem__("count", close_calls["count"] + 1),
    )

    host.set_viewport(236, 66, 1684, 974, visible=True)

    # Minimiza -> abre PiP
    events.clear()
    main_form.WindowState = "Minimized"
    host.notify_window_resized()
    assert host.is_pip_active is True
    assert len(created_pips) == 1
    pip1 = created_pips[0]
    assert panel in pip1.Controls.items
    assert panel not in main_form.Controls.items

    # Clica em "—" (Ocultar para segundo plano)
    events.clear()
    seq_before = host.pip_closed_seq
    assert host.trigger_pip_hide() is True
    assert host.is_pip_active is False
    assert pip1.IsDisposed is True
    assert panel in main_form.Controls.items
    assert events.index("main.Controls.Add") < events.index("pip.Dispose")
    assert main_form.WindowState == "Minimized"
    assert "main.Activate" not in events
    assert close_calls["count"] == 0
    assert paused_state["paused"] is False
    assert paused_state["toggles"] == 0
    assert host.pip_closed_seq == seq_before
    assert panel.Visible is True
    assert host.is_visible is True
    assert "panel.SendToBack" in events
    assert "webview.BringToFront" in events

    # Resize espurio ainda minimizado NAO reabre o PiP
    host.notify_window_resized()
    assert host.is_pip_active is False
    assert len(created_pips) == 1

    # Restaurar janela principal mantem o video visivel sem parar/recarregar
    events.clear()
    main_form.WindowState = "Maximized"
    host.notify_window_resized()
    assert host.is_pip_active is False
    assert panel in main_form.Controls.items
    assert panel.Visible is True
    assert close_calls["count"] == 0
    assert paused_state["paused"] is False

    # Minimizar novamente volta a abrir o PiP normalmente
    main_form.WindowState = "Minimized"
    host.notify_window_resized()
    assert host.is_pip_active is True
    assert len(created_pips) == 2

    # Contrato estrutural dos 4 botoes na barra PiP: Play/Pause, Ocultar (—), Expandir, Fechar (X)
    win32_src = (PROJECT_ROOT / "app" / "desktop" / "win32_host.py").read_text(encoding="utf-8")
    assert 'btn_rects = {"play": play_rect, "hide": hide_rect, "expand": expand_rect, "close": close_rect}' in win32_src
    assert 'if hit == "hide":' in win32_src
    assert "self.trigger_pip_hide()" in win32_src
    assert 'elif key == "hide":' in win32_src

    # Integracao com ApiBridge: trigger_pip_hide NAO chama stop_playback, trigger_pip_close chama
    bridge_events: list[str] = []
    bridge_host = NativeMpvHost()
    bridge_main = _FakeMainForm(bridge_events)
    bridge_panel = _FakeControl("panel", bridge_events)
    bridge_host._native_form = bridge_main
    bridge_host._panel = bridge_panel
    bridge_host._pip_form_factory = lambda x, y, w, h: _FakePipForm(x, y, w, h, bridge_events)
    db, bridge = _make_bridge(tmp_path, bridge_host)
    stop_calls = {"count": 0}
    orig_stop = bridge.stop_playback

    def _spy_stop() -> dict[str, object]:
        stop_calls["count"] += 1
        return orig_stop()

    bridge.stop_playback = _spy_stop  # type: ignore[method-assign]
    try:
        bridge._current_item = SimpleNamespace(title="Serie Teste", source_id=0)  # type: ignore[assignment]
        bridge_host._visible = True
        assert bridge_host.enter_pip() is True
        assert bridge_host.trigger_pip_hide() is True
        assert stop_calls["count"] == 0
        assert bridge_host.is_visible is True

        assert bridge_host.enter_pip() is True
        assert bridge_host.trigger_pip_close() is True
        assert stop_calls["count"] == 1
    finally:
        bridge.shutdown()
        db.close()


def test_api_bridge_pip_setting_persistence_and_factory_reset(tmp_path: Path) -> None:
    events: list[str] = []
    host = NativeMpvHost()
    main_form = _FakeMainForm(events)
    panel = _FakeControl("panel", events)
    host._native_form = main_form
    host._panel = panel
    host._pip_form_factory = lambda x, y, w, h: _FakePipForm(x, y, w, h, events)

    db, bridge = _make_bridge(tmp_path, host)
    try:
        # Padrao: ativado
        assert bridge.get_settings()["pip_on_minimize"] is True
        assert bridge.get_bootstrap()["pip_on_minimize"] is True
        assert host.is_pip_enabled is True

        # Desativa e verifica persistencia
        res = bridge.save_settings({"pip_on_minimize": False})
        assert res["ok"] is True
        assert bridge.get_settings()["pip_on_minimize"] is False
        assert host.is_pip_enabled is False

        # Reativa e testa factory_reset fechando PiP e voltando padrao para True
        bridge.save_settings({"pip_on_minimize": False})
        host._pip_enabled = True
        bridge._current_item = SimpleNamespace(title="Filme Teste", source_id=0)  # type: ignore[assignment]
        host._visible = True
        assert host.enter_pip() is True
        assert host.is_pip_active is True

        reset_res = bridge.factory_reset()
        assert reset_res["ok"] is True
        assert host.is_pip_active is False
        assert bridge.get_settings()["pip_on_minimize"] is True
        assert host.is_pip_enabled is True
    finally:
        bridge.shutdown()
        db.close()


def test_pip_toggle_in_settings_edge_headless() -> None:
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    assert edge_bin is not None, "Microsoft Edge nao encontrado para verificacao headless."

    html = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    theme_css = (PROJECT_ROOT / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    comp_css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    icons_js = (PROJECT_ROOT / "web" / "js" / "icons.js").read_text(encoding="utf-8")
    app_js = (PROJECT_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html)
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{comp_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)

    mock_script = r"""
    <script>
      window.__savedPrefs = [];
      let curSettings = {
        hwdec: "auto-safe",
        default_aspect_ratio: "auto",
        reconnect_max_attempts: 3,
        cache_secs: 30,
        timeshift_enabled: true,
        timeshift_max_minutes: 120,
        timeshift_max_disk_mb: 8192,
        downloads_dir: "C:\\Videos",
        auto_boost_on_startup: false,
        pip_on_minimize: true,
        db_path: "C:\\Dados\\mirmidown_iptv.db",
        mpv_version: "0.38",
      };
      window.MirmidownPlayer = { init: () => {}, isActive: () => false, closePlayer: async () => {}, openItem: async () => {} };
      window.MirmidownApi = {
        consume_boot_bundle: async () => null,
        get_preloaded_catalog_bundle: async () => null,
        demote_thumbnails: async () => ({ ok: true }),
        get_bootstrap: async () => ({ revision: 1, sources: [], active_source: null, sync_state: { running: false }, batch_state: { running: false }, pip_on_minimize: true }),
        get_download_status_map: async () => ({ active_count: 0, has_active: false, by_item_id: {}, by_url: {}, by_title: {} }),
        get_home_data: async () => ({ active_source: null, counts: { live: 0, movie: 0, series: 0 }, continue_watching: [], favorites: [], featured: null }),
        get_settings: async () => ({ ...curSettings }),
        get_download_settings: async () => ({ max_concurrent: 0, speed_limit_mbs: 0 }),
        save_settings: async (payload) => {
          window.__savedPrefs.push(payload);
          curSettings = { ...curSettings, ...payload };
          return { ok: true, settings: { ...curSettings } };
        },
        telemetry_set_panel_visible: async () => ({ ok: true }),
      };
    </script>
    """

    driver = r"""
    <script>
      window.addEventListener("load", async () => {
        try {
          await new Promise((r) => setTimeout(r, 150));
          await window.MirmidownApp.navigate("settings");
          await new Promise((r) => setTimeout(r, 150));

          const row = document.getElementById("pref-pip-minimize-row");
          const chk = document.getElementById("pref-pip-on-minimize");
          const title = row ? row.querySelector(".booster-toggle-title").textContent.trim() : "";
          const desc = row ? row.querySelector(".booster-toggle-desc").textContent.trim() : "";
          const defaultChecked = chk ? chk.checked : null;

          // Alterna toggle -> salva imediatamente
          chk.click();
          await new Promise((r) => setTimeout(r, 120));

          // Clica em Salvar preferencias -> inclui pip_on_minimize
          document.getElementById("pref-save-btn").click();
          await new Promise((r) => setTimeout(r, 120));

          const out = document.createElement("pre");
          out.id = "PIP_UI_RESULT";
          out.textContent = JSON.stringify({ title, desc, defaultChecked, savedPrefs: window.__savedPrefs });
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "PIP_UI_ERROR";
          out.textContent = String(err && err.stack ? err.stack : err);
          document.body.appendChild(out);
        }
      });
    </script>
    """

    inlined = inlined.replace("</body>", f"{mock_script}<script>{icons_js}</script><script>{app_js}</script>{driver}</body>")
    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_pip_ui_"))
    try:
        probe = tmp_dir / "pip_ui.html"
        probe.write_text(inlined, encoding="utf-8")
        proc = subprocess.run(
            [
                str(edge_bin),
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                f"--user-data-dir={tmp_dir / 'edge_p'}",
                "--window-size=1360,820",
                "--virtual-time-budget=5000",
                "--dump-dom",
                probe.as_uri(),
            ],
            capture_output=True,
            timeout=30,
        )
        dom = proc.stdout.decode("utf-8", errors="replace")
        err_m = re.search(r'<pre id="PIP_UI_ERROR">(.*?)</pre>', dom, re.S)
        assert not err_m, f"JS error: {err_m.group(1)}"
        m = re.search(r'<pre id="PIP_UI_RESULT">(.*?)</pre>', dom, re.S)
        assert m, "PIP_UI_RESULT not found"
        data = json.loads(m.group(1))

        assert data["title"] == "Picture-in-Picture (PiP) ao minimizar"
        assert data["desc"] == "Mantém o vídeo em uma janela flutuante no canto da tela ao minimizar o aplicativo."
        assert data["defaultChecked"] is True
        assert len(data["savedPrefs"]) == 2
        assert data["savedPrefs"][0]["pip_on_minimize"] is False
        assert data["savedPrefs"][1]["pip_on_minimize"] is False
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
