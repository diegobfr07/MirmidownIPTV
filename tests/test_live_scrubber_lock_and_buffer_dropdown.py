"""Testes da trava da bolinha em 100% no player ao vivo (estilo YouTube) e do dropdown de buffer (0s, 10s, 30s, 60s)."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from app.core.config import (
    ALLOWED_BUFFER_PRESETS,
    DEFAULT_BUFFER_SECS,
    AppPaths,
    normalize_buffer_secs,
)
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.playback_service import PlaybackEngine
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache


def _make_bridge(tmp_path: Path, db_name: str = "buffer_presets.db"):
    db = Database(tmp_path / db_name)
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
        db_path=tmp_path / db_name,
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
    return db, bridge


def test_buffer_presets_dropdown_contracts_zero_number_input_and_shielding() -> None:
    root = Path(__file__).resolve().parents[1]
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")
    html = (root / "web" / "index.html").read_text(encoding="utf-8")
    css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # 1. Dropdown de presets (0, 10, 30, 60) no lugar de <input id="pref-cache" type="number">
    assert 'id="pref-cache" type="number"' not in app_js
    assert 'id="pref-cache" type="number"' not in html
    assert '<label for="pref-cache">Buffer em memória (segundos)</label>' in app_js
    assert '<select id="pref-cache" class="select-native">' in app_js
    assert '0s — Tempo real (sem pré-buffer)' in app_js
    assert '10s — Baixa latência' in app_js
    assert '30s — Equilibrado (Recomendado)' in app_js
    assert '60s — 1 minuto (Conexão instável)' in app_js

    # 2. Presets oficiais e mapeamento de valores legados
    assert ALLOWED_BUFFER_PRESETS == (0, 10, 30, 60)
    assert DEFAULT_BUFFER_SECS == 30
    assert normalize_buffer_secs(0) == 0
    assert normalize_buffer_secs("0") == 0
    assert normalize_buffer_secs(10) == 10
    assert normalize_buffer_secs(30) == 30
    assert normalize_buffer_secs(60) == 60
    assert normalize_buffer_secs(5) == 10
    assert normalize_buffer_secs(20) == 30
    assert normalize_buffer_secs(-3) == 0
    assert normalize_buffer_secs(120) == 60
    assert normalize_buffer_secs("invalido") == 30

    # 3. Estilo da barra de progresso roxa + bolinha branca + zero emojis
    assert "--progress-pct" in css
    assert ".seek-slider::-webkit-slider-thumb" in css
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(app_js) is None
    assert emoji_re.search(css) is None

    # 4. Blindagem absoluta de app/main.py e app/desktop/win32_host.py
    expected_shielded = {
        "app/main.py": "56B0A50C398EC3FBD5EB95577CBEAE2A18826EEF4B56D892E35F3862B93C3749",
        "app/desktop/win32_host.py": "7ECC6A53532E17386594081C586DD16261AADF07331E55191B181E74457F9345",
    }
    for rel, sha in expected_shielded.items():
        actual = hashlib.sha256((root / rel).read_bytes()).hexdigest().upper()
        assert actual == sha, f"Arquivo blindado modificado: {rel}"


def test_buffer_zero_persists_across_restart_and_configures_mpv_without_prebuffer(tmp_path: Path) -> None:
    # 1) Salva 0s e verifica retorno imediato
    db1, bridge1 = _make_bridge(tmp_path)
    try:
        res = bridge1.save_settings(
            {
                "hwdec": "auto-safe",
                "default_aspect_ratio": "auto",
                "reconnect_max_attempts": 3,
                "cache_secs": 0,
                "timeshift_enabled": True,
                "timeshift_max_disk_mb": 4096,
            }
        )
        assert res["ok"] is True
        assert res["settings"]["cache_secs"] == 0
    finally:
        bridge1.shutdown()
        db1.close()

    # 2) Simula reinicializacao completa do app lendo o mesmo banco SQLite -> DEVE continuar 0 (nunca voltar para 5!)
    db2, bridge2 = _make_bridge(tmp_path)
    try:
        reloaded = bridge2.get_settings()
        assert reloaded["cache_secs"] == 0
        assert bridge2._engine is not None
        assert bridge2._engine._cache_secs == 0

        # Testa perfil real de cache do libmpv com cache_secs == 0 (cache-pause-initial=False, cache-pause-wait=0, cache="yes")
        fake_player: dict[str, Any] = {}
        bridge2._engine._apply_stream_cache_profile(fake_player, is_live=True)
        assert fake_player["cache"] == "yes"
        assert fake_player["cache-pause-initial"] is False
        assert fake_player["cache-pause-wait"] == 0
        assert fake_player["demuxer-readahead-secs"] == 1

        # Testa atualizacao para 60s
        res60 = bridge2.save_settings(
            {
                "hwdec": "auto-safe",
                "default_aspect_ratio": "auto",
                "reconnect_max_attempts": 3,
                "cache_secs": 60,
                "timeshift_enabled": True,
                "timeshift_max_disk_mb": 4096,
            }
        )
        assert res60["settings"]["cache_secs"] == 60
        assert bridge2._engine._cache_secs == 60
        fake_player2: dict[str, Any] = {}
        bridge2._engine._apply_stream_cache_profile(fake_player2, is_live=True)
        assert fake_player2["cache-pause-initial"] is True
        assert fake_player2["cache-pause-wait"] == 1
        assert fake_player2["demuxer-readahead-secs"] == 60.0
    finally:
        bridge2.shutdown()
        db2.close()


def test_live_scrubber_locks_at_100_percent_disables_plus10_and_rolls_back_on_pause_or_rewind() -> None:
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

function makeEl(id, initialClasses = []) {{
  const listeners = {{}};
  const styleProps = {{}};
  const el = {{
    id,
    tagName: "DIV",
    style: {{
      setProperty: (k, v) => {{ styleProps[k] = String(v); }},
      getPropertyValue: (k) => styleProps[k] || "",
    }},
    classList: makeClassList(initialClasses),
    attrs: {{}},
    textContent: "",
    innerHTML: "",
    title: "",
    value: "0",
    disabled: false,
    children: [],
    getAttribute: (k) => (k in el.attrs ? el.attrs[k] : null),
    setAttribute: (k, v) => {{ el.attrs[k] = String(v); }},
    getBoundingClientRect: () => ({{ left: 0, top: 0, width: 1100, height: 463, right: 1100, bottom: 463 }}),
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
let keydownHandler = null;
global.setInterval = (fn) => {{ pollCallback = fn; return 1; }};
global.clearInterval = () => {{}};

let relativeSeekCalls = [];
let seekTimeshiftCalls = [];
let seekToLiveCalls = [];
let mockState = {{
  state: "playing",
  core_idle: false,
  is_live: true,
  media_kind: "live",
  seekable: true,
  timeshift_enabled: true,
  timeshift_start: 0,
  timeshift_end: 30,
  position: 0,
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
  addEventListener: (ev, fn) => {{ if (ev === "keydown") keydownHandler = fn; }},
  MirmidownIcons: {{ get: () => "" }},
  MirmidownApp: {{ activatePlayerView: () => {{}}, showToast: () => {{}} }},
  MirmidownApi: {{
    set_video_viewport: async () => ({{ ok: true }}),
    play_item: async () => ({{ ok: true, is_live: true, item: {{ id: 9, title: "Globo HD", media_type: "live" }} }}),
    seek_relative: async (delta) => {{
      relativeSeekCalls.push(delta);
      mockState.position = Math.max(0, Math.min(mockState.timeshift_end, mockState.position + delta));
      return {{ ok: true, seekable: true, position: mockState.position }};
    }},
    seek_timeshift: async (target) => {{
      seekTimeshiftCalls.push(target);
      mockState.position = target;
      return {{ ok: true }};
    }},
    toggle_pause: async () => {{
      mockState.paused = !mockState.paused;
      return {{ ok: true, paused: mockState.paused }};
    }},
    seek_to_live: async (anchorTarget) => {{
      seekToLiveCalls.push(anchorTarget);
      mockState.paused = false;
      mockState.position = typeof anchorTarget === "number" && anchorTarget > 0 ? anchorTarget : mockState.position;
      return {{ ok: true }};
    }},
    get_player_state: async () => ({{ ...mockState }}),
  }},
}};

eval(fs.readFileSync("{player_js_path}", "utf8"));
window.MirmidownPlayer.init();

(async () => {{
  const slider = byId["player-seek-slider"];
  const fwdBtn = byId["player-seek-fwd-btn"];
  const backBtn = byId["player-seek-back-btn"];
  const pauseBtn = byId["player-play-pause-btn"];
  const pill = byId["btn-back-to-live"];
  const badge = byId["player-live-badge"];
  const durEl = byId["player-duration"];
  const tsBuf = byId["player-ts-buf"];

  await window.MirmidownPlayer.openItem(9, "live");

  // 1) Canal ao vivo com buffer de protecao de 15s e 30s a frente desde t=0s ate t=120s:
  //    liveManualTimeshift=false, bolinha 100% estatica (sem andar/quicar), #player-live-badge e #player-ts-buf ocultos, contador unico MM:SS, +10s DESABILITADO
  for (const [pos, aheadBuf, expectedLbl] of [[0, 15, "00:00"], [3, 15, "00:03"], [15, 15, "00:15"], [15, 30, "00:15"], [43, 30, "00:43"], [90, 30, "01:30"], [120, 30, "02:00"]]) {{
    mockState.position = pos;
    mockState.timeshift_end = pos + aheadBuf;
    await pollCallback();
    if (window.MirmidownPlayer.isLiveManualTimeshift() !== false) {{
      throw new Error(`liveManualTimeshift must stay false at pos=${{pos}} buf=${{aheadBuf}}`);
    }}
    if (slider.value !== "1000" || slider.style.getPropertyValue("--progress-pct") !== "100%") {{
      throw new Error(`Expected static 100% at pos=${{pos}} buf=${{aheadBuf}}, got val=${{slider.value}}`);
    }}
    if (!badge.classList.contains("hidden")) {{
      throw new Error("#player-live-badge must stay hidden in live mode");
    }}
    if (!tsBuf.classList.contains("hidden")) {{
      throw new Error("#player-ts-buf must stay hidden (no duplicate Buffer: label)");
    }}
    if (durEl.textContent !== expectedLbl || durEl.classList.contains("is-timeshift")) {{
      throw new Error(`Expected single counter ${{expectedLbl}}, got ${{durEl.textContent}}`);
    }}
    if (!pill.classList.contains("is-live-now") || pill.classList.contains("is-behind-live")) {{
      throw new Error("Live pill must NOT blink to .is-behind-live due to ahead buffer");
    }}
    if (!fwdBtn.disabled || fwdBtn.getAttribute("aria-disabled") !== "true") {{
      throw new Error("+10s MUST stay disabled at live edge even with 30s ahead buffer");
    }}
  }}

  // Tentar pressionar +10s ou ArrowRight no limite ao vivo (com 30s de pre-buffer a frente) -> IGNORADO!
  fwdBtn.dispatch("click");
  await keydownHandler({{ key: "ArrowRight", code: "ArrowRight", target: null, preventDefault() {{}} }});
  if (relativeSeekCalls.length !== 0) {{
    throw new Error("Forward seek at live edge must NOT invade ahead protection buffer");
  }}

  // 2) Recuar -10s duas vezes (120 -> 110 -> 100) com 30s de pre-buffer (timeshift_end=150):
  //    ativa liveManualTimeshift=true ancorado em 120 (NAO em 150!), contador unico mostra "Timeshift -00:20" (.is-timeshift)
  nowPerf = 10000;
  backBtn.dispatch("click");
  await Promise.resolve();
  backBtn.dispatch("click");
  await Promise.resolve();
  await pollCallback();
  if (window.MirmidownPlayer.isLiveManualTimeshift() !== true) throw new Error("Expected liveManualTimeshift=true after -10s");
  if (durEl.textContent !== "Timeshift -00:20" || !durEl.classList.contains("is-timeshift")) {{
    throw new Error("Expected single counter 'Timeshift -00:20', got " + durEl.textContent);
  }}
  const pctAfterRewind = Number(slider.getAttribute("data-progress-pct"));
  if (!(pctAfterRewind > 80 && pctAfterRewind < 86)) throw new Error("Expected ~83.33% (100/120), got " + pctAfterRewind);
  if (fwdBtn.disabled) throw new Error("+10s MUST be enabled in manual timeshift");
  if (!pill.classList.contains("is-behind-live")) throw new Error("Expected .is-behind-live stable");

  // Avancar +10s uma vez -> 100 -> 110 (ainda 10s atras da ancora 120)
  fwdBtn.dispatch("click");
  await Promise.resolve();
  await pollCallback();
  if (durEl.textContent !== "Timeshift -00:10") throw new Error("Expected 'Timeshift -00:10', got " + durEl.textContent);

  // Avancar +10s segunda vez -> chega na ancora 120 -> encaixa automaticamente no Ao Vivo (NAO invade 120..150!)
  fwdBtn.dispatch("click");
  await Promise.resolve();
  await pollCallback();
  if (window.MirmidownPlayer.isLiveManualTimeshift() !== false) throw new Error("Expected auto-snap back to live at anchor 120");
  if (mockState.position > 120.5) throw new Error("Forward seek MUST NOT invade ahead buffer! pos=" + mockState.position);
  if (slider.value !== "1000" || !fwdBtn.disabled || !pill.classList.contains("is-live-now")) {{
    throw new Error("Expected static 100% live state after reaching live anchor");
  }}
  if (durEl.textContent !== "02:00" || durEl.classList.contains("is-timeshift")) {{
    throw new Error("Expected single counter restored to '02:00', got " + durEl.textContent);
  }}

  // 3) Pausar manualmente em pos=120 (buf a frente=150) e esperar 15s reais -> ancora sobe para 135, contador unico mostra "Timeshift -00:15"
  nowPerf = 20000;
  pauseBtn.dispatch("click");
  await Promise.resolve();
  nowPerf = 35000; // +15s pausado
  mockState.timeshift_end = 165;
  await pollCallback();
  if (window.MirmidownPlayer.isLiveManualTimeshift() !== true) throw new Error("Expected liveManualTimeshift=true when paused");
  if (durEl.textContent !== "Timeshift -00:15" || !durEl.classList.contains("is-timeshift")) {{
    throw new Error("Expected 'Timeshift -00:15' after 15s paused, got " + durEl.textContent);
  }}
  const pctPaused = Number(slider.getAttribute("data-progress-pct"));
  if (!(pctPaused > 85 && pctPaused < 92)) throw new Error("Expected paused rollback ~88.9%, got " + pctPaused);
  if (!pill.classList.contains("is-behind-live") || fwdBtn.disabled) throw new Error("Expected dark pill + enabled +10s while paused");

  // Clicar em Ao vivo -> sai imediatamente do timeshift manual, despausa, volta a 100% estatico e preserva buffer de protecao (ancora ~135)
  pill.dispatch("click");
  await Promise.resolve();
  await pollCallback();
  const lastAnchorSent = seekToLiveCalls[seekToLiveCalls.length - 1];
  if (!(lastAnchorSent >= 134 && lastAnchorSent <= 136)) throw new Error("Expected seek_to_live anchor ~135 (preserving 30s buffer), got " + lastAnchorSent);
  if (window.MirmidownPlayer.isLiveManualTimeshift() !== false) throw new Error("Expected liveManualTimeshift=false after Ao vivo");
  if (slider.value !== "1000" || !fwdBtn.disabled || !pill.classList.contains("is-live-now")) {{
    throw new Error("Expected click on Ao vivo from paused state to snap back to 100% live");
  }}

  // 4) Arrastar slider manualmente para tras (50%) -> ativa liveManualTimeshift=true ancorado na posicao real (135), destino ~67.5
  nowPerf = 40000;
  slider.value = "500";
  slider.dispatch("change");
  await Promise.resolve();
  await pollCallback();
  if (window.MirmidownPlayer.isLiveManualTimeshift() !== true) throw new Error("Expected liveManualTimeshift=true after slider drag");
  if (seekTimeshiftCalls.length !== 1 || !(seekTimeshiftCalls[0] > 60 && seekTimeshiftCalls[0] < 75)) {{
    throw new Error("Expected slider drag to seek relative to real anchor (135), got " + JSON.stringify(seekTimeshiftCalls));
  }}
  if (!pill.classList.contains("is-behind-live")) throw new Error("Expected dark pill after slider drag");

  console.log("LIVE_SCRUBBER_LOCK_OK");
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True)
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, f"Live scrubber lock test failed:\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    assert "LIVE_SCRUBBER_LOCK_OK" in stdout
