"""Testes automatizados do redesign visual Roxo & Obsidiana e toggle real dos seletores do player."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.desktop.win32_host import (
    DWM_POPUP_BORDER_COLOR_BGR,
    DWMWCP_ROUND,
    POPUP_BG_RGB,
    POPUP_BORDER_RGB,
    POPUP_CHECK_RGB,
    POPUP_HOVER_RGB,
    POPUP_SELECTED_BORDER_RGB,
    POPUP_SELECTED_RGB,
    POPUP_TOGGLE_GUARD_SECS,
    NativeMpvHost,
)
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache


class _FakeNativeHost(NativeMpvHost):
    """Simula abertura/fechamento sincrono de popup WinForms para testar toggle e janela de 280ms."""

    def __init__(self) -> None:
        super().__init__()
        self.open_calls: list[dict[str, Any]] = []
        self.close_calls: int = 0
        self._last_on_closed: Callable[[], None] | None = None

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
        norm_kind = str(kind or "").strip().lower() or None
        self.open_calls.append(
            {
                "kind": norm_kind,
                "items": list(items),
                "client_x": client_x,
                "client_y": client_y,
                "anchor_right_x": anchor_right_x,
            }
        )
        with self._lock:
            self._popup_open = True
            self._active_popup_kind = norm_kind
            self._last_closed_popup_kind = None
            self._last_closed_popup_ts = 0.0
            self._last_on_closed = on_closed
        return True

    def close_native_popup_menu(self) -> None:
        self.close_calls += 1
        self.record_popup_closed(self._active_popup_kind)

    def simulate_winforms_mousedown_dismiss(self) -> None:
        """Simula WinForms fechando o ContextMenuStrip no mousedown (antes do evento click do botao)."""
        cb = self._last_on_closed
        self.record_popup_closed(self._active_popup_kind)
        if cb is not None:
            cb()


def _make_bridge(tmp_path: Path):
    db = Database(tmp_path / "selectors.db")
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    sm = SourceManager(srepo, mrepo, MemoryCredentialStore())
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo)
    ic = ImageCache(tmp_path / "img_cache")
    project_root = Path(__file__).resolve().parents[1]
    paths = AppPaths(
        project_root=project_root,
        data_dir=tmp_path,
        db_path=tmp_path / "selectors.db",
        log_dir=tmp_path / "logs",
        image_cache_dir=tmp_path / "img_cache",
        timeshift_cache_dir=tmp_path / "ts_cache",
        default_downloads_dir=tmp_path / "downloads",
        assets_dir=project_root / "assets",
        mpv_dll_dir=project_root / "libs" / "mpv",
    )
    host = _FakeNativeHost()
    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=ds,
        image_cache=ic,
        headless_player=True,
        mpv_host=host,
    )
    return db, host, bridge


def test_toggle_same_selector_opens_then_closes_including_mousedown_280ms_guard(tmp_path: Path) -> None:
    db, host, bridge = _make_bridge(tmp_path)
    try:
        # 1o clique em Proporcao -> abre (active_kind == 'aspect')
        r1 = bridge.open_native_player_menu("aspect", 500, 600, 380, 560, 1.0, 520)
        assert r1["ok"] is True
        assert r1["opened"] is True
        assert r1["toggled_closed"] is False
        assert r1["active_kind"] == "aspect"
        assert host.active_popup_kind == "aspect"
        assert len(host.open_calls) == 1
        assert host.open_calls[0]["anchor_right_x"] == 520.0

        # 2o clique no mesmo botao enquanto aberto -> fecha (active_kind is None)
        r2 = bridge.open_native_player_menu("aspect", 500, 600, 380, 560, 1.0, 520)
        assert r2["ok"] is True
        assert r2["opened"] is False
        assert r2["toggled_closed"] is True
        assert r2["active_kind"] is None
        assert host.active_popup_kind is None
        assert len(host.open_calls) == 1  # Nao reabriu!

        # 3o clique -> abre novamente
        r3 = bridge.open_native_player_menu("aspect", 500, 600, 380, 560, 1.0, 520)
        assert r3["opened"] is True and r3["active_kind"] == "aspect"
        assert len(host.open_calls) == 2

        # Simula cenario real Windows: mousedown fecha ContextMenuStrip e click chega 60ms depois (< 280ms)
        host.simulate_winforms_mousedown_dismiss()
        assert host.active_popup_kind is None
        time.sleep(0.06)
        r4 = bridge.open_native_player_menu("aspect", 500, 600, 380, 560, 1.0, 520)
        assert r4["opened"] is False
        assert r4["toggled_closed"] is True
        assert r4["active_kind"] is None
        assert len(host.open_calls) == 2  # Protegido pela janela de 280ms!

        # Apos > 280ms, clicar novamente abre normalmente
        host.simulate_winforms_mousedown_dismiss()
        time.sleep(POPUP_TOGGLE_GUARD_SECS + 0.03)
        r5 = bridge.open_native_player_menu("aspect", 500, 600, 380, 560, 1.0, 520)
        assert r5["opened"] is True and r5["active_kind"] == "aspect"
    finally:
        bridge.shutdown()
        db.close()


def test_switch_directly_between_aspect_subtitle_and_audio_without_lock(tmp_path: Path) -> None:
    db, host, bridge = _make_bridge(tmp_path)
    try:
        # Abre Proporcao
        r_aspect = bridge.open_native_player_menu("aspect", 500, 600, 380, 560, 1.0, 520)
        assert r_aspect["opened"] is True and r_aspect["active_kind"] == "aspect"

        # Clica diretamente em Legenda ("sub" ou "subtitle") -> troca imediatamente sem travar
        host.simulate_winforms_mousedown_dismiss()
        r_sub = bridge.open_native_player_menu("sub", 350, 600, 230, 560, 1.0, 370)
        assert r_sub["opened"] is True
        assert r_sub["toggled_closed"] is False
        assert r_sub["active_kind"] == "subtitle"
        assert host.active_popup_kind == "subtitle"

        # Troca diretamente para Audio
        r_aud = bridge.open_native_player_menu("audio", 200, 600, 80, 560, 1.0, 220)
        assert r_aud["opened"] is True
        assert r_aud["active_kind"] == "audio"
        assert host.active_popup_kind == "audio"

        # 2o clique em Audio fecha
        r_aud_close = bridge.open_native_player_menu("audio", 200, 600, 80, 560, 1.0, 220)
        assert r_aud_close["opened"] is False and r_aud_close["active_kind"] is None
    finally:
        bridge.shutdown()
        db.close()


def test_visual_contracts_purple_obsidian_no_windows_blue_rounded_zero_emojis_and_shielding() -> None:
    root = Path(__file__).resolve().parents[1]
    win32_src = (root / "app" / "desktop" / "win32_host.py").read_text(encoding="utf-8")
    player_js = (root / "web" / "js" / "player.js").read_text(encoding="utf-8")
    css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # Paleta Roxo & Obsidiana exata no Win32 host
    assert POPUP_BG_RGB == (18, 13, 34)               # #120D22
    assert POPUP_BORDER_RGB == (66, 45, 122)          # #422D7A
    assert POPUP_HOVER_RGB == (35, 24, 68)            # #231844
    assert POPUP_SELECTED_RGB == (54, 34, 108)        # #36226C
    assert POPUP_SELECTED_BORDER_RGB == (139, 92, 246)# #8B5CF6
    assert POPUP_CHECK_RGB == (192, 132, 252)         # #C084FC
    assert POPUP_TOGGLE_GUARD_SECS == 0.45
    assert DWM_POPUP_BORDER_COLOR_BGR == 0x007A2D42
    assert DWMWCP_ROUND == 2
    assert "radius=12" in win32_src
    assert "menu.ShowCheckMargin = False" in win32_src
    assert "menu.ShowImageMargin = False" in win32_src
    assert "mi.Checked = False" in win32_src
    assert "def OnRenderItemCheck(" in win32_src
    assert "def OnRenderImageMargin(" in win32_src
    assert "0078d7" not in win32_src.lower()
    assert "99d1ff" not in win32_src.lower()

    # Contratos de CSS dos botoes gatilho e fallback dropup
    assert "0078d7" not in css.lower()
    assert "99d1ff" not in css.lower()
    assert "#140F24" in css
    assert "#21173D" in css
    assert "#8B5CF6" in css
    assert "#A855F7" in css
    assert "#120D22" in css
    assert "#422D7A" in css
    assert "#231844" in css
    assert "#36226C" in css
    assert ".dropup-trigger.is-open" in css
    assert "rotate(180deg)" in css

    # Contratos de toggle 1-clique + protecao de polling 450ms em player.js
    assert "POPUP_POLL_GUARD_MS = 450" in player_js
    assert "uiOpenKind" in player_js
    assert "lastUiToggleAt" in player_js
    assert "suppressNextClick" in player_js
    assert 'addEventListener("pointerdown"' in player_js
    assert 'addEventListener("mousedown"' in player_js
    assert "close_native_player_menu" in player_js
    assert "is-open" in player_js

    # Zero emojis Unicode
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(player_js) is None
    assert emoji_re.search(css) is None

    # Blindagem absoluta de app/main.py e app/services/playback_service.py
    expected_shielded = {
        "app/main.py": "402FEF431E111B06A9950C0F3285AFCF89EC436DAD0C2F11503A3B1DC1D596C0",
        "app/services/playback_service.py": "A2D3E275884403A674374AF999FE9F9E6F8BAAC13821D3805203799997EC98DB",
    }
    for rel, sha in expected_shielded.items():
        actual = hashlib.sha256((root / rel).read_bytes()).hexdigest().upper()
        assert actual == sha, f"Arquivo blindado modificado: {rel}"


def test_winforms_popup_zero_check_margin_zero_blue_pixels_and_clean_vector_checkmark() -> None:
    if sys.platform != "win32":
        return

    import clr  # type: ignore[import-not-found]

    clr.AddReference("System.Windows.Forms")
    clr.AddReference("System.Drawing")
    import System.Drawing as Drawing  # type: ignore[import-not-found]
    import System.Windows.Forms as WinForms  # type: ignore[import-not-found]

    host = NativeMpvHost()
    items = [
        {"label": "Automático", "value": "auto", "selected": True},
        {"label": "16:9 Widescreen", "value": "16:9", "selected": False},
        {"label": "Preencher tela", "value": "stretch", "selected": False},
    ]
    menu, menu_w, menu_h = host._build_native_popup_menu(items)
    try:
        assert menu.ShowCheckMargin is False
        assert menu.ShowImageMargin is False
        assert menu.Items.Count == 3
        for idx in range(menu.Items.Count):
            mi = menu.Items[idx]
            assert mi.Checked is False
            assert isinstance(mi.Tag, dict)
            assert mi.Tag["selected"] is (idx == 0)

        # OnRenderItemCheck e OnRenderImageMargin devem ser no-ops puros (0 pixels alterados)
        renderer = menu.Renderer
        probe_bmp = Drawing.Bitmap(220, 40)
        try:
            g = Drawing.Graphics.FromImage(probe_bmp)
            try:
                g.Clear(Drawing.Color.FromArgb(*POPUP_BG_RGB))
                renderer.DrawImageMargin(WinForms.ToolStripRenderEventArgs(g, menu))
                renderer.DrawItemCheck(
                    WinForms.ToolStripItemImageRenderEventArgs(g, menu.Items[0], Drawing.Rectangle(4, 4, 16, 16))
                )
            finally:
                g.Dispose()
            for x in range(probe_bmp.Width):
                for y in range(probe_bmp.Height):
                    c = probe_bmp.GetPixel(x, y)
                    assert (c.R, c.G, c.B) == POPUP_BG_RGB
        finally:
            probe_bmp.Dispose()

        # Renderizacao real completa do ContextMenuStrip -> zero pixels azul Windows (#0078D7 / #99D1FF)
        bmp = Drawing.Bitmap(menu_w, menu_h)
        try:
            menu.DrawToBitmap(bmp, Drawing.Rectangle(0, 0, menu_w, menu_h))
            win_blue_px = 0
            bg_px = 0
            sel_pill_px = 0
            sel_border_px = 0
            check_px = 0
            for x in range(bmp.Width):
                for y in range(bmp.Height):
                    c = bmp.GetPixel(x, y)
                    rgb = (c.R, c.G, c.B)
                    if rgb in ((0, 120, 215), (153, 209, 255), (51, 153, 255)) or (c.B > 150 and c.G > c.R + 25):
                        win_blue_px += 1
                    if rgb == POPUP_BG_RGB:
                        bg_px += 1
                    elif rgb == POPUP_SELECTED_RGB:
                        sel_pill_px += 1
                    elif rgb == POPUP_SELECTED_BORDER_RGB:
                        sel_border_px += 1
                    elif rgb == POPUP_CHECK_RGB:
                        check_px += 1
            assert win_blue_px == 0, f"Encontrados {win_blue_px} pixels azul Windows no popup!"
            assert bg_px > 5000
            assert sel_pill_px > 2000
            assert sel_border_px > 50
            assert check_px >= 10
        finally:
            bmp.Dispose()
    finally:
        menu.Dispose()


def test_1click_mousedown_suppresses_click_and_450ms_poll_guard_in_runtime(tmp_path: Path) -> None:
    # 1) Backend: close_native_player_menu zera active_popup_kind sincronamente
    db, host, bridge = _make_bridge(tmp_path)
    try:
        r_open = bridge.open_native_player_menu("aspect", 500, 600, 380, 560, 1.0, 520)
        assert r_open["opened"] is True
        assert host.active_popup_kind == "aspect"

        r_close = bridge.close_native_player_menu("aspect")
        assert r_close["closed"] is True
        assert r_close["active_kind"] is None
        assert host.active_popup_kind is None
        assert host.is_popup_open is False
    finally:
        bridge.shutdown()
        db.close()

    # 2) Frontend: executa player.js em sandbox Node (se disponivel) validando mousedown -> click ignorado -> poll <450ms -> 2o mousedown fecha
    node_bin = shutil.which("node")
    if not node_bin:
        return

    root = Path(__file__).resolve().parents[1]
    player_js_path = str(root / "web" / "js" / "player.js").replace("\\", "\\\\")
    harness = f"""
const fs = require("fs");
let nowPerf = 1000;
global.performance = {{ now: () => nowPerf }};
global.requestAnimationFrame = (cb) => cb();
global.ResizeObserver = class {{ observe() {{}} disconnect() {{}} }};

function makeClassList(initial = []) {{
  const set = new Set(initial);
  return {{
    add: (...cls) => cls.forEach((c) => set.add(c)),
    remove: (...cls) => cls.forEach((c) => set.delete(c)),
    toggle: (c, force) => {{
      if (force === undefined) {{ if (set.has(c)) set.delete(c); else set.add(c); }}
      else if (force) set.add(c); else set.delete(c);
    }},
    contains: (c) => set.has(c),
  }};
}}

function makeEl(id, attrs = {{}}) {{
  const listeners = {{}};
  const el = {{
    id,
    tagName: "BUTTON",
    style: {{}},
    classList: makeClassList(),
    attrs: {{ ...attrs }},
    textContent: "",
    innerHTML: "",
    value: "0",
    children: [],
    getAttribute: (k) => (k in el.attrs ? el.attrs[k] : null),
    setAttribute: (k, v) => {{ el.attrs[k] = String(v); }},
    getBoundingClientRect: () => ({{ left: 400, top: 600, right: 540, bottom: 636, width: 140, height: 36 }}),
    addEventListener: (ev, fn) => {{ (listeners[ev] ||= []).push(fn); }},
    dispatch: (ev, extra = {{}}) => {{
      const evt = {{ type: ev, button: 0, target: el, preventDefault() {{}}, stopPropagation() {{}}, ...extra }};
      (listeners[ev] || []).forEach((fn) => fn(evt));
    }},
    closest: () => null,
    querySelector: () => null,
    appendChild: (c) => el.children.push(c),
  }};
  return el;
}}

const byId = {{}};
const ids = [
  "app-shell", "view-player", "player-header", "player-controls", "video-viewport",
  "player-title", "player-live-badge", "player-status-bar", "player-status-msg",
  "player-retry-btn", "player-back-btn", "player-fav-btn", "player-fs-btn",
  "player-elapsed", "player-duration", "player-seek-slider", "player-ts-buf",
  "btn-back-to-live", "player-play-pause-btn", "player-seek-back-btn",
  "player-seek-fwd-btn", "player-stop-btn", "player-mute-btn", "player-volume-slider",
  "next-episode-card", "next-ep-badge", "next-ep-code", "next-ep-title",
  "next-ep-progress-fill", "next-ep-play-btn", "next-ep-cancel-btn",
  "dropup-menu-audio", "dropup-menu-sub", "dropup-menu-aspect"
];
ids.forEach((id) => {{ byId[id] = makeEl(id); }});

const triggers = {{}};
["audio", "sub", "aspect"].forEach((k) => {{
  const wrap = makeEl("dropup-" + k);
  const trig = makeEl("trig-" + k, {{ "data-dropup": k }});
  wrap.querySelector = (sel) => (sel === ".dropup-trigger" ? trig : null);
  byId["dropup-" + k] = wrap;
  triggers[k] = trig;
}});

global.document = {{
  getElementById: (id) => byId[id] || null,
  querySelector: (sel) => {{
    const m = sel.match(/data-dropup="([^"]+)"/);
    if (m) return triggers[m[1]] || null;
    return null;
  }},
  querySelectorAll: (sel) => (sel === ".dropup-trigger[data-dropup]" ? Object.values(triggers) : []),
  createElement: () => makeEl("dyn"),
  addEventListener: () => {{}},
  activeElement: null,
  fullscreenElement: null,
}};

const apiCalls = [];
let serverNativeOpen = false;
let serverActiveKind = null;
let pollCallback = null;
global.setInterval = (fn) => {{ pollCallback = fn; return 1; }};
global.clearInterval = () => {{}};

global.window = {{
  devicePixelRatio: 1,
  screenX: 0,
  screenY: 0,
  addEventListener: () => {{}},
  MirmidownIcons: {{ get: () => "", play: "", pause: "", volume: "", mute: "", heartOutline: "", heartFilled: "", fullscreen: "", exitFullscreen: "" }},
  MirmidownApp: {{ activatePlayerView: () => {{}}, showToast: () => {{}} }},
  MirmidownApi: {{
    set_video_viewport: async () => ({{ ok: true }}),
    play_item: async () => ({{ ok: true, is_live: false, item: {{ id: 1, title: "Teste" }} }}),
    open_native_player_menu: async (kind) => {{
      apiCalls.push(["open", kind]);
      serverNativeOpen = true;
      serverActiveKind = kind;
      return {{ ok: true, native: true, opened: true, closed: false, toggled_closed: false, active_kind: kind }};
    }},
    close_native_player_menu: async (kind) => {{
      apiCalls.push(["close", kind]);
      serverNativeOpen = false;
      serverActiveKind = null;
      return {{ ok: true, closed: true, active_kind: null }};
    }},
    get_player_state: async () => ({{
      state: "playing", core_idle: false, position: 10, duration: 100, seekable: true,
      paused: false, muted: false, volume: 80, tracks: [], aspect: "auto",
      native_popup_open: serverNativeOpen, active_menu_kind: serverActiveKind,
    }}),
  }},
}};

eval(fs.readFileSync("{player_js_path}", "utf8"));
window.MirmidownPlayer.init();

(async () => {{
  await window.MirmidownPlayer.openItem(1, "home");

  // 1o mousedown em Proporcao -> abre imediatamente
  nowPerf = 2000;
  triggers.aspect.dispatch("mousedown");
  if (window.MirmidownPlayer.getUiOpenKind() !== "aspect") throw new Error("Expected uiOpenKind=aspect after 1st mousedown");
  if (!triggers.aspect.classList.contains("is-open")) throw new Error("Expected .is-open on aspect trigger");

  // Evento click subsequente do mesmo clique fisico -> 100% ignorado!
  nowPerf = 2020;
  triggers.aspect.dispatch("click");
  await Promise.resolve();
  if (window.MirmidownPlayer.getUiOpenKind() !== "aspect") throw new Error("Subsequent click must NOT close or reopen");
  if (apiCalls.length !== 1 || apiCalls[0][0] !== "open") throw new Error("Expected exactly 1 open call, got " + JSON.stringify(apiCalls));

  // Polling dentro de 450ms com resposta obsoleta (native_popup_open=false) -> NAO pode desvirar seta!
  nowPerf = 2250;
  serverNativeOpen = false;
  serverActiveKind = null;
  await pollCallback();
  if (window.MirmidownPlayer.getUiOpenKind() !== "aspect") throw new Error("Poll within 450ms must NOT overwrite uiOpenKind");
  if (!triggers.aspect.classList.contains("is-open")) throw new Error("Poll within 450ms must NOT remove .is-open");

  // 2o mousedown no mesmo botao -> fecha NA HORA em 1 clique!
  nowPerf = 2300;
  triggers.aspect.dispatch("mousedown");
  if (window.MirmidownPlayer.getUiOpenKind() !== null) throw new Error("Expected uiOpenKind=null after 2nd mousedown");
  if (triggers.aspect.classList.contains("is-open")) throw new Error("Expected .is-open removed immediately");
  triggers.aspect.dispatch("click");
  await Promise.resolve();
  if (apiCalls.length !== 2 || apiCalls[1][0] !== "close") throw new Error("Expected close call on 2nd mousedown, got " + JSON.stringify(apiCalls));

  // Reabre em 1 clique, fecha por fora (WinForms) e valida sincronizacao apos > 450ms
  nowPerf = 3000;
  triggers.aspect.dispatch("mousedown");
  triggers.aspect.dispatch("click");
  await Promise.resolve();
  if (window.MirmidownPlayer.getUiOpenKind() !== "aspect") throw new Error("Expected reopen on 3rd mousedown");
  serverNativeOpen = false;
  serverActiveKind = null;
  nowPerf = 3600;
  await pollCallback();
  if (window.MirmidownPlayer.getUiOpenKind() !== null) throw new Error("Expected poll after 450ms to sync outside close");
  if (triggers.aspect.classList.contains("is-open")) throw new Error("Expected .is-open cleared after outside close");

  console.log("NODE_1CLICK_OK");
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True)
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, f"Node 1-click simulation failed:\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    assert "NODE_1CLICK_OK" in stdout
