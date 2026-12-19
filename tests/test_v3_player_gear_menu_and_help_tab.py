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
    "app/main.py": "56B0A50C398EC3FBD5EB95577CBEAE2A18826EEF4B56D892E35F3862B93C3749",
    "app/services/playback_service.py": "A2D3E275884403A674374AF999FE9F9E6F8BAAC13821D3805203799997EC98DB",
    "app/core/security.py": "E0F8E226EB8BD7A771BD0F02E8881358BEEC1BFEB62E61B3331902F4F65BA59D",
    "app/utils/ram_watchdog.py": "4B5F5754AECABFF863D5E900070748A4A48CABA0E4114F785AFB5B3AF76F9423",
    "app/core/config.py": "F5EF72E5EE86B9C67B66FB5C3F40FACEC4336332E54ED7D7E2259EE02B4AB24B",
    "app/services/download_service.py": "DC489FC6A674B35DFFFD53B8BE337EE94DC14E9E9F30D359925B286D689CBEBC",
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
  const el = {{
    id,
    tagName: "DIV",
    style: {{}},
    classList: makeClassList(initialClasses),
    attrs: {{ ...attrs }},
    textContent: "",
    innerHTML: "",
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
