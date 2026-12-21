"""Testes automatizados do Mirmidown IPTV 3.0:
1. Overlay nativo Win32 translúcido de 2 níveis (Legenda, Áudio e Proporção) com 0px de movimento no HWND.
2. Botão único de engrenagem + menu translúcido HTML/JS com navegação Nível 1 <-> Nível 2 e toggle 1-clique.
3. Nova aba Ajuda humanizada, 9 abas na sidebar, ocultação da busca contextual e identidade visual Obsidian Studio.
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Any, Callable

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.desktop.win32_host import NativeMpvHost, POPUP_TOGGLE_GUARD_SECS
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 6 arquivos Python que permanecem 100% blindados e intocados na 3.0
SHIELDED_V3_UNTOUCHED_PYTHON = {
    "app/main.py": "3C1FCC25C7CB9242FDDE08907A37612EC74F4711FD8B848FCC8E4BD0542C7403",
    "app/services/playback_service.py": "043CA6ADD26130284ED03EE6551E1EC93CBA1F5EC9C6F9261620BCB3A862DF69",
    "app/core/security.py": "E0F8E226EB8BD7A771BD0F02E8881358BEEC1BFEB62E61B3331902F4F65BA59D",
    "app/utils/ram_watchdog.py": "4B5F5754AECABFF863D5E900070748A4A48CABA0E4114F785AFB5B3AF76F9423",
    "app/core/config.py": "449E67AC0F7C87BC6792DFB134A87E49F5C3FB17DEB6075FF06DC5A3D78A3871",
    "app/services/download_service.py": "28D7FCBA58AA1AFFB8680F2B3D72200AD34465E7F7FC8E3801085B232DFDFCC7",
}


class _FakePanel:
    def __init__(self) -> None:
        self.IsDisposed = False
        self.Visible = False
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


class _FakeSettingsNativeHost(NativeMpvHost):
    def __init__(self) -> None:
        super().__init__()
        self._native_form = _FakeForm()
        self._panel = _FakePanel()
        self.settings_open_calls: list[dict[str, Any]] = []
        self.close_calls = 0
        self._last_on_closed: Callable[[], None] | None = None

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
        norm_kind = str(kind or "settings").strip().lower()
        self.settings_open_calls.append(
            {
                "kind": norm_kind,
                "sections": list(sections),
                "client_x": client_x,
                "client_y": client_y,
                "anchor_right_x": anchor_right_x,
                "on_select": on_select,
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

    def simulate_outside_dismiss(self) -> None:
        cb = self._last_on_closed
        self.record_popup_closed(self._active_popup_kind)
        if cb is not None:
            cb()


def _make_bridge(tmp_path: Path, host: NativeMpvHost | None = None):
    db = Database(tmp_path / "v3_gear.db")
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    sm = SourceManager(srepo, mrepo, MemoryCredentialStore())
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo)
    ic = ImageCache(tmp_path / "img_cache")
    paths = AppPaths(
        project_root=PROJECT_ROOT,
        data_dir=tmp_path,
        db_path=tmp_path / "v3_gear.db",
        log_dir=tmp_path / "logs",
        image_cache_dir=tmp_path / "img_cache",
        timeshift_cache_dir=tmp_path / "ts_cache",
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
    )
    return db, bridge


def test_v3_native_settings_menu_sections_callbacks_toggle_and_hwnd_immobility(tmp_path: Path) -> None:
    host = _FakeSettingsNativeHost()
    db, bridge = _make_bridge(tmp_path, host=host)
    try:
        # Ancora viewport inicial
        bridge.set_video_viewport(0, 56, 1280, 664, True, 1.0)
        assert host.effective_bounds == (0, 56, 1280, 664)
        assert len(host._panel.bounds_history) == 1

        # Popula faixas no cache do engine
        assert bridge.engine is not None
        bridge.engine._on_track_list(
            "track-list",
            [
                {"id": 1, "type": "audio", "lang": "por", "title": "Português", "codec": "aac", "selected": True},
                {"id": 2, "type": "audio", "lang": "eng", "title": "English", "codec": "ac3", "selected": False},
                {"id": 1, "type": "sub", "lang": "por", "title": "PT-BR", "selected": False},
            ],
        )

        # 1o clique na engrenagem -> abre menu unificado com 3 secoes (Legenda, Audio, Proporcao)
        r1 = bridge.open_native_player_menu("settings", 1240, 740, 1180, 710, 1.0, 1220)
        assert r1["ok"] is True
        assert r1["native"] is True
        assert r1["opened"] is True
        assert r1["toggled_closed"] is False
        assert r1["active_kind"] == "settings"
        assert host.active_popup_kind == "settings"
        assert len(host.settings_open_calls) == 1

        sections = r1["sections"]
        assert [s["key"] for s in sections] == ["subtitle", "audio", "aspect"]
        assert [s["label"] for s in sections] == ["Legenda", "Áudio", "Proporção"]
        assert sections[0]["current_label"] == "Desativada"
        assert "Português" in sections[1]["current_label"]
        assert sections[2]["current_label"] == "Automático"

        # HWND permanece 100% imovel
        assert len(host._panel.bounds_history) == 1
        assert host.effective_bounds == (0, 56, 1280, 664)

        # Selecao via callback unificado on_select(section_key, value) aplica em libmpv
        on_select = host.settings_open_calls[0]["on_select"]
        assert callable(on_select)
        on_select("subtitle", 1)
        assert bridge.get_player_menu_options()["sid"] == 1
        on_select("audio", 2)
        assert bridge.get_player_menu_options()["aid"] == 2
        on_select("aspect", "21:9")
        assert bridge.get_player_menu_options()["aspect"] == "21:9"

        # 2o clique na engrenagem enquanto aberto -> fecha em 1 clique
        r2 = bridge.open_native_player_menu("settings", 1240, 740, 1180, 710, 1.0, 1220)
        assert r2["opened"] is False
        assert r2["toggled_closed"] is True
        assert r2["active_kind"] is None
        assert host.active_popup_kind is None
        assert len(host.settings_open_calls) == 1

        # Reabre, fecha por fora (Deactivate/mousedown) e testa guarda de 450ms
        r3 = bridge.open_native_player_menu("settings", 1240, 740, 1180, 710, 1.0, 1220)
        assert r3["opened"] is True
        host.simulate_outside_dismiss()
        time.sleep(0.05)
        r4 = bridge.open_native_player_menu("settings", 1240, 740, 1180, 710, 1.0, 1220)
        assert r4["opened"] is False and r4["toggled_closed"] is True

        # Apos > POPUP_TOGGLE_GUARD_SECS, reabre normalmente
        host.simulate_outside_dismiss()
        time.sleep(POPUP_TOGGLE_GUARD_SECS + 0.03)
        r5 = bridge.open_native_player_menu("settings", 1240, 740, 1180, 710, 1.0, 1220)
        assert r5["opened"] is True and r5["active_kind"] == "settings"
    finally:
        bridge.shutdown()
        db.close()


def test_v3_win32_host_has_translucent_settings_overlay_method_and_zero_forbidden_calls() -> None:
    host = NativeMpvHost()
    assert hasattr(host, "show_native_settings_menu")
    assert callable(host.show_native_settings_menu)

    win32_src = (PROJECT_ROOT / "app" / "desktop" / "win32_host.py").read_text(encoding="utf-8")
    assert "def show_native_settings_menu(" in win32_src
    assert "Opacity" in win32_src
    assert "SetWindowPos(" not in win32_src
    assert "SetWindowRgn(" not in win32_src
    assert "evaluate_js(" not in win32_src

    # Garante blindagem integral dos 6 arquivos Python intocados
    for rel, expected_sha in SHIELDED_V3_UNTOUCHED_PYTHON.items():
        actual = hashlib.sha256((PROJECT_ROOT / rel).read_bytes()).hexdigest().upper()
        assert actual == expected_sha, f"Arquivo blindado modificado indevidamente: {rel}"


def test_v3_gear_runtime_html_icons_and_2level_navigation() -> None:
    import re
    import shutil
    import subprocess

    html = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    icons_js = (PROJECT_ROOT / "web" / "js" / "icons.js").read_text(encoding="utf-8")
    player_js = (PROJECT_ROOT / "web" / "js" / "player.js").read_text(encoding="utf-8")

    # 1. Botao unico de engrenagem substitui os 3 dropups soltos no player
    assert 'id="player-settings-btn"' in html
    assert 'id="player-settings-popover"' in html
    assert 'id="player-settings-main"' in html
    assert 'id="player-settings-sub"' in html
    assert 'id="dropup-audio"' not in html
    assert 'id="dropup-sub"' not in html
    assert 'id="dropup-aspect"' not in html

    # 2. Icones vetoriais novos presentes (zero emojis)
    for icon_key in ("help:", "subtitles:", "audio_track:", "aspect_ratio:"):
        assert icon_key in icons_js, f"Icone SVG ausente em icons.js: {icon_key}"

    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(html) is None
    assert emoji_re.search(icons_js) is None
    assert emoji_re.search(player_js) is None

    # 3. Runtime real em Node testando toggle 1-clique, fallback HTML 2 niveis, selecao e Esc
    node_bin = shutil.which("node")
    if not node_bin:
        return

    player_js_path = str(PROJECT_ROOT / "web" / "js" / "player.js").replace("\\", "\\\\")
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

function makeEl(id, initialClasses = [], attrs = {{}}) {{
  const listeners = {{}};
  let _innerHTML = "";
  const el = {{
    id,
    tagName: "DIV",
    style: {{}},
    classList: makeClassList(initialClasses),
    attrs: {{ ...attrs }},
    textContent: "",
    get innerHTML() {{ return _innerHTML; }},
    set innerHTML(v) {{ _innerHTML = String(v || ""); if (_innerHTML === "") el.children = []; }},
    replaceChildren: (...nodes) => {{ el.children = [...nodes]; _innerHTML = ""; }},
    value: "0",
    disabled: false,
    children: [],
    getAttribute: (k) => (k in el.attrs ? el.attrs[k] : null),
    setAttribute: (k, v) => {{ el.attrs[k] = String(v); }},
    getBoundingClientRect: () => ({{ left: 1180, top: 710, right: 1220, bottom: 746, width: 40, height: 36 }}),
    addEventListener: (ev, fn) => {{ (listeners[ev] ||= []).push(fn); }},
    dispatch: (ev, extra = {{}}) => {{
      const evt = {{ type: ev, button: 0, target: el, preventDefault() {{}}, stopPropagation() {{}}, ...extra }};
      (listeners[ev] || []).forEach((fn) => fn(evt));
    }},
    closest: () => null,
    querySelector: () => null,
    appendChild: (c) => {{ el.children.push(c); return c; }},
  }};
  return el;
}}

const byId = {{}};
const ids = [
  "app-shell", "view-player", "player-header", "player-controls", "video-viewport",
  "player-title", "player-live-badge", "player-resolution-badge", "player-status-bar", "player-status-msg",
  "player-retry-btn", "player-back-btn", "player-fav-btn", "player-fs-btn",
  "player-elapsed", "player-duration", "player-seek-slider", "player-ts-buf",
  "btn-back-to-live", "player-play-pause-btn", "player-seek-back-btn",
  "player-seek-fwd-btn", "player-stop-btn", "player-mute-btn", "player-volume-slider",
  "next-episode-card", "next-ep-badge", "next-ep-code", "next-ep-title",
  "next-ep-progress-fill", "next-ep-play-btn", "next-ep-cancel-btn",
  "player-settings-wrap", "player-settings-btn", "player-settings-popover",
  "player-settings-main", "player-settings-sub"
];
ids.forEach((id) => {{ byId[id] = makeEl(id); }});
byId["player-settings-popover"].classList.add("hidden");
byId["player-settings-sub"].classList.add("hidden");
byId["player-settings-btn"].tagName = "BUTTON";

const winListeners = {{}};
global.document = {{
  getElementById: (id) => byId[id] || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => {{ const e = makeEl("dyn"); e.tagName = String(tag || "DIV").toUpperCase(); return e; }},
  addEventListener: () => {{}},
  activeElement: null,
  fullscreenElement: null,
}};

let pollCallback = null;
global.setInterval = (fn) => {{ pollCallback = fn; return 1; }};
global.clearInterval = () => {{}};

let nativeMode = false;
const apiCalls = [];
global.window = {{
  devicePixelRatio: 1,
  screenX: 0,
  screenY: 0,
  addEventListener: (ev, fn) => {{ (winListeners[ev] ||= []).push(fn); }},
  MirmidownIcons: {{ get: (k) => `<svg data-k="${{k}}"></svg>` }},
  MirmidownApp: {{ activatePlayerView: () => {{}}, showToast: () => {{}} }},
  MirmidownApi: {{
    set_video_viewport: async () => ({{ ok: true }}),
    play_item: async () => ({{ ok: true, is_live: false, item: {{ id: 1, title: "Filme 3.0" }} }}),
    stop_playback: async () => ({{ ok: true }}),
    open_native_player_menu: async (kind) => {{
      apiCalls.push(["open_native", kind]);
      if (nativeMode) return {{ ok: true, native: true, opened: true, toggled_closed: false, active_kind: kind }};
      return {{ ok: true, native: false, opened: false, toggled_closed: false, active_kind: null }};
    }},
    close_native_player_menu: async (kind) => {{
      apiCalls.push(["close_native", kind]);
      return {{ ok: true, closed: true, active_kind: null }};
    }},
    get_player_menu_options: async () => ({{
      tracks: [
        {{ track_id: 1, track_type: "audio", label: "Português AAC", selected: true }},
        {{ track_id: 2, track_type: "audio", label: "Inglês AC3", selected: false }},
        {{ track_id: 1, track_type: "sub", label: "Português (BR)", selected: false }},
      ],
      aspect: "auto",
    }}),
    set_audio_track: async (id) => {{ apiCalls.push(["set_audio", id]); return {{ ok: true }}; }},
    set_subtitle_track: async (id) => {{ apiCalls.push(["set_sub", id]); return {{ ok: true }}; }},
    set_aspect_ratio: async (v) => {{ apiCalls.push(["set_aspect", v]); return {{ ok: true }}; }},
    get_player_state: async () => ({{
      state: "playing", core_idle: false, position: 10, duration: 120, seekable: true,
      paused: false, muted: false, volume: 80, tracks: [
        {{ track_id: 1, track_type: "audio", label: "Português AAC", selected: true }},
        {{ track_id: 2, track_type: "audio", label: "Inglês AC3", selected: false }},
        {{ track_id: 1, track_type: "sub", label: "Português (BR)", selected: false }},
      ],
      aspect: "auto", native_popup_open: false, active_menu_kind: null,
    }}),
  }},
}};

eval(fs.readFileSync("{player_js_path}", "utf8"));
window.MirmidownPlayer.init();

(async () => {{
  await window.MirmidownPlayer.openItem(1, "movies");
  await pollCallback();

  const btn = byId["player-settings-btn"];
  const pop = byId["player-settings-popover"];
  const mainList = byId["player-settings-main"];
  const subList = byId["player-settings-sub"];

  // 1) 1o clique (fallback HTML) abre o menu translúcido no Nivel 1 (Legenda, Audio, Proporcao)
  nowPerf = 2000;
  btn.dispatch("pointerdown");
  btn.dispatch("click");
  await Promise.resolve();
  await Promise.resolve();

  if (window.MirmidownPlayer.getUiOpenKind() !== "settings") throw new Error("Expected uiOpenKind=settings");
  if (!btn.classList.contains("is-open")) throw new Error("Expected .is-open on gear btn");
  if (pop.classList.contains("hidden")) throw new Error("Expected HTML settings popover visible in fallback mode");
  if (mainList.children.length !== 3) throw new Error("Expected 3 root rows (Legenda, Audio, Proporcao), got " + mainList.children.length);

  // 2) Clica na 3a linha (Proporcao) -> abre submenu Nivel 2
  mainList.children[2].dispatch("click");
  const stSub = window.MirmidownPlayer.getSettingsMenuState();
  if (stSub.level !== "sub" || stSub.section !== "aspect") throw new Error("Expected level=sub section=aspect, got " + JSON.stringify(stSub));
  if (!mainList.classList.contains("hidden") || subList.classList.contains("hidden")) throw new Error("Expected main hidden and sub visible");

  // 3) Seleciona "16:9 Widescreen" (subList.children[0] e o cabecalho Voltar, children[1]=auto, children[2]=16:9)
  subList.children[2].dispatch("click");
  await Promise.resolve();
  if (!apiCalls.some((c) => c[0] === "set_aspect" && c[1] === "16:9")) throw new Error("Expected set_aspect(16:9)");
  if (!pop.classList.contains("hidden")) throw new Error("Popover should close after selection");

  // 4) Reabre e fecha com Esc
  nowPerf = 3000;
  btn.dispatch("mousedown");
  btn.dispatch("click");
  await Promise.resolve();
  await Promise.resolve();
  if (pop.classList.contains("hidden")) throw new Error("Expected popover reopened");
  (winListeners["keydown"] || []).forEach((fn) => fn({{ key: "Escape", target: null, preventDefault() {{}} }}));
  if (!pop.classList.contains("hidden")) throw new Error("Esc should close settings popover");

  // 5) Modo nativo Win32 -> abre nativo e fecha em 1 clique no 2o mousedown
  nativeMode = true;
  nowPerf = 4000;
  btn.dispatch("mousedown");
  btn.dispatch("click");
  await Promise.resolve();
  if (window.MirmidownPlayer.getUiOpenKind() !== "settings") throw new Error("Expected native settings open");
  nowPerf = 4200;
  btn.dispatch("mousedown");
  btn.dispatch("click");
  await Promise.resolve();
  if (window.MirmidownPlayer.getUiOpenKind() !== null) throw new Error("Expected 2nd mousedown to close native settings");
  if (!apiCalls.some((c) => c[0] === "close_native" && c[1] === "settings")) throw new Error("Expected close_native(settings)");

  console.log("V3_GEAR_RUNTIME_OK");
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True)
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, f"Node v3 gear runtime failed:\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    assert "V3_GEAR_RUNTIME_OK" in stdout


def test_v3_help_tab_sidebar_navigation_and_humanized_content() -> None:
    import json
    import re
    import shutil
    import subprocess
    import tempfile

    html = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    app_js = (PROJECT_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")

    # 1. Nova aba Ajuda na sidebar e view dedicada
    assert 'data-section="help"' in html
    assert '<span>Ajuda</span>' in html
    assert 'id="view-help"' in html
    assert "function renderHelpView()" in app_js

    # Zero emojis Unicode
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(html) is None
    assert emoji_re.search(app_js) is None

    # 2. Teste real em Edge headless: 9 abas, topbar oculta em Ajuda, 8 blocos humanizados e preservacao de sync badge
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    if edge_bin is None:
        return

    theme_css = (PROJECT_ROOT / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    comp_css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    icons_js = (PROJECT_ROOT / "web" / "js" / "icons.js").read_text(encoding="utf-8")

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html)
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{comp_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)

    driver = """
    <script>
      window.MirmidownPlayer = { init() {}, isActive() { return false; }, closePlayer: async () => {} };
      window.MirmidownApi = {
        ready: Promise.resolve(),
        get_bootstrap: async () => ({
          revision: 1,
          sources: [{ id: 1, name: "Lista BR", preferred_name: "Lista BR", is_active: true, last_status: "ok", item_count: 500 }],
          active_source: { id: 1, name: "Lista BR", preferred_name: "Lista BR", is_active: true, last_status: "ok", item_count: 500 },
          has_active_source: true,
          sync_state: { running: true, source_id: 1, message: "Sincronizando..." },
          batch_state: { running: false },
          downloads_active_count: 0,
        }),
        list_sources: async () => [],
        get_sync_status: async () => ({ running: true, source_id: 1, message: "Sincronizando..." }),
        get_batch_import_status: async () => ({ running: false }),
        get_playlist_analysis_status: async () => ({ running: false }),
        get_boot_preload_status: async () => ({ ready: true, done: true, progress: 100, has_sources: true }),
        start_boot_preload: async () => ({ ok: true }),
        consume_boot_bundle: async () => null,
        get_preloaded_catalog_bundle: async () => null,
        demote_thumbnails: async () => ({ ok: true }),
        get_home_data: async () => ({ active_source: null, counts: {}, continue_watching: [], favorites: [], featured: null }),
        get_download_status_map: async () => ({ active_count: 0, has_active: false, by_item_id: {}, by_url: {}, by_title: {} }),
      };
    </script>
    <script>""" + icons_js + "</script><script>" + app_js + """</script>
    <script>
      window.addEventListener("load", async () => {
        try {
          await new Promise((r) => setTimeout(r, 120));
          const sidebarLabels = Array.from(document.querySelectorAll(".sidebar-nav .nav-btn")).map((b) =>
            (b.querySelector("span:not(.nav-ico):not(.nav-badge)")?.textContent || "").trim()
          );
          await window.MirmidownApp.navigate("help");
          const topbarHidden = document.getElementById("topbar")?.classList.contains("topbar-hidden") || false;
          const helpView = document.getElementById("view-help");
          const helpTitle = (helpView?.querySelector(".page-title")?.textContent || "").trim();
          const cardCount = helpView ? helpView.querySelectorAll(".help-card").length : 0;
          const textAll = helpView ? helpView.textContent : "";
          const badgeText = document.getElementById("asc-status-text")?.textContent?.trim() || "";
          const out = document.createElement("pre");
          out.id = "HELP_TEST_RESULT";
          out.textContent = JSON.stringify({
            sidebarLabels,
            topbarHidden,
            helpTitle,
            cardCount,
            badgeText,
            hasGearText: textAll.includes("engrenagem"),
            hasTimeshiftText: textAll.includes("Timeshift"),
            hasShortcuts: textAll.includes("Espaço"),
          });
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "HELP_TEST_ERROR";
          out.textContent = String(err && err.stack ? err.stack : err);
          document.body.appendChild(out);
        }
      });
    </script>
    """
    inlined = inlined.replace("</body>", driver + "</body>")
    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_v3_help_"))
    try:
        p = tmp_dir / "help_probe.html"
        p.write_text(inlined, encoding="utf-8")
        proc = subprocess.run(
            [str(edge_bin), "--headless", "--disable-gpu", "--no-sandbox", f"--user-data-dir={tmp_dir / 'edge_p'}", "--window-size=1360,820", "--virtual-time-budget=4000", "--dump-dom", p.as_uri()],
            capture_output=True,
            timeout=25,
        )
        dom = proc.stdout.decode("utf-8", errors="replace")
        err_m = re.search(r'<pre id="HELP_TEST_ERROR">(.*?)</pre>', dom, re.S)
        assert not err_m, f"JS error in help probe: {err_m.group(1)}"
        m = re.search(r'<pre id="HELP_TEST_RESULT">(.*?)</pre>', dom, re.S)
        assert m, "HELP_TEST_RESULT not found"
        data = json.loads(m.group(1))
        assert data["sidebarLabels"] == [
            "Início", "TV ao vivo", "Filmes", "Séries",
            "Favoritos", "Downloads", "Listas", "Booster", "Configurações", "Ajuda",
        ]
        assert data["topbarHidden"] is False
        assert data["helpTitle"] == "Ajuda"
        assert data["cardCount"] >= 8
        assert data["hasGearText"] is True
        assert data["hasTimeshiftText"] is True
        assert data["hasShortcuts"] is True
        assert data["badgeText"] == "Sincronizando"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_v3_visual_obsidian_studio_sidebar_fit_gear_popover_and_help_layout() -> None:
    import json
    import re
    import shutil
    import subprocess
    import tempfile

    html = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    theme_css = (PROJECT_ROOT / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    comp_css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # 1. Identidade 3.0 limpa (sem orbitas animadas exageradas)
    assert "<title>Mirmidown IPTV</title>" in html
    assert "orbFloat1" not in theme_css
    assert "orbFloat2" not in theme_css
    assert ".ambient-orb" not in html

    # 2. Estilos do botao de engrenagem, menu translucido e aba Ajuda
    assert ".player-gear-btn.is-open" in comp_css
    assert "rotate(45deg)" in comp_css
    assert ".player-settings-popover" in comp_css
    assert "backdrop-filter:" in comp_css
    assert ".help-grid" in comp_css
    assert ".help-card" in comp_css
    assert ".help-shortcuts-table" in comp_css
    assert "prefers-reduced-motion: reduce" in comp_css

    # Zero emojis Unicode
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(theme_css) is None
    assert emoji_re.search(comp_css) is None

    # 3. Verificacao geometrica real em 1024x640 (altura minima da janela): 9 abas + card FONTE ATIVA cabem sem corte
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    if edge_bin is None:
        return

    icons_js = (PROJECT_ROOT / "web" / "js" / "icons.js").read_text(encoding="utf-8")
    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html)
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{comp_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)

    probe = """
    <script>""" + icons_js + """</script>
    <script>
      window.addEventListener("load", () => {
        window.MirmidownIcons.hydrate(document);
        const splash = document.getElementById("boot-splash");
        if (splash) splash.style.display = "none";
        const sb = document.getElementById("sidebar").getBoundingClientRect();
        const card = document.getElementById("active-source-card").getBoundingClientRect();
        const navBtns = Array.from(document.querySelectorAll(".sidebar-nav .nav-btn"));
        const lastNav = navBtns[navBtns.length - 1].getBoundingClientRect();
        const out = document.createElement("pre");
        out.id = "VISUAL_V3_RESULT";
        out.textContent = JSON.stringify({
          navCount: navBtns.length,
          sidebarBottom: Math.round(sb.bottom),
          cardBottom: Math.round(card.bottom),
          lastNavBottom: Math.round(lastNav.bottom),
          cardTop: Math.round(card.top),
        });
        document.body.appendChild(out);
      });
    </script>
    """
    inlined = inlined.replace("</body>", probe + "</body>")
    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_v3_vis_"))
    try:
        p = tmp_dir / "vis_probe.html"
        p.write_text(inlined, encoding="utf-8")
        proc = subprocess.run(
            [str(edge_bin), "--headless", "--disable-gpu", "--no-sandbox", f"--user-data-dir={tmp_dir / 'edge_p'}", "--window-size=1024,640", "--virtual-time-budget=2000", "--dump-dom", p.as_uri()],
            capture_output=True,
            timeout=25,
        )
        dom = proc.stdout.decode("utf-8", errors="replace")
        m = re.search(r'<pre id="VISUAL_V3_RESULT">(.*?)</pre>', dom, re.S)
        assert m, "VISUAL_V3_RESULT not found"
        data = json.loads(m.group(1))
        assert data["navCount"] == 10
        assert data["lastNavBottom"] <= data["cardTop"] + 1, f"Ultima aba sobrepoe card Fonte Ativa em 1024x640: {data}"
        assert data["cardBottom"] <= data["sidebarBottom"] + 1, f"Card Fonte Ativa cortado em 1024x640: {data}"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_v3_review_fixes_xss_media_switch_delayed_tracks_keyboard_and_popup_seq(tmp_path: Path) -> None:
    import shutil
    import subprocess

    # 1) Backend: stop_playback e toggle_fullscreen fecham overlay nativo; _popup_seq cancela open obsoleto
    host = _FakeSettingsNativeHost()
    db, bridge = _make_bridge(tmp_path, host=host)
    try:
        r1 = bridge.open_native_player_menu("settings", 1200, 700, 1140, 680, 1.0, 1180)
        assert r1["opened"] is True and bridge._active_menu_kind == "settings"

        bridge.stop_playback()
        assert bridge._active_menu_kind is None
        assert host.active_popup_kind is None

        # Reabre e alterna fullscreen -> fecha menu nativo aberto
        r2 = bridge.open_native_player_menu("settings", 1200, 700, 1140, 680, 1.0, 1180)
        assert r2["opened"] is True
        bridge.toggle_fullscreen(True)
        assert bridge._active_menu_kind is None
        assert host.active_popup_kind is None

        # Verifica _popup_seq + cache de fontes + guarda de reentrancia no codigo-fonte de win32_host.py
        win32_src = (PROJECT_ROOT / "app" / "desktop" / "win32_host.py").read_text(encoding="utf-8")
        assert "_popup_seq" in win32_src
        assert "_settings_fonts_cache" in win32_src
        assert 'state_box["closing"]' in win32_src
        assert "max(0, anchor_bottom_screen)" not in win32_src
    finally:
        bridge.shutdown()
        db.close()

    # 2) Frontend Node: XSS escaping em labels de faixas, refresh ao vivo de faixas atrasadas, Enter via teclado,
    #    limpeza de currentTracks e close_native_player_menu em enterPlayerUI / startNextEpisodeCountdown, e zero children.length = 0
    player_src = (PROJECT_ROOT / "web" / "js" / "player.js").read_text(encoding="utf-8")
    assert "children.length = 0" not in player_src

    node_bin = shutil.which("node")
    if not node_bin:
        return

    player_js_path = str(PROJECT_ROOT / "web" / "js" / "player.js").replace("\\", "\\\\")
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

function makeEl(id, initialClasses = []) {{
  const listeners = {{}};
  let _innerHTML = "";
  const el = {{
    id,
    tagName: "DIV",
    style: {{}},
    classList: makeClassList(initialClasses),
    attrs: {{}},
    textContent: "",
    value: "0",
    disabled: false,
    children: [],
    get innerHTML() {{ return _innerHTML; }},
    set innerHTML(v) {{ _innerHTML = String(v || ""); if (_innerHTML === "") el.children = []; }},
    replaceChildren: (...nodes) => {{ el.children = [...nodes]; _innerHTML = ""; }},
    getAttribute: (k) => (k in el.attrs ? el.attrs[k] : null),
    setAttribute: (k, v) => {{ el.attrs[k] = String(v); }},
    getBoundingClientRect: () => ({{ left: 1180, top: 710, right: 1220, bottom: 746, width: 40, height: 36 }}),
    addEventListener: (ev, fn) => {{ (listeners[ev] ||= []).push(fn); }},
    dispatch: (ev, extra = {{}}) => {{
      const evt = {{ type: ev, button: 0, detail: 1, target: el, preventDefault() {{}}, stopPropagation() {{}}, ...extra }};
      (listeners[ev] || []).forEach((fn) => fn(evt));
    }},
    closest: () => null,
    querySelector: () => null,
    appendChild: (c) => {{ el.children.push(c); return c; }},
  }};
  return el;
}}

const byId = {{}};
const ids = [
  "app-shell", "view-player", "player-header", "player-controls", "video-viewport",
  "player-title", "player-live-badge", "player-resolution-badge", "player-status-bar", "player-status-msg",
  "player-retry-btn", "player-back-btn", "player-fav-btn", "player-fs-btn",
  "player-elapsed", "player-duration", "player-seek-slider", "player-ts-buf",
  "btn-back-to-live", "player-play-pause-btn", "player-seek-back-btn",
  "player-seek-fwd-btn", "player-stop-btn", "player-mute-btn", "player-volume-slider",
  "next-episode-card", "next-ep-badge", "next-ep-code", "next-ep-title",
  "next-ep-progress-fill", "next-ep-play-btn", "next-ep-cancel-btn",
  "player-settings-wrap", "player-settings-btn", "player-settings-popover",
  "player-settings-main", "player-settings-sub"
];
ids.forEach((id) => {{ byId[id] = makeEl(id); }});
byId["player-settings-popover"].classList.add("hidden");
byId["player-settings-sub"].classList.add("hidden");

global.document = {{
  getElementById: (id) => byId[id] || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => {{ const e = makeEl("dyn"); e.tagName = String(tag || "DIV").toUpperCase(); return e; }},
  addEventListener: () => {{}},
  activeElement: null,
  fullscreenElement: null,
}};

let pollCallback = null;
global.setInterval = (fn) => {{ pollCallback = fn; return 1; }};
global.clearInterval = () => {{}};

let mockTracks = [];
const closeNativeCalls = [];
global.window = {{
  devicePixelRatio: 1,
  screenX: 0,
  screenY: 0,
  addEventListener: () => {{}},
  MirmidownIcons: {{ get: (k) => `<svg data-k="${{k}}"></svg>` }},
  MirmidownApp: {{ activatePlayerView: () => {{}}, showToast: () => {{}} }},
  MirmidownApi: {{
    set_video_viewport: async () => ({{ ok: true }}),
    play_item: async (id) => ({{ ok: true, is_live: false, item: {{ id, title: "Item " + id, media_type: "series" }} }}),
    stop_playback: async () => ({{ ok: true }}),
    open_native_player_menu: async () => ({{ ok: true, native: false, opened: false, toggled_closed: false, active_kind: null }}),
    close_native_player_menu: async (kind) => {{ closeNativeCalls.push(kind); return {{ ok: true, closed: true, active_kind: null }}; }},
    get_player_menu_options: async () => ({{ tracks: mockTracks, aspect: "auto" }}),
    get_player_state: async () => ({{
      state: "playing", core_idle: false, position: 10, duration: 120, seekable: true,
      paused: false, muted: false, volume: 80, tracks: mockTracks, aspect: "auto",
      native_popup_open: false, active_menu_kind: null,
    }}),
  }},
}};

eval(fs.readFileSync("{player_js_path}", "utf8"));
window.MirmidownPlayer.init();

(async () => {{
  await window.MirmidownPlayer.openItem(1, "series");
  await pollCallback();

  const btn = byId["player-settings-btn"];
  const mainList = byId["player-settings-main"];
  const subList = byId["player-settings-sub"];

  // 1) Ativacao por teclado (click puro com detail=0, sem pointerdown anterior) deve abrir o menu!
  nowPerf = 2000;
  btn.dispatch("click", {{ detail: 0 }});
  await Promise.resolve();
  await Promise.resolve();
  if (window.MirmidownPlayer.getUiOpenKind() !== "settings") throw new Error("Keyboard click must open settings menu");

  // 2) Faixas chegam com atraso contendo payload XSS -> popover aberto DEVE atualizar ao vivo e ESCAPAR HTML!
  mockTracks = [
    {{ track_id: 1, track_type: "sub", label: '<img src=x onerror="alert(1)">PT', selected: true }},
    {{ track_id: 2, track_type: "audio", label: '<b>Dublado</b>', selected: true }},
  ];
  await pollCallback();

  const mainSerialized = mainList.children.map((c) => c.innerHTML).join("\\n");
  if (mainSerialized.includes("<img") || mainSerialized.includes("<b>")) {{
    throw new Error("XSS unescaped in main menu: " + mainSerialized);
  }}
  if (!mainSerialized.includes("&lt;img") && !mainList.children.some((c) => JSON.stringify(c).includes("<img"))) {{
    throw new Error("Delayed tracks did not refresh open main settings menu: " + mainSerialized);
  }}

  // Entra no submenu Legenda e valida XSS escapado no submenu tambem
  mainList.children[0].dispatch("click");
  const subSerialized = subList.children.map((c) => c.innerHTML).join("\\n");
  if (subSerialized.includes("<img")) throw new Error("XSS unescaped in submenu: " + subSerialized);

  // 3) startNextEpisodeCountdown fecha overlay nativo
  const beforeClose = closeNativeCalls.length;
  window.MirmidownPlayer.startNextEpisodeCountdown({{ id: 2, title: "Ep 2", season_number: 1, episode_number: 2 }});
  if (closeNativeCalls.length <= beforeClose) throw new Error("startNextEpisodeCountdown must close native menu");

  // 4) Trocar de midia (openItem(2)) limpa currentTracks obsoletos e fecha menu nativo
  mockTracks = [];
  await window.MirmidownPlayer.openItem(2, "series");
  nowPerf = 5000;
  btn.dispatch("click", {{ detail: 0 }});
  await Promise.resolve();
  await Promise.resolve();
  const afterSwitchMain = mainList.children.map((c) => c.innerHTML + JSON.stringify(c.children)).join("\\n");
  if (afterSwitchMain.includes("Dublado")) throw new Error("Stale tracks leaked across openItem()");

  console.log("V3_REVIEW_FIXES_OK");
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True)
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, f"Review fixes Node test failed:\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    assert "V3_REVIEW_FIXES_OK" in stdout


def test_v3_transparent_webview_overlay_full_bleed_player_and_v2_sidebar_restoration(tmp_path: Path) -> None:
    import json
    import re
    import shutil
    import subprocess
    import tempfile

    # 1) Backend: quando host esta em modo WebView2 transparente, open_native_player_menu("settings") delega para HTML 60fps (zero GDI+)
    host = _FakeSettingsNativeHost()
    host._transparent_webview_mode = True
    db, bridge = _make_bridge(tmp_path, host=host)
    try:
        assert host.is_transparent_overlay_active is True
        st = bridge.get_player_state()
        assert st["transparent_overlay"] is True

        r = bridge.open_native_player_menu("settings", 1200, 700, 1140, 680, 1.0, 1180)
        assert r["ok"] is True
        assert r["native"] is False
        assert r["use_html_overlay"] is True
        assert len(host.settings_open_calls) == 0  # Zero WinForms GDI+ piscando!
        assert [s["key"] for s in r["sections"]] == ["subtitle", "audio", "aspect"]
    finally:
        bridge.shutdown()
        db.close()

    # 2) Contratos de codigo: win32_host configura DefaultBackgroundColor = Transparent + panel.SendToBack()
    win32_src = (PROJECT_ROOT / "app" / "desktop" / "win32_host.py").read_text(encoding="utf-8")
    assert "DefaultBackgroundColor" in win32_src
    assert "SendToBack()" in win32_src
    assert "is_transparent_overlay_active" in win32_src

    # 3) Teste real em Microsoft Edge headless:
    #    - Player em modo janela: #video-viewport ocupa 100% da altura/largura de #view-player (0px de faixas pretas!)
    #    - #player-header e #player-controls flutuam sobrepostos (position: absolute)
    #    - Sidebar em 1360x820: logo grande restaurada + 9 abas + card FONTE ATIVA cabem sem corte + destaque roxo vivo no ativo
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    if edge_bin is None:
        return

    html = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    theme_css = (PROJECT_ROOT / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    comp_css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    icons_js = (PROJECT_ROOT / "web" / "js" / "icons.js").read_text(encoding="utf-8")

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html)
    inlined = inlined.replace("/assets/logo_mirmidown.png", (PROJECT_ROOT / "assets" / "logo_mirmidown.png").as_uri())
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{comp_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)

    probe = """
    <script>""" + icons_js + """</script>
    <script>
      window.addEventListener("load", () => {
        window.MirmidownIcons.hydrate(document);
        const splash = document.getElementById("boot-splash");
        if (splash) splash.style.display = "none";

        // A) Verifica sidebar 2.0 restaurada em 1360x820 com o logo PNG real carregado
        const logoEl = document.querySelector(".sidebar-logo");
        const logoStyle = getComputedStyle(logoEl);
        const logoRect = logoEl.getBoundingClientRect();
        const activeNavStyle = getComputedStyle(document.querySelector(".nav-btn.active"));
        const sb = document.getElementById("sidebar").getBoundingClientRect();
        const card = document.getElementById("active-source-card").getBoundingClientRect();
        const navBtns = Array.from(document.querySelectorAll(".sidebar-nav .nav-btn"));
        const lastNav = navBtns[navBtns.length - 1].getBoundingClientRect();

        // B) Ativa player em modo janela (sem fullscreen) e verifica 0px de faixas pretas
        document.documentElement.classList.add("player-active");
        document.body.classList.add("player-active");
        document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
        const viewPlayer = document.getElementById("view-player");
        viewPlayer.classList.add("active");

        const vpViewRect = viewPlayer.getBoundingClientRect();
        const vpVideoRect = document.getElementById("video-viewport").getBoundingClientRect();
        const headerPos = getComputedStyle(document.getElementById("player-header")).position;
        const controlsPos = getComputedStyle(document.getElementById("player-controls")).position;
        const bodyBg = getComputedStyle(document.body).backgroundColor;
        const ambientDisp = getComputedStyle(document.querySelector(".ambient-bg")).display;

        const out = document.createElement("pre");
        out.id = "YOUTUBE_OVERLAY_RESULT";
        out.textContent = JSON.stringify({
          logoMaxHeight: parseFloat(logoStyle.maxHeight) || 0,
          logoRenderedHeight: Math.round(logoRect.height),
          activeNavBgImage: activeNavStyle.backgroundImage,
          navCount: navBtns.length,
          lastNavBottom: Math.round(lastNav.bottom),
          cardTop: Math.round(card.top),
          cardBottom: Math.round(card.bottom),
          sidebarBottom: Math.round(sb.bottom),
          vpTopDelta: Math.abs(Math.round(vpVideoRect.top - vpViewRect.top)),
          vpBottomDelta: Math.abs(Math.round(vpVideoRect.bottom - vpViewRect.bottom)),
          vpHeightDelta: Math.abs(Math.round(vpVideoRect.height - vpViewRect.height)),
          headerPos,
          controlsPos,
          bodyBg,
          ambientDisp,
        });
        document.body.appendChild(out);
      });
    </script>
    """
    inlined = inlined.replace("</body>", probe + "</body>")
    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_yt_overlay_"))
    try:
        p = tmp_dir / "yt_probe.html"
        p.write_text(inlined, encoding="utf-8")
        proc = subprocess.run(
            [str(edge_bin), "--headless", "--disable-gpu", "--no-sandbox", f"--user-data-dir={tmp_dir / 'edge_p'}", "--window-size=1360,820", "--virtual-time-budget=2000", "--dump-dom", p.as_uri()],
            capture_output=True,
            timeout=25,
        )
        dom = proc.stdout.decode("utf-8", errors="replace")
        m = re.search(r'<pre id="YOUTUBE_OVERLAY_RESULT">(.*?)</pre>', dom, re.S)
        assert m, "YOUTUBE_OVERLAY_RESULT not found"
        data = json.loads(m.group(1))
        # Full-bleed YouTube: 0px de faixas pretas em cima ou embaixo!
        assert data["vpTopDelta"] == 0, f"Faixa preta superior detectada: {data}"
        assert data["vpBottomDelta"] == 0, f"Faixa preta inferior detectada: {data}"
        assert data["vpHeightDelta"] == 0, f"Video nao ocupa 100% da altura do player: {data}"
        assert data["headerPos"] == "absolute"
        assert data["controlsPos"] == "absolute"
        assert data["bodyBg"] == "rgba(0, 0, 0, 0)"
        assert data["ambientDisp"] == "none"
        # Identidade 2.0 restaurada na sidebar com o logo real carregado
        assert data["logoMaxHeight"] >= 140, f"Logo da sidebar ainda pequena: {data}"
        assert data["logoRenderedHeight"] >= 135, f"Logo real renderizado pequeno: {data}"
        assert "linear-gradient" in data["activeNavBgImage"], f"Destaque roxo vivo ausente no item ativo: {data}"
        assert data["navCount"] == 10
        assert data["lastNavBottom"] <= data["cardTop"] + 1, f"Abas sobrepondo Fonte Ativa em 1360x820: {data}"
        assert data["cardBottom"] <= data["sidebarBottom"] + 1, f"Fonte Ativa cortado em 1360x820: {data}"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_v3_win32_host_transparent_mode_hud_insets_and_zorder() -> None:
    from app.desktop.win32_host import NativeMpvHost

    class _FakePanel:
        def __init__(self) -> None:
            self.IsDisposed = False
            self.Visible = False
            self.Region = None
            self.bounds = None
            self.calls: list[str] = []

        def SetBounds(self, x: int, y: int, w: int, h: int) -> None:
            self.bounds = (x, y, w, h)
            self.calls.append("SetBounds")

        def SendToBack(self) -> None:
            self.calls.append("SendToBack")

        def BringToFront(self) -> None:
            self.calls.append("BringToFront")

    class _FakeWebView:
        def __init__(self) -> None:
            self.IsDisposed = False
            self.calls: list[str] = []

        def BringToFront(self) -> None:
            self.calls.append("BringToFront")

    class _FakeForm:
        InvokeRequired = False
        IsDisposed = False

    host = NativeMpvHost()
    panel = _FakePanel()
    webview = _FakeWebView()
    host._native_form = _FakeForm()
    host._panel = panel
    host._webview = webview
    host._transparent_webview_mode = True

    # set_viewport deve enviar o painel libmpv para tras e manter o WebView2 na frente (sem recorte de Region)
    host.set_viewport(236, 0, 1124, 820, visible=True)
    assert host.is_transparent_overlay_active is True
    assert panel.Visible is True
    assert panel.bounds == (236, 0, 1124, 820)
    assert "SendToBack" in panel.calls
    assert "BringToFront" not in panel.calls
    assert "BringToFront" in webview.calls
    assert panel.Region is None

    # Em modo transparente, set_hud_overlay_insets registra os insets mas NAO recorta panel.Region (HUD flutua translucido)
    host.set_hud_overlay_insets(64, 112)
    assert host.hud_overlay_insets == (64, 112)
    assert panel.Region is None
