"""Testes de contrato e runtime (Node.js) para o spinner circular minimalista de buffering com debounce de 1s."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
INDEX_HTML = PROJECT_ROOT / "web" / "index.html"
COMPONENTS_CSS = PROJECT_ROOT / "web" / "styles" / "components.css"
PLAYER_JS = PROJECT_ROOT / "web" / "js" / "player.js"


def test_buffering_banner_removed_and_minimalist_spinner_contracts() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    css = COMPONENTS_CSS.read_text(encoding="utf-8")
    js = PLAYER_JS.read_text(encoding="utf-8")

    # Faixa horizontal "Carregando buffer..." removida completamente
    assert "Carregando buffer..." not in js
    assert "Carregando buffer..." not in html

    # Elemento minimalista centralizado sem texto visivel nem emojis
    m = re.search(
        r'<div\s+[^>]*id="player-buffer-spinner"[^>]*>(.*?)</div>',
        html,
        re.S,
    )
    assert m is not None, "#player-buffer-spinner ausente em web/index.html"
    inner_html = m.group(1)
    assert 'class="player-buffer-ring"' in inner_html
    inner_text = re.sub(r"<[^>]+>", "", inner_html).strip()
    assert inner_text == "", f"Spinner nao deve conter texto visivel, encontrado: {inner_text!r}"

    # Estilos discretos sem barra/caixa e com anel giratorio
    spinner_block = css[css.index(".player-buffer-spinner {") : css.index(".player-buffer-spinner.hidden")]
    assert "background: transparent;" in spinner_block
    assert "pointer-events: none;" in spinner_block
    assert "position: absolute;" in spinner_block
    ring_block = css[css.index(".player-buffer-ring {") : css.index("}", css.index(".player-buffer-ring {")) + 1]
    assert "border-radius: 50%;" in ring_block
    assert "animation: spin" in ring_block
    assert "#player-buffer-spinner" in css

    # Debounce de 1000ms no player.js
    assert "const BUFFER_SPINNER_DEBOUNCE_MS = 1000;" in js
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(html) is None
    assert emoji_re.search(js) is None


def test_player_buffer_spinner_debounce_runtime_node() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None, "Node.js nao encontrado para testar web/js/player.js."

    player_js_path = str(PLAYER_JS).replace("\\", "\\\\")
    script = rf"""
const fs = require("fs");
const assert = require("assert");

let nowMs = 1000;
let nextTimerId = 1;
const timers = new Map();

global.performance = {{ now: () => nowMs }};
global.requestAnimationFrame = (cb) => {{ cb(); return 1; }};
global.ResizeObserver = class {{ observe() {{}} disconnect() {{}} }};
global.setTimeout = (fn, delay = 0) => {{
  const id = nextTimerId++;
  timers.set(id, {{ fn, runAt: nowMs + Math.max(0, Number(delay) || 0) }});
  return id;
}};
global.clearTimeout = (id) => {{
  timers.delete(id);
}};
global.setInterval = (fn) => {{ pollCallback = fn; return 1; }};
global.clearInterval = () => {{}};

function advanceTime(ms) {{
  const target = nowMs + ms;
  while (true) {{
    let earliestId = null;
    let earliest = null;
    for (const [id, info] of timers.entries()) {{
      if (info.runAt <= target && (!earliest || info.runAt < earliest.runAt)) {{
        earliestId = id;
        earliest = info;
      }}
    }}
    if (earliestId === null) break;
    nowMs = earliest.runAt;
    timers.delete(earliestId);
    earliest.fn();
  }}
  nowMs = target;
}}

function makeClassList() {{
  const s = new Set();
  return {{
    add: (...cs) => cs.forEach((c) => s.add(c)),
    remove: (...cs) => cs.forEach((c) => s.delete(c)),
    toggle: (c, force) => {{
      if (force === undefined) {{
        if (s.has(c)) {{ s.delete(c); return false; }}
        s.add(c); return true;
      }}
      if (force) s.add(c); else s.delete(c);
      return Boolean(force);
    }},
    contains: (c) => s.has(c),
  }};
}}

function makeEl(id, tagName = "DIV") {{
  const listeners = {{}};
  const attrs = {{}};
  const styleProps = {{}};
  const cl = makeClassList();
  if (id === "player-buffer-spinner" || id === "player-status-bar") {{
    cl.add("hidden");
  }}
  return {{
    id,
    tagName,
    value: id === "player-volume-slider" ? "80" : "0",
    textContent: "",
    innerHTML: "",
    title: "",
    disabled: false,
    isContentEditable: false,
    classList: cl,
    style: {{
      setProperty: (k, v) => {{ styleProps[k] = v; }},
      getPropertyValue: (k) => styleProps[k] || "",
    }},
    setAttribute: (k, v) => {{ attrs[k] = String(v); }},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    addEventListener: (ev, fn) => {{ (listeners[ev] = listeners[ev] || []).push(fn); }},
    dispatch: (ev) => {{ (listeners[ev] || []).forEach((fn) => fn({{ preventDefault() {{}}, stopPropagation() {{}} }})); }},
    getBoundingClientRect: () => ({{ left: 0, top: 0, width: 1280, height: 720 }}),
    closest: () => null,
    appendChild: () => {{}},
    replaceChildren: () => {{}},
  }};
}}

const byId = {{}};
[
  "app-shell", "view-player", "player-header", "player-controls", "video-viewport",
  "player-buffer-spinner", "player-title", "player-live-badge", "player-resolution-badge",
  "player-status-bar", "player-status-msg", "player-retry-btn", "player-back-btn",
  "player-fav-btn", "player-fs-btn", "player-elapsed", "player-duration",
  "player-seek-slider", "player-ts-buf", "btn-back-to-live", "player-play-pause-btn",
  "player-seek-back-btn", "player-seek-fwd-btn", "player-stop-btn", "player-mute-btn",
  "player-volume-slider", "next-episode-card", "next-ep-badge", "next-ep-code",
  "next-ep-title", "next-ep-progress-fill", "next-ep-play-btn", "next-ep-cancel-btn",
  "player-settings-wrap", "player-settings-btn", "player-settings-popover",
  "player-settings-main", "player-settings-sub", "mini-player-shell", "mini-player-bar",
  "mini-player-title", "mini-player-live-dot", "mini-player-play-btn",
  "mini-player-expand-btn", "mini-player-close-btn", "mini-player-video-slot",
].forEach((id) => {{
  byId[id] = makeEl(id, id === "player-volume-slider" || id === "player-seek-slider" ? "INPUT" : "DIV");
}});

global.document = {{
  documentElement: makeEl("html", "HTML"),
  body: makeEl("body", "BODY"),
  getElementById: (id) => byId[id] || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => makeEl("dyn", String(tag || "DIV").toUpperCase()),
  addEventListener: () => {{}},
  activeElement: null,
  fullscreenElement: null,
}};

let pollCallback = null;
let mockState = {{
  state: "playing",
  core_idle: false,
  is_live: true,
  media_kind: "live",
  seekable: true,
  timeshift_enabled: true,
  timeshift_start: 0,
  timeshift_end: 30,
  position: 10,
  duration: 0,
  paused: false,
  paused_for_cache: false,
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
  MirmidownApp: {{ activatePlayerView: () => {{}}, showToast: () => {{}}, navigate: () => {{}} }},
  MirmidownApi: {{
    set_video_viewport: async () => ({{ ok: true }}),
    set_mini_player_mode: async () => ({{ ok: true }}),
    stop_playback: async () => ({{ ok: true }}),
    play_item: async (id) => ({{
      ok: true,
      is_live: true,
      item: {{ id, title: `Canal ${{id}}`, media_type: "live" }},
    }}),
    toggle_pause: async () => {{
      mockState.paused = !mockState.paused;
      return {{ ok: true, paused: mockState.paused }};
    }},
    get_player_state: async () => ({{ ...mockState }}),
  }},
}};

eval(fs.readFileSync("{player_js_path}", "utf8"));
window.MirmidownPlayer.init();

(async () => {{
  const spinner = byId["player-buffer-spinner"];
  const statusBar = byId["player-status-bar"];

  await window.MirmidownPlayer.openItem(1, "live");
  await pollCallback();
  assert.strictEqual(spinner.classList.contains("hidden"), true);
  assert.strictEqual(statusBar.classList.contains("hidden"), true);

  // 1) Micro-buffering (< 1000ms): nunca exibe spinner nem barra de texto
  mockState.state = "buffering";
  await pollCallback();
  for (const step of [250, 250, 250]) {{
    advanceTime(step);
    await pollCallback();
    assert.strictEqual(spinner.classList.contains("hidden"), true, "Nao pode aparecer antes de 1000ms");
    assert.strictEqual(statusBar.classList.contains("hidden"), true, "Barra horizontal nao deve aparecer em buffering");
  }}
  // Volta a tocar aos 800ms -> cancela timer pendente
  advanceTime(50);
  mockState.state = "playing";
  await pollCallback();
  advanceTime(1500);
  assert.strictEqual(spinner.classList.contains("hidden"), true, "Timer deve ser cancelado ao retomar reproducao");

  // 2) Buffering prolongado (>= 1000ms): invisivel em 999ms, visivel em 1000ms
  mockState.state = "buffering";
  await pollCallback();
  advanceTime(999);
  assert.strictEqual(spinner.classList.contains("hidden"), true, "Ainda oculto em 999ms");
  advanceTime(1);
  assert.strictEqual(spinner.classList.contains("hidden"), false, "Visivel em 1000ms");
  assert.strictEqual(statusBar.classList.contains("hidden"), true, "Barra horizontal permanece oculta");

  // Retomar reproducao -> esconde imediatamente
  mockState.state = "playing";
  await pollCallback();
  assert.strictEqual(spinner.classList.contains("hidden"), true, "Deve ocultar imediatamente ao retomar");

  // 3) paused_for_cache: true tambem respeita debounce de 1000ms
  mockState.paused_for_cache = true;
  await pollCallback();
  advanceTime(999);
  assert.strictEqual(spinner.classList.contains("hidden"), true);
  advanceTime(1);
  assert.strictEqual(spinner.classList.contains("hidden"), false);
  mockState.paused_for_cache = false;
  await pollCallback();
  assert.strictEqual(spinner.classList.contains("hidden"), true);

  // 4) Oculta imediatamente ao pausar (tanto pendente quanto visivel)
  mockState.state = "buffering";
  await pollCallback();
  advanceTime(1000);
  assert.strictEqual(spinner.classList.contains("hidden"), false);
  mockState.paused = true;
  await pollCallback();
  assert.strictEqual(spinner.classList.contains("hidden"), true, "Deve ocultar imediatamente ao pausar");

  // 5) Oculta imediatamente ao trocar de canal
  mockState.paused = false;
  mockState.state = "buffering";
  await pollCallback();
  advanceTime(1000);
  assert.strictEqual(spinner.classList.contains("hidden"), false);
  await window.MirmidownPlayer.openItem(2, "live");
  assert.strictEqual(spinner.classList.contains("hidden"), true, "Deve ocultar imediatamente ao trocar de canal");

  // 6) Oculta imediatamente ao entrar no Mini Player
  mockState.state = "buffering";
  await pollCallback();
  advanceTime(1000);
  assert.strictEqual(spinner.classList.contains("hidden"), false);
  await window.MirmidownPlayer.enterMiniPlayer();
  assert.strictEqual(spinner.classList.contains("hidden"), true, "Deve ocultar ao entrar no Mini Player");
  await window.MirmidownPlayer.expandFromMiniPlayer();

  // 7) Oculta imediatamente ao fechar o player
  mockState.state = "buffering";
  await pollCallback();
  advanceTime(1000);
  assert.strictEqual(spinner.classList.contains("hidden"), false);
  await window.MirmidownPlayer.closePlayer(false);
  assert.strictEqual(spinner.classList.contains("hidden"), true, "Deve ocultar imediatamente ao fechar o player");

  // 8) Reconexao e erro continuam usando #player-status-bar
  mockState.state = "playing";
  await window.MirmidownPlayer.openItem(3, "live");
  mockState.state = "reconnecting";
  await pollCallback();
  assert.strictEqual(statusBar.classList.contains("hidden"), false);
  assert.strictEqual(byId["player-status-msg"].textContent, "Reconectando stream...");
  assert.strictEqual(spinner.classList.contains("hidden"), true);

  console.log("BUFFER_SPINNER_DEBOUNCE_OK");
}})().catch((err) => {{
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
}});
"""
    proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, f"Falha no teste Node de debounce:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "BUFFER_SPINNER_DEBOUNCE_OK" in proc.stdout
