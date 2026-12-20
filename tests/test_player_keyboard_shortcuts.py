"""Testes unitarios e de runtime (Node.js) para os atalhos de teclado unificados do player."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PLAYER_JS = PROJECT_ROOT / "web" / "js" / "player.js"


def test_player_has_single_unified_keydown_listener() -> None:
    src = PLAYER_JS.read_text(encoding="utf-8")
    assert src.count('addEventListener("keydown"') == 1
    for snippet in (
        'e.key === "ArrowUp"',
        'e.key === "w"',
        'e.key === "W"',
        'e.key === "ArrowDown"',
        'e.key === "s"',
        'e.key === "S"',
        'e.key === "ArrowLeft"',
        'e.key === "a"',
        'e.key === "A"',
        'e.key === "ArrowRight"',
        'e.key === "d"',
        'e.key === "D"',
        'e.code === "Space"',
        'e.key === "m"',
        'e.key === "M"',
        "isContentEditable",
        "e.preventDefault()",
    ):
        assert snippet in src, f"Trecho esperado ausente em player.js: {snippet}"


def test_player_keyboard_shortcuts_runtime_node() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None, "Node.js nao encontrado para testar web/js/player.js."

    player_js_path = str(PLAYER_JS).replace("\\", "\\\\")
    script = rf"""
const fs = require("fs");
const assert = require("assert");

let nowPerf = 1000;
global.performance = {{ now: () => nowPerf }};
global.requestAnimationFrame = (cb) => {{ cb(); return 1; }};
global.ResizeObserver = class {{ observe() {{}} disconnect() {{}} }};
global.setTimeout = () => 1;
global.clearTimeout = () => {{}};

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
  return {{
    id,
    tagName,
    value: id === "player-volume-slider" ? "80" : "0",
    textContent: "",
    innerHTML: "",
    title: "",
    disabled: false,
    isContentEditable: false,
    classList: makeClassList(),
    style: {{
      setProperty: (k, v) => {{ styleProps[k] = v; }},
      getPropertyValue: (k) => styleProps[k] || "",
    }},
    setAttribute: (k, v) => {{ attrs[k] = String(v); }},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    addEventListener: (ev, fn) => {{ (listeners[ev] = listeners[ev] || []).push(fn); }},
    getBoundingClientRect: () => ({{ left: 0, top: 0, width: 1280, height: 720 }}),
    closest: () => null,
    appendChild: () => {{}},
    replaceChildren: () => {{}},
  }};
}}

const byId = {{}};
[
  "app-shell", "view-player", "player-header", "player-controls", "video-viewport",
  "player-title", "player-live-badge", "player-resolution-badge", "player-status-bar",
  "player-status-msg", "player-retry-btn", "player-back-btn", "player-fav-btn",
  "player-fs-btn", "player-elapsed", "player-duration", "player-seek-slider",
  "player-ts-buf", "btn-back-to-live", "player-play-pause-btn", "player-seek-back-btn",
  "player-seek-fwd-btn", "player-stop-btn", "player-mute-btn", "player-volume-slider",
  "next-episode-card", "next-ep-badge", "next-ep-code", "next-ep-title",
  "next-ep-progress-fill", "next-ep-play-btn", "next-ep-cancel-btn",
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
const keydownListeners = [];
global.setInterval = (fn) => {{ pollCallback = fn; return 1; }};
global.clearInterval = () => {{}};

const calls = {{
  setVolume: [],
  seekRelative: [],
  togglePause: 0,
  toggleMute: 0,
  toggleFullscreen: 0,
}};

let mockState = {{
  state: "playing",
  core_idle: false,
  is_live: false,
  media_kind: "vod",
  seekable: true,
  timeshift_enabled: true,
  timeshift_start: 0,
  timeshift_end: 0,
  position: 120,
  duration: 600,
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
  addEventListener: (ev, fn) => {{
    if (ev === "keydown") keydownListeners.push(fn);
  }},
  MirmidownIcons: {{ get: () => "" }},
  MirmidownApp: {{ activatePlayerView: () => {{}}, showToast: () => {{}}, navigate: () => {{}} }},
  MirmidownApi: {{
    set_video_viewport: async () => ({{ ok: true }}),
    play_item: async () => ({{
      ok: true,
      is_live: mockState.is_live,
      item: {{ id: 1, title: "Filme Teste", media_type: mockState.is_live ? "live" : "movie" }},
    }}),
    set_volume: async (vol) => {{
      calls.setVolume.push(vol);
      mockState.volume = vol;
      return {{ ok: true, volume: vol }};
    }},
    seek_relative: async (delta) => {{
      calls.seekRelative.push(delta);
      mockState.position = Math.max(0, mockState.position + delta);
      return {{ ok: true, seekable: true, position: mockState.position }};
    }},
    toggle_pause: async () => {{
      calls.togglePause += 1;
      mockState.paused = !mockState.paused;
      return {{ ok: true, paused: mockState.paused }};
    }},
    toggle_mute: async () => {{
      calls.toggleMute += 1;
      mockState.muted = !mockState.muted;
      return {{ ok: true, muted: mockState.muted }};
    }},
    toggle_fullscreen: async () => {{
      calls.toggleFullscreen += 1;
      return {{ ok: true, fullscreen: true }};
    }},
    get_player_state: async () => ({{ ...mockState }}),
  }},
}};

eval(fs.readFileSync("{player_js_path}", "utf8"));
window.MirmidownPlayer.init();

assert.strictEqual(keydownListeners.length, 1, "Deve haver apenas 1 listener keydown");
const fireKey = async (opts) => {{
  let prevented = false;
  await keydownListeners[0]({{
    key: opts.key || "",
    code: opts.code || "",
    ctrlKey: Boolean(opts.ctrlKey),
    altKey: Boolean(opts.altKey),
    metaKey: Boolean(opts.metaKey),
    target: opts.target || null,
    preventDefault: () => {{ prevented = true; }},
  }});
  return prevented;
}};

(async () => {{
  // 0. Player inativo -> ignora tudo
  assert.strictEqual(await fireKey({{ key: "w" }}), false);
  assert.strictEqual(calls.setVolume.length, 0);

  // 1. VOD ativo
  await window.MirmidownPlayer.openItem(1, "movies");
  await pollCallback();

  // W / w / ArrowUp -> +5% ate clamp em 100
  assert.strictEqual(await fireKey({{ key: "w" }}), true);
  assert.strictEqual(await fireKey({{ key: "W" }}), true);
  assert.strictEqual(await fireKey({{ key: "ArrowUp" }}), true);
  assert.strictEqual(await fireKey({{ key: "ArrowUp" }}), true);
  assert.strictEqual(await fireKey({{ key: "ArrowUp" }}), true);
  assert.deepStrictEqual(calls.setVolume, [85, 90, 95, 100, 100]);
  assert.strictEqual(byId["player-volume-slider"].value, "100");

  // S / s / ArrowDown -> -5%
  calls.setVolume.length = 0;
  assert.strictEqual(await fireKey({{ key: "s" }}), true);
  assert.strictEqual(await fireKey({{ key: "S" }}), true);
  assert.strictEqual(await fireKey({{ key: "ArrowDown" }}), true);
  assert.deepStrictEqual(calls.setVolume, [95, 90, 85]);
  assert.strictEqual(byId["player-volume-slider"].value, "85");

  // Clamp inferior em 0
  mockState.volume = 2;
  await pollCallback();
  calls.setVolume.length = 0;
  assert.strictEqual(await fireKey({{ key: "ArrowDown" }}), true);
  assert.strictEqual(await fireKey({{ key: "s" }}), true);
  assert.deepStrictEqual(calls.setVolume, [0, 0]);
  assert.strictEqual(byId["player-volume-slider"].value, "0");

  // A / a / ArrowLeft -> -10s; D / d / ArrowRight -> +10s
  assert.strictEqual(await fireKey({{ key: "a" }}), true);
  assert.strictEqual(await fireKey({{ key: "A" }}), true);
  assert.strictEqual(await fireKey({{ key: "ArrowLeft" }}), true);
  assert.strictEqual(await fireKey({{ key: "d" }}), true);
  assert.strictEqual(await fireKey({{ key: "D" }}), true);
  assert.strictEqual(await fireKey({{ key: "ArrowRight" }}), true);
  assert.deepStrictEqual(calls.seekRelative, [-10, -10, -10, 10, 10, 10]);

  // Space -> Play / Pause
  assert.strictEqual(await fireKey({{ code: "Space", key: " " }}), true);
  assert.strictEqual(await fireKey({{ code: "Space", key: " " }}), true);
  assert.strictEqual(calls.togglePause, 2);

  // M / m -> Mute / Unmute
  assert.strictEqual(await fireKey({{ key: "m" }}), true);
  assert.strictEqual(await fireKey({{ key: "M" }}), true);
  assert.strictEqual(calls.toggleMute, 2);

  // 2. Campos editaveis (INPUT, TEXTAREA, SELECT, contentEditable) e activeElement INPUT -> ignorados
  calls.setVolume.length = 0;
  calls.seekRelative.length = 0;
  calls.togglePause = 0;
  calls.toggleMute = 0;

  const editableTargets = [
    {{ tagName: "INPUT", isContentEditable: false }},
    {{ tagName: "TEXTAREA", isContentEditable: false }},
    {{ tagName: "SELECT", isContentEditable: false }},
    {{ tagName: "DIV", isContentEditable: true }},
  ];
  const allKeys = [
    {{ key: "w" }}, {{ key: "W" }}, {{ key: "ArrowUp" }},
    {{ key: "s" }}, {{ key: "S" }}, {{ key: "ArrowDown" }},
    {{ key: "a" }}, {{ key: "A" }}, {{ key: "ArrowLeft" }},
    {{ key: "d" }}, {{ key: "D" }}, {{ key: "ArrowRight" }},
    {{ code: "Space", key: " " }}, {{ key: "m" }}, {{ key: "M" }},
  ];
  for (const target of editableTargets) {{
    for (const k of allKeys) {{
      assert.strictEqual(await fireKey({{ ...k, target }}), false);
    }}
  }}
  // Tambem respeita document.activeElement em INPUT mesmo se e.target for null/div
  document.activeElement = {{ tagName: "INPUT", isContentEditable: false }};
  for (const k of allKeys) {{
    assert.strictEqual(await fireKey({{ ...k, target: null }}), false);
  }}
  document.activeElement = null;
  assert.strictEqual(calls.setVolume.length, 0);
  assert.strictEqual(calls.seekRelative.length, 0);
  assert.strictEqual(calls.togglePause, 0);
  assert.strictEqual(calls.toggleMute, 0);

  // Modificadores (Ctrl/Alt/Meta) -> ignorados
  assert.strictEqual(await fireKey({{ key: "w", ctrlKey: true }}), false);
  assert.strictEqual(await fireKey({{ key: "a", altKey: true }}), false);
  assert.strictEqual(await fireKey({{ key: "m", metaKey: true }}), false);
  assert.strictEqual(calls.setVolume.length, 0);
  assert.strictEqual(calls.seekRelative.length, 0);
  assert.strictEqual(calls.toggleMute, 0);

  // 3. Ao vivo / Timeshift: D/ArrowRight bloqueado no limite ao vivo; A ativa timeshift e entao D avanca
  mockState.is_live = true;
  mockState.media_kind = "live";
  mockState.seekable = true;
  mockState.timeshift_enabled = true;
  mockState.timeshift_start = 0;
  mockState.position = 120;
  mockState.timeshift_end = 150;
  await window.MirmidownPlayer.openItem(2, "live");
  await pollCallback();
  calls.seekRelative.length = 0;

  assert.strictEqual(await fireKey({{ key: "d" }}), true);
  assert.strictEqual(await fireKey({{ key: "ArrowRight" }}), true);
  assert.deepStrictEqual(calls.seekRelative, []);

  nowPerf = 10000;
  assert.strictEqual(await fireKey({{ key: "a" }}), true);
  assert.strictEqual(window.MirmidownPlayer.isLiveManualTimeshift(), true);
  assert.deepStrictEqual(calls.seekRelative, [-10]);
  await pollCallback();
  assert.strictEqual(await fireKey({{ key: "d" }}), true);
  assert.strictEqual(calls.seekRelative.length >= 1, true);

  console.log("KEYBOARD_SHORTCUTS_OK");
}})().catch((err) => {{
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
}});
"""
    proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, f"Falha no teste Node de atalhos:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "KEYBOARD_SHORTCUTS_OK" in proc.stdout
