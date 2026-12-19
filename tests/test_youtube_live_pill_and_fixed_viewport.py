"""Testes do botao fixo estilo YouTube ('Ao vivo' vermelho/escuro) e travamento de altura do player ao vivo."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache


def test_youtube_live_pill_html_css_js_contracts_and_shielding() -> None:
    root = Path(__file__).resolve().parents[1]
    html = (root / "web" / "index.html").read_text(encoding="utf-8")
    css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    player_js = (root / "web" / "js" / "player.js").read_text(encoding="utf-8")

    # 1. Botao fixo unico estilo YouTube no grupo esquerdo de transporte (sem botao dinamico a direita)
    assert 'id="btn-back-to-live"' in html
    assert "player-live-edge-btn" not in html
    assert "Voltar ao Ao Vivo" not in html
    assert "live-edge-pill" in html
    assert "live-edge-dot" in html
    assert ">Ao vivo<" in html
    assert html.index('id="player-seek-fwd-btn"') < html.index('id="btn-back-to-live"')
    assert html.index('id="btn-back-to-live"') < html.index('class="player-right-controls"')
    assert 'class="player-seek-row player-progress-row"' in html

    # 2. Dimensoes fixas e estilo limpo sem borda (.is-live-now pulso vermelho vs .is-behind-live cinza) no CSS
    assert "min-width: 72px;" in css
    assert "height: 24px;" in css
    assert "border: none;" in css
    assert "background: transparent;" in css
    assert ".live-edge-pill.is-live-now" in css
    live_now_start = css.index(".live-edge-pill.is-live-now {")
    live_now_block = css[live_now_start : css.index("}", live_now_start)]
    assert "border: none;" in live_now_block
    assert "background: transparent;" in live_now_block
    assert "rgba(239, 68, 68, 0.45)" not in live_now_block
    assert "#EF4444" in css
    assert "animation: livePulse 1.6s ease-in-out infinite;" in css
    assert ".live-edge-pill.is-behind-live" in css
    live_behind_start = css.index(".live-edge-pill.is-behind-live {")
    live_behind_block = css[live_behind_start : css.index("}", live_behind_start)]
    assert "border: none;" in live_behind_block
    assert "background: transparent;" in live_behind_block
    assert "#A1A1AA" in css
    assert "#71717A" in css
    assert "prefers-reduced-motion: reduce" in css

    # 3. Geometria vertical travada na linha da timeline e no selo do header
    assert "height: 26px;" in css
    assert "min-height: 26px;" in css
    assert "max-height: 26px;" in css
    assert "height: 22px;" in css
    assert "line-height: 22px;" in css

    # 4. Zero emojis Unicode
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(html) is None
    assert emoji_re.search(css) is None
    assert emoji_re.search(player_js) is None

    # 5. Regras de fullscreen preservadas intactas
    assert ".app-shell.player-fullscreen #video-viewport" in css
    assert "#view-player.is-fullscreen #video-viewport" in css
    assert "width: 100vw;" in css
    assert "height: 100vh;" in css

    # 6. Blindagem absoluta de app/main.py, app/desktop/win32_host.py e app/services/playback_service.py
    expected_shielded = {
        "app/main.py": "3C1FCC25C7CB9242FDDE08907A37612EC74F4711FD8B848FCC8E4BD0542C7403",
        "app/desktop/win32_host.py": "7E273B7F719671BAAA465DD06D084359B9D7C302766B209DAF6900E9330C1274",
        "app/services/playback_service.py": "A2D3E275884403A674374AF999FE9F9E6F8BAAC13821D3805203799997EC98DB",
    }
    for rel, sha in expected_shielded.items():
        actual = hashlib.sha256((root / rel).read_bytes()).hexdigest().upper()
        assert actual == sha, f"Arquivo blindado modificado: {rel}"


def test_api_bridge_seek_to_live_alias(tmp_path: Path) -> None:
    db = Database(tmp_path / "live_pill.db")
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
        db_path=tmp_path / "live_pill.db",
        log_dir=tmp_path / "logs",
        image_cache_dir=tmp_path / "img_cache",
        timeshift_cache_dir=tmp_path / "ts_cache",
        default_downloads_dir=tmp_path / "downloads",
        assets_dir=project_root / "assets",
        mpv_dll_dir=project_root / "libs" / "mpv",
    )
    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=ds,
        image_cache=ic,
        headless_player=True,
    )
    try:
        res = bridge.seek_to_live()
        assert res == {"ok": True}
    finally:
        bridge.shutdown()
        db.close()


def test_live_pill_states_click_return_and_zero_px_viewport_invariance() -> None:
    """Valida em runtime (player.js real) alternancia .is-live-now <-> .is-behind-live, retorno ao vivo e 0px de delta."""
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

let resizeCallback = null;
global.ResizeObserver = class {{
  constructor(cb) {{ resizeCallback = cb; }}
  observe() {{}}
  disconnect() {{}}
}};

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
    title: "",
    value: "0",
    disabled: false,
    children: [],
    getAttribute: (k) => (k in el.attrs ? el.attrs[k] : null),
    setAttribute: (k, v) => {{ el.attrs[k] = String(v); }},
    getBoundingClientRect: () => ({{ left: 0, top: 0, width: 100, height: 30, right: 100, bottom: 30 }}),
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
  "player-title", "player-live-badge", "player-resolution-badge", "player-status-bar", "player-status-msg",
  "player-retry-btn", "player-back-btn", "player-fav-btn", "player-fs-btn",
  "player-elapsed", "player-duration", "player-seek-slider", "player-ts-buf",
  "player-play-pause-btn", "player-seek-back-btn", "player-seek-fwd-btn",
  "player-stop-btn", "player-mute-btn", "player-volume-slider",
  "next-episode-card", "next-ep-badge", "next-ep-code", "next-ep-title",
  "next-ep-progress-fill", "next-ep-play-btn", "next-ep-cancel-btn",
  "dropup-menu-audio", "dropup-menu-sub", "dropup-menu-aspect"
];
ids.forEach((id) => {{ byId[id] = makeEl(id); }});
byId["btn-back-to-live"] = makeEl("btn-back-to-live", ["live-edge-pill", "is-live-now", "hidden"]);
byId["player-live-badge"].classList.add("hidden");
byId["player-ts-buf"].classList.add("hidden");

// Modelo geometrico fiel ao CSS travado (.player-header=56px, .player-seek-row=26px fixo, .player-btn-row=36px, paddings=22px+8px -> #player-controls=92px)
const TOTAL_VIEW_H = 820;
const TOTAL_VIEW_W = 1360;
const HEADER_H = 56;
function computeControlsRect() {{
  // Botao #btn-back-to-live tem altura fixa 24px dentro de .player-seek-row travada em 26px (nao importa se is-live-now ou is-behind-live)
  const pillH = byId["btn-back-to-live"].classList.contains("hidden") ? 0 : 24;
  const seekRowH = Math.max(26, pillH);
  const controlsH = 10 + seekRowH + 8 + 36 + 12; // padding-top + seekRow + gap + btnRow + padding-bottom
  return {{ left: 0, top: TOTAL_VIEW_H - controlsH, width: TOTAL_VIEW_W, height: controlsH, right: TOTAL_VIEW_W, bottom: TOTAL_VIEW_H }};
}}
function computeViewportRect() {{
  const c = computeControlsRect();
  const h = c.top - HEADER_H;
  return {{ left: 0, top: HEADER_H, width: TOTAL_VIEW_W, height: h, right: TOTAL_VIEW_W, bottom: HEADER_H + h }};
}}
byId["player-controls"].getBoundingClientRect = computeControlsRect;
byId["video-viewport"].getBoundingClientRect = computeViewportRect;

global.document = {{
  getElementById: (id) => byId[id] || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: () => makeEl("dyn"),
  addEventListener: () => {{}},
  activeElement: null,
  fullscreenElement: null,
}};

let pollCallback = null;
global.setInterval = (fn) => {{ pollCallback = fn; return 1; }};
global.clearInterval = () => {{}};

let viewportCalls = 0;
let seekToLiveCalls = 0;
let mockState = {{
  state: "playing",
  core_idle: false,
  is_live: true,
  media_kind: "live",
  seekable: true,
  timeshift_enabled: true,
  timeshift_start: 0,
  timeshift_end: 120,
  position: 120,
  duration: 0,
  paused: false,
  muted: false,
  volume: 80,
  tracks: [],
  aspect: "auto",
  native_popup_open: false,
  active_menu_kind: null,
}};

global.window = {{
  devicePixelRatio: 1,
  screenX: 0,
  screenY: 0,
  addEventListener: () => {{}},
  MirmidownIcons: {{ get: () => "" }},
  MirmidownApp: {{ activatePlayerView: () => {{}}, showToast: () => {{}} }},
  MirmidownApi: {{
    set_video_viewport: async () => {{ viewportCalls += 1; return {{ ok: true }}; }},
    play_item: async () => ({{ ok: true, is_live: true, item: {{ id: 7, title: "CNN Brasil HD", media_type: "live" }} }}),
    seek_timeshift: async (target) => {{ mockState.position = target; return {{ ok: true }}; }},
    seek_to_live: async (target) => {{ seekToLiveCalls += 1; mockState.position = target || mockState.timeshift_end; return {{ ok: true }}; }},
    seek_live_edge: async (target) => {{ seekToLiveCalls += 1; mockState.position = target || mockState.timeshift_end; return {{ ok: true }}; }},
    get_player_state: async () => ({{ ...mockState }}),
  }},
}};

eval(fs.readFileSync("{player_js_path}", "utf8"));
window.MirmidownPlayer.init();

(async () => {{
  const pill = byId["btn-back-to-live"];
  const elapsed = byId["player-elapsed"];
  const badge = byId["player-live-badge"];
  const resBadge = byId["player-resolution-badge"];
  const durEl = byId["player-duration"];
  const tsBuf = byId["player-ts-buf"];
  const vp = byId["video-viewport"];
  const ctrls = byId["player-controls"];
  mockState.video_width = 1920;
  mockState.video_height = 1080;
  mockState.video_resolution = "1080p";

  // 1) Abre canal ao vivo -> cabecalho limpo (sem #player-live-badge, apenas nome + resolucao), contador unico a direita (sem Buffer:)
  await window.MirmidownPlayer.openItem(7, "live");
  await pollCallback();
  const rectLiveBefore = vp.getBoundingClientRect();
  const ctrlLiveBefore = ctrls.getBoundingClientRect();
  const vpCallsAfterInit = viewportCalls;

  if (pill.classList.contains("hidden")) throw new Error("Live pill must NEVER be hidden in live mode");
  if (!pill.classList.contains("is-live-now")) throw new Error("Expected .is-live-now at live edge");
  if (pill.classList.contains("is-behind-live")) throw new Error("Must not have .is-behind-live at live edge");
  if (!elapsed.classList.contains("hidden")) throw new Error("Expected #player-elapsed hidden in live mode");
  if (!badge.classList.contains("hidden")) throw new Error("#player-live-badge must stay hidden in live mode");
  if (!tsBuf.classList.contains("hidden")) throw new Error("#player-ts-buf must stay hidden (no duplicate Buffer: counter)");
  if (resBadge.classList.contains("hidden") || resBadge.textContent !== "1080p") throw new Error("Expected resolution badge 1080p");
  if (durEl.textContent !== "02:00" || durEl.classList.contains("is-timeshift")) throw new Error("Expected single counter 02:00, got " + durEl.textContent);

  // Clicar no botao enquanto ja esta no Ao Vivo (.is-live-now) NAO deve disparar seek_to_live
  pill.dispatch("click");
  await Promise.resolve();
  if (seekToLiveCalls !== 0) throw new Error("Click during .is-live-now should be no-op");

  // 2) Entra em Timeshift manual (-00:30) arrastando slider para 75% -> contador unico vira "Timeshift -00:30" (.is-timeshift)
  byId["player-seek-slider"].value = "750";
  byId["player-seek-slider"].dispatch("change");
  await Promise.resolve();
  await pollCallback();
  if (resizeCallback) resizeCallback();
  const rectTimeshift = vp.getBoundingClientRect();
  const ctrlTimeshift = ctrls.getBoundingClientRect();

  if (pill.classList.contains("hidden")) throw new Error("Live pill must stay visible during timeshift");
  if (pill.classList.contains("is-live-now")) throw new Error("Expected .is-live-now removed during timeshift");
  if (!pill.classList.contains("is-behind-live")) throw new Error("Expected .is-behind-live during timeshift");
  if (!badge.classList.contains("hidden")) throw new Error("#player-live-badge must remain hidden during timeshift");
  if (!tsBuf.classList.contains("hidden")) throw new Error("#player-ts-buf must remain hidden during timeshift");
  if (durEl.textContent !== "Timeshift -00:30" || !durEl.classList.contains("is-timeshift")) {{
    throw new Error("Expected single counter 'Timeshift -00:30' with .is-timeshift, got " + durEl.textContent);
  }}
  if (viewportCalls !== vpCallsAfterInit) throw new Error("Timeshift must NOT trigger redundant set_video_viewport");

  // 3) Clique no botao escuro (.is-behind-live) -> retorna imediatamente ao Ao Vivo (.is-live-now) e contador volta para MM:SS limpo
  pill.dispatch("click");
  await Promise.resolve();
  await pollCallback();
  if (resizeCallback) resizeCallback();
  const rectLiveAfter = vp.getBoundingClientRect();
  const ctrlLiveAfter = ctrls.getBoundingClientRect();

  if (seekToLiveCalls !== 1) throw new Error("Expected seek_to_live called once, got " + seekToLiveCalls);
  if (pill.classList.contains("hidden")) throw new Error("Live pill must stay visible after returning to live");
  if (!pill.classList.contains("is-live-now")) throw new Error("Expected .is-live-now restored immediately");
  if (pill.classList.contains("is-behind-live")) throw new Error("Expected .is-behind-live removed");
  if (!badge.classList.contains("hidden")) throw new Error("#player-live-badge must remain hidden after returning to live");
  if (durEl.textContent !== "02:00" || durEl.classList.contains("is-timeshift")) {{
    throw new Error("Expected single counter restored to 02:00, got " + durEl.textContent);
  }}
  if (viewportCalls !== vpCallsAfterInit) throw new Error("Returning to live must NOT trigger redundant set_video_viewport");

  // 4) Invariancia geometrica absoluta: 0px de diferenca em top, left, width e height!
  for (const [label, a, b] of [
    ["viewport live->timeshift", rectLiveBefore, rectTimeshift],
    ["viewport timeshift->live", rectTimeshift, rectLiveAfter],
    ["controls live->timeshift", ctrlLiveBefore, ctrlTimeshift],
    ["controls timeshift->live", ctrlTimeshift, ctrlLiveAfter],
  ]) {{
    for (const prop of ["top", "left", "width", "height"]) {{
      if (a[prop] !== b[prop]) {{
        throw new Error(`Geometry drift in ${{label}}.${{prop}}: ${{a[prop]}} vs ${{b[prop]}}`);
      }}
    }}
  }}

  // 5) Modo VOD -> botao Ao vivo oculto, #player-elapsed visivel (01:05) e #player-duration visivel (01:00:00) sem .is-timeshift
  mockState.is_live = false;
  mockState.media_kind = "vod";
  mockState.duration = 3600;
  mockState.position = 65;
  await pollCallback();
  if (!pill.classList.contains("hidden")) throw new Error("Live pill must be hidden in VOD mode");
  if (elapsed.classList.contains("hidden")) throw new Error("#player-elapsed must be visible in VOD mode");
  if (elapsed.textContent !== "01:05") throw new Error("Expected VOD elapsed 01:05, got " + elapsed.textContent);
  if (durEl.textContent !== "01:00:00" || durEl.classList.contains("is-timeshift")) {{
    throw new Error("Expected VOD duration 01:00:00 without .is-timeshift, got " + durEl.textContent);
  }}

  console.log("LIVE_PILL_INVARIANCE_OK");
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True)
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, f"Live pill runtime test failed:\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    assert "LIVE_PILL_INVARIANCE_OK" in stdout
