/* Controlador do Player Hibrido (libmpv nativo em Win32 HWND + controles HTML glassmorphism) */
(function () {
  const AUTO_HIDE_MS = 2500;
  const BUFFER_SPINNER_DEBOUNCE_MS = 1000;
  const SEEK_GUARD_MS = 900;
  const PAUSE_GUARD_MS = 400;
  const POPUP_POLL_GUARD_MS = 450;
  const POPUP_TOGGLE_GUARD_MS = 450;
  const LIVE_SNAP_TOLERANCE_SECS = 1.5;
  const SEEK_STEP_SECS = 10;
  const VOLUME_STEP = 5;
  const NEXT_EPISODE_COUNTDOWN_SECS = 5;
  const ASPECT_OPTIONS = [
    { value: "auto", label: "Automático" },
    { value: "16:9", label: "16:9 Widescreen" },
    { value: "4:3", label: "4:3 Clássico" },
    { value: "21:9", label: "21:9 Cinema" },
    { value: "stretch", label: "Preencher tela" },
  ];

  const state = {
    active: false,
    miniMode: false,
    returnSection: "home",
    returnContext: null,
    currentItem: null,
    isLive: false,
    mediaKind: "vod",
    isPaused: false,
    isPlaying: false,
    isMuted: false,
    volume: 80,
    isFullscreen: false,
    position: 0,
    duration: 0,
    seekable: false,
    timeshiftEnabled: true,
    tsStart: 0,
    tsEnd: 0,
    liveManualTimeshift: false,
    liveAnchorStreamPos: 0,
    liveAnchorWallMs: 0,
    isSeeking: false,
    seekGuardUntilMs: 0,
    seekTargetPos: null,
    pauseGuardUntilMs: 0,
    pauseTarget: null,
    renderedPausedState: null,
    renderedMutedState: null,
    openDropup: null,
    uiOpenKind: null,
    activeKind: null,
    lastUiToggleAt: 0,
    suppressNextClick: false,
    lastTriggerDownAt: 0,
    lastClosedKind: null,
    lastClosedAt: 0,
    pollTimer: null,
    hideTimer: null,
    bufferTimer: null,
    bufferPending: false,
    bufferSpinnerVisible: false,
    resizeObserver: null,
    tracksSig: "",
    currentTracks: [],
    settingsLevel: "main",
    settingsSection: null,
    aspect: "auto",
    lastPlayArgs: null,
    lastPointerActivityMs: 0,
    lastDoubleClickSeq: 0,
    lastWindowResizeSeq: 0,
    lastPipClosedSeq: 0,
    nativePopupOpen: false,
    transparentOverlay: false,
    controlsHidden: false,
    lastViewportSig: "",
    lastMiniViewportSig: "",
    manualStopRequested: false,
    eofHandledSessionId: null,
    nextEpLookupInFlight: false,
    nextEpItem: null,
    nextEpTimer: null,
    nextEpRemaining: 0,
    nextEpCardVisible: false,
  };

  const els = {};

  function fmtTime(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h > 0 ? `${pad(h)}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
  }

  function cacheElements() {
    els.shell = document.getElementById("app-shell");
    els.view = document.getElementById("view-player");
    els.header = document.getElementById("player-header");
    els.controls = document.getElementById("player-controls");
    els.viewport = document.getElementById("video-viewport");
    els.title = document.getElementById("player-title");
    els.liveBadge = document.getElementById("player-live-badge");
    els.resBadge = document.getElementById("player-resolution-badge");
    els.statusBar = document.getElementById("player-status-bar");
    els.statusMsg = document.getElementById("player-status-msg");
    els.retryBtn = document.getElementById("player-retry-btn");
    els.bufferSpinner = document.getElementById("player-buffer-spinner");
    els.backBtn = document.getElementById("player-back-btn");
    els.favBtn = document.getElementById("player-fav-btn");
    els.fsBtn = document.getElementById("player-fs-btn");
    els.elapsed = document.getElementById("player-elapsed");
    els.duration = document.getElementById("player-duration");
    els.seekSlider = document.getElementById("player-seek-slider");
    els.tsBuf = document.getElementById("player-ts-buf");
    els.liveEdgeBtn = document.getElementById("btn-back-to-live") || document.getElementById("player-live-edge-btn");
    els.playPauseBtn = document.getElementById("player-play-pause-btn");
    els.seekBackBtn = document.getElementById("player-seek-back-btn");
    els.seekFwdBtn = document.getElementById("player-seek-fwd-btn");
    els.stopBtn = document.getElementById("player-stop-btn");
    els.muteBtn = document.getElementById("player-mute-btn");
    els.volumeSlider = document.getElementById("player-volume-slider");
    els.nextEpCard = document.getElementById("next-episode-card");
    els.nextEpBadge = document.getElementById("next-ep-badge");
    els.nextEpCode = document.getElementById("next-ep-code");
    els.nextEpTitle = document.getElementById("next-ep-title");
    els.nextEpProgressFill = document.getElementById("next-ep-progress-fill");
    els.nextEpPlayBtn = document.getElementById("next-ep-play-btn");
    els.nextEpCancelBtn = document.getElementById("next-ep-cancel-btn");
    els.settingsWrap = document.getElementById("player-settings-wrap");
    els.settingsBtn = document.getElementById("player-settings-btn");
    els.settingsPopover = document.getElementById("player-settings-popover");
    els.settingsMain = document.getElementById("player-settings-main");
    els.settingsSub = document.getElementById("player-settings-sub");
    els.miniShell = document.getElementById("mini-player-shell");
    els.miniBar = document.getElementById("mini-player-bar");
    els.miniTitle = document.getElementById("mini-player-title");
    els.miniLiveDot = document.getElementById("mini-player-live-dot");
    els.miniPlayBtn = document.getElementById("mini-player-play-btn");
    els.miniExpandBtn = document.getElementById("mini-player-expand-btn");
    els.miniCloseBtn = document.getElementById("mini-player-close-btn");
    els.miniVideoSlot = document.getElementById("mini-player-video-slot");
  }

  function updateMiniPlayerMeta() {
    if (els.miniTitle) {
      els.miniTitle.textContent = (els.title && els.title.textContent) || state.currentItem?.title || "Reproduzindo";
    }
    if (els.miniLiveDot) {
      els.miniLiveDot.classList.toggle("hidden", !state.isLive);
    }
  }

  async function syncMiniViewport(force = false) {
    if (!state.active || !state.miniMode || !window.MirmidownApi || typeof window.MirmidownApi.set_mini_player_mode !== "function") {
      return;
    }
    const dpr = window.devicePixelRatio || 1;
    if (els.miniVideoSlot) {
      const rect = els.miniVideoSlot.getBoundingClientRect();
      const rw = Math.round(rect.width);
      const rh = Math.round(rect.height);
      const rl = Math.round(rect.left);
      const rt = Math.round(rect.top);
      if (rw > 2 && rh > 2) {
        const sig = `${rl}:${rt}:${rw}:${rh}:${dpr.toFixed(2)}`;
        if (!force && sig === state.lastMiniViewportSig) return;
        state.lastMiniViewportSig = sig;
        await window.MirmidownApi.set_mini_player_mode(true, rect.left, rect.top, rect.width, rect.height, dpr).catch(() => {});
        return;
      }
    }
    if (force) {
      await window.MirmidownApi.set_mini_player_mode(true, null, null, null, null, dpr).catch(() => {});
    }
  }

  async function syncViewport(force = false) {
    if (!state.active || state.miniMode || !els.viewport) return;
    const rect = els.viewport.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const rw = Math.round(rect.width);
    const rh = Math.round(rect.height);
    const rl = Math.round(rect.left);
    const rt = Math.round(rect.top);
    if (rw > 2 && rh > 2) {
      const sig = `${rl}:${rt}:${rw}:${rh}:${dpr.toFixed(2)}`;
      if (!force && sig === state.lastViewportSig) return;
      state.lastViewportSig = sig;
      await window.MirmidownApi.set_video_viewport(rect.left, rect.top, rect.width, rect.height, true, dpr).catch(() => {});
    }
  }

  const syncViewportBounds = syncViewport;

  function hideViewport() {
    state.lastViewportSig = "";
    window.MirmidownApi.set_video_viewport(0, 0, 0, 0, false, 1).catch(() => {});
  }

  function normalizeSelectorKind(key) {
    const raw = String(key || "").trim().toLowerCase();
    if (raw === "settings" || raw === "gear" || raw === "config" || raw === "engrenagem") return "settings";
    if (raw === "sub" || raw === "subtitle") return "subtitle";
    if (raw === "audio") return "audio";
    if (raw === "aspect") return "aspect";
    return raw;
  }

  function domKeyForKind(kind) {
    const norm = normalizeSelectorKind(kind);
    return norm === "subtitle" ? "sub" : norm;
  }

  function syncTriggerOpenClasses(activeKind) {
    const normActive = activeKind ? normalizeSelectorKind(activeKind) : null;
    if (els.settingsBtn) {
      const gearOpen = normActive === "settings";
      els.settingsBtn.classList.toggle("is-open", gearOpen);
      els.settingsBtn.classList.toggle("open", gearOpen);
      els.settingsBtn.setAttribute("aria-expanded", gearOpen ? "true" : "false");
    }
    ["audio", "sub", "aspect"].forEach((domKey) => {
      const wrap = document.getElementById(`dropup-${domKey}`);
      if (!wrap) return;
      const trig = wrap.querySelector(".dropup-trigger");
      const isOpen = normActive !== null && domKeyForKind(normActive) === domKey;
      if (trig) {
        trig.classList.toggle("is-open", isOpen);
        trig.classList.toggle("open", isOpen);
        trig.setAttribute("aria-expanded", isOpen ? "true" : "false");
      }
    });
  }

  function buildSettingsSections() {
    const tracks = Array.isArray(state.currentTracks) ? state.currentTracks : [];
    const subTracks = tracks.filter((t) => t.track_type === "sub");
    const anySubSel = subTracks.some((t) => Boolean(t.selected));
    let subCurrent = "Desativada";
    const subItems = [{ label: "Desativada", value: "no", selected: !anySubSel }];
    subTracks.forEach((tr) => {
      const lbl = tr.label || `Legenda ${tr.track_id}`;
      if (tr.selected) subCurrent = lbl;
      subItems.push({ label: lbl, value: tr.track_id, selected: Boolean(tr.selected) });
    });

    const audioTracks = tracks.filter((t) => t.track_type === "audio");
    let audioCurrent = "Padrão";
    const audioItems = [];
    if (audioTracks.length === 0) {
      audioItems.push({ label: "Padrão", value: null, selected: true });
    } else {
      audioCurrent = audioTracks[0].label || `Áudio ${audioTracks[0].track_id}`;
      audioTracks.forEach((tr) => {
        const lbl = tr.label || `Faixa ${tr.track_id}`;
        if (tr.selected) audioCurrent = lbl;
        audioItems.push({ label: lbl, value: tr.track_id, selected: Boolean(tr.selected) });
      });
    }

    const curAspect = ASPECT_OPTIONS.find((o) => o.value === state.aspect) || ASPECT_OPTIONS[0];
    const aspectItems = ASPECT_OPTIONS.map((opt) => ({
      label: opt.label,
      value: opt.value,
      selected: state.aspect === opt.value,
    }));

    return [
      { key: "subtitle", label: "Legenda", icon: "subtitles", current: subCurrent, items: subItems },
      { key: "audio", label: "Áudio", icon: "audio_track", current: audioCurrent, items: audioItems },
      { key: "aspect", label: "Proporção", icon: "aspect_ratio", current: curAspect.label, items: aspectItems },
    ];
  }

  function escHtml(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function clearEl(el) {
    if (!el) return;
    if (typeof el.replaceChildren === "function") {
      el.replaceChildren();
    } else {
      el.innerHTML = "";
    }
  }

  function refreshOpenSettingsPopover() {
    if (state.openDropup !== "settings" || !els.settingsPopover || els.settingsPopover.classList.contains("hidden")) {
      return;
    }
    if (state.settingsLevel === "sub" && state.settingsSection) {
      renderSettingsSub(state.settingsSection);
    } else {
      renderSettingsMain();
    }
  }

  function renderSettingsMain() {
    if (!els.settingsMain || !els.settingsSub) return;
    state.settingsLevel = "main";
    state.settingsSection = null;
    clearEl(els.settingsMain);
    els.settingsMain.classList.remove("hidden");
    els.settingsSub.classList.add("hidden");

    const sections = buildSettingsSections();
    sections.forEach((sec) => {
      const row = document.createElement("button");
      row.type = "button";
      row.className = "settings-menu-row";
      row.setAttribute("role", "menuitem");
      row.setAttribute("data-settings-section", sec.key);
      row.innerHTML = `
        <span class="settings-row-left">
          <span class="settings-row-ico">${window.MirmidownIcons.get(sec.icon)}</span>
          <span class="settings-row-label">${escHtml(sec.label)}</span>
        </span>
        <span class="settings-row-right">
          <span class="settings-row-value">${escHtml(sec.current)}</span>
          <span class="settings-row-chevron">${window.MirmidownIcons.get("chevron_right")}</span>
        </span>
      `;
      row.addEventListener("click", (e) => {
        if (e && typeof e.stopPropagation === "function") e.stopPropagation();
        renderSettingsSub(sec.key);
      });
      els.settingsMain.appendChild(row);
    });
  }

  function renderSettingsSub(sectionKey) {
    if (!els.settingsMain || !els.settingsSub) return;
    const sections = buildSettingsSections();
    const sec = sections.find((s) => s.key === sectionKey);
    if (!sec) {
      renderSettingsMain();
      return;
    }
    state.settingsLevel = "sub";
    state.settingsSection = sec.key;
    clearEl(els.settingsSub);
    els.settingsMain.classList.add("hidden");
    els.settingsSub.classList.remove("hidden");

    const backBtn = document.createElement("button");
    backBtn.type = "button";
    backBtn.className = "settings-sub-header";
    backBtn.innerHTML = `
      <span class="settings-back-ico">${window.MirmidownIcons.get("chevron_left")}</span>
      <span>${escHtml(sec.label)}</span>
    `;
    backBtn.addEventListener("click", (e) => {
      if (e && typeof e.stopPropagation === "function") e.stopPropagation();
      renderSettingsMain();
    });
    els.settingsSub.appendChild(backBtn);

    sec.items.forEach((item) => {
      const optBtn = document.createElement("button");
      optBtn.type = "button";
      optBtn.className = "settings-sub-option" + (item.selected ? " selected" : "");
      optBtn.setAttribute("role", "menuitemradio");
      optBtn.setAttribute("aria-checked", item.selected ? "true" : "false");
      optBtn.innerHTML = `
        <span class="settings-check-slot">${item.selected ? window.MirmidownIcons.get("check") : ""}</span>
        <span class="settings-option-label">${escHtml(item.label)}</span>
      `;
      optBtn.addEventListener("click", async (e) => {
        if (e && typeof e.stopPropagation === "function") e.stopPropagation();
        closeAllDropups(true);
        if (sec.key === "subtitle") {
          await window.MirmidownApi.set_subtitle_track(item.value);
          state.tracksSig = "";
        } else if (sec.key === "audio") {
          if (item.value !== null && item.value !== undefined) {
            await window.MirmidownApi.set_audio_track(item.value);
            state.tracksSig = "";
          }
        } else if (sec.key === "aspect") {
          state.aspect = item.value;
          populateAspectDropup();
          await window.MirmidownApi.set_aspect_ratio(item.value);
        }
      });
      els.settingsSub.appendChild(optBtn);
    });
  }

  function closeAllDropups(alsoCloseNative = false) {
    const hadOpen = Boolean(state.openDropup || state.uiOpenKind || state.activeKind || state.nativePopupOpen);
    const prevKind = state.uiOpenKind || state.activeKind;
    state.openDropup = null;
    state.uiOpenKind = null;
    state.activeKind = null;
    state.settingsLevel = "main";
    state.settingsSection = null;
    if (els.settingsPopover) {
      els.settingsPopover.classList.add("hidden");
    }
    if (els.settingsMain) {
      els.settingsMain.classList.remove("hidden");
    }
    if (els.settingsSub) {
      els.settingsSub.classList.add("hidden");
    }
    ["audio", "sub", "aspect"].forEach((key) => {
      const wrap = document.getElementById(`dropup-${key}`);
      const menu = document.getElementById(`dropup-menu-${key}`);
      if (!wrap || !menu) return;
      menu.classList.add("hidden");
    });
    syncTriggerOpenClasses(null);
    if (alsoCloseNative && hadOpen) {
      state.nativePopupOpen = false;
      state.lastUiToggleAt = performance.now();
      if (prevKind) {
        state.lastClosedKind = prevKind;
        state.lastClosedAt = Date.now();
      }
      if (window.MirmidownApi && typeof window.MirmidownApi.close_native_player_menu === "function") {
        window.MirmidownApi.close_native_player_menu(prevKind).catch(() => {});
      }
    }
    if (hadOpen) {
      scheduleAutoHide();
    }
  }

  async function openDropupMenu(normKind, domKey, triggerEl) {
    const btn =
      triggerEl ||
      (normKind === "settings" ? els.settingsBtn : document.querySelector(`.dropup-trigger[data-dropup="${domKey}"]`));
    const skipNativeForHtmlOverlay = normKind === "settings" && state.transparentOverlay && Boolean(els.settingsPopover);
    if (!skipNativeForHtmlOverlay && btn && window.MirmidownApi && typeof window.MirmidownApi.open_native_player_menu === "function") {
      const rect = btn.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      const sx = (window.screenX || 0) + rect.right;
      const sy = (window.screenY || 0) + Math.max(0, rect.top - 8);
      try {
        const res = await window.MirmidownApi.open_native_player_menu(
          normKind,
          sx,
          sy,
          rect.left,
          Math.max(0, rect.top - 8),
          dpr,
          rect.right
        );
        // Se o usuario ja clicou novamente durante a chamada assincrona, descarta resposta obsoleta
        if (state.uiOpenKind !== normKind) {
          return;
        }
        if (res && res.use_html_overlay) {
          state.transparentOverlay = true;
        }
        if (res && res.toggled_closed) {
          state.uiOpenKind = null;
          state.activeKind = null;
          state.nativePopupOpen = false;
          state.lastClosedKind = null;
          state.lastClosedAt = 0;
          syncTriggerOpenClasses(null);
          scheduleAutoHide();
          return;
        }
        if (res && res.native && res.opened) {
          state.nativePopupOpen = true;
          state.uiOpenKind = normKind;
          state.activeKind = normKind;
          state.lastClosedKind = null;
          state.lastClosedAt = 0;
          syncTriggerOpenClasses(normKind);
          return;
        }
      } catch (_err) {
        // fallback para menu HTML caso nao haja janela nativa
      }
    }

    if (state.uiOpenKind !== normKind) {
      return;
    }

    // Fallback HTML translucido estilo YouTube para o menu da engrenagem
    if (normKind === "settings" && els.settingsPopover) {
      state.openDropup = "settings";
      state.uiOpenKind = "settings";
      state.activeKind = "settings";
      renderSettingsMain();
      els.settingsPopover.classList.remove("hidden");
      syncTriggerOpenClasses("settings");
      clearAutoHide();
      if (window.MirmidownApi && typeof window.MirmidownApi.get_player_menu_options === "function") {
        window.MirmidownApi.get_player_menu_options()
          .then((opts) => {
            if (!opts) return;
            if (opts.tracks) populateTracks(opts.tracks);
            if (opts.aspect && opts.aspect !== state.aspect) {
              state.aspect = opts.aspect;
              populateAspectDropup();
            }
            if (state.openDropup === "settings") {
              if (state.settingsLevel === "sub" && state.settingsSection) {
                renderSettingsSub(state.settingsSection);
              } else {
                renderSettingsMain();
              }
            }
          })
          .catch(() => {});
      }
      return;
    }

    // Fallback HTML dropup legado (ex.: modo headless sem WinForms)
    const wrap = document.getElementById(`dropup-${domKey}`);
    const menu = document.getElementById(`dropup-menu-${domKey}`);
    if (!wrap || !menu) return;
    state.openDropup = domKey;
    state.uiOpenKind = normKind;
    state.activeKind = normKind;
    menu.classList.remove("hidden");
    syncTriggerOpenClasses(normKind);
    clearAutoHide();
    if (window.MirmidownApi && typeof window.MirmidownApi.get_player_menu_options === "function") {
      window.MirmidownApi.get_player_menu_options()
        .then((opts) => {
          if (!opts) return;
          if (opts.tracks) populateTracks(opts.tracks);
          if (opts.aspect && opts.aspect !== state.aspect) {
            state.aspect = opts.aspect;
            populateAspectDropup();
          }
        })
        .catch(() => {});
    }
  }

  function handleTriggerPress(key, triggerEl, e) {
    if (e) {
      if (typeof e.button === "number" && e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
    }
    const normKind = normalizeSelectorKind(key);
    const domKey = domKeyForKind(normKind);
    state.lastUiToggleAt = performance.now();

    // Se este seletor ja esta aberto -> fecha em 1 clique imediatamente sem quicar
    if (state.uiOpenKind === normKind) {
      state.uiOpenKind = null;
      state.activeKind = null;
      state.openDropup = null;
      state.nativePopupOpen = false;
      state.settingsLevel = "main";
      state.settingsSection = null;
      state.lastClosedKind = normKind;
      state.lastClosedAt = Date.now();
      if (els.settingsPopover) els.settingsPopover.classList.add("hidden");
      ["audio", "sub", "aspect"].forEach((k) => {
        const m = document.getElementById(`dropup-menu-${k}`);
        if (m) m.classList.add("hidden");
      });
      syncTriggerOpenClasses(null);
      if (window.MirmidownApi && typeof window.MirmidownApi.close_native_player_menu === "function") {
        window.MirmidownApi.close_native_player_menu(normKind).catch(() => {});
      }
      scheduleAutoHide();
      return;
    }

    // Estava fechado ou outro seletor estava aberto -> abre imediatamente este seletor
    state.uiOpenKind = normKind;
    state.activeKind = normKind;
    state.openDropup = null;
    if (els.settingsPopover) els.settingsPopover.classList.add("hidden");
    ["audio", "sub", "aspect"].forEach((k) => {
      const m = document.getElementById(`dropup-menu-${k}`);
      if (m) m.classList.add("hidden");
    });
    syncTriggerOpenClasses(normKind);
    clearAutoHide();
    openDropupMenu(normKind, domKey, triggerEl);
  }

  function populateAspectDropup() {
    const menu = document.getElementById("dropup-menu-aspect");
    const valEl = document.querySelector("#dropup-aspect .dropup-value");
    if (!menu) return;
    menu.innerHTML = "";
    ASPECT_OPTIONS.forEach((opt) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "dropup-option" + (state.aspect === opt.value ? " selected" : "");
      btn.textContent = opt.label;
      btn.addEventListener("click", async () => {
        state.aspect = opt.value;
        if (valEl) valEl.textContent = opt.label;
        closeAllDropups();
        populateAspectDropup();
        await window.MirmidownApi.set_aspect_ratio(opt.value);
      });
      menu.appendChild(btn);
    });
    const current = ASPECT_OPTIONS.find((o) => o.value === state.aspect) || ASPECT_OPTIONS[0];
    if (valEl) valEl.textContent = current.label;
  }

  function populateTracks(tracks) {
    const sig = JSON.stringify(tracks || []);
    if (sig === state.tracksSig) return;
    state.tracksSig = sig;
    state.currentTracks = Array.isArray(tracks) ? tracks : [];

    const audioTracks = (tracks || []).filter((t) => t.track_type === "audio");
    const subTracks = (tracks || []).filter((t) => t.track_type === "sub");

    const audioMenu = document.getElementById("dropup-menu-audio");
    const audioVal = document.querySelector("#dropup-audio .dropup-value");
    if (audioMenu) {
      audioMenu.innerHTML = "";
      if (audioTracks.length === 0) {
        const empty = document.createElement("button");
        empty.type = "button";
        empty.className = "dropup-option selected";
        empty.textContent = "Padrão";
        empty.addEventListener("click", closeAllDropups);
        audioMenu.appendChild(empty);
        if (audioVal) audioVal.textContent = "Padrão";
      } else {
        let selectedLabel = audioTracks[0].label || `Áudio ${audioTracks[0].track_id}`;
        audioTracks.forEach((tr) => {
          const label = tr.label || `Faixa ${tr.track_id}`;
          if (tr.selected) selectedLabel = label;
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "dropup-option" + (tr.selected ? " selected" : "");
          btn.textContent = label;
          btn.addEventListener("click", async () => {
            if (audioVal) audioVal.textContent = label;
            closeAllDropups();
            await window.MirmidownApi.set_audio_track(tr.track_id);
            state.tracksSig = "";
          });
          audioMenu.appendChild(btn);
        });
        if (audioVal) audioVal.textContent = selectedLabel;
      }
    }

    const subMenu = document.getElementById("dropup-menu-sub");
    const subVal = document.querySelector("#dropup-sub .dropup-value");
    if (subMenu) {
      subMenu.innerHTML = "";
      let selectedSub = "Desativada";
      const offBtn = document.createElement("button");
      const anySubSel = subTracks.some((t) => t.selected);
      offBtn.type = "button";
      offBtn.className = "dropup-option" + (!anySubSel ? " selected" : "");
      offBtn.textContent = "Desativada";
      offBtn.addEventListener("click", async () => {
        if (subVal) subVal.textContent = "Desativada";
        closeAllDropups();
        await window.MirmidownApi.set_subtitle_track("no");
        state.tracksSig = "";
      });
      subMenu.appendChild(offBtn);

      subTracks.forEach((tr) => {
        const label = tr.label || `Legenda ${tr.track_id}`;
        if (tr.selected) selectedSub = label;
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "dropup-option" + (tr.selected ? " selected" : "");
        btn.textContent = label;
        btn.addEventListener("click", async () => {
          if (subVal) subVal.textContent = label;
          closeAllDropups();
          await window.MirmidownApi.set_subtitle_track(tr.track_id);
          state.tracksSig = "";
        });
        subMenu.appendChild(btn);
      });
      if (subVal) subVal.textContent = selectedSub;
    }

    refreshOpenSettingsPopover();
  }

  function clearAutoHide() {
    if (state.hideTimer) {
      clearTimeout(state.hideTimer);
      state.hideTimer = null;
    }
  }

  function hideBufferSpinner() {
    if (state.bufferTimer) {
      clearTimeout(state.bufferTimer);
      state.bufferTimer = null;
    }
    state.bufferPending = false;
    state.bufferSpinnerVisible = false;
    if (els.bufferSpinner) {
      els.bufferSpinner.classList.add("hidden");
    }
  }

  function scheduleBufferSpinner() {
    if (!state.active || state.miniMode || state.isPaused) {
      hideBufferSpinner();
      return;
    }
    if (state.bufferSpinnerVisible || state.bufferPending) {
      return;
    }
    state.bufferPending = true;
    state.bufferTimer = setTimeout(() => {
      state.bufferTimer = null;
      if (!state.active || state.miniMode || state.isPaused || !state.bufferPending) {
        state.bufferPending = false;
        return;
      }
      state.bufferPending = false;
      state.bufferSpinnerVisible = true;
      if (els.bufferSpinner) {
        els.bufferSpinner.classList.remove("hidden");
      }
    }, BUFFER_SPINNER_DEBOUNCE_MS);
  }

  function updateFullscreenHudOverlay() {
    if (!window.MirmidownApi || typeof window.MirmidownApi.set_fullscreen_hud_insets !== "function") {
      return;
    }
    if (!state.active || !state.isFullscreen || state.controlsHidden) {
      window.MirmidownApi.set_fullscreen_hud_insets(0, 0, window.devicePixelRatio || 1).catch(() => {});
      return;
    }
    const dpr = window.devicePixelRatio || 1;
    let topH = els.header ? Math.ceil(els.header.getBoundingClientRect().height) : 0;
    if (els.statusBar && !els.statusBar.classList.contains("hidden")) {
      topH += Math.ceil(els.statusBar.getBoundingClientRect().height);
    }
    const bottomH = els.controls ? Math.ceil(els.controls.getBoundingClientRect().height) : 0;
    window.MirmidownApi.set_fullscreen_hud_insets(topH, bottomH, dpr).catch(() => {});
  }

  function applyControlsVisibility(hidden) {
    state.controlsHidden = Boolean(hidden);
    // Oculta visualmente sem alterar o layout de #video-viewport (HWND permanece 100% imovel)
    const op = state.controlsHidden ? "0" : "1";
    const vis = state.controlsHidden ? "hidden" : "visible";
    const pe = state.controlsHidden ? "none" : "auto";
    if (els.header) {
      els.header.style.opacity = op;
      els.header.style.visibility = vis;
      els.header.style.pointerEvents = pe;
    }
    if (els.controls) {
      els.controls.style.opacity = op;
      els.controls.style.visibility = vis;
      els.controls.style.pointerEvents = pe;
    }
    if (state.isFullscreen) {
      updateFullscreenHudOverlay();
    }
  }

  function showControls() {
    if (!state.active || !els.view) return;
    if (state.controlsHidden) {
      applyControlsVisibility(false);
    }
    scheduleAutoHide();
  }

  function scheduleAutoHide() {
    clearAutoHide();
    if (!state.active || state.isPaused || !state.isPlaying || state.isSeeking || state.openDropup || state.nativePopupOpen || state.nextEpCardVisible) {
      return;
    }
    state.hideTimer = setTimeout(() => {
      if (!state.active || state.isPaused || !state.isPlaying || state.isSeeking || state.openDropup || state.nativePopupOpen || state.nextEpCardVisible) {
        return;
      }
      applyControlsVisibility(true);
    }, AUTO_HIDE_MS);
  }

  function updateResolutionBadge(label, width, height) {
    if (!els.resBadge) return;
    const w = Math.max(0, Number(width) || 0);
    const h = Math.max(0, Number(height) || 0);
    let text = String(label || "").trim();
    if (!text && h > 0) {
      if (h >= 2160) text = "4K";
      else if (h >= 1080) text = "1080p";
      else if (h >= 720) text = "720p";
      else if (h >= 480) text = "480p";
      else text = "SD";
    }
    if (!text) {
      els.resBadge.classList.add("hidden");
      els.resBadge.textContent = "";
      els.resBadge.title = "";
      return;
    }
    els.resBadge.textContent = text;
    els.resBadge.title = w > 0 && h > 0 ? `Resolução detectada: ${w}×${h} (${text})` : `Resolução detectada: ${text}`;
    els.resBadge.classList.remove("hidden");
  }

  function updateFavButton() {
    if (!els.favBtn) return;
    if (!state.currentItem || !state.currentItem.id) {
      els.favBtn.classList.add("hidden");
      els.favBtn.classList.remove("is-favorited");
      els.favBtn.setAttribute("aria-pressed", "false");
      return;
    }
    els.favBtn.classList.remove("hidden");
    const isFav = Boolean(state.currentItem.is_favorite);
    els.favBtn.classList.toggle("is-favorited", isFav);
    els.favBtn.innerHTML = `<span class="btn-ico">${window.MirmidownIcons.get(isFav ? "star_filled" : "star_outline")}</span>`;
    const label = isFav ? "Remover dos favoritos" : "Adicionar aos favoritos";
    els.favBtn.title = label;
    els.favBtn.setAttribute("aria-label", label);
    els.favBtn.setAttribute("aria-pressed", isFav ? "true" : "false");
  }

  function updateFullscreenUI(isFs) {
    state.isFullscreen = Boolean(isFs);
    if (els.shell) {
      els.shell.classList.toggle("player-fullscreen", state.isFullscreen);
    }
    if (els.view) {
      els.view.classList.toggle("is-fullscreen", state.isFullscreen);
    }
    if (els.fsBtn) {
      const label = state.isFullscreen ? "Sair da tela cheia" : "Tela cheia";
      els.fsBtn.innerHTML = `<span class="btn-ico">${window.MirmidownIcons.get(state.isFullscreen ? "exit_fullscreen" : "fullscreen")}</span>`;
      els.fsBtn.title = `${label} (F)`;
      els.fsBtn.setAttribute("aria-label", label);
    }
    requestAnimationFrame(() =>
      requestAnimationFrame(() => {
        syncViewport(true);
        updateFullscreenHudOverlay();
      })
    );
  }

  function setSeekSliderProgress(pct) {
    if (!els.seekSlider) return;
    const clampedPct = Math.max(0, Math.min(100, Number(pct) || 0));
    els.seekSlider.value = String(Math.round(clampedPct * 10));
    if (els.seekSlider.style && typeof els.seekSlider.style.setProperty === "function") {
      els.seekSlider.style.setProperty("--progress-pct", `${clampedPct}%`);
    } else if (els.seekSlider.style) {
      els.seekSlider.style["--progress-pct"] = `${clampedPct}%`;
    }
    els.seekSlider.setAttribute("data-progress-pct", String(Number(clampedPct.toFixed(2))));
  }

  function enterManualLiveTimeshift(anchorPos) {
    if (!state.isLive) return;
    if (!state.liveManualTimeshift) {
      const baseAnchor = Math.max(0, Number(anchorPos !== undefined ? anchorPos : state.position) || 0);
      state.liveAnchorStreamPos = baseAnchor;
      state.liveAnchorWallMs = performance.now();
      state.liveManualTimeshift = true;
    }
  }

  function exitManualLiveTimeshift() {
    state.liveManualTimeshift = false;
    state.liveAnchorStreamPos = 0;
    state.liveAnchorWallMs = 0;
  }

  function getCurrentLiveAnchor(posSec) {
    const pos = Math.max(0, Number(posSec !== undefined ? posSec : state.position) || 0);
    if (!state.liveManualTimeshift) {
      return pos;
    }
    const elapsedWall = Math.max(0, (performance.now() - state.liveAnchorWallMs) / 1000);
    return Math.max(state.liveAnchorStreamPos + elapsedWall, pos);
  }

  function computeLiveTimelineState(posSec) {
    const pos = Math.max(0, Number(posSec) || 0);
    const baseStart = Math.max(0, Number(state.tsStart) || 0);
    const currentLiveAnchor = getCurrentLiveAnchor(pos);
    const rewindSpan = Math.max(0, currentLiveAnchor - baseStart);
    const allowTs = Boolean(state.seekable && state.timeshiftEnabled && rewindSpan >= 5);

    // Estado padrao ao vivo: buffer de protecao a frente (tsEnd) NUNCA e tratado como atraso de timeshift!
    if (!state.liveManualTimeshift) {
      return {
        pos,
        currentLiveAnchor,
        userLagSecs: 0,
        span: rewindSpan,
        allowTs,
        inManualTimeshift: false,
        atLiveEdge: true,
        isBehind: false,
        progressPct: 100,
      };
    }

    const userLagSecs = Math.max(0, currentLiveAnchor - pos);
    const relPos = baseStart > 0 && currentLiveAnchor > baseStart ? Math.max(0, pos - baseStart) : pos;
    const relSpan = baseStart > 0 && currentLiveAnchor > baseStart ? (currentLiveAnchor - baseStart) : currentLiveAnchor;
    const progressPct = Math.min(99.2, Math.max(0, (relPos / Math.max(relSpan, 1)) * 100));

    return {
      pos,
      currentLiveAnchor,
      userLagSecs,
      span: rewindSpan,
      allowTs,
      inManualTimeshift: true,
      atLiveEdge: false,
      isBehind: true,
      progressPct,
    };
  }

  function isSeekInteractive() {
    if (!state.active) return false;
    if (state.isLive) {
      const liveInfo = computeLiveTimelineState(state.position);
      return liveInfo.allowTs;
    }
    return Boolean(state.seekable && state.duration > 0);
  }

  function applySeekControlsAvailability(enabled, allowForward = enabled) {
    const allow = Boolean(enabled);
    const allowFwd = Boolean(allow && allowForward);
    if (els.seekSlider) {
      els.seekSlider.disabled = !allow;
      els.seekSlider.setAttribute("aria-disabled", allow ? "false" : "true");
      els.seekSlider.classList.toggle("live-unseekable", state.isLive && !allow);
    }
    if (els.seekBackBtn) {
      els.seekBackBtn.disabled = !allow;
      els.seekBackBtn.setAttribute("aria-disabled", allow ? "false" : "true");
      els.seekBackBtn.classList.toggle("is-disabled", !allow);
    }
    if (els.seekFwdBtn) {
      els.seekFwdBtn.disabled = !allowFwd;
      els.seekFwdBtn.setAttribute("aria-disabled", allowFwd ? "false" : "true");
      els.seekFwdBtn.classList.toggle("is-disabled", !allowFwd);
    }
  }

  function updateLivePillState(isLive, isBehind) {
    const liveMode = Boolean(isLive);
    const behindLive = liveMode && Boolean(isBehind);
    if (els.elapsed) {
      els.elapsed.classList.toggle("hidden", liveMode);
    }
    if (!els.liveEdgeBtn) return;
    if (!liveMode) {
      els.liveEdgeBtn.classList.add("hidden");
      els.liveEdgeBtn.classList.remove("is-live-now", "is-behind-live");
      return;
    }
    // Em canais ao vivo o botao permanece sempre montado e visivel com dimensoes travadas (nunca alterna display:none)
    els.liveEdgeBtn.classList.remove("hidden");
    els.liveEdgeBtn.classList.toggle("is-live-now", !behindLive);
    els.liveEdgeBtn.classList.toggle("is-behind-live", behindLive);
    els.liveEdgeBtn.title = behindLive ? "Voltar para a transmissão ao vivo" : "Transmissão ao vivo";
    els.liveEdgeBtn.setAttribute(
      "aria-label",
      behindLive ? "Voltar para a transmissão ao vivo" : "Transmissão ao vivo"
    );
  }

  async function seekToLive() {
    if (!state.isLive || !els.liveEdgeBtn) return;
    if (!state.liveManualTimeshift && !els.liveEdgeBtn.classList.contains("is-behind-live")) return;
    const anchorTarget = state.liveManualTimeshift ? getCurrentLiveAnchor(state.position) : null;
    exitManualLiveTimeshift();
    if (anchorTarget !== null && anchorTarget > 0) {
      state.seekTargetPos = anchorTarget;
      state.seekGuardUntilMs = Date.now() + SEEK_GUARD_MS;
      state.position = anchorTarget;
    }
    state.isPaused = false;
    state.pauseTarget = false;
    state.pauseGuardUntilMs = Date.now() + PAUSE_GUARD_MS;
    renderPlayPauseButton(false);
    updateLivePillState(true, false);
    setSeekSliderProgress(100);
    if (els.liveBadge) {
      els.liveBadge.classList.add("hidden");
    }
    if (els.tsBuf) {
      els.tsBuf.classList.add("hidden");
    }
    if (els.duration) {
      els.duration.classList.remove("is-timeshift");
      els.duration.textContent = fmtTime(state.position);
    }
    const liveInfo = computeLiveTimelineState(state.position);
    applySeekControlsAvailability(liveInfo.allowTs, false);
    if (window.MirmidownApi && typeof window.MirmidownApi.seek_to_live === "function") {
      await window.MirmidownApi.seek_to_live(anchorTarget);
    } else if (window.MirmidownApi && typeof window.MirmidownApi.seek_live_edge === "function") {
      await window.MirmidownApi.seek_live_edge(anchorTarget);
    }
    showControls();
  }

  function renderSeekDisplay(posSec) {
    const safePos = Math.max(0, Number(posSec) || 0);
    if (state.isLive) {
      const info = computeLiveTimelineState(safePos);
      setSeekSliderProgress(info.progressPct);
      updateLivePillState(true, info.isBehind);
      applySeekControlsAvailability(info.allowTs, info.isBehind);
      // Cabecalho enxuto: oculta #player-live-badge (estado ja exibido no botao fixo "Ao vivo") e #player-ts-buf redundante
      if (els.liveBadge) {
        els.liveBadge.classList.add("hidden");
      }
      if (els.tsBuf) {
        els.tsBuf.classList.add("hidden");
      }
      // Contador unico na ponta direita da timeline: MM:SS no tempo real vs "Timeshift -MM:SS" em timeshift/pausa
      if (els.duration) {
        if (info.inManualTimeshift) {
          els.duration.classList.add("is-timeshift");
          els.duration.textContent = `Timeshift -${fmtTime(info.userLagSecs)}`;
        } else {
          els.duration.classList.remove("is-timeshift");
          els.duration.textContent = fmtTime(info.pos > 0 ? info.pos : info.span);
        }
      }
      return;
    }

    updateLivePillState(false, false);
    if (els.elapsed) els.elapsed.textContent = fmtTime(safePos);
    if (els.duration) {
      els.duration.classList.remove("is-timeshift");
      els.duration.textContent = state.duration > 0 ? fmtTime(state.duration) : "--:--";
    }
    if (els.seekSlider) {
      if (state.duration > 0) {
        setSeekSliderProgress((safePos / state.duration) * 100);
      } else {
        setSeekSliderProgress(0);
      }
    }
  }

  async function performRelativeSeek(deltaSeconds) {
    if (!isSeekInteractive()) return;
    const delta = Number(deltaSeconds) || 0;
    if (!Number.isFinite(delta) || delta === 0) return;

    let effectiveDelta = delta;
    let previewTarget = state.position + delta;
    if (state.isLive) {
      // No estado ao vivo (liveManualTimeshift=false), +10s/ArrowRight e estritamente bloqueado (jamais avanca no pre-buffer)
      if (delta > 0 && !state.liveManualTimeshift) {
        return;
      }
      const basePos = state.seekTargetPos !== null && Date.now() < state.seekGuardUntilMs
        ? state.seekTargetPos
        : Math.max(0, state.position || 0);

      // Recuar (-10s / ArrowLeft) ativa timeshift manual ancorado no ponto ao vivo real (sem somar pre-buffer)
      if (delta < 0) {
        enterManualLiveTimeshift(basePos);
      }

      const currentAnchor = getCurrentLiveAnchor(basePos);
      // Limita destino maximo a currentLiveAnchor (jamais entra no buffer de protecao a frente)
      if (delta > 0 && basePos + delta >= currentAnchor - LIVE_SNAP_TOLERANCE_SECS) {
        await seekToLive();
        return;
      }
      previewTarget = Math.max(state.tsStart, Math.min(currentAnchor, basePos + delta));
      effectiveDelta = previewTarget - basePos;
      if (Math.abs(effectiveDelta) < 0.25) return;
    } else {
      const basePos = state.seekTargetPos !== null && Date.now() < state.seekGuardUntilMs
        ? state.seekTargetPos
        : state.position;
      previewTarget = Math.max(0, basePos + delta);
      if (state.duration > 0) {
        previewTarget = Math.min(state.duration, previewTarget);
      }
    }

    state.seekTargetPos = previewTarget;
    state.seekGuardUntilMs = Date.now() + SEEK_GUARD_MS;
    state.position = previewTarget;
    renderSeekDisplay(previewTarget);
    showControls();

    try {
      const res = await window.MirmidownApi.seek_relative(effectiveDelta);
      if (res && res.ok && typeof res.position === "number" && Number.isFinite(res.position)) {
        state.seekTargetPos = res.position;
        state.seekGuardUntilMs = Date.now() + SEEK_GUARD_MS;
        state.position = res.position;
        renderSeekDisplay(res.position);
      } else if (res && res.seekable === false) {
        state.seekGuardUntilMs = 0;
        state.seekTargetPos = null;
        state.seekable = false;
        applySeekControlsAvailability(false);
      }
    } catch (_err) {
      // ignora erro transitorio de ponte
    }
  }

  function isEditableTarget(el) {
    if (!el) return false;
    const tag = String(el.tagName || "").toUpperCase();
    if (["INPUT", "TEXTAREA", "SELECT"].includes(tag)) {
      return true;
    }
    if (Boolean(el.isContentEditable)) {
      return true;
    }
    if (typeof el.getAttribute === "function") {
      const ce = el.getAttribute("contenteditable");
      if (ce === "" || String(ce).toLowerCase() === "true") {
        return true;
      }
    }
    return false;
  }

  function setVolumeSliderVisual(vol) {
    if (!els.volumeSlider) return;
    const pct = Math.max(0, Math.min(100, Number(vol) || 0));
    if (els.volumeSlider.style && typeof els.volumeSlider.style.setProperty === "function") {
      els.volumeSlider.style.setProperty("--vol-pct", `${pct}%`);
    } else if (els.volumeSlider.style) {
      els.volumeSlider.style["--vol-pct"] = `${pct}%`;
    }
  }

  async function adjustVolume(delta) {
    if (!state.active) return;
    const step = Number(delta);
    if (!Number.isFinite(step) || step === 0) return;
    const sliderVal = els.volumeSlider ? Number(els.volumeSlider.value) : NaN;
    const baseVol = Number.isFinite(state.volume)
      ? state.volume
      : (Number.isFinite(sliderVal) ? sliderVal : 80);
    const nextVol = Math.max(0, Math.min(100, Math.round(baseVol + step)));
    state.volume = nextVol;
    if (els.volumeSlider) {
      els.volumeSlider.value = String(nextVol);
    }
    setVolumeSliderVisual(state.isMuted ? 0 : nextVol);
    showControls();
    if (window.MirmidownApi && typeof window.MirmidownApi.set_volume === "function") {
      try {
        const res = await window.MirmidownApi.set_volume(nextVol);
        if (res && typeof res.volume === "number" && Number.isFinite(res.volume)) {
          const synced = Math.max(0, Math.min(100, Math.round(res.volume)));
          state.volume = synced;
          if (els.volumeSlider) {
            els.volumeSlider.value = String(synced);
          }
          setVolumeSliderVisual(state.isMuted ? 0 : synced);
        }
      } catch (_err) {
        // polling reconciliara o volume real
      }
    }
  }

  function renderPlayPauseButton(paused, force = false) {
    if (!els.playPauseBtn && !els.miniPlayBtn) return;
    const isPaused = Boolean(paused);
    // Evita reescrever innerHTML a cada polling de 250ms (impede cancelamento de clique entre mousedown e mouseup)
    if (!force && state.renderedPausedState === isPaused) return;
    state.renderedPausedState = isPaused;
    const label = isPaused ? "Reproduzir" : "Pausar";
    const iconHtml = `<span class="btn-ico">${window.MirmidownIcons.get(isPaused ? "play" : "pause")}</span>`;
    if (els.playPauseBtn) {
      els.playPauseBtn.innerHTML = iconHtml;
      els.playPauseBtn.title = `${label} (Espaço)`;
      els.playPauseBtn.setAttribute("aria-label", label);
      els.playPauseBtn.classList.toggle("is-paused", isPaused);
    }
    if (els.miniPlayBtn) {
      els.miniPlayBtn.innerHTML = iconHtml;
      els.miniPlayBtn.title = label;
      els.miniPlayBtn.setAttribute("aria-label", label);
      els.miniPlayBtn.classList.toggle("is-paused", isPaused);
    }
  }

  function renderMuteButton(muted, force = false) {
    if (!els.muteBtn) return;
    const isMuted = Boolean(muted);
    if (!force && state.renderedMutedState === isMuted) return;
    state.renderedMutedState = isMuted;
    const label = isMuted ? "Ativar som" : "Silenciar";
    els.muteBtn.innerHTML = `<span class="btn-ico">${window.MirmidownIcons.get(isMuted ? "volume_muted" : "volume_on")}</span>`;
    els.muteBtn.title = `${label} (M)`;
    els.muteBtn.setAttribute("aria-label", label);
  }

  async function togglePlayPauseOptimistic() {
    if (!state.active) return;
    const nextPaused = !state.isPaused;
    state.isPaused = nextPaused;
    state.pauseTarget = nextPaused;
    state.pauseGuardUntilMs = Date.now() + PAUSE_GUARD_MS;
    if (state.isLive && nextPaused) {
      enterManualLiveTimeshift(state.position);
    }
    if (nextPaused) {
      hideBufferSpinner();
    }
    renderPlayPauseButton(nextPaused);
    if (state.isLive) {
      renderSeekDisplay(state.position);
    }
    showControls();
    try {
      const res = await window.MirmidownApi.toggle_pause();
      if (res && res.ok) {
        state.isPaused = Boolean(res.paused);
        state.pauseTarget = state.isPaused;
        state.pauseGuardUntilMs = Date.now() + PAUSE_GUARD_MS;
        if (state.isPaused) {
          hideBufferSpinner();
        }
        renderPlayPauseButton(state.isPaused);
        if (state.isLive) {
          renderSeekDisplay(state.position);
        }
      }
    } catch (_err) {
      // polling reconciliara o estado real
    }
  }

  function clearSeekingState() {
    if (!state.isSeeking) return;
    state.isSeeking = false;
    scheduleAutoHide();
  }

  /* =========================================================
     AUTOPLAY DE PROXIMO EPISODIO (EXCLUSIVO PARA SERIES)
     ========================================================= */
  function formatNextEpisodeCode(ep) {
    if (!ep) return "";
    if (ep.episode_code) return String(ep.episode_code);
    const s = Number(ep.season_number);
    const e = Number(ep.episode_number);
    if (Number.isFinite(s) && s > 0 && Number.isFinite(e) && e > 0) {
      return `S${String(s).padStart(2, "0")}E${String(e).padStart(2, "0")}`;
    }
    if (Number.isFinite(e) && e > 0) {
      return `EP ${String(e).padStart(2, "0")}`;
    }
    return "";
  }

  function renderNextEpisodeCountdown() {
    const rem = Math.max(0, Number(state.nextEpRemaining) || 0);
    if (els.nextEpBadge) {
      els.nextEpBadge.textContent = `PRÓXIMO EPISÓDIO EM ${rem}S`;
    }
    if (els.nextEpProgressFill) {
      const pct = Math.max(0, Math.min(100, Math.round((rem / NEXT_EPISODE_COUNTDOWN_SECS) * 100)));
      els.nextEpProgressFill.style.width = `${pct}%`;
    }
  }

  function cancelNextEpisodeCountdown() {
    if (state.nextEpTimer) {
      clearInterval(state.nextEpTimer);
      state.nextEpTimer = null;
    }
    state.nextEpItem = null;
    state.nextEpRemaining = 0;
    state.nextEpCardVisible = false;
    if (els.nextEpCard) {
      els.nextEpCard.classList.add("hidden");
    }
  }

  async function playNextEpisodeNow() {
    const nextEp = state.nextEpItem;
    const preservedCtx = state.returnContext;
    cancelNextEpisodeCountdown();
    if (!state.active || !nextEp || !nextEp.id) return;
    await openItem(nextEp.id, state.returnSection, 0, preservedCtx);
  }

  function startNextEpisodeCountdown(ep) {
    if (!state.active || !ep || !ep.id) return;
    cancelNextEpisodeCountdown();
    state.nextEpItem = ep;
    state.nextEpRemaining = NEXT_EPISODE_COUNTDOWN_SECS;
    state.nextEpCardVisible = true;

    const code = formatNextEpisodeCode(ep);
    if (els.nextEpCode) {
      els.nextEpCode.textContent = code;
      els.nextEpCode.classList.toggle("hidden", !code);
    }
    if (els.nextEpTitle) {
      els.nextEpTitle.textContent = ep.title || "Próximo episódio";
    }
    renderNextEpisodeCountdown();

    // O episodio atual ja chegou ao fim (EOF); fecha menu aberto e oculta o HWND ocioso para clique limpo no cartao HTML
    closeAllDropups(true);
    hideViewport();
    clearAutoHide();
    applyControlsVisibility(false);

    if (els.nextEpCard) {
      els.nextEpCard.classList.remove("hidden");
    }

    state.nextEpTimer = setInterval(() => {
      if (!state.active || !state.nextEpCardVisible) {
        cancelNextEpisodeCountdown();
        return;
      }
      state.nextEpRemaining -= 1;
      if (state.nextEpRemaining <= 0) {
        playNextEpisodeNow();
      } else {
        renderNextEpisodeCountdown();
      }
    }, 1000);
  }

  async function handleNaturalSeriesEof(sessionId) {
    if (!state.active || state.manualStopRequested) return;
    const item = state.currentItem;
    if (!item || item.media_type !== "series" || !item.id) return;
    const sidKey = sessionId != null ? Number(sessionId) : Number(item.id);
    if (state.eofHandledSessionId === sidKey || state.nextEpLookupInFlight) return;

    state.eofHandledSessionId = sidKey;
    state.nextEpLookupInFlight = true;
    const itemIdAtEof = item.id;

    try {
      const nextEp = await window.MirmidownApi.get_next_series_episode(Number(itemIdAtEof));
      if (!state.active || state.manualStopRequested || !state.currentItem || state.currentItem.id !== itemIdAtEof) {
        return;
      }
      if (nextEp && nextEp.id) {
        startNextEpisodeCountdown(nextEp);
      } else {
        window.MirmidownApp?.showToast("Você chegou ao último episódio desta série.", "info");
      }
    } catch (_err) {
      // falha de consulta nao interrompe o player
    } finally {
      state.nextEpLookupInFlight = false;
    }
  }

  async function pollPlayerState() {
    if (!state.active) return;
    try {
      const st = await window.MirmidownApi.get_player_state();
      if (!state.active || !st) return;

      // Consome atividade de ponteiro e duplo-clique do painel nativo sem evaluate_js bloqueante
      const nativePtrMs = Number(st.last_pointer_activity_ms) || 0;
      if (nativePtrMs > state.lastPointerActivityMs) {
        const hadBaseline = state.lastPointerActivityMs > 0;
        state.lastPointerActivityMs = nativePtrMs;
        if (hadBaseline) {
          showControls();
        }
      }
      const nativeDblSeq = Number(st.double_click_seq) || 0;
      if (nativeDblSeq > state.lastDoubleClickSeq) {
        const hadBaseline = state.lastDoubleClickSeq >= 0 && state.pollBaselineReady;
        state.lastDoubleClickSeq = nativeDblSeq;
        if (hadBaseline) {
          if (state.miniMode) {
            expandFromMiniPlayer().catch(() => {});
          } else {
            window.MirmidownApi.toggle_fullscreen()
              .then((fsRes) => {
                if (fsRes && fsRes.ok) updateFullscreenUI(fsRes.fullscreen);
              })
              .catch(() => {});
          }
        }
      }
      const nativeResizeSeq = Number(st.window_resize_seq) || 0;
      if (nativeResizeSeq > state.lastWindowResizeSeq) {
        const hadBaseline = state.pollBaselineReady;
        state.lastWindowResizeSeq = nativeResizeSeq;
        if (hadBaseline) {
          requestAnimationFrame(() =>
            requestAnimationFrame(() => {
              if (state.miniMode) {
                syncMiniViewport(true);
              } else {
                syncViewport(true);
                if (state.isFullscreen) updateFullscreenHudOverlay();
              }
            })
          );
        }
      }
      const nativePipClosedSeq = Number(st.pip_closed_seq) || 0;
      if (nativePipClosedSeq > state.lastPipClosedSeq) {
        const hadBaseline = state.pollBaselineReady;
        state.lastPipClosedSeq = nativePipClosedSeq;
        if (hadBaseline && state.active) {
          closePlayer(!state.miniMode);
          return;
        }
      }
      state.pollBaselineReady = true;

      const wasNativePopupOpen = state.nativePopupOpen;
      state.nativePopupOpen = Boolean(st.native_popup_open);
      if (typeof st.transparent_overlay === "boolean") {
        state.transparentOverlay = st.transparent_overlay;
      }
      const serverKind = st.active_menu_kind ? normalizeSelectorKind(st.active_menu_kind) : null;
      const withinUiGuard = performance.now() - state.lastUiToggleAt < POPUP_POLL_GUARD_MS;

      if (!withinUiGuard) {
        if (state.nativePopupOpen) {
          if (serverKind && state.uiOpenKind !== serverKind) {
            state.uiOpenKind = serverKind;
            state.activeKind = serverKind;
            syncTriggerOpenClasses(serverKind);
          }
          clearAutoHide();
        } else if ((wasNativePopupOpen || state.uiOpenKind !== null) && !state.openDropup) {
          if (state.uiOpenKind) {
            state.lastClosedKind = state.uiOpenKind;
            state.lastClosedAt = Date.now();
          }
          state.uiOpenKind = null;
          state.activeKind = null;
          syncTriggerOpenClasses(null);
          scheduleAutoHide();
        }
      } else if (state.uiOpenKind !== null) {
        clearAutoHide();
      }

      const ps = st.state || "stopped";
      const rawPos = Number(st.position);
      const pos = Number.isFinite(rawPos) && rawPos >= 0 ? rawPos : 0;
      const rawDur = Number(st.duration);
      const dur = Number.isFinite(rawDur) && rawDur > 0 ? rawDur : 0;
      const activelyRendering = ps === "playing" || st.core_idle === false || pos > 0.15;
      state.isLive = Boolean(st.is_live);
      state.mediaKind = String(st.media_kind || (state.isLive ? "live" : "vod"));
      const nowMs = Date.now();
      const rawPaused = Boolean(st.paused);
      if (state.pauseTarget !== null && nowMs < state.pauseGuardUntilMs) {
        if (rawPaused === state.pauseTarget) {
          state.pauseGuardUntilMs = 0;
          state.pauseTarget = null;
          state.isPaused = rawPaused;
        } else {
          state.isPaused = state.pauseTarget;
        }
      } else {
        state.pauseGuardUntilMs = 0;
        state.pauseTarget = null;
        state.isPaused = rawPaused;
      }
      state.isPlaying = activelyRendering && !state.isPaused && ps !== "stopped" && ps !== "error";
      state.isMuted = Boolean(st.muted);
      state.duration = dur;
      state.timeshiftEnabled = st.timeshift_enabled !== false;
      state.tsStart = Number.isFinite(Number(st.timeshift_start)) ? Math.max(0, Number(st.timeshift_start)) : 0;
      state.tsEnd = Number.isFinite(Number(st.timeshift_end)) ? Math.max(0, Number(st.timeshift_end)) : 0;
      state.seekable = typeof st.seekable === "boolean"
        ? st.seekable
        : (state.isLive ? (state.timeshiftEnabled && (state.tsEnd - state.tsStart) >= 5) : dur > 0);
      if (st.aspect && st.aspect !== state.aspect) {
        state.aspect = st.aspect;
        populateAspectDropup();
        refreshOpenSettingsPopover();
      }
      if (Boolean(st.fullscreen) !== state.isFullscreen) {
        updateFullscreenUI(Boolean(st.fullscreen));
      }

      const isBuffering =
        (ps === "buffering" || Boolean(st.paused_for_cache)) &&
        !state.isPaused &&
        ps !== "error" &&
        !st.error &&
        ps !== "stopped" &&
        ps !== "reconnecting";
      if (isBuffering) {
        scheduleBufferSpinner();
      } else {
        hideBufferSpinner();
      }

      // Status bar: apenas erro, conexao inicial ou reconexao (buffering usa spinner circular com debounce de 1s)
      if (ps === "error" || st.error) {
        els.statusBar.classList.remove("hidden");
        els.statusBar.classList.add("error");
        els.statusMsg.textContent = st.error || "Falha ao reproduzir este stream.";
        els.retryBtn.classList.remove("hidden");
      } else if (ps === "reconnecting") {
        els.statusBar.classList.remove("hidden", "error");
        els.statusMsg.textContent = "Reconectando stream...";
        els.retryBtn.classList.add("hidden");
      } else if (activelyRendering) {
        els.statusBar.classList.add("hidden");
        els.statusBar.classList.remove("error");
      } else if (ps === "loading" || ps === "connecting") {
        els.statusBar.classList.remove("hidden", "error");
        els.statusMsg.textContent = "Conectando ao stream...";
        els.retryBtn.classList.add("hidden");
      } else {
        els.statusBar.classList.add("hidden");
        els.statusBar.classList.remove("error");
      }

      // Play/Pause e Mute: so atualiza innerHTML quando o estado realmente muda (zero perda de clique)
      renderPlayPauseButton(state.isPaused);
      renderMuteButton(state.isMuted);
      if (document.activeElement !== els.volumeSlider && typeof st.volume === "number") {
        const volVal = Math.max(0, Math.min(100, Math.round(st.volume)));
        state.volume = volVal;
        if (els.volumeSlider) {
          els.volumeSlider.value = String(volVal);
        }
        setVolumeSliderVisual(state.isMuted ? 0 : volVal);
      }

      // Live / Timeshift vs VOD seek bar (com janela de protecao pos-seek sem saltos visuais)
      let displayPos = pos;
      if (state.seekTargetPos !== null && nowMs < state.seekGuardUntilMs) {
        if (Math.abs(pos - state.seekTargetPos) <= 2.5) {
          state.seekGuardUntilMs = 0;
          state.seekTargetPos = null;
          displayPos = pos;
        } else {
          displayPos = state.seekTargetPos;
        }
      } else if (state.seekTargetPos !== null) {
        state.seekGuardUntilMs = 0;
        state.seekTargetPos = null;
      }
      state.position = displayPos;

      if (state.isLive) {
        const info = computeLiveTimelineState(displayPos);
        if (els.liveBadge) els.liveBadge.classList.add("hidden");
        if (els.tsBuf) els.tsBuf.classList.add("hidden");
        if (!state.isSeeking) {
          renderSeekDisplay(displayPos);
        } else {
          applySeekControlsAvailability(info.allowTs, info.isBehind);
        }
      } else {
        if (els.liveBadge) els.liveBadge.classList.add("hidden");
        if (els.tsBuf) els.tsBuf.classList.add("hidden");
        updateLivePillState(false, false);
        const allowVodSeek = Boolean(state.seekable && state.duration > 0);
        applySeekControlsAvailability(allowVodSeek, allowVodSeek);
        if (!state.isSeeking) {
          renderSeekDisplay(displayPos);
        }
      }

      populateTracks(st.tracks || []);
      updateResolutionBadge(st.video_resolution, st.video_width, st.video_height);

      // Fim natural de episodio de serie -> aciona contagem regressiva de 5s para o proximo episodio
      if (
        st.eof_reached === true &&
        st.stop_reason === "eof" &&
        !state.manualStopRequested &&
        state.currentItem &&
        state.currentItem.media_type === "series"
      ) {
        handleNaturalSeriesEof(st.session_id);
      }

      if (!state.miniMode) {
        if (state.isPlaying && !state.hideTimer && !state.controlsHidden && !state.nextEpCardVisible) {
          scheduleAutoHide();
        } else if (!state.isPlaying && state.controlsHidden) {
          showControls();
        }
      }
    } catch (_err) {
      // ignora erro transitorio de polling
    }
  }

  function startPolling() {
    stopPolling();
    state.pollTimer = setInterval(pollPlayerState, 250);
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  async function enterPlayerUI(title, item, isLive, returnSection) {
    state.returnSection = returnSection || state.returnSection || "home";
    state.currentItem = item || null;
    state.isLive = Boolean(isLive);
    state.position = 0;
    state.duration = 0;
    state.seekable = false;
    state.tsStart = 0;
    state.tsEnd = 0;
    exitManualLiveTimeshift();
    state.isSeeking = false;
    state.seekGuardUntilMs = 0;
    state.seekTargetPos = null;
    state.pauseGuardUntilMs = 0;
    state.pauseTarget = null;
    state.renderedPausedState = null;
    state.renderedMutedState = null;
    state.tracksSig = "";
    state.currentTracks = [];
    state.pollBaselineReady = false;
    state.lastViewportSig = "";
    state.manualStopRequested = false;
    state.eofHandledSessionId = null;
    state.nextEpLookupInFlight = false;
    hideBufferSpinner();
    cancelNextEpisodeCountdown();
    if (state.miniMode) {
      state.miniMode = false;
      state.lastMiniViewportSig = "";
      if (els.miniShell) els.miniShell.classList.add("hidden");
      if (window.MirmidownApi && typeof window.MirmidownApi.set_mini_player_mode === "function") {
        await window.MirmidownApi.set_mini_player_mode(false).catch(() => {});
      }
    }
    state.active = true;
    document.documentElement?.classList?.add("player-active");
    document.body?.classList?.add("player-active");

    els.title.textContent = title || "Reproduzindo";
    if (els.liveBadge) els.liveBadge.classList.add("hidden");
    updateResolutionBadge("", 0, 0);
    if (els.tsBuf) els.tsBuf.classList.add("hidden");
    updateLivePillState(state.isLive, false);
    els.elapsed.textContent = "00:00";
    els.duration.classList.remove("is-timeshift");
    els.duration.textContent = state.isLive ? "00:00" : "--:--";
    setSeekSliderProgress(state.isLive ? 100 : 0);
    applySeekControlsAvailability(false, false);
    els.statusBar.classList.remove("hidden", "error");
    els.statusMsg.textContent = "Conectando ao stream...";
    els.retryBtn.classList.add("hidden");
    els.view.classList.remove("controls-hidden");
    applyControlsVisibility(false);

    updateFavButton();
    populateAspectDropup();
    closeAllDropups(true);

    if (window.MirmidownApp && window.MirmidownApp.activatePlayerView) {
      window.MirmidownApp.activatePlayerView();
    }

    // Aguarda layout do #video-viewport estabilizar e ancora o HWND ANTES do libmpv abrir a midia
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    await syncViewport(true);
    startPolling();
  }

  async function openItem(itemId, returnSection, resumePosition = null, returnContext = null) {
    state.returnContext = returnContext || null;
    state.lastPlayArgs = { kind: "item", itemId, returnSection, resumePosition, returnContext: state.returnContext };
    await enterPlayerUI("Carregando...", null, false, returnSection);
    const res = await window.MirmidownApi.play_item(Number(itemId), resumePosition);
    if (!res || !res.ok) {
      await closePlayer(true);
      window.MirmidownApp?.showToast(res?.message || "Não foi possível reproduzir este item.", "error");
      return;
    }
    state.currentItem = res.item || null;
    state.isLive = Boolean(res.is_live);
    exitManualLiveTimeshift();
    els.title.textContent = res.item?.title || "Reproduzindo";
    if (els.liveBadge) els.liveBadge.classList.add("hidden");
    if (els.tsBuf) els.tsBuf.classList.add("hidden");
    updateLivePillState(state.isLive, false);
    if (state.isLive) {
      els.duration.classList.remove("is-timeshift");
      els.duration.textContent = "00:00";
      setSeekSliderProgress(100);
      applySeekControlsAvailability(false, false);
    }
    updateFavButton();
  }

  async function openLocalFile(filePath, title, returnSection) {
    state.returnContext = null;
    state.lastPlayArgs = { kind: "local", filePath, title, returnSection };
    await enterPlayerUI(title || "Arquivo Local", null, false, returnSection);
    const res = await window.MirmidownApi.play_local_file(filePath, title || null);
    if (!res || !res.ok) {
      await closePlayer(true);
      window.MirmidownApp?.showToast(res?.message || "Arquivo local indisponível.", "error");
      return;
    }
    state.currentItem = res.item || null;
    state.isLive = false;
    els.title.textContent = title || res.item?.title || "Arquivo Local";
    els.liveBadge.classList.add("hidden");
    updateLivePillState(false, false);
    updateFavButton();
  }

  async function enterMiniPlayer() {
    if (!state.active) return false;
    if (state.miniMode) {
      updateMiniPlayerMeta();
      await syncMiniViewport(false);
      return true;
    }
    if (state.isFullscreen) {
      if (window.MirmidownApi && typeof window.MirmidownApi.toggle_fullscreen === "function") {
        await window.MirmidownApi.toggle_fullscreen(false).catch(() => {});
      }
      updateFullscreenUI(false);
    }
    cancelNextEpisodeCountdown();
    closeAllDropups(true);
    clearAutoHide();
    hideBufferSpinner();
    state.miniMode = true;
    state.lastMiniViewportSig = "";
    state.lastViewportSig = "";
    document.documentElement?.classList?.remove("player-active");
    document.body?.classList?.remove("player-active");
    if (els.miniShell) els.miniShell.classList.remove("hidden");
    updateMiniPlayerMeta();
    renderPlayPauseButton(state.isPaused, true);
    await new Promise((resolve) => requestAnimationFrame(resolve));
    await syncMiniViewport(true);
    return true;
  }

  async function expandFromMiniPlayer() {
    if (!state.active || !state.miniMode) return false;
    if (els.miniShell) els.miniShell.classList.add("hidden");
    state.miniMode = false;
    state.lastMiniViewportSig = "";
    state.lastViewportSig = "";
    if (window.MirmidownApi && typeof window.MirmidownApi.set_mini_player_mode === "function") {
      await window.MirmidownApi.set_mini_player_mode(false).catch(() => {});
    }
    document.documentElement?.classList?.add("player-active");
    document.body?.classList?.add("player-active");
    if (window.MirmidownApp && typeof window.MirmidownApp.activatePlayerView === "function") {
      window.MirmidownApp.activatePlayerView();
    }
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    await syncViewport(true);
    showControls();
    return true;
  }

  async function closePlayer(navigateBack = true) {
    if (!state.active) return;
    const returnCtx = state.returnContext;
    const wasMini = state.miniMode;
    state.returnContext = null;
    state.manualStopRequested = true;
    cancelNextEpisodeCountdown();
    state.active = false;
    state.miniMode = false;
    state.lastMiniViewportSig = "";
    if (els.miniShell) els.miniShell.classList.add("hidden");
    document.documentElement?.classList?.remove("player-active");
    document.body?.classList?.remove("player-active");
    exitManualLiveTimeshift();
    updateResolutionBadge("", 0, 0);
    stopPolling();
    clearAutoHide();
    hideBufferSpinner();
    closeAllDropups(true);
    updateFullscreenUI(false);
    if (wasMini && window.MirmidownApi && typeof window.MirmidownApi.set_mini_player_mode === "function") {
      await window.MirmidownApi.set_mini_player_mode(false).catch(() => {});
    }
    hideViewport();
    await window.MirmidownApi.stop_playback().catch(() => {});
    if (navigateBack && window.MirmidownApp) {
      if (returnCtx && returnCtx.view === "details" && typeof window.MirmidownApp.returnToDetailContext === "function") {
        await window.MirmidownApp.returnToDetailContext(returnCtx);
      } else if (typeof window.MirmidownApp.navigate === "function") {
        window.MirmidownApp.navigate(state.returnSection || "home", { forceHistoryRefresh: true });
      }
    }
  }

  function bindEvents() {
    cacheElements();

    els.view.addEventListener("mousemove", () => showControls());
    els.view.addEventListener("click", (e) => {
      if (!e.target.closest(".dropup") && !e.target.closest(".player-settings-wrap") && performance.now() - state.lastUiToggleAt >= 120) {
        closeAllDropups(true);
      }
      showControls();
    });

    if (els.viewport) {
      els.viewport.addEventListener("dblclick", async (e) => {
        e.preventDefault();
        const res = await window.MirmidownApi.toggle_fullscreen();
        if (res && res.ok) updateFullscreenUI(res.fullscreen);
      });
    }

    els.backBtn.addEventListener("click", () => closePlayer(true));
    if (els.stopBtn) {
      els.stopBtn.addEventListener("click", () => closePlayer(true));
    }

    if (els.nextEpPlayBtn) {
      els.nextEpPlayBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        playNextEpisodeNow();
      });
    }
    if (els.nextEpCancelBtn) {
      els.nextEpCancelBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        cancelNextEpisodeCountdown();
      });
    }

    els.retryBtn.addEventListener("click", () => {
      if (!state.lastPlayArgs) return;
      if (state.lastPlayArgs.kind === "item") {
        openItem(
          state.lastPlayArgs.itemId,
          state.lastPlayArgs.returnSection,
          state.lastPlayArgs.resumePosition,
          state.lastPlayArgs.returnContext || null
        );
      } else if (state.lastPlayArgs.kind === "local") {
        openLocalFile(state.lastPlayArgs.filePath, state.lastPlayArgs.title, state.lastPlayArgs.returnSection);
      }
    });

    els.playPauseBtn.addEventListener("click", () => {
      togglePlayPauseOptimistic();
    });

    if (els.miniPlayBtn) {
      els.miniPlayBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        togglePlayPauseOptimistic();
      });
    }
    if (els.miniExpandBtn) {
      els.miniExpandBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        expandFromMiniPlayer().catch(() => {});
      });
    }
    if (els.miniCloseBtn) {
      els.miniCloseBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        closePlayer(false);
      });
    }

    if (els.seekBackBtn) {
      els.seekBackBtn.addEventListener("click", () => {
        performRelativeSeek(-SEEK_STEP_SECS);
      });
    }
    if (els.seekFwdBtn) {
      els.seekFwdBtn.addEventListener("click", () => {
        performRelativeSeek(SEEK_STEP_SECS);
      });
    }

    els.muteBtn.addEventListener("click", async () => {
      await window.MirmidownApi.toggle_mute();
      pollPlayerState();
    });

    if (els.volumeSlider) {
      const initVol = Number(els.volumeSlider.value);
      if (Number.isFinite(initVol)) {
        state.volume = Math.max(0, Math.min(100, Math.round(initVol)));
      }
      setVolumeSliderVisual(state.volume);
      els.volumeSlider.addEventListener("input", () => {
        const vol = Math.max(0, Math.min(100, Math.round(Number(els.volumeSlider.value) || 0)));
        state.volume = vol;
        setVolumeSliderVisual(vol);
        window.MirmidownApi.set_volume(vol).catch(() => {});
        showControls();
      });
    }

    const beginSeekDrag = () => {
      if (!isSeekInteractive()) return;
      state.isSeeking = true;
      clearAutoHide();
    };
    els.seekSlider.addEventListener("pointerdown", beginSeekDrag);
    els.seekSlider.addEventListener("mousedown", beginSeekDrag);

    // Preview fluido durante arraste sem disparar comandos redundantes ao libmpv
    els.seekSlider.addEventListener("input", () => {
      if (!isSeekInteractive()) return;
      state.isSeeking = true;
      clearAutoHide();
      const ratio = Math.max(0, Math.min(1, Number(els.seekSlider.value) / 1000));
      setSeekSliderProgress(ratio * 100);
      if (state.isLive) {
        const anchor = getCurrentLiveAnchor(state.position);
        const span = Math.max(0, anchor - state.tsStart);
        if (span >= 5) {
          const previewPos = state.tsStart + ratio * span;
          const behind = Math.max(0, anchor - previewPos);
          const inTs = ratio < 0.99 && behind > LIVE_SNAP_TOLERANCE_SECS;
          updateLivePillState(true, inTs);
          if (els.duration) {
            els.duration.classList.toggle("is-timeshift", inTs);
            els.duration.textContent = inTs ? `Timeshift -${fmtTime(behind)}` : fmtTime(previewPos);
          }
        }
      } else if (state.duration > 0) {
        els.elapsed.textContent = fmtTime(ratio * state.duration);
      }
    });

    els.seekSlider.addEventListener("pointerup", clearSeekingState);
    els.seekSlider.addEventListener("mouseup", clearSeekingState);
    els.seekSlider.addEventListener("pointercancel", clearSeekingState);
    els.seekSlider.addEventListener("blur", clearSeekingState);
    window.addEventListener("pointerup", clearSeekingState);

    els.seekSlider.addEventListener("change", async () => {
      if (!isSeekInteractive()) {
        clearSeekingState();
        return;
      }
      const ratio = Math.max(0, Math.min(1, Number(els.seekSlider.value) / 1000));
      if (state.isLive) {
        if (ratio >= 0.99) {
          state.isSeeking = false;
          if (state.liveManualTimeshift) {
            await seekToLive();
          } else {
            renderSeekDisplay(state.position);
          }
          return;
        }
        enterManualLiveTimeshift(state.position);
        const anchor = getCurrentLiveAnchor(state.position);
        const span = Math.max(0, anchor - state.tsStart);
        if (span >= 5) {
          const target = Math.max(state.tsStart, Math.min(anchor, state.tsStart + ratio * span));
          if (anchor - target <= LIVE_SNAP_TOLERANCE_SECS) {
            state.isSeeking = false;
            await seekToLive();
            return;
          }
          state.seekTargetPos = target;
          state.seekGuardUntilMs = Date.now() + SEEK_GUARD_MS;
          state.position = target;
          renderSeekDisplay(target);
          await window.MirmidownApi.seek_timeshift(target);
        }
      } else if (state.duration > 0) {
        const target = ratio * state.duration;
        state.seekTargetPos = target;
        state.seekGuardUntilMs = Date.now() + SEEK_GUARD_MS;
        state.position = target;
        renderSeekDisplay(target);
        await window.MirmidownApi.seek(target);
      }
      state.isSeeking = false;
      scheduleAutoHide();
    });

    if (els.liveEdgeBtn) {
      els.liveEdgeBtn.addEventListener("click", () => {
        seekToLive().catch(() => {});
      });
    }

    els.fsBtn.addEventListener("click", async () => {
      const res = await window.MirmidownApi.toggle_fullscreen();
      if (res && res.ok) updateFullscreenUI(res.fullscreen);
    });

    els.favBtn.addEventListener("click", async () => {
      if (!state.currentItem || !state.currentItem.id) return;
      const res = await window.MirmidownApi.toggle_favorite(state.currentItem.id);
      if (res && res.ok) {
        state.currentItem.is_favorite = Boolean(res.is_favorite);
        updateFavButton();
        window.MirmidownApp?.syncFavoriteAcrossDOM(state.currentItem.id, state.currentItem.is_favorite);
        window.MirmidownApp?.showToast(
          state.currentItem.is_favorite ? "Adicionado aos favoritos." : "Removido dos favoritos.",
          "success"
        );
      }
    });

    // Botao unico de engrenagem (Player 3.0 estilo YouTube) + fallback para dropups legados
    const bindMenuTrigger = (btn, kindKey) => {
      if (!btn) return;
      const onTriggerDown = (e) => {
        if (typeof e.button === "number" && e.button !== 0) return;
        const nowPerf = performance.now();
        // Evita disparo duplo quando o navegador emite pointerdown seguido de mousedown para o mesmo clique fisico
        if (e.type === "mousedown" && nowPerf - state.lastTriggerDownAt < 60) {
          e.preventDefault();
          e.stopPropagation();
          state.suppressNextClick = true;
          return;
        }
        state.lastTriggerDownAt = nowPerf;
        state.suppressNextClick = true;
        handleTriggerPress(kindKey, btn, e);
      };
      btn.addEventListener("pointerdown", onTriggerDown);
      btn.addEventListener("mousedown", onTriggerDown);
      btn.addEventListener("pointercancel", () => {
        state.suppressNextClick = false;
      });
      btn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (state.suppressNextClick) {
          state.suppressNextClick = false;
          return;
        }
        handleTriggerPress(kindKey, btn, e);
      });
    };

    if (els.settingsBtn) {
      bindMenuTrigger(els.settingsBtn, "settings");
    }
    document.querySelectorAll(".dropup-trigger[data-dropup]").forEach((btn) => {
      bindMenuTrigger(btn, btn.getAttribute("data-dropup"));
    });

    // ResizeObserver garante alinhamento pixel-perfect do HWND nativo do libmpv sem disparos redundantes
    state.resizeObserver = new ResizeObserver(() => {
      if (!state.active) return;
      if (state.miniMode) syncMiniViewport(false);
      else syncViewportBounds(false);
    });
    if (els.viewport) {
      state.resizeObserver.observe(els.viewport);
    }
    if (els.miniVideoSlot) {
      state.resizeObserver.observe(els.miniVideoSlot);
    }
    window.addEventListener("resize", () => {
      if (state.active) {
        requestAnimationFrame(() =>
          requestAnimationFrame(() => {
            if (state.miniMode) {
              syncMiniViewport(true);
            } else {
              syncViewport(true);
              if (state.isFullscreen) updateFullscreenHudOverlay();
            }
          })
        );
      }
    });
    document.addEventListener("fullscreenchange", () => {
      if (state.active && Boolean(document.fullscreenElement) !== state.isFullscreen) {
        updateFullscreenUI(Boolean(document.fullscreenElement));
      }
    });

    // Atalhos de teclado unificados durante a reproducao
    window.addEventListener("keydown", async (e) => {
      if (!state.active || state.miniMode) return;
      if (e.ctrlKey || e.altKey || e.metaKey) return;
      if (isEditableTarget(e.target) || isEditableTarget(document.activeElement)) {
        return;
      }
      if (e.code === "Space" || e.key === " " || e.key === "Spacebar") {
        e.preventDefault();
        await togglePlayPauseOptimistic();
      } else if (e.key === "ArrowUp" || e.key === "w" || e.key === "W") {
        e.preventDefault();
        await adjustVolume(VOLUME_STEP);
      } else if (e.key === "ArrowDown" || e.key === "s" || e.key === "S") {
        e.preventDefault();
        await adjustVolume(-VOLUME_STEP);
      } else if (e.key === "ArrowLeft" || e.key === "a" || e.key === "A") {
        e.preventDefault();
        await performRelativeSeek(-SEEK_STEP_SECS);
      } else if (e.key === "ArrowRight" || e.key === "d" || e.key === "D") {
        e.preventDefault();
        await performRelativeSeek(SEEK_STEP_SECS);
      } else if (e.key === "f" || e.key === "F") {
        e.preventDefault();
        const res = await window.MirmidownApi.toggle_fullscreen();
        if (res && res.ok) updateFullscreenUI(res.fullscreen);
      } else if (e.key === "m" || e.key === "M") {
        e.preventDefault();
        const res = await window.MirmidownApi.toggle_mute();
        if (res && res.ok && typeof res.muted === "boolean") {
          state.isMuted = res.muted;
          renderMuteButton(state.isMuted);
          setVolumeSliderVisual(state.isMuted ? 0 : state.volume);
        }
        showControls();
      } else if (e.key === "Escape") {
        e.preventDefault();
        if (state.nextEpCardVisible) {
          cancelNextEpisodeCountdown();
        } else if (state.openDropup || state.uiOpenKind || state.activeKind || state.nativePopupOpen) {
          closeAllDropups(true);
        } else if (state.isFullscreen) {
          const res = await window.MirmidownApi.toggle_fullscreen(false);
          if (res && res.ok) updateFullscreenUI(false);
        } else {
          closePlayer(true);
        }
      }
    });
  }

  window.MirmidownPlayer = {
    init: bindEvents,
    openItem,
    openLocalFile,
    closePlayer,
    enterMiniPlayer,
    expandFromMiniPlayer,
    isActive: () => state.active,
    isMiniMode: () => state.miniMode,
    getUiOpenKind: () => state.uiOpenKind,
    getSettingsMenuState: () => ({
      open: state.uiOpenKind === "settings",
      level: state.settingsLevel,
      section: state.settingsSection,
    }),
    isLiveManualTimeshift: () => state.liveManualTimeshift,
    syncViewport,
    syncViewportBounds,
    seekToLive,
    startNextEpisodeCountdown,
    cancelNextEpisodeCountdown,
  };
})();
