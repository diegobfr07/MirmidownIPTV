/* SPA principal do Mirmidown IPTV (HTML5 / CSS3 / JS + PyWebView + libmpv) */
(function () {
  const appState = {
    currentSection: "home",
    revision: 1,
    sources: [],
    activeSource: null,
    preloadedBundle: null,
    loadedRevision: {
      home: 0,
      live: 0,
      movies: 0,
      series: 0,
      my_list: 0,
      downloads: 0,
      lists: 0,
      booster: 0,
      settings: 0,
    },
    catalog: {
      live: { category: "Todas", search: "", categories: [], items: [], offset: 0, hasMore: false, loadingMore: false, prefetchedUrls: new Set() },
      movies: { category: "Todas", search: "", categories: [], items: [], offset: 0, hasMore: false, loadingMore: false, prefetchedUrls: new Set() },
      series: { category: "Todas", search: "", categories: [], items: [], offset: 0, hasMore: false, loadingMore: false, prefetchedUrls: new Set() },
    },
    detailSynopsisSeq: 0,
    myListTab: "favorites",
    myListSearchQuery: "",
    myListCache: null,
    catalogSearchDebounceTimer: null,
    downloadsSearchQuery: "",
    downloadsDataCache: null,
    downloadsPollTimer: null,
    downloadSyncTimer: null,
    prevDownloadStatusById: {},
    dlLocalRefreshInFlight: false,
    downloadSettings: { max_concurrent: 0, speed_limit_mbs: 0 },
    dlSliderDragging: false,
    dlSaveDebounceTimer: null,
    dlSettingsPendingSave: false,
    downloadStatusMap: { active_count: 0, has_active: false, by_item_id: {}, by_url: {}, by_title: {} },
    syncPollTimer: null,
    syncingSourceId: null,
    sourceSyncFeedback: {},
    batchPollTimer: null,
    batchState: null,
    batchModalOpen: false,
    batchLastApproved: 0,
    batchFirstActivatedHandled: false,
    analysisPollTimer: null,
    analysisState: null,
    analysisLastDone: 0,
    sourcesExpanded: false,
    sourcesFilter: "all",
    sourcesQuery: "",
    sidebarCatalogCounts: { sourceId: null, revision: 0, live: 0, movie: 0, series: 0 },
    boosterIncludeVpns: false,
    boosterScanData: null,
    boosterLastResult: null,
    boosterDnsStatus: null,
    boosterDnsLatency: null,
    boosterBusy: false,
    boosterDnsBusy: false,
    boosterSubTab: "perf",
    telemetryBottomTab: "chart",
    telemetryWindowSecs: 60,
    telemetryPollTimer: null,
    telemetryActive: false,
    telemetryData: null,
    startupAutoBoostRan: false,
    currentDetailContext: null,
    playerReturnContext: null,
  };

  const SETTINGS_SOURCES_COLLAPSED_LIMIT = 15;
  const SETTINGS_LARGE_SOURCE_MIN_ITEMS = 10000;

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function normalizeSearchText(value) {
    return String(value ?? "")
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "")
      .toLowerCase();
  }

  function tokenizeSearchQuery(query) {
    return normalizeSearchText(query).trim().split(/\s+/).filter(Boolean);
  }

  function matchesAllSearchTokens(haystack, query) {
    const tokens = tokenizeSearchQuery(query);
    if (!tokens.length) return true;
    const normHay = normalizeSearchText(haystack);
    return tokens.every((tok) => normHay.includes(tok));
  }

  function fmtInt(n) {
    return Number(n || 0).toLocaleString("pt-BR");
  }

  function fmtBytes(bytes) {
    const b = Number(bytes || 0);
    if (b <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const idx = Math.min(units.length - 1, Math.floor(Math.log(b) / Math.log(1024)));
    return `${(b / Math.pow(1024, idx)).toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
  }

  function fmtTime(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const pad = (x) => String(x).padStart(2, "0");
    return h > 0 ? `${pad(h)}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
  }

  function initials(title) {
    const parts = String(title || "IP").trim().split(/\s+/).filter(Boolean);
    if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
    return String(title || "IP").slice(0, 2).toUpperCase();
  }

  function ico(name) {
    return window.MirmidownIcons.get(name);
  }

  function showToast(message, type = "info") {
    const root = document.getElementById("toast-root");
    if (!root) return;
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    root.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.25s ease";
      setTimeout(() => el.remove(), 260);
    }, 3400);
  }

  function openModal(title, bodyHtml, footerHtml) {
    const root = document.getElementById("modal-root");
    if (!root) return null;
    root.innerHTML = `
      <div class="modal-card">
        <div class="modal-header">
          <h3 class="modal-title">${esc(title)}</h3>
          <button type="button" class="btn btn-secondary btn-icon btn-sm" id="modal-close-x" title="Fechar">
            <span class="btn-ico">${ico("cancel")}</span>
          </button>
        </div>
        <div class="modal-body">${bodyHtml}</div>
        <div class="modal-footer">${footerHtml || ""}</div>
      </div>
    `;
    root.classList.remove("hidden");
    const closeBtn = root.querySelector("#modal-close-x");
    if (closeBtn) closeBtn.addEventListener("click", closeModal);
    root.onclick = (e) => {
      if (e.target === root) closeModal();
    };
    return root;
  }

  function closeModal() {
    const root = document.getElementById("modal-root");
    if (root) {
      root.classList.add("hidden");
      root.innerHTML = "";
    }
  }

  function updateDownloadsBadge(count) {
    const badge = document.getElementById("nav-downloads-badge");
    if (!badge) return;
    const n = Math.max(0, Number(count || 0));
    badge.textContent = String(n);
    badge.classList.toggle("hidden", n <= 0);
  }

  function fmtSpeed(bps, mbps) {
    const b = Number(bps || 0);
    if (b <= 0) return "--";
    if (b >= 1024 * 1024) {
      const m = typeof mbps === "number" && mbps > 0 ? mbps : b / (1024 * 1024);
      return `${m.toFixed(2)} MB/s`;
    }
    return `${(b / 1024).toFixed(0)} KB/s`;
  }

  /* =========================================================
     PRE-CARREGAMENTO PESADO NA TELA DE ABERTURA (#boot-splash)
     ========================================================= */
  function scheduleStartupAutoBoost(boot) {
    if (!boot || !boot.auto_boost_on_startup || appState.startupAutoBoostRan) return;
    if (!window.MirmidownApi || typeof window.MirmidownApi.booster_activate !== "function") return;
    appState.startupAutoBoostRan = true;
    setTimeout(async () => {
      try {
        const res = await window.MirmidownApi.booster_activate(false);
        if (res && res.ok) {
          appState.boosterLastResult = res;
        }
      } catch (_err) {
        // execucao silenciosa em background
      }
    }, 120);
  }

  async function runStartupWithSplash() {
    const overlay = document.getElementById("boot-splash");
    const statusEl = document.getElementById("splash-status-text");
    const detailEl = document.getElementById("splash-detail-text");
    const pctEl = document.getElementById("splash-pct-text");
    const barEl = document.getElementById("splash-progress-bar");

    const setSplash = (pct, label, detail) => {
      const clamped = Math.max(0, Math.min(100, Math.round(pct)));
      if (statusEl && label) statusEl.textContent = label;
      if (detailEl && detail !== undefined) detailEl.textContent = detail;
      if (pctEl) pctEl.textContent = `${clamped}%`;
      if (barEl) barEl.style.width = `${clamped}%`;
    };

    try {
      setSplash(5, "Inicializando Mirmidown IPTV...", "Verificando fontes IPTV cadastradas...");
      const boot = await window.MirmidownApi.get_bootstrap();
      appState.revision = boot.revision || 1;
      appState.sources = boot.sources || [];
      appState.activeSource = boot.active_source || null;
      if (boot.sync_state && boot.sync_state.running && boot.sync_state.source_id != null) {
        const runningSid = Number(boot.sync_state.source_id);
        appState.syncingSourceId = runningSid;
        appState.sourceSyncFeedback[runningSid] = {
          state: "syncing",
          message: boot.sync_state.message || "Sincronizando catálogo...",
        };
        attachSyncPolling(runningSid);
      }
      if (boot.batch_state && boot.batch_state.running) {
        startBatchImportTracking(boot.batch_state, false);
      }
      renderSourceControls();
      updateDownloadsBadge(Number(boot.downloads_active_count || 0));

      // Sem nenhuma fonte IPTV cadastrada: pula etapas 2 e 3 imediatamente e abre Listas
      if (!boot.sources || boot.sources.length === 0 || !boot.has_active_source) {
        await window.MirmidownApi.start_boot_preload().catch(() => {});
        await renderHomeView(true);
        if (overlay) {
          overlay.classList.add("fade-out");
          setTimeout(() => overlay.remove(), 300);
        }
        if (!boot.sources || boot.sources.length === 0) {
          await navigate("lists");
        }
        scheduleStartupAutoBoost(boot);
        return;
      }

      // Dispara o pre-carregamento pesado em paralelo (Etapa 1 DB -> Etapa 2 4 abas RAM -> Etapa 3 miniaturas)
      await window.MirmidownApi.start_boot_preload();

      const maxWaitDeadline = performance.now() + 13000;
      while (performance.now() < maxWaitDeadline) {
        const st = await window.MirmidownApi.get_boot_preload_status();
        if (st) {
          setSplash(st.progress || 10, st.label || "Aquecendo catálogo...", st.detail || "");
          if (st.done || st.skipped) {
            break;
          }
        }
        await new Promise((r) => setTimeout(r, 120));
      }

      // Hidrata todas as 4 abas principais diretamente da RAM pre-carregada
      const bundle = await window.MirmidownApi.get_preloaded_catalog_bundle();
      if (bundle) {
        appState.preloadedBundle = bundle;
        await renderHomeView(true, bundle.home);
        if (bundle.live) {
          appState.catalog.live.categories = bundle.live.categories || [];
          appState.catalog.live.items = bundle.live.items || [];
        }
        if (bundle.movies) {
          appState.catalog.movies.categories = bundle.movies.categories || [];
          appState.catalog.movies.items = bundle.movies.items || [];
        }
        if (bundle.series) {
          appState.catalog.series.categories = bundle.series.categories || [];
          appState.catalog.series.items = bundle.series.items || [];
        }
      } else {
        await renderHomeView(true);
      }

      setSplash(100, "Pronto!", "Interface liberada com catálogo e miniaturas aquecidos.");
      scheduleStartupAutoBoost(boot);
    } catch (err) {
      showToast(`Aviso na inicialização: ${err?.message || err}`, "error");
    }

    if (overlay) {
      overlay.classList.add("fade-out");
      setTimeout(() => overlay.remove(), 380);
    }
  }

  /* =========================================================
     CONTROLES DE FONTE (CARD LATERAL) E BUSCA CONTEXTUAL POR ABA
     ========================================================= */
  function resolveActiveSourceForSidebar() {
    const cur = appState.activeSource;
    if (cur && cur.id != null) {
      const fresh = (appState.sources || []).find((s) => Number(s.id) === Number(cur.id));
      if (fresh) return fresh;
      return cur;
    }
    return (appState.sources || []).find((s) => Boolean(s.is_active)) || null;
  }

  function updateSidebarCatalogCounts(explicitCounts = null) {
    const wrap = document.getElementById("sidebar-catalog-counts");
    const liveEl = document.getElementById("scc-live");
    const liveVal = document.getElementById("scc-live-val");
    const moviesEl = document.getElementById("scc-movies");
    const moviesVal = document.getElementById("scc-movies-val");
    const seriesEl = document.getElementById("scc-series");
    const seriesVal = document.getElementById("scc-series-val");
    if (!wrap) return;

    const active = resolveActiveSourceForSidebar();
    if (!active) {
      wrap.classList.add("hidden");
      return;
    }

    const activeId = Number(active.id);
    if (explicitCounts && typeof explicitCounts === "object") {
      appState.sidebarCatalogCounts = {
        sourceId: activeId,
        revision: appState.revision,
        live: Number(explicitCounts.live || 0),
        movie: Number(explicitCounts.movie || 0),
        series: Number(explicitCounts.series || 0),
      };
    }

    const cached = appState.sidebarCatalogCounts;
    const cachedTotal = cached.live + cached.movie + cached.series;
    const useCached = cached.sourceId === activeId && cached.revision === appState.revision && cachedTotal > 0;
    const live = useCached ? cached.live : Number(active.live_count || 0);
    const movie = useCached ? cached.movie : Number(active.movie_count || 0);
    const series = useCached ? cached.series : Number(active.series_count || 0);

    if (live + movie + series <= 0) {
      wrap.classList.add("hidden");
      return;
    }

    wrap.classList.remove("hidden");
    if (liveVal) liveVal.textContent = fmtInt(live);
    if (moviesVal) moviesVal.textContent = fmtInt(movie);
    if (seriesVal) seriesVal.textContent = fmtInt(series);
    if (liveEl) liveEl.title = `Canais ao vivo: ${fmtInt(live)}`;
    if (moviesEl) moviesEl.title = `Filmes: ${fmtInt(movie)}`;
    if (seriesEl) seriesEl.title = `Séries: ${fmtInt(series)}`;
  }

  function updateActiveSourceSidebarBadge() {
    const active = resolveActiveSourceForSidebar();
    const card = document.getElementById("active-source-card");
    const pill = document.getElementById("asc-status-pill");
    const statusTxt = document.getElementById("asc-status-text");
    if (!pill || !statusTxt) return;

    const applyStatus = (cls, label, title) => {
      pill.className = cls;
      pill.title = title;
      if (card) card.title = title;
      statusTxt.textContent = label;
      updateSidebarCatalogCounts();
    };

    if (!active) {
      applyStatus("asc-status offline", "Offline", "Nenhuma fonte ativa");
      return;
    }

    const activeSid = Number(active.id);
    const fb = appState.sourceSyncFeedback[activeSid] || null;
    const rawStatus = String(active.last_status || "").trim().toLowerCase();
    const isSyncingActive =
      (appState.syncingSourceId !== null && Number(appState.syncingSourceId) === activeSid) ||
      fb?.state === "syncing" ||
      rawStatus === "syncing";

    if (isSyncingActive) {
      applyStatus(
        "asc-status is-syncing",
        "Sincronizando",
        fb?.message || "Sincronizando catálogo em segundo plano..."
      );
      return;
    }

    const isErrorActive =
      fb?.state === "error" ||
      ["error", "invalid", "offline", "failed"].includes(rawStatus);
    if (isErrorActive) {
      applyStatus(
        "asc-status offline is-error",
        "Offline",
        fb?.message || active.last_status_message || "Falha na sincronização da fonte ativa"
      );
      return;
    }

    const isOnline =
      fb?.state === "active" ||
      rawStatus === "ok" ||
      rawStatus === "valid" ||
      Number(active.item_count || 0) > 0;
    if (isOnline) {
      applyStatus(
        "asc-status online",
        "Online",
        fb?.message || active.last_status_message || "Fonte ativa online"
      );
      return;
    }

    applyStatus("asc-status offline", "Offline", active.last_status_message || "Aguardando sincronização");
  }

  function renderSourceControls() {
    const active = resolveActiveSourceForSidebar();
    if (active) {
      appState.activeSource = active;
    }
    updateActiveSourceSidebarBadge();
  }

  const TOPBAR_SEARCH_PLACEHOLDERS = {
    home: "Buscar",
    live: "Buscar canais...",
    movies: "Buscar filmes...",
    series: "Buscar séries...",
    my_list: "Buscar favoritos...",
    downloads: "Buscar downloads...",
    lists: "Buscar listas...",
    booster: "Buscar",
    settings: "Buscar",
    help: "Buscar",
    detail: "Buscar",
    search: "Buscar",
    player: "Buscar",
  };

  function updateTopbarSearchContext(section) {
    const topbar = document.getElementById("topbar");
    const form = document.getElementById("global-search-form");
    const input = document.getElementById("global-search-input");

    if (topbar) {
      topbar.classList.remove("topbar-hidden");
    }
    if (form) {
      form.classList.remove("hidden");
    }
    if (!input) return;

    input.placeholder = TOPBAR_SEARCH_PLACEHOLDERS[section] || "Buscar";
    if (section === "live" || section === "movies" || section === "series") {
      input.value = appState.catalog[section]?.search || "";
    } else if (section === "my_list") {
      input.value = appState.myListSearchQuery || "";
    } else if (section === "downloads") {
      input.value = appState.downloadsSearchQuery || "";
    } else if (section === "lists") {
      input.value = appState.sourcesQuery || "";
    } else if (section !== "search") {
      input.value = "";
    }
  }

  async function refreshSourcesState() {
    const boot = await window.MirmidownApi.get_bootstrap();
    appState.revision = boot.revision || appState.revision;
    appState.sources = boot.sources || [];
    appState.activeSource = boot.active_source || null;
    if (boot.sync_state && boot.sync_state.running && boot.sync_state.source_id != null) {
      const sid = Number(boot.sync_state.source_id);
      appState.syncingSourceId = sid;
      appState.sourceSyncFeedback[sid] = {
        state: "syncing",
        message: boot.sync_state.message || "Sincronizando catálogo...",
      };
      if (!appState.syncPollTimer) {
        attachSyncPolling(sid);
      }
    }
    if (boot.batch_state) {
      appState.batchState = boot.batch_state;
    }
    renderSourceControls();
  }

  /* =========================================================
     TRIAGEM AUTOMATICA EM LOTE (MODAL + BARRA EM SEGUNDO PLANO)
     ========================================================= */
  function openBatchImportModal(initialStatus = null) {
    if (initialStatus) {
      appState.batchState = initialStatus;
    }
    appState.batchModalOpen = true;
    const modal = document.getElementById("batch-import-modal");
    if (modal) {
      modal.classList.remove("hidden");
    }
    updateBatchProgressUI(appState.batchState);
  }

  function minimizeBatchImportModal() {
    appState.batchModalOpen = false;
    const modal = document.getElementById("batch-import-modal");
    if (modal) {
      modal.classList.add("hidden");
    }
    updateBatchProgressUI(appState.batchState);
  }

  function closeBatchImportModal() {
    appState.batchModalOpen = false;
    const modal = document.getElementById("batch-import-modal");
    if (modal) {
      modal.classList.add("hidden");
    }
  }

  function updateBatchProgressUI(st) {
    const bgBanner = document.getElementById("batch-bg-banner");
    if (!st) {
      if (bgBanner) bgBanner.classList.add("hidden");
      return;
    }

    const tested = Number(st.tested ?? st.done ?? 0);
    const total = Number(st.total ?? 0);
    const approved = Number(st.approved ?? 0);
    const failed = Number(st.failed ?? 0);
    const pct = total > 0 ? Math.min(100, Math.round((tested / total) * 100)) : 0;
    const running = Boolean(st.running);
    const cancelling = Boolean(st.cancel_requested);

    const testedEl = document.getElementById("batch-modal-tested");
    const pctEl = document.getElementById("batch-modal-pct");
    const barEl = document.getElementById("batch-modal-bar");
    const approvedEl = document.getElementById("batch-modal-approved");
    const failedEl = document.getElementById("batch-modal-failed");
    const hostEl = document.getElementById("batch-modal-host");
    const firstBanner = document.getElementById("batch-first-active-banner");
    const firstNameEl = document.getElementById("batch-first-active-name");
    const stopBtn = document.getElementById("batch-stop-btn");

    if (testedEl) testedEl.textContent = `Testadas: ${fmtInt(tested)} / ${fmtInt(total)}`;
    if (pctEl) pctEl.textContent = `${pct}%`;
    if (barEl) barEl.style.width = `${pct}%`;
    if (approvedEl) approvedEl.textContent = fmtInt(approved);
    if (failedEl) failedEl.textContent = fmtInt(failed);
    if (hostEl) {
      hostEl.textContent = cancelling
        ? "Interrompendo validação..."
        : st.current_host || (running ? "Validando servidores..." : "Finalizado");
    }

    const hasFirstActive = Boolean(st.first_activated_id || st.first_activated_label);
    if (firstBanner) {
      firstBanner.classList.toggle("hidden", !hasFirstActive);
    }
    if (firstNameEl) {
      firstNameEl.textContent = st.first_activated_label ? `Lista ativa: ${st.first_activated_label}` : "";
    }
    if (stopBtn) {
      stopBtn.disabled = !running || cancelling;
    }

    if (bgBanner) {
      bgBanner.classList.toggle("hidden", !running);
      const bgText = document.getElementById("batch-bg-text");
      const bgBar = document.getElementById("batch-bg-bar");
      const bgStop = document.getElementById("batch-bg-stop-btn");
      if (bgText) {
        bgText.textContent = cancelling
          ? `Interrompendo validação: ${fmtInt(tested)}/${fmtInt(total)} · ${fmtInt(approved)} aprovadas · ${fmtInt(failed)} reprovadas`
          : `Validando listas em segundo plano: ${fmtInt(tested)}/${fmtInt(total)} · ${fmtInt(approved)} aprovadas · ${fmtInt(failed)} reprovadas`;
      }
      if (bgBar) bgBar.style.width = `${pct}%`;
      if (bgStop) bgStop.disabled = !running || cancelling;
    }
  }

  async function stopBatchImport() {
    const stopBtn = document.getElementById("batch-stop-btn");
    const bgStop = document.getElementById("batch-bg-stop-btn");
    if (stopBtn) stopBtn.disabled = true;
    if (bgStop) bgStop.disabled = true;
    try {
      const res = await window.MirmidownApi.cancel_batch_import();
      if (res && res.status) {
        appState.batchState = res.status;
        updateBatchProgressUI(res.status);
      }
      showToast("Interrompendo validação em lote...", "info");
    } catch (_err) {
      // polling atualizara estado final
    }
  }

  function startBatchImportTracking(initialStatus, openModalNow = true) {
    appState.batchState = initialStatus || null;
    appState.batchLastApproved = Number(initialStatus?.approved || 0);
    appState.batchFirstActivatedHandled = Boolean(initialStatus?.first_activated_id);
    if (openModalNow) {
      openBatchImportModal(initialStatus);
    } else {
      updateBatchProgressUI(initialStatus);
    }
    attachBatchImportPolling();
  }

  function attachBatchImportPolling() {
    if (appState.batchPollTimer) {
      clearInterval(appState.batchPollTimer);
      appState.batchPollTimer = null;
    }

    appState.batchPollTimer = setInterval(async () => {
      try {
        const st = await window.MirmidownApi.get_batch_import_status();
        if (!st) return;
        appState.batchState = st;
        updateBatchProgressUI(st);

        let shouldRefreshTable = false;

        if (st.first_activated_id && !appState.batchFirstActivatedHandled) {
          appState.batchFirstActivatedHandled = true;
          shouldRefreshTable = true;
          await refreshSourcesState();
          const syncSt = await window.MirmidownApi.get_sync_status().catch(() => null);
          if (syncSt && syncSt.running && syncSt.source_id != null && !appState.syncPollTimer) {
            const runningSid = Number(syncSt.source_id);
            appState.syncingSourceId = runningSid;
            appState.sourceSyncFeedback[runningSid] = {
              state: "syncing",
              message: syncSt.message || "Sincronizando catálogo...",
            };
            attachSyncPolling(runningSid);
          }
        }

        const currentApproved = Number(st.approved || 0);
        if (currentApproved > appState.batchLastApproved) {
          appState.batchLastApproved = currentApproved;
          shouldRefreshTable = true;
          await refreshSourcesState();
        }

        if (shouldRefreshTable && appState.currentSection === "lists") {
          refreshSettingsTableLive();
        }

        if (!st.running) {
          clearInterval(appState.batchPollTimer);
          appState.batchPollTimer = null;
          closeBatchImportModal();
          updateBatchProgressUI(st);
          // Apos triagem em lote, acompanha analise automatica em segundo plano se iniciada
          window.MirmidownApi.get_playlist_analysis_status?.()
            .then((anSt) => {
              if (anSt && anSt.running) {
                appState.analysisState = anSt;
                updateAnalysisProgressUI(anSt);
                attachAnalysisPolling();
              }
            })
            .catch(() => {});

          if (st.revision) {
            appState.revision = st.revision;
          }
          await refreshSourcesState();

          const syncSt = await window.MirmidownApi.get_sync_status().catch(() => null);
          if (syncSt && syncSt.running && syncSt.source_id != null && !appState.syncPollTimer) {
            const runningSid = Number(syncSt.source_id);
            appState.syncingSourceId = runningSid;
            appState.sourceSyncFeedback[runningSid] = {
              state: "syncing",
              message: syncSt.message || "Sincronizando catálogo...",
            };
            attachSyncPolling(runningSid);
          }

          if (appState.currentSection === "lists") {
            refreshSettingsTableLive();
          } else if (st.first_activated_id) {
            await reloadActiveSection();
          }

          const hasErr = Boolean(st.result && st.result.error);
          const approvedN = Number(st.approved || 0);
          const failedN = Number(st.failed || 0);
          const summaryMsg =
            st.message ||
            `Validação concluída: ${approvedN} listas aprovadas e ${failedN} reprovadas.`;
          showToast(summaryMsg, hasErr ? "error" : approvedN > 0 ? "success" : "info");
        }
      } catch (_err) {
        // aguarda proximo tick se houver erro transitorio
      }
    }, 350);
  }

  function getSourceRowVisualState(src) {
    const sid = Number(src.id);
    const fb = appState.sourceSyncFeedback[sid] || null;
    const rawStatus = (src.last_status || "").toLowerCase();
    const isSyncingThis = appState.syncingSourceId === sid || fb?.state === "syncing";
    const anySyncing = appState.syncingSourceId !== null;

    if (isSyncingThis) {
      const msg = fb?.message || "Sincronizando catálogo em segundo plano...";
      return {
        state: "syncing",
        badgeCls: "syncing",
        badgeTxt: "Sincronizando",
        btnCls: "syncing",
        btnIcon: "sync",
        btnLabel: "Sincronizando...",
        spin: true,
        disabled: true,
        tooltip: msg,
      };
    }

    const isError = fb?.state === "error" || (rawStatus === "error" && !src.is_active);
    if (isError) {
      const errMsg = fb?.message || src.last_status_message || "Falha ao ativar ou sincronizar esta fonte.";
      return {
        state: "error",
        badgeCls: "error",
        badgeTxt: "Erro",
        btnCls: "error",
        btnIcon: "alert",
        btnLabel: "Erro",
        spin: false,
        disabled: anySyncing,
        tooltip: errMsg,
      };
    }

    if (src.is_active) {
      return {
        state: "active",
        badgeCls: "active",
        badgeTxt: "Ativa",
        btnCls: "in-use",
        btnIcon: "check",
        btnLabel: "Em uso",
        spin: false,
        disabled: anySyncing,
        tooltip: src.last_status_message || "Fonte ativa em uso",
      };
    }

    if (rawStatus === "ok") {
      return {
        state: "valid",
        badgeCls: "valid",
        badgeTxt: "Válida",
        btnCls: "play",
        btnIcon: "play",
        btnLabel: "Play",
        spin: false,
        disabled: anySyncing,
        tooltip: src.last_status_message || "Fonte validada — clique em Play para ativar e sincronizar",
      };
    }

    return {
      state: "pending",
      badgeCls: "pending",
      badgeTxt: "Pendente",
      btnCls: "play",
      btnIcon: "play",
      btnLabel: "Play",
      spin: false,
      disabled: anySyncing,
      tooltip: src.last_status_message || "Clique em Play para validar, ativar e sincronizar",
    };
  }

  function updateSettingsSyncUI() {
    updateActiveSourceSidebarBadge();
    const view = document.getElementById("view-lists");
    if (!view) return;
    appState.sources.forEach((src) => {
      const row = view.querySelector(`tr[data-src-row="${src.id}"]`);
      if (!row) return;
      const vis = getSourceRowVisualState(src);
      row.title = vis.tooltip;
      const badge = row.querySelector(".status-badge");
      if (badge) {
        badge.className = `status-badge ${vis.badgeCls}`;
        badge.title = vis.tooltip;
        badge.innerHTML = vis.spin
          ? `<span class="badge-ico animate-spin">${ico("sync")}</span><span>${esc(vis.badgeTxt)}</span>`
          : esc(vis.badgeTxt);
      }
      const btn = row.querySelector(`[data-play-src="${src.id}"]`);
      if (btn) {
        btn.className = `action-cell-btn ${vis.btnCls}`;
        btn.disabled = vis.disabled;
        btn.title = vis.tooltip;
        btn.setAttribute("data-sync-state", vis.state);
        btn.innerHTML = `<span class="btn-ico${vis.spin ? " animate-spin" : ""}">${ico(vis.btnIcon)}</span><span>${esc(vis.btnLabel)}</span>`;
      }
    });
  }

  function attachSyncPolling(sourceId) {
    const sid = Number(sourceId);
    updateActiveSourceSidebarBadge();
    if (appState.syncPollTimer) clearInterval(appState.syncPollTimer);
    appState.syncPollTimer = setInterval(async () => {
      try {
        const st = await window.MirmidownApi.get_sync_status();
        if (!st) return;
        if (st.running) {
          const activeSid = Number(st.source_id || sid);
          appState.syncingSourceId = activeSid;
          appState.sourceSyncFeedback[activeSid] = {
            state: "syncing",
            message: st.message || "Sincronizando catálogo...",
          };
          updateActiveSourceSidebarBadge();
          updateSettingsSyncUI();
          return;
        }

        clearInterval(appState.syncPollTimer);
        appState.syncPollTimer = null;
        const doneSid = Number(st.source_id || sid);
        appState.syncingSourceId = null;

        if (st.ok) {
          // Limpa erro anterior desta fonte e marca como ativa
          Object.keys(appState.sourceSyncFeedback).forEach((k) => {
            if (appState.sourceSyncFeedback[k]?.state === "active" || appState.sourceSyncFeedback[k]?.state === "syncing") {
              delete appState.sourceSyncFeedback[k];
            }
          });
          appState.sourceSyncFeedback[doneSid] = {
            state: "active",
            message: st.message || `Sincronizado (${fmtInt(st.item_count)} itens).`,
          };
        } else {
          appState.sourceSyncFeedback[doneSid] = {
            state: "error",
            message: st.message || "Falha ao sincronizar fonte.",
          };
        }

        if (st.revision) appState.revision = st.revision;
        await refreshSourcesState();
        if (st.ok && st.item_count != null) {
          const syncedSrc = (appState.sources || []).find((s) => Number(s.id) === doneSid);
          if (syncedSrc) {
            syncedSrc.item_count = Math.max(Number(syncedSrc.item_count || 0), Number(st.item_count || 0));
            syncedSrc.last_status = "ok";
          }
        }
        renderSourceControls();
        updateSettingsSyncUI();

        if (st.ok) {
          showToast(st.message || `Sincronizado (${fmtInt(st.item_count)} itens).`, "success");
        } else {
          showToast(st.message || "Falha ao sincronizar fonte.", "error");
        }
        await reloadActiveSection();
      } catch (_err) {
        // aguarda proximo tick se houver erro transitorio
      }
    }, 450);
  }

  async function activateSourceById(sourceId) {
    const res = await window.MirmidownApi.set_active_source(sourceId);
    if (!res || !res.ok) {
      showToast(res?.message || "Erro ao trocar fonte.", "error");
      return;
    }
    appState.revision = res.revision || (appState.revision + 1);
    await refreshSourcesState();
    showToast(`Fonte ativa: ${res.source.preferred_name || res.source.name}`, "success");
    if (res.source.item_count === 0) {
      await startSyncForSource(sourceId);
    } else {
      await reloadActiveSection();
    }
  }

  async function startSyncForSource(sourceId) {
    const sid = Number(sourceId);
    if (appState.syncingSourceId !== null) {
      showToast("Já existe uma sincronização em andamento.", "info");
      return;
    }

    // Feedback visual IMEDIATO (amarelo girando) antes mesmo do roundtrip IPC
    appState.syncingSourceId = sid;
    appState.sourceSyncFeedback[sid] = {
      state: "syncing",
      message: "Ativando, validando e sincronizando catálogo...",
    };
    // Promove imediatamente a fonte escolhida para ativa e atualiza tabela + card lateral sem esperar polling
    const prevActiveId = appState.activeSource?.id != null ? Number(appState.activeSource.id) : null;
    appState.sources.forEach((s) => {
      s.is_active = Number(s.id) === sid;
    });
    appState.activeSource = appState.sources.find((s) => Number(s.id) === sid) || appState.activeSource;
    renderSourceControls();
    updateSettingsSyncUI();

    let res = null;
    try {
      res = await window.MirmidownApi.activate_and_sync_source(sid);
    } catch (err) {
      res = { ok: false, message: err?.message || "Falha ao iniciar sincronização." };
    }

    if (!res || !res.ok) {
      appState.syncingSourceId = null;
      const errMsg = res?.message || "Não foi possível iniciar a sincronização.";
      appState.sourceSyncFeedback[sid] = { state: "error", message: errMsg };
      if (prevActiveId !== null && prevActiveId !== sid) {
        // Mantem estado visual fiel: se a nova fonte falhou ao iniciar, marca ERRO nela
      }
      renderSourceControls();
      updateSettingsSyncUI();
      showToast(errMsg, "error");
      return;
    }

    renderSourceControls();
    if (appState.currentSection === "lists") {
      refreshSettingsTableLive();
    }

    showToast("Sincronizando catálogo em segundo plano...", "info");
    attachSyncPolling(sid);
  }

  /* =========================================================
     NAVEGACAO INSTANTANEA COM CACHE DE REVISAO
     ========================================================= */
  function stopTelemetryPolling() {
    if (appState.telemetryPollTimer) {
      clearInterval(appState.telemetryPollTimer);
      appState.telemetryPollTimer = null;
    }
    if (appState.telemetryActive) {
      appState.telemetryActive = false;
      // Mantem coleta continua no backend (apenas reduz frequencia para 5s em segundo plano)
      if (window.MirmidownApi && typeof window.MirmidownApi.telemetry_set_panel_visible === "function") {
        window.MirmidownApi.telemetry_set_panel_visible(false).catch(() => {});
      }
    }
  }

  function stopViewTimers() {
    if (appState.downloadsPollTimer) {
      clearInterval(appState.downloadsPollTimer);
      appState.downloadsPollTimer = null;
    }
    if (appState.downloadSyncTimer) {
      clearInterval(appState.downloadSyncTimer);
      appState.downloadSyncTimer = null;
    }
    stopTelemetryPolling();
  }

  function activatePlayerView() {
    stopViewTimers();
    updateTopbarSearchContext("player");
    document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
    document.getElementById("view-player")?.classList.add("active");
  }

  async function navigate(section, opts = {}) {
    if (window.MirmidownPlayer && window.MirmidownPlayer.isActive()) {
      if (typeof window.MirmidownPlayer.enterMiniPlayer === "function") {
        await window.MirmidownPlayer.enterMiniPlayer();
      } else {
        await window.MirmidownPlayer.closePlayer(false);
      }
    }
    stopViewTimers();
    const prevSection = appState.currentSection;

    if (section !== prevSection) {
      if (appState.catalogSearchDebounceTimer) {
        clearTimeout(appState.catalogSearchDebounceTimer);
        appState.catalogSearchDebounceTimer = null;
      }
      if (prevSection === "downloads") {
        appState.downloadsSearchQuery = "";
      } else if (prevSection === "lists") {
        appState.sourcesQuery = "";
      } else if (prevSection === "my_list") {
        appState.myListSearchQuery = "";
      } else if (prevSection === "live" || prevSection === "movies" || prevSection === "series") {
        if (appState.catalog[prevSection]?.search) {
          appState.catalog[prevSection].search = "";
          appState.loadedRevision[prevSection] = 0;
        }
      }
      window.MirmidownApi.demote_thumbnails().catch(() => {});
    }
    appState.currentSection = section;
    updateTopbarSearchContext(section);

    // 1. Troca instantanea do DOM antes de qualquer chamada
    document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
    document.getElementById(`view-${section}`)?.classList.add("active");
    document.querySelectorAll(".nav-btn").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-section") === section);
    });

    // 2. Carrega apenas se revisao mudou ou se e view dinamica
    if (section === "home") {
      if (opts.forceHistoryRefresh || appState.loadedRevision.home !== appState.revision) {
        await renderHomeView(true);
      }
    } else if (section === "live" || section === "movies" || section === "series") {
      if (appState.loadedRevision[section] !== appState.revision) {
        await renderCatalogView(section);
      }
    } else if (section === "my_list") {
      await renderMyListView();
    } else if (section === "downloads") {
      await renderDownloadsView();
      appState.downloadsPollTimer = setInterval(renderDownloadsView, 1000);
    } else if (section === "lists") {
      if (prevSection !== "lists") {
        appState.sourcesExpanded = false;
      }
      await renderListsView();
    } else if (section === "booster") {
      await renderBoosterView();
    } else if (section === "settings") {
      await renderSettingsView();
    } else if (section === "help") {
      renderHelpView();
    }
  }

  async function reloadActiveSection() {
    const sec = appState.currentSection;
    if (["home", "live", "movies", "series", "my_list", "downloads", "lists", "settings"].includes(sec)) {
      appState.loadedRevision[sec] = 0;
      await navigate(sec);
    }
  }

  /* =========================================================
     COMPONENTES DE CARD + FAVORITO IN-PLACE (ZERO PULO DE TELA)
     ========================================================= */
  function isSafeImgSrc(url) {
    const raw = String(url || "").trim();
    if (!raw) return false;
    return /^(?:https?:\/\/|\/(?!\/))/i.test(raw);
  }

  function thumbHtml(thumbUrl, title) {
    if (isSafeImgSrc(thumbUrl)) {
      return `
        <img src="${esc(thumbUrl)}" alt="${esc(title)}" loading="lazy"
          onerror="this.style.display='none';this.nextElementSibling.style.display='inline';" />
        <span class="thumb-initials" style="display:none;">${esc(initials(title))}</span>
      `;
    }
    return `<span class="thumb-initials">${esc(initials(title))}</span>`;
  }

  const SERIES_EP_STRIP_RE = /(?:\s*[-–—|:]\s*)?(?:\bS\d{1,2}\s*[-_.]?\s*E\d{1,3}\b|\bT\d{1,2}\s*[-_.]?\s*E(?:P)?\.?\s*\d{1,3}\b|\b\d{1,2}x\d{1,3}\b|\b(?:Temporada|Temp\.?|Season)\s*\d{1,2}\b|\b(?:Epis[oó]dio|Ep\.?)\s*\d{1,3}\b).*$/i;
  const SERIES_SEASON_EXTRACT_RES = [
    /\bS(\d{1,2})\s*[-_.]?\s*E(\d{1,3})\b/i,
    /\bT(\d{1,2})\s*[-_.]?\s*E(?:P)?\.?\s*(\d{1,3})\b/i,
    /\b(\d{1,2})x(\d{1,3})\b/i,
    /\b(?:Temporada|Temp\.?|Season)\s*(\d{1,2})\b/i,
  ];

  function extractSeriesBaseTitleClient(raw) {
    const text = String(raw || "").trim();
    if (!text) return "";
    const cleaned = text.replace(SERIES_EP_STRIP_RE, "").replace(/[\s\-–—|:]+$/g, "").trim();
    return cleaned || text;
  }

  function parseSeasonFromTitleClient(raw) {
    const text = String(raw || "").trim();
    for (const re of SERIES_SEASON_EXTRACT_RES) {
      const m = text.match(re);
      if (m && m[1]) {
        const n = Number(m[1]);
        if (n > 0) return n;
      }
    }
    return null;
  }

  function hasEpisodePatternClient(raw) {
    return SERIES_EP_STRIP_RE.test(String(raw || ""));
  }

  function mediaCardHtml(item, kind = "live") {
    const isLive = kind === "live";
    const cls = isLive ? "live-card" : "poster-card";
    const isFav = Boolean(item.is_favorite);
    const liveBadge = isLive
      ? `<span class="live-pill-badge"><span class="live-pulse-dot"></span><span>AO VIVO</span></span>`
      : "";
    const seriesBase = item.series_title || (item.media_type === "series" ? extractSeriesBaseTitleClient(item.title) : "");
    const seasonAttr = item.season_number != null ? String(item.season_number) : "";
    return `
      <article class="media-card ${cls}" data-item-id="${item.id}" data-media-type="${esc(item.media_type)}" data-source-id="${item.source_id || ""}" data-series-base="${esc(seriesBase)}" data-season-num="${esc(seasonAttr)}">
        <div class="card-thumb">
          ${liveBadge}
          ${thumbHtml(item.thumb_url, item.title)}
        </div>
        <div class="card-body">
          <div class="card-title" title="${esc(item.title)}">${esc(item.title)}</div>
          <div class="card-footer">
            <span class="card-cat" title="${esc(item.category)}">${esc(item.category || "")}</span>
            <button type="button" class="fav-btn ${isFav ? "favorited" : ""}" data-fav-id="${item.id}"
              title="${isFav ? "Remover dos favoritos" : "Adicionar aos favoritos"}">
              <span class="btn-ico">${ico(isFav ? "star_filled" : "star_outline")}</span>
            </button>
          </div>
        </div>
      </article>
    `;
  }

  function seriesCardHtml(series) {
    const sCnt = Number(series.season_count || 0);
    const eCnt = Number(series.episode_count || 0);
    const sLbl = sCnt === 1 ? "1 temporada" : `${sCnt} temporadas`;
    const eLbl = eCnt === 1 ? "1 episódio" : `${eCnt} episódios`;
    const meta = sCnt > 0 ? `${sLbl} · ${eLbl}` : eLbl;
    const initSeason = series.matched_season != null && Number(series.matched_season) > 0
      ? String(Number(series.matched_season))
      : "";
    return `
      <article class="media-card poster-card" data-media-type="series" data-series-source="${series.source_id}" data-series-title="${esc(series.series_title)}" data-initial-season="${esc(initSeason)}">
        <div class="card-thumb">${thumbHtml(series.thumb_url, series.series_title)}</div>
        <div class="card-body">
          <div class="card-title" title="${esc(series.series_title)}">${esc(series.series_title)}</div>
          <div class="card-footer">
            <span class="card-meta-lilac" title="${esc(meta)}">${esc(meta)}</span>
          </div>
        </div>
      </article>
    `;
  }

  function applyDetailFavoriteButtonState(btn, isFavorite) {
    if (!btn) return;
    const isFav = Boolean(isFavorite);
    btn.classList.toggle("is-active", isFav);
    btn.classList.toggle("favorited", isFav);
    btn.setAttribute("aria-pressed", isFav ? "true" : "false");
    btn.title = isFav ? "Remover dos favoritos" : "Adicionar aos favoritos";
    btn.innerHTML = `<span class="btn-ico">${ico(isFav ? "star_filled" : "star_outline")}</span><span>${isFav ? "Nos favoritos" : "Adicionar aos favoritos"}</span>`;
  }

  function syncFavoriteAcrossDOM(itemId, isFavorite) {
    const isFav = Boolean(isFavorite);
    document.querySelectorAll(`.fav-btn[data-fav-id="${itemId}"]`).forEach((btn) => {
      btn.classList.toggle("favorited", isFav);
      btn.title = isFav ? "Remover dos favoritos" : "Adicionar aos favoritos";
      btn.innerHTML = `<span class="btn-ico">${ico(isFav ? "star_filled" : "star_outline")}</span>`;
    });
    document.querySelectorAll(`#det-fav-btn[data-detail-fav-id="${itemId}"]`).forEach((btn) => {
      applyDetailFavoriteButtonState(btn, isFav);
    });
    // Marca apenas Minha lista e Home para atualizar na proxima visita (sem reconstruir a grade atual!)
    appState.loadedRevision.my_list = 0;
    appState.loadedRevision.home = 0;
  }

  function bindCardInteractions(container, returnSection) {
    container.querySelectorAll(".fav-btn[data-fav-id]").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const itemId = Number(btn.getAttribute("data-fav-id"));
        const res = await window.MirmidownApi.toggle_favorite(itemId);
        if (res && res.ok) {
          syncFavoriteAcrossDOM(itemId, Boolean(res.is_favorite));
        }
      });
    });

    container.querySelectorAll(".media-card[data-item-id]").forEach((card) => {
      card.addEventListener("click", () => {
        const itemId = Number(card.getAttribute("data-item-id"));
        const mtype = card.getAttribute("data-media-type");
        const titleEl = card.querySelector(".card-title");
        const rawTitle = titleEl?.getAttribute("title") || titleEl?.textContent || "";
        if (mtype === "live") {
          window.MirmidownPlayer.openItem(itemId, returnSection);
        } else if (mtype === "series" || hasEpisodePatternClient(rawTitle)) {
          const sid = Number(card.getAttribute("data-source-id")) || Number(appState.activeSource?.id || 0);
          const seriesBase =
            card.getAttribute("data-series-base") || extractSeriesBaseTitleClient(rawTitle);
          const rawSeason = card.getAttribute("data-season-num");
          const targetSeason =
            rawSeason && Number(rawSeason) > 0 ? Number(rawSeason) : parseSeasonFromTitleClient(rawTitle);
          if (sid && seriesBase) {
            openSeriesDetail(sid, seriesBase, returnSection, 0, targetSeason);
          } else {
            openMovieDetail(itemId, returnSection);
          }
        } else {
          openMovieDetail(itemId, returnSection);
        }
      });
    });

    container.querySelectorAll(".media-card[data-series-title]").forEach((card) => {
      card.addEventListener("click", () => {
        const sid = Number(card.getAttribute("data-series-source"));
        const title = card.getAttribute("data-series-title");
        const rawSeason = card.getAttribute("data-initial-season");
        const targetSeason = rawSeason && Number(rawSeason) > 0 ? Number(rawSeason) : null;
        openSeriesDetail(sid, title, returnSection, 0, targetSeason);
      });
    });
  }

  /* =========================================================
     VIEW: INICIO
     ========================================================= */
  function buildShelfHtml(id, title, cardsHtml) {
    if (!cardsHtml) return "";
    return `
      <section class="shelf">
        <div class="shelf-header">
          <h3 class="shelf-title">${esc(title)}</h3>
          <div class="shelf-arrows">
            <button type="button" class="shelf-arrow-btn" data-scroll-left="${id}" title="Anterior" aria-label="Anterior">
              <span class="btn-ico">${ico("chevron_left")}</span>
            </button>
            <button type="button" class="shelf-arrow-btn" data-scroll-right="${id}" title="Próximo" aria-label="Próximo">
              <span class="btn-ico">${ico("chevron_right")}</span>
            </button>
          </div>
        </div>
        <div class="shelf-row" id="${id}">${cardsHtml}</div>
      </section>
    `;
  }

  async function renderHomeView(force = false, preloadedData = null) {
    const view = document.getElementById("view-home");
    if (!view) return;
    if (!force && appState.loadedRevision.home === appState.revision) return;

    const data = preloadedData || (await window.MirmidownApi.get_home_data());
    appState.loadedRevision.home = appState.revision;

    const counts = data.counts || { live: 0, movie: 0, series: 0 };
    updateSidebarCatalogCounts(counts);
    const contList = data.continue_watching || [];
    let feat = data.featured;
    const isFromHistory = Boolean(
      feat && contList.some((h) => Number(h.media_item_id) === Number(feat.id))
    );
    // Sem historico recente, prioriza filme/serie do catalogo no Hero quando disponivel
    if (!isFromHistory && contList.length === 0 && (!feat || feat.media_type === "live")) {
      const vodCandidate = (data.movies_preview || [])[0] || null;
      if (vodCandidate) {
        feat = vodCandidate;
      }
    }

    let heroHtml;
    if (feat) {
      const isLiveFeat = feat.media_type === "live";
      const mlabel = isLiveFeat ? "TV ao vivo" : feat.media_type === "series" ? "Série" : "Filme";
      const heroModeCls = isLiveFeat || !feat.thumb_url ? "hero-live" : "hero-cinema";
      const primaryPlayLabel = isLiveFeat
        ? (isFromHistory ? "Retomar canal" : "Assistir agora")
        : "Reproduzir agora";
      const historyTagHtml = isFromHistory
        ? `<div class="stat-pills"><span class="stat-pill stat-pill-history">ÚLTIMO VISUALIZADO</span></div>`
        : "";
      const detailBtnHtml = !isLiveFeat
        ? `
              <button type="button" class="btn-hero-detail" id="hero-detail-btn">
                <span class="btn-ico">${ico("info")}</span>
                <span>Ver detalhes</span>
              </button>`
        : "";
      const heroVisualHtml = isLiveFeat || !feat.thumb_url
        ? `
          <div class="hero-live-showcase">
            <div class="hero-live-glow" aria-hidden="true"></div>
            <div class="hero-live-glass">
              ${isLiveFeat ? `<span class="live-pill-badge"><span class="live-pulse-dot"></span><span>AO VIVO</span></span>` : ""}
              ${thumbHtml(feat.thumb_url, feat.title)}
            </div>
          </div>
        `
        : `
          <div class="hero-cinema-backdrop" aria-hidden="true">
            <img src="${esc(feat.thumb_url)}" alt="" onerror="this.style.display='none';" />
          </div>
          <div class="hero-cinema-poster">
            ${thumbHtml(feat.thumb_url, feat.title)}
          </div>
        `;

      heroHtml = `
        <div class="hero-banner ${heroModeCls}">
          <div class="hero-left">
            ${historyTagHtml}
            <h1 class="hero-title">${esc(feat.title)}</h1>
            <p class="hero-sub">
              <span class="hero-sub-type">${esc(mlabel)}</span>
              ${feat.category ? `<span class="hero-sub-dot">·</span><span>${esc(feat.category)}</span>` : ""}
            </p>
            <div class="hero-actions">
              <button type="button" class="btn btn-primary btn-hero-play" id="hero-play-btn">
                <span class="btn-ico">${ico("play")}</span>
                <span>${primaryPlayLabel}</span>
              </button>
              ${detailBtnHtml}
            </div>
          </div>
          ${heroVisualHtml}
        </div>
      `;
    } else {
      heroHtml = `
        <div class="hero-banner hero-live">
          <div class="hero-left">
            <div class="stat-pills">
              <span class="stat-pill"><span class="btn-ico">${ico("bolt")}</span><span>Mirmidown IPTV</span></span>
            </div>
            <h1 class="hero-title">Bem-vindo ao Mirmidown IPTV</h1>
            <p class="hero-sub">Importe suas fontes M3U, Xtream ou arquivo .txt em Listas para começar a assistir.</p>
            <div class="hero-actions">
              <button type="button" class="btn btn-primary btn-hero-play" id="hero-go-lists">
                <span class="btn-ico">${ico("lists")}</span>
                <span>Abrir Listas</span>
              </button>
            </div>
          </div>
          <div class="hero-live-showcase">
            <div class="hero-live-glow" aria-hidden="true"></div>
            <div class="hero-live-glass">
              <img src="/assets/logo_mirmidown.png" alt="Mirmidown IPTV" />
            </div>
          </div>
        </div>
      `;
    }

    const contCards = contList
      .map((h) => {
        const isLiveHist = h.media_type === "live";
        const pct = Math.max(0, Math.min(100, Math.round(Number(h.progress_pct) || 0)));
        const progressHtml = !isLiveHist
          ? `
              <div class="history-progress-overlay">
                <div class="progress-thin"><div class="progress-thin-fill" style="width:${pct}%;"></div></div>
              </div>`
          : "";
        return `
          <article class="media-card history-card ${isLiveHist ? "history-live" : "history-vod"}" data-resume-id="${h.media_item_id}" data-resume-pos="${isLiveHist ? 0 : h.position_seconds}">
            <div class="card-thumb">
              ${isLiveHist ? `<span class="live-pill-badge"><span class="live-pulse-dot"></span><span>AO VIVO</span></span>` : ""}
              ${thumbHtml(h.thumb_url, h.title)}
              <div class="history-thumb-vignette" aria-hidden="true"></div>
              ${progressHtml}
            </div>
            <div class="card-body">
              <div class="history-title-row">
                <div class="card-title" title="${esc(h.title)}">${esc(h.title)}</div>
                ${!isLiveHist ? `<span class="history-pct">${pct}%</span>` : ""}
              </div>
              <div class="card-footer">
                <span class="card-cat" title="${esc(h.category || "")}">${esc(h.category || "")}</span>
                <button type="button" class="btn-resume-pill">
                  <span class="btn-ico">${ico("play")}</span>
                  <span>${isLiveHist ? "Assistir" : "Retomar"}</span>
                </button>
              </div>
            </div>
          </article>
        `;
      })
      .join("");

    const favCards = (data.favorites || [])
      .map((i) => mediaCardHtml(i, i.media_type === "live" ? "live" : "poster"))
      .join("");
    const liveCards = (data.live_preview || []).map((i) => mediaCardHtml(i, "live")).join("");
    const movieCards = (data.movies_preview || []).map((i) => mediaCardHtml(i, "poster")).join("");
    const seriesCards = (data.series_preview || []).map((s) => seriesCardHtml(s)).join("");

    view.innerHTML =
      heroHtml +
      buildShelfHtml("shelf-continue", "Continuar assistindo", contCards) +
      buildShelfHtml("shelf-favorites", "Meus favoritos", favCards) +
      buildShelfHtml("shelf-live", "TV ao vivo", liveCards) +
      buildShelfHtml("shelf-movies", "Filmes em destaque", movieCards) +
      buildShelfHtml("shelf-series", "Séries em destaque", seriesCards);

    if (feat) {
      view.querySelector("#hero-play-btn")?.addEventListener("click", () => {
        window.MirmidownPlayer.openItem(feat.id, "home");
      });
      view.querySelector("#hero-detail-btn")?.addEventListener("click", () => {
        if (feat.media_type === "live") {
          window.MirmidownPlayer.openItem(feat.id, "home");
        } else if (feat.media_type === "series" && feat.source_id && (feat.series_title || feat.title)) {
          openSeriesDetail(feat.source_id, feat.series_title || feat.title, "home");
        } else {
          openMovieDetail(feat.id, "home");
        }
      });
    } else {
      view.querySelector("#hero-go-lists")?.addEventListener("click", () => navigate("lists"));
    }

    view.querySelectorAll(".history-card[data-resume-id]").forEach((card) => {
      card.addEventListener("click", () => {
        const mid = Number(card.getAttribute("data-resume-id"));
        const pos = Number(card.getAttribute("data-resume-pos") || 0);
        window.MirmidownPlayer.openItem(mid, "home", pos > 0 ? pos : null);
      });
    });

    const syncShelfArrows = (rowEl) => {
      if (!rowEl || !rowEl.id) return;
      const leftBtn = view.querySelector(`[data-scroll-left="${rowEl.id}"]`);
      const rightBtn = view.querySelector(`[data-scroll-right="${rowEl.id}"]`);
      const atStart = rowEl.scrollLeft <= 2;
      const atEnd = rowEl.scrollLeft + rowEl.clientWidth >= rowEl.scrollWidth - 2;
      if (leftBtn) leftBtn.disabled = atStart;
      if (rightBtn) rightBtn.disabled = atEnd;
    };

    view.querySelectorAll(".shelf-row").forEach((rowEl) => {
      rowEl.addEventListener("scroll", () => syncShelfArrows(rowEl), { passive: true });
      syncShelfArrows(rowEl);
      requestAnimationFrame(() => syncShelfArrows(rowEl));
    });

    view.querySelectorAll("[data-scroll-left]").forEach((b) => {
      b.addEventListener("click", () => {
        const el = document.getElementById(b.getAttribute("data-scroll-left"));
        if (el) {
          el.scrollLeft -= 520;
          syncShelfArrows(el);
        }
      });
    });
    view.querySelectorAll("[data-scroll-right]").forEach((b) => {
      b.addEventListener("click", () => {
        const el = document.getElementById(b.getAttribute("data-scroll-right"));
        if (el) {
          el.scrollLeft += 520;
          syncShelfArrows(el);
        }
      });
    });

    bindCardInteractions(view, "home");
  }

  /* =========================================================
     VIEWS DE CATALOGO: TV AO VIVO, FILMES, SERIES (GRADE PAGINADA + PREFETCH NO SCROLL)
     ========================================================= */
  const CATALOG_META = {
    live: { title: "TV ao vivo", apiType: "live", placeholder: "Filtrar canais...", pageSize: 120 },
    movies: { title: "Filmes", apiType: "movie", placeholder: "Filtrar filmes...", pageSize: 120 },
    series: { title: "Séries", apiType: "series", placeholder: "Filtrar séries...", pageSize: 100 },
  };

  function collectUpcomingThumbUrls(section, grid) {
    const st = appState.catalog[section];
    if (!st || !grid || !st.items.length) return [];
    const cards = grid.querySelectorAll(".media-card");
    if (!cards.length) return [];

    const gridRect = grid.getBoundingClientRect();
    let firstBelowIdx = -1;
    for (let i = 0; i < cards.length; i += 1) {
      const r = cards[i].getBoundingClientRect();
      if (r.top >= gridRect.bottom - 40) {
        firstBelowIdx = i;
        break;
      }
    }
    if (firstBelowIdx < 0) {
      firstBelowIdx = Math.max(0, cards.length - 60);
    }

    const slice = st.items.slice(firstBelowIdx, firstBelowIdx + 60);
    const toSend = [];
    for (const item of slice) {
      const u = item.thumb_url || item.logo_url || item.poster_url || "";
      if (u && !st.prefetchedUrls.has(u)) {
        st.prefetchedUrls.add(u);
        toSend.push(u);
      }
    }
    return toSend;
  }

  function triggerScrollThumbPrefetch(section, grid) {
    const urls = collectUpcomingThumbUrls(section, grid);
    if (urls.length > 0 && window.MirmidownApi && typeof window.MirmidownApi.prefetch_thumbs === "function") {
      window.MirmidownApi.prefetch_thumbs(urls).catch(() => {});
    }
  }

  async function renderCatalogView(section) {
    const view = document.getElementById(`view-${section}`);
    if (!view) return;
    const meta = CATALOG_META[section];
    const st = appState.catalog[section];
    st.category = "Todas";
    st.search = "";
    st.offset = 0;
    st.hasMore = false;
    st.loadingMore = false;
    st.prefetchedUrls = new Set();

    const pre =
      appState.preloadedBundle &&
      appState.preloadedBundle.revision === appState.revision &&
      appState.preloadedBundle[section]
        ? appState.preloadedBundle[section]
        : null;

    const categories = pre ? pre.categories : await window.MirmidownApi.get_categories(meta.apiType);
    st.categories = categories || [];
    appState.loadedRevision[section] = appState.revision;

    view.innerHTML = `
      <div class="page-header">
        <h2 class="page-title"><span class="page-title-accent"></span>${esc(meta.title)}</h2>
      </div>
      <div class="catalog-layout">
        <aside class="cat-sidebar" id="cats-${section}"></aside>
        <div class="catalog-content">
          <div class="catalog-meta" id="meta-${section}">Carregando...</div>
          <div class="card-grid" id="grid-${section}"></div>
        </div>
      </div>
    `;

    renderCatalogCategories(section);
    await loadCatalogItems(section, pre ? pre.items : null);

    const grid = view.querySelector(`#grid-${section}`);
    if (grid) {
      let scrollDebounce = null;
      grid.addEventListener("scroll", () => {
        clearTimeout(scrollDebounce);
        scrollDebounce = setTimeout(() => {
          triggerScrollThumbPrefetch(section, grid);
          const nearBottom = grid.scrollTop + grid.clientHeight >= grid.scrollHeight - 420;
          if (nearBottom && st.hasMore && !st.loadingMore && st.items.length < 1800) {
            loadMoreCatalogItems(section);
          }
        }, 120);
      });
    }
  }

  function renderCatalogCategories(section) {
    const container = document.getElementById(`cats-${section}`);
    if (!container) return;
    const st = appState.catalog[section];
    if (!st.categories.length) {
      container.innerHTML = `<div class="catalog-meta" style="padding:10px;">Nenhuma categoria encontrada.</div>`;
      return;
    }
    container.innerHTML = st.categories
      .map((c) => `
        <button type="button" class="cat-item ${st.category === c.name ? "active" : ""}"
          data-cat="${esc(c.name)}" title="${esc(c.name)}">
          <span class="cat-name">${esc(c.name)}</span>
          <span class="cat-count">${fmtInt(c.count)}</span>
        </button>
      `)
      .join("");

    container.querySelectorAll(".cat-item[data-cat]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const chosen = btn.getAttribute("data-cat");
        if (st.category === chosen) return;
        st.category = chosen;
        container.querySelectorAll(".cat-item").forEach((el) => el.classList.remove("active"));
        btn.classList.add("active");
        window.MirmidownApi.demote_thumbnails().catch(() => {});
        await loadCatalogItems(section);
      });
    });
  }

  async function fetchCatalogPage(section, limit, offset) {
    const st = appState.catalog[section];
    if (section === "live") {
      return (await window.MirmidownApi.get_live_channels(st.category, st.search, limit, offset)) || [];
    }
    if (section === "movies") {
      return (await window.MirmidownApi.get_movies(st.category, st.search, limit, offset)) || [];
    }
    return (await window.MirmidownApi.get_series(st.category, st.search, limit, offset)) || [];
  }

  async function loadCatalogItems(section, preloadedItems = null) {
    const st = appState.catalog[section];
    const meta = CATALOG_META[section];
    const grid = document.getElementById(`grid-${section}`);
    const metaEl = document.getElementById(`meta-${section}`);
    if (!grid || !metaEl) return;

    st.offset = 0;
    st.loadingMore = false;
    st.prefetchedUrls = new Set();

    let items = [];
    if (preloadedItems !== null && st.category === "Todas" && !st.search) {
      items = preloadedItems.slice(0, meta.pageSize);
      st.hasMore = preloadedItems.length >= meta.pageSize;
    } else {
      items = await fetchCatalogPage(section, meta.pageSize, 0);
      st.hasMore = items.length >= meta.pageSize;
    }
    st.items = items || [];
    st.offset = st.items.length;

    if (!st.items.length) {
      metaEl.textContent = "0 resultados";
      const emptyMsg = st.search
        ? `Nenhum item encontrado para "${esc(st.search)}" em "${esc(st.category)}".`
        : `Nenhum item encontrado para "${esc(st.category)}".`;
      grid.innerHTML = `<div class="surface-card" style="width:100%;">${emptyMsg}</div>`;
      return;
    }

    metaEl.textContent = `${fmtInt(st.items.length)}${st.hasMore ? "+" : ""} item(ns) em "${st.category}"`;
    if (section === "series") {
      grid.innerHTML = st.items.map((s) => seriesCardHtml(s)).join("");
    } else {
      const kind = section === "live" ? "live" : "poster";
      grid.innerHTML = st.items.map((i) => mediaCardHtml(i, kind)).join("");
    }
    grid.scrollTop = 0;
    bindCardInteractions(grid, section);
    requestAnimationFrame(() => triggerScrollThumbPrefetch(section, grid));
  }

  async function loadMoreCatalogItems(section) {
    const st = appState.catalog[section];
    const meta = CATALOG_META[section];
    const grid = document.getElementById(`grid-${section}`);
    const metaEl = document.getElementById(`meta-${section}`);
    if (!grid || !metaEl || st.loadingMore || !st.hasMore) return;

    st.loadingMore = true;
    try {
      const nextBatch = await fetchCatalogPage(section, meta.pageSize, st.offset);
      if (!nextBatch.length) {
        st.hasMore = false;
        metaEl.textContent = `${fmtInt(st.items.length)} item(ns) em "${st.category}"`;
        return;
      }
      st.items = st.items.concat(nextBatch);
      st.offset = st.items.length;
      st.hasMore = nextBatch.length >= meta.pageSize && st.items.length < 1800;

      const fragWrap = document.createElement("div");
      if (section === "series") {
        fragWrap.innerHTML = nextBatch.map((s) => seriesCardHtml(s)).join("");
      } else {
        const kind = section === "live" ? "live" : "poster";
        fragWrap.innerHTML = nextBatch.map((i) => mediaCardHtml(i, kind)).join("");
      }
      bindCardInteractions(fragWrap, section);
      while (fragWrap.firstChild) {
        grid.appendChild(fragWrap.firstChild);
      }
      metaEl.textContent = `${fmtInt(st.items.length)}${st.hasMore ? "+" : ""} item(ns) em "${st.category}"`;
      triggerScrollThumbPrefetch(section, grid);
    } finally {
      st.loadingMore = false;
    }
  }

  /* =========================================================
     VIEW: DETALHES (FILME / SERIE) + SINOPSE AUTOMATICA
     ========================================================= */
  function buildDetailSynopsisSkeletonHtml(boxId = "detail-synopsis-box") {
    return `
      <div id="${esc(boxId)}" class="detail-synopsis-box">
        <div class="detail-synopsis-skeleton">
          <div class="skel-pills">
            <span class="skel-pill"></span>
            <span class="skel-pill"></span>
            <span class="skel-pill short"></span>
          </div>
          <div class="skel-line"></div>
          <div class="skel-line"></div>
          <div class="skel-line short"></div>
        </div>
      </div>
    `;
  }

  function renderDetailSynopsisIntoBox(box, meta) {
    if (!box) return;
    if (!meta || !meta.found) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    const pills = [];
    if (meta.release_year) {
      pills.push(`<span class="detail-meta-pill">${esc(meta.release_year)}</span>`);
    }
    if (meta.duration_text) {
      pills.push(`<span class="detail-meta-pill">${esc(meta.duration_text)}</span>`);
    }
    if (meta.rating_text) {
      pills.push(
        `<span class="detail-meta-pill rating"><span class="btn-ico">${ico("star_filled")}</span><span>${esc(meta.rating_text)}</span></span>`
      );
    }
    if (meta.genre_text) {
      pills.push(`<span class="detail-meta-pill">${esc(meta.genre_text)}</span>`);
    }

    const synopsisHtml = meta.synopsis
      ? `<p class="detail-synopsis-text">${esc(meta.synopsis)}</p>`
      : "";
    const castHtml = meta.cast_text
      ? `<div class="detail-cast-text"><strong>Elenco:</strong> ${esc(meta.cast_text)}</div>`
      : "";

    if (!pills.length && !synopsisHtml) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }

    box.classList.remove("hidden");
    box.innerHTML = `
      ${pills.length ? `<div class="detail-meta-pills">${pills.join("")}</div>` : ""}
      ${synopsisHtml}
      ${castHtml}
    `;
  }

  async function hydrateDetailSynopsisAsync(seq, fetcher, boxId = "detail-synopsis-box") {
    const box = document.getElementById(boxId);
    if (!box) return;
    try {
      const meta = await fetcher();
      if (seq !== appState.detailSynopsisSeq || appState.currentSection !== "detail") {
        return;
      }
      renderDetailSynopsisIntoBox(document.getElementById(boxId), meta);
    } catch (_err) {
      if (seq === appState.detailSynopsisSeq) {
        const curBox = document.getElementById(boxId);
        if (curBox) {
          curBox.classList.add("hidden");
          curBox.innerHTML = "";
        }
      }
    }
  }

  async function returnToDetailContext(ctx) {
    const detail = ctx && ctx.detail ? ctx.detail : ctx;
    if (!detail) {
      await navigate("home", { forceHistoryRefresh: true });
      return;
    }
    appState.loadedRevision.home = 0;
    appState.loadedRevision.my_list = 0;
    if (detail.kind === "series" && detail.sourceId != null && detail.seriesTitle) {
      await openSeriesDetail(
        detail.sourceId,
        detail.seriesTitle,
        detail.returnSection || "series",
        detail.selectedSeasonIdx || 0
      );
      return;
    }
    if (detail.itemId != null) {
      await openMovieDetail(detail.itemId, detail.returnSection || "movies");
      return;
    }
    await navigate(detail.returnSection || "home", { forceHistoryRefresh: true });
  }

  /* =========================================================
     PROGRESSO CIRCULAR SVG E VISTO VERDE NOS BOTOES DE DOWNLOAD
     ========================================================= */
  const DL_RING_RADIUS = 15;
  const DL_RING_CIRCUMFERENCE = Number((2 * Math.PI * DL_RING_RADIUS).toFixed(2)); // 94.25

  function normalizeDownloadTitleClient(raw) {
    let s = String(raw || "").trim();
    if (!s) return "";
    s = s.replace(/\.part$/i, "").replace(/\.(mp4|mkv|avi|mov|webm|ts|m4v)$/i, "");
    s = s.replace(/\s*\(\d+\)\s*$/, "");
    s = s.normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
    s = s.replace(/\b([st]\d{1,2})[\s._\-]+(e\d{1,3})\b/gi, "$1$2");
    s = s.replace(/_/g, " ").replace(/[^\p{L}\p{N}]+/gu, " ");
    return s.replace(/\s+/g, " ").trim();
  }

  function lookupDownloadEntry(itemId, normTitle) {
    const map = appState.downloadStatusMap || {};
    const idKey = itemId != null ? String(Number(itemId)) : "";
    if (idKey && map.by_item_id && map.by_item_id[idKey]) {
      return map.by_item_id[idKey];
    }
    const tKey = String(normTitle || "").trim();
    if (tKey && map.by_title && map.by_title[tKey]) {
      return map.by_title[tKey];
    }
    return { status: "idle", progress: 0, task_id: null };
  }

  function buildDownloadRingSvgHtml(progressPct, status) {
    const rawPct = Math.max(0, Math.min(100, Number(progressPct) || 0));
    const visualPct = status === "queued" && rawPct < 6 ? 8 : Math.max(rawPct, status === "downloading" ? 4 : 0);
    const offset = Number((DL_RING_CIRCUMFERENCE * (1 - visualPct / 100)).toFixed(2));
    return `
      <span class="dl-ring-wrap ${status === "queued" ? "is-queued" : ""}" aria-hidden="true">
        <svg class="dl-ring-svg" viewBox="0 0 36 36">
          <circle class="dl-ring-track" cx="18" cy="18" r="${DL_RING_RADIUS}"></circle>
          <circle class="dl-ring-fill" cx="18" cy="18" r="${DL_RING_RADIUS}" stroke-dasharray="${DL_RING_CIRCUMFERENCE}" stroke-dashoffset="${offset}"></circle>
        </svg>
      </span>
    `;
  }

  function buildDownloadCheckSvgHtml() {
    return `
      <span class="dl-check-wrap" aria-hidden="true">
        <svg class="dl-check-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="12" cy="12" r="9.5" stroke-opacity="0.35"></circle>
          <path d="M8 12.4l2.7 2.7L16.2 9.5"></path>
        </svg>
      </span>
    `;
  }

  function buildDownloadButtonInnerHtml(entry, variant = "icon") {
    const status = String(entry?.status || "idle").toLowerCase();
    const pct = Math.max(0, Math.min(100, Math.round(Number(entry?.progress || 0))));
    if (status === "completed") {
      return variant === "full"
        ? `${buildDownloadCheckSvgHtml()}<span>Baixado</span>`
        : buildDownloadCheckSvgHtml();
    }
    if (status === "queued" || status === "downloading" || status === "paused") {
      const ring = buildDownloadRingSvgHtml(entry?.progress || 0, status);
      if (variant === "full") {
        const lbl =
          status === "queued"
            ? "Na fila..."
            : status === "paused"
            ? `Pausado ${pct}%`
            : `Baixando ${pct}%`;
        return `${ring}<span>${lbl}</span>`;
      }
      return `${ring}<span class="dl-ring-pct-label">${status === "queued" ? "..." : `${pct}%`}</span>`;
    }
    return variant === "full"
      ? `<span class="btn-ico">${ico("downloads")}</span><span>Baixar VOD</span>`
      : `<span class="btn-ico">${ico("downloads")}</span>`;
  }

  function applyDownloadButtonState(btn, entry, variant = "icon") {
    if (!btn) return;
    const status = String(entry?.status || "idle").toLowerCase();
    const pct = Math.max(0, Math.min(100, Number(entry?.progress || 0)));
    const isBusy = status === "queued" || status === "downloading" || status === "paused";
    const isDone = status === "completed";

    btn.setAttribute("data-dl-status", status);
    btn.setAttribute("data-dl-progress", String(Math.round(pct)));
    btn.classList.toggle("is-downloading", isBusy);
    btn.classList.toggle("is-queued", status === "queued");
    btn.classList.toggle("is-paused", status === "paused");
    btn.classList.toggle("is-completed", isDone);
    if (isBusy || isDone) {
      btn.setAttribute("aria-disabled", "true");
    } else {
      btn.removeAttribute("aria-disabled");
    }

    if (isDone) {
      btn.title = "Este arquivo já foi baixado";
    } else if (status === "queued") {
      btn.title = "Download na fila de espera";
    } else if (status === "paused") {
      btn.title = `Download pausado (${Math.round(pct)}%)`;
    } else if (status === "downloading") {
      btn.title = `Baixando (${Math.round(pct)}%)`;
    } else {
      btn.title = variant === "full" ? "Baixar VOD" : "Baixar episódio";
    }

    // Atualiza suavemente o stroke-dashoffset quando ja esta no estado circular sem recriar o SVG
    const existingFill = btn.querySelector(".dl-ring-fill");
    if (isBusy && existingFill) {
      const visualPct = status === "queued" && pct < 6 ? 8 : Math.max(pct, status === "downloading" ? 4 : 0);
      const offset = Number((DL_RING_CIRCUMFERENCE * (1 - visualPct / 100)).toFixed(2));
      existingFill.setAttribute("stroke-dashoffset", String(offset));
      btn.querySelector(".dl-ring-wrap")?.classList.toggle("is-queued", status === "queued");
      if (variant === "full") {
        const lblEl = btn.querySelector("span:last-child");
        if (lblEl) {
          lblEl.textContent =
            status === "queued"
              ? "Na fila..."
              : status === "paused"
              ? `Pausado ${Math.round(pct)}%`
              : `Baixando ${Math.round(pct)}%`;
        }
      } else {
        const pctEl = btn.querySelector(".dl-ring-pct-label");
        if (pctEl) pctEl.textContent = status === "queued" ? "..." : `${Math.round(pct)}%`;
      }
      return;
    }

    btn.innerHTML = buildDownloadButtonInnerHtml(entry, variant);
  }

  function syncVisibleDetailDownloadButtons() {
    const view = document.getElementById("view-detail");
    if (!view || appState.currentSection !== "detail") return;
    view.querySelectorAll("[data-dl-btn-id]").forEach((btn) => {
      const itemId = Number(btn.getAttribute("data-dl-btn-id"));
      const normTitle = btn.getAttribute("data-dl-norm-title") || "";
      const variant = btn.getAttribute("data-dl-variant") || "icon";
      const entry = lookupDownloadEntry(itemId, normTitle);
      applyDownloadButtonState(btn, entry, variant);
    });
  }

  async function refreshDownloadStatusMap() {
    if (!window.MirmidownApi || typeof window.MirmidownApi.get_download_status_map !== "function") {
      return appState.downloadStatusMap;
    }
    try {
      const map = await window.MirmidownApi.get_download_status_map();
      if (map) {
        appState.downloadStatusMap = map;
        updateDownloadsBadge(Number(map.active_count || 0));
        syncVisibleDetailDownloadButtons();
      }
      return map;
    } catch (_err) {
      return appState.downloadStatusMap;
    }
  }

  function ensureDetailDownloadSync() {
    if (appState.currentSection !== "detail") return;
    if (!appState.downloadStatusMap?.has_active) {
      if (appState.downloadSyncTimer) {
        clearInterval(appState.downloadSyncTimer);
        appState.downloadSyncTimer = null;
      }
      return;
    }
    if (appState.downloadSyncTimer) return;
    appState.downloadSyncTimer = setInterval(async () => {
      if (appState.currentSection !== "detail") {
        clearInterval(appState.downloadSyncTimer);
        appState.downloadSyncTimer = null;
        return;
      }
      const map = await refreshDownloadStatusMap();
      if (!map || !map.has_active) {
        clearInterval(appState.downloadSyncTimer);
        appState.downloadSyncTimer = null;
      }
    }, 800);
  }

  async function handleDownloadButtonClick(btn, itemId, normTitle, variant = "icon") {
    if (!btn) return;
    const curStatus = String(btn.getAttribute("data-dl-status") || "idle").toLowerCase();
    if (curStatus === "completed") {
      showToast("Este arquivo já foi baixado.", "info");
      return;
    }
    if (curStatus === "queued" || curStatus === "downloading" || curStatus === "paused" || btn.dataset.dlBusy === "1") {
      showToast("Este download já está em andamento.", "info");
      return;
    }

    btn.dataset.dlBusy = "1";
    applyDownloadButtonState(btn, { status: "queued", progress: 0 }, variant);
    try {
      const res = await window.MirmidownApi.start_download(Number(itemId));
      if (res && res.already_exists) {
        const dupEntry = {
          status: res.status || "completed",
          progress: Number(res.progress_pct ?? (res.status === "completed" ? 100 : 0)),
          task_id: res.task_id ?? null,
        };
        applyDownloadButtonState(btn, dupEntry, variant);
        showToast(res.message || "Este download já existe.", "info");
        await refreshDownloadStatusMap();
        ensureDetailDownloadSync();
        return;
      }
      if (res && res.ok) {
        const startedEntry = {
          status: res.status || "queued",
          progress: Number(res.progress_pct || 0),
          task_id: res.task_id ?? null,
        };
        applyDownloadButtonState(btn, startedEntry, variant);
        updateDownloadsBadge(Number(res.active_count || 1));
        showToast(`Download iniciado: ${res.title}`, "success");
        await refreshDownloadStatusMap();
        ensureDetailDownloadSync();
      } else {
        applyDownloadButtonState(btn, { status: "idle", progress: 0 }, variant);
        showToast(res?.message || "Erro ao iniciar download.", "error");
      }
    } catch (err) {
      applyDownloadButtonState(btn, { status: "idle", progress: 0 }, variant);
      showToast(`Erro ao iniciar download: ${err?.message || err}`, "error");
    } finally {
      delete btn.dataset.dlBusy;
    }
  }

  async function openMovieDetail(itemId, returnSection) {
    const [item] = await Promise.all([
      window.MirmidownApi.get_item_detail(Number(itemId)),
      refreshDownloadStatusMap(),
    ]);
    if (!item) {
      showToast("Item não encontrado.", "error");
      return;
    }
    // Blindagem de roteamento: episodios de serie nunca abrem em Detalhes do Filme
    if (item.media_type === "series" || hasEpisodePatternClient(item.title)) {
      const seriesBase = item.series_title || extractSeriesBaseTitleClient(item.title);
      const targetSeason =
        item.season_number && Number(item.season_number) > 0
          ? Number(item.season_number)
          : parseSeasonFromTitleClient(item.title);
      if (item.source_id && seriesBase) {
        await openSeriesDetail(item.source_id, seriesBase, returnSection || "series", 0, targetSeason);
        return;
      }
    }
    const originSection = returnSection || "movies";
    const detailCtx = {
      kind: "movie",
      itemId: Number(item.id),
      returnSection: originSection,
    };
    appState.currentDetailContext = detailCtx;
    appState.playerReturnContext = null;

    const view = document.getElementById("view-detail");
    const resume = Number(item.resume_seconds || 0);
    const isFav = Boolean(item.is_favorite);
    const normTitle = item.normalized_title || normalizeDownloadTitleClient(item.title);
    const dlEntry = lookupDownloadEntry(item.id, normTitle);

    view.innerHTML = `
      <div class="page-header">
        <button type="button" class="btn btn-secondary" id="detail-back-btn">
          <span class="btn-ico">${ico("back")}</span><span>Voltar</span>
        </button>
        <h2 class="page-title"><span class="page-title-accent"></span>Detalhes do Filme</h2>
      </div>
      <div class="detail-hero">
        <div class="detail-poster">${thumbHtml(item.thumb_url, item.title)}</div>
        <div class="hero-left">
          <div class="stat-pills">
            <span class="stat-pill">${esc(item.category || "Filmes")}</span>
            ${item.year ? `<span class="stat-pill">${esc(item.year)}</span>` : ""}
          </div>
          <h1 class="hero-title">${esc(item.title)}</h1>
          <div class="hero-actions">
            ${resume > 10 ? `<button type="button" class="btn btn-primary" id="det-resume-btn"><span class="btn-ico">${ico("play")}</span><span>Retomar de ${fmtTime(resume)}</span></button>` : ""}
            <button type="button" class="btn ${resume > 10 ? "btn-secondary" : "btn-primary"}" id="det-play-btn">
              <span class="btn-ico">${ico("play")}</span><span>${resume > 10 ? "Assistir do início" : "Assistir agora"}</span>
            </button>
            <button type="button" class="btn btn-secondary btn-dl-progress" id="det-dl-btn" data-dl-btn-id="${item.id}" data-dl-norm-title="${esc(normTitle)}" data-dl-variant="full">
              ${buildDownloadButtonInnerHtml(dlEntry, "full")}
            </button>
            <button type="button" class="btn btn-secondary btn-detail-fav ${isFav ? "is-active favorited" : ""}" id="det-fav-btn" data-detail-fav-id="${item.id}" aria-pressed="${isFav ? "true" : "false"}" title="${isFav ? "Remover dos favoritos" : "Adicionar aos favoritos"}">
              <span class="btn-ico">${ico(isFav ? "star_filled" : "star_outline")}</span>
              <span>${isFav ? "Nos favoritos" : "Adicionar aos favoritos"}</span>
            </button>
          </div>
          ${buildDetailSynopsisSkeletonHtml()}
        </div>
      </div>
    `;

    document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
    view.classList.add("active");
    appState.currentSection = "detail";
    updateTopbarSearchContext("detail");

    const dlBtn = view.querySelector("#det-dl-btn");
    applyDownloadButtonState(dlBtn, dlEntry, "full");
    ensureDetailDownloadSync();

    const synSeq = ++appState.detailSynopsisSeq;
    hydrateDetailSynopsisAsync(synSeq, () => window.MirmidownApi.get_or_fetch_media_synopsis(Number(item.id)));

    const playerCtx = { view: "details", detail: { ...detailCtx } };

    view.querySelector("#detail-back-btn")?.addEventListener("click", () => {
      appState.currentDetailContext = null;
      appState.playerReturnContext = null;
      navigate(originSection, { forceHistoryRefresh: true });
    });
    view.querySelector("#det-resume-btn")?.addEventListener("click", () => {
      appState.playerReturnContext = playerCtx;
      window.MirmidownPlayer.openItem(item.id, originSection, resume, playerCtx);
    });
    view.querySelector("#det-play-btn")?.addEventListener("click", () => {
      appState.playerReturnContext = playerCtx;
      window.MirmidownPlayer.openItem(item.id, originSection, 0, playerCtx);
    });
    dlBtn?.addEventListener("click", () => {
      handleDownloadButtonClick(dlBtn, item.id, normTitle, "full");
    });
    const favBtn = view.querySelector("#det-fav-btn");
    favBtn?.addEventListener("click", async () => {
      if (favBtn.disabled) return;
      favBtn.disabled = true;
      try {
        const res = await window.MirmidownApi.toggle_favorite(Number(item.id));
        if (res && res.ok) {
          item.is_favorite = Boolean(res.is_favorite);
          applyDetailFavoriteButtonState(favBtn, item.is_favorite);
          syncFavoriteAcrossDOM(item.id, item.is_favorite);
          showToast(
            item.is_favorite ? "Adicionado aos favoritos." : "Removido dos favoritos.",
            "success"
          );
        } else {
          showToast(res?.message || "Não foi possível atualizar favoritos.", "error");
        }
      } catch (err) {
        showToast(`Erro ao atualizar favoritos: ${err?.message || err}`, "error");
      } finally {
        favBtn.disabled = false;
      }
    });
  }

  async function openSeriesDetail(sourceId, seriesTitle, returnSection, initialSeasonIdx = 0, targetSeasonNumber = null) {
    const [data] = await Promise.all([
      window.MirmidownApi.get_series_detail(sourceId, seriesTitle),
      refreshDownloadStatusMap(),
    ]);
    const seasons = data.seasons || [];
    const originSection = returnSection || "series";
    let resolvedSeasonIdx = Number(initialSeasonIdx) || 0;
    if (targetSeasonNumber != null && Number(targetSeasonNumber) > 0 && seasons.length > 0) {
      const matchIdx = seasons.findIndex((s) => Number(s.season) === Number(targetSeasonNumber));
      if (matchIdx >= 0) {
        resolvedSeasonIdx = matchIdx;
      }
    }
    const safeSeasonIdx =
      seasons.length > 0 ? Math.max(0, Math.min(seasons.length - 1, resolvedSeasonIdx)) : 0;

    const allEpisodes = seasons.flatMap((s) => s.episodes || []);
    const repEpisode = allEpisodes.find((ep) => ep.is_favorite) || allEpisodes[0] || null;
    const isSeriesFav = Boolean(repEpisode && repEpisode.is_favorite);

    const detailCtx = {
      kind: "series",
      sourceId: Number(sourceId),
      seriesTitle: String(seriesTitle || data.series_title || ""),
      selectedSeasonIdx: safeSeasonIdx,
      returnSection: originSection,
    };
    appState.currentDetailContext = detailCtx;
    appState.playerReturnContext = null;

    const view = document.getElementById("view-detail");

    view.innerHTML = `
      <div class="page-header">
        <button type="button" class="btn btn-secondary" id="detail-back-btn">
          <span class="btn-ico">${ico("back")}</span><span>Voltar</span>
        </button>
        <h2 class="page-title"><span class="page-title-accent"></span>Detalhes da Série</h2>
      </div>
      <div class="detail-hero">
        <div class="detail-poster">${thumbHtml(data.thumb_url, data.series_title)}</div>
        <div class="hero-left">
          <div class="stat-pills">
            <span class="stat-pill">${esc(data.category || "Séries")}</span>
            <span class="stat-pill">${seasons.length} temporada(s)</span>
          </div>
          <h1 class="hero-title">${esc(data.series_title)}</h1>
          <div class="hero-actions" style="flex-wrap:wrap;">
            <div class="inline-row" style="min-width:220px;">
              <select id="season-select" class="select-native">
                ${seasons.map((s, idx) => `<option value="${idx}" ${idx === safeSeasonIdx ? "selected" : ""}>Temporada ${s.season} (${s.episodes.length} ep.)</option>`).join("")}
              </select>
            </div>
            ${
              repEpisode
                ? `
              <button type="button" class="btn btn-secondary btn-detail-fav ${isSeriesFav ? "is-active favorited" : ""}" id="det-fav-btn" data-detail-fav-id="${repEpisode.id}" aria-pressed="${isSeriesFav ? "true" : "false"}" title="${isSeriesFav ? "Remover dos favoritos" : "Adicionar aos favoritos"}">
                <span class="btn-ico">${ico(isSeriesFav ? "star_filled" : "star_outline")}</span>
                <span>${isSeriesFav ? "Nos favoritos" : "Adicionar aos favoritos"}</span>
              </button>`
                : ""
            }
          </div>
          ${buildDetailSynopsisSkeletonHtml("series-detail-synopsis-box")}
        </div>
      </div>
      <div class="surface-card">
        <h3 class="section-title">Episódios</h3>
        <div class="episodes-list" id="series-episodes-list"></div>
      </div>
    `;

    document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
    view.classList.add("active");
    appState.currentSection = "detail";
    updateTopbarSearchContext("detail");

    const synSeq = ++appState.detailSynopsisSeq;
    const cleanSeriesTitle = String(seriesTitle || data.series_title || "");
    hydrateDetailSynopsisAsync(
      synSeq,
      () =>
        repEpisode && repEpisode.id != null
          ? window.MirmidownApi.get_or_fetch_media_synopsis(Number(repEpisode.id), cleanSeriesTitle)
          : window.MirmidownApi.get_or_fetch_series_synopsis(Number(sourceId), cleanSeriesTitle),
      "series-detail-synopsis-box"
    );

    view.querySelector("#detail-back-btn")?.addEventListener("click", () => {
      appState.currentDetailContext = null;
      appState.playerReturnContext = null;
      navigate(originSection, { forceHistoryRefresh: true });
    });

    const seriesFavBtn = view.querySelector("#det-fav-btn");
    if (seriesFavBtn && repEpisode) {
      seriesFavBtn.addEventListener("click", async () => {
        if (seriesFavBtn.disabled) return;
        seriesFavBtn.disabled = true;
        try {
          const res = await window.MirmidownApi.toggle_favorite(Number(repEpisode.id));
          if (res && res.ok) {
            repEpisode.is_favorite = Boolean(res.is_favorite);
            applyDetailFavoriteButtonState(seriesFavBtn, repEpisode.is_favorite);
            syncFavoriteAcrossDOM(repEpisode.id, repEpisode.is_favorite);
            showToast(
              repEpisode.is_favorite ? "Adicionado aos favoritos." : "Removido dos favoritos.",
              "success"
            );
          } else {
            showToast(res?.message || "Não foi possível atualizar favoritos.", "error");
          }
        } catch (err) {
          showToast(`Erro ao atualizar favoritos: ${err?.message || err}`, "error");
        } finally {
          seriesFavBtn.disabled = false;
        }
      });
    }

    function renderSeasonEpisodes(idx) {
      detailCtx.selectedSeasonIdx = Number(idx) || 0;
      const list = view.querySelector("#series-episodes-list");
      const seasonObj = seasons[idx];
      if (!list || !seasonObj) return;
      list.innerHTML = seasonObj.episodes
        .map((ep) => {
          const epTag = ep.episode_number != null ? `E${String(ep.episode_number).padStart(2, "0")}` : "EP";
          const resumeTxt = ep.resume_seconds > 10 ? ` · Retomar ${fmtTime(ep.resume_seconds)}` : "";
          const epNormTitle = ep.normalized_title || normalizeDownloadTitleClient(ep.title);
          const dlEntry = lookupDownloadEntry(ep.id, epNormTitle);
          return `
            <div class="episode-row">
              <div>
                <strong>${esc(epTag)} — ${esc(ep.title)}</strong>
                <div class="catalog-meta">${esc(ep.category || "")}${esc(resumeTxt)}</div>
              </div>
              <div class="inline-row">
                <button type="button" class="btn btn-primary btn-sm" data-play-ep="${ep.id}">
                  <span class="btn-ico">${ico("play")}</span><span>Assistir</span>
                </button>
                <button type="button" class="btn btn-secondary btn-sm btn-dl-progress btn-dl-ep" data-dl-ep="${ep.id}" data-dl-btn-id="${ep.id}" data-dl-norm-title="${esc(epNormTitle)}" data-dl-variant="icon" title="Baixar episódio">
                  ${buildDownloadButtonInnerHtml(dlEntry, "icon")}
                </button>
              </div>
            </div>
          `;
        })
        .join("");

      list.querySelectorAll("[data-play-ep]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const epId = Number(btn.getAttribute("data-play-ep"));
          const playerCtx = { view: "details", detail: { ...detailCtx } };
          appState.playerReturnContext = playerCtx;
          window.MirmidownPlayer.openItem(epId, originSection, null, playerCtx);
        });
      });
      list.querySelectorAll("[data-dl-ep]").forEach((btn) => {
        const epId = Number(btn.getAttribute("data-dl-ep"));
        const epNorm = btn.getAttribute("data-dl-norm-title") || "";
        applyDownloadButtonState(btn, lookupDownloadEntry(epId, epNorm), "icon");
        btn.addEventListener("click", () => {
          handleDownloadButtonClick(btn, epId, epNorm, "icon");
        });
      });
      ensureDetailDownloadSync();
    }

    const sel = view.querySelector("#season-select");
    if (sel) {
      sel.addEventListener("change", () => renderSeasonEpisodes(Number(sel.value)));
    }
    if (seasons.length > 0) renderSeasonEpisodes(safeSeasonIdx);
  }

  /* =========================================================
     VIEW: BUSCA GLOBAL
     ========================================================= */
  async function runGlobalSearch(query) {
    const q = (query || "").trim();
    if (!q) return;
    const inMini = Boolean(
      window.MirmidownPlayer &&
      typeof window.MirmidownPlayer.isMiniMode === "function" &&
      window.MirmidownPlayer.isMiniMode()
    );
    if (window.MirmidownPlayer && window.MirmidownPlayer.isActive() && !inMini) {
      await window.MirmidownPlayer.closePlayer(false);
    }
    stopViewTimers();
    const view = document.getElementById("view-search");
    document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
    view.classList.add("active");
    appState.currentSection = "search";
    updateTopbarSearchContext("search");

    const res = await window.MirmidownApi.search_global(q);
    const total = (res.live?.length || 0) + (res.movie?.length || 0) + (res.series?.length || 0);

    view.innerHTML = `
      <div class="page-header">
        <h2 class="page-title"><span class="page-title-accent"></span>Busca: "${esc(q)}"</h2>
        <span class="catalog-meta">${fmtInt(total)} resultado(s)</span>
      </div>
      ${res.live?.length ? `<h3 class="section-title">TV ao vivo (${res.live.length})</h3><div class="card-grid" style="margin-bottom:20px;">${res.live.map((i) => mediaCardHtml(i, "live")).join("")}</div>` : ""}
      ${res.movie?.length ? `<h3 class="section-title">Filmes (${res.movie.length})</h3><div class="card-grid" style="margin-bottom:20px;">${res.movie.map((i) => mediaCardHtml(i, "poster")).join("")}</div>` : ""}
      ${res.series?.length ? `<h3 class="section-title">Séries (${res.series.length})</h3><div class="card-grid" style="margin-bottom:20px;">${res.series.map((s) => seriesCardHtml(s)).join("")}</div>` : ""}
      ${total === 0 ? `<div class="surface-card">Nenhum canal, filme ou série encontrado para "${esc(q)}".</div>` : ""}
    `;
    bindCardInteractions(view, "search");
  }

  /* =========================================================
     VIEW: MINHA LISTA (FAVORITOS + HISTORICO)
     ========================================================= */
  function renderMyListContent() {
    const view = document.getElementById("view-my_list");
    const content = view?.querySelector("#my-list-content");
    if (!view || !content || !appState.myListCache) return;

    const { favs, hist } = appState.myListCache;
    const query = String(appState.myListSearchQuery || "").trim();
    const filteredFavs = query
      ? favs.filter((i) => matchesAllSearchTokens(`${i.title || ""} ${i.category || ""} ${i.series_title || ""}`, query))
      : favs;
    const filteredHist = query
      ? hist.filter((h) => matchesAllSearchTokens(`${h.title || ""} ${h.category || ""}`, query))
      : hist;

    const favTabBtn = view.querySelector('[data-ml-tab="favorites"]');
    if (favTabBtn) favTabBtn.textContent = `Favoritos (${filteredFavs.length})`;
    const histTabBtn = view.querySelector('[data-ml-tab="history"]');
    if (histTabBtn) histTabBtn.textContent = `Histórico (${filteredHist.length})`;

    const isFavTab = appState.myListTab === "favorites";
    if (isFavTab) {
      if (!favs.length) {
        content.innerHTML = `<div class="surface-card">Você ainda não favoritou nenhum canal, filme ou série.</div>`;
      } else if (!filteredFavs.length) {
        content.innerHTML = `<div class="surface-card">Nenhum favorito encontrado para "${esc(query)}".</div>`;
      } else {
        content.innerHTML = `<div class="card-grid">${filteredFavs.map((i) => mediaCardHtml(i, i.media_type === "live" ? "live" : "poster")).join("")}</div>`;
        bindCardInteractions(content, "my_list");
      }
    } else {
      if (!hist.length) {
        content.innerHTML = `<div class="surface-card">Nenhum item reproduzido recentemente.</div>`;
      } else if (!filteredHist.length) {
        content.innerHTML = `<div class="surface-card">Nenhum item do histórico encontrado para "${esc(query)}".</div>`;
      } else {
        content.innerHTML = `
          <div class="history-list">
            ${filteredHist
              .map((h) => `
                <div class="history-row">
                  <div>
                    <strong>${esc(h.title)}</strong>
                    <div class="catalog-meta">${esc(h.category || "")} · ${h.progress_pct}% · ${fmtTime(h.position_seconds)}</div>
                  </div>
                  <div class="inline-row">
                    <button type="button" class="btn btn-primary btn-sm" data-resume-item="${h.media_item_id}" data-resume-sec="${h.position_seconds}">
                      <span class="btn-ico">${ico("play")}</span><span>Retomar</span>
                    </button>
                    <button type="button" class="btn btn-secondary btn-sm" data-rm-hist="${h.id}" title="Remover do histórico">
                      <span class="btn-ico">${ico("delete")}</span>
                    </button>
                  </div>
                </div>
              `)
              .join("")}
          </div>
        `;
        content.querySelectorAll("[data-resume-item]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const mid = Number(btn.getAttribute("data-resume-item"));
            const sec = Number(btn.getAttribute("data-resume-sec") || 0);
            window.MirmidownPlayer.openItem(mid, "my_list", sec > 0 ? sec : null);
          });
        });
        content.querySelectorAll("[data-rm-hist]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            await window.MirmidownApi.remove_history_entry(Number(btn.getAttribute("data-rm-hist")));
            appState.loadedRevision.home = 0;
            renderMyListView();
          });
        });
      }
    }
  }

  async function renderMyListView() {
    const view = document.getElementById("view-my_list");
    if (!view) return;
    const [favs, hist] = await Promise.all([
      window.MirmidownApi.get_favorites(),
      window.MirmidownApi.get_history(),
    ]);
    appState.loadedRevision.my_list = appState.revision;
    appState.myListCache = { favs: favs || [], hist: hist || [] };

    const isFavTab = appState.myListTab === "favorites";
    view.innerHTML = `
      <div class="page-header">
        <h2 class="page-title"><span class="page-title-accent"></span>Favoritos</h2>
        ${!isFavTab && (hist || []).length ? `<button type="button" class="btn btn-danger btn-sm" id="clear-history-btn"><span class="btn-ico">${ico("delete")}</span><span>Limpar histórico</span></button>` : ""}
      </div>
      <div class="tab-bar">
        <button type="button" class="tab-btn ${isFavTab ? "active" : ""}" data-ml-tab="favorites">Favoritos (${(favs || []).length})</button>
        <button type="button" class="tab-btn ${!isFavTab ? "active" : ""}" data-ml-tab="history">Histórico (${(hist || []).length})</button>
      </div>
      <div id="my-list-content"></div>
    `;

    view.querySelectorAll("[data-ml-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        appState.myListTab = btn.getAttribute("data-ml-tab");
        renderMyListView();
      });
    });

    view.querySelector("#clear-history-btn")?.addEventListener("click", async () => {
      await window.MirmidownApi.clear_history();
      showToast("Histórico limpo.", "success");
      appState.loadedRevision.home = 0;
      renderMyListView();
    });

    renderMyListContent();
  }

  /* =========================================================
     VIEW: DOWNLOADS VOD (COM FILTRO LOCAL CONTEXTUAL NA TOPBAR)
     ========================================================= */
  function isCompletedDownloadStatus(status) {
    const s = String(status || "").trim().toLowerCase();
    return s === "completed" || s === "done" || s === "finished";
  }

  function filterDownloadsLocally(data, rawQuery) {
    const allTasks = data?.tasks || [];
    const queueTasks = allTasks.filter((t) => !isCompletedDownloadStatus(t.status));
    const allFiles = data?.local_files || [];
    const q = String(rawQuery || "").trim();
    if (!q) {
      return { tasks: queueTasks, totalQueueCount: queueTasks.length, local_files: allFiles, query: "" };
    }
    const tasks = queueTasks.filter((t) =>
      matchesAllSearchTokens(`${t.title || ""} ${t.destination_path || ""}`, q)
    );
    const local_files = allFiles.filter((f) =>
      matchesAllSearchTokens(`${f.name || ""} ${f.path || ""}`, q)
    );
    return { tasks, totalQueueCount: queueTasks.length, local_files, query: q };
  }

  const DL_CONCURRENT_STOPS = [1, 3, 5, 0];

  function dlConcurrentToSliderIdx(maxConcurrent) {
    const n = Number(maxConcurrent);
    if (!Number.isFinite(n) || n <= 0) return 3;
    if (n <= 1) return 0;
    if (n <= 3) return 1; // mapeia 2 legado -> 3
    return 2; // mapeia 4 legado -> 5
  }

  function dlSliderIdxToConcurrent(sliderIdx) {
    const idx = Math.max(0, Math.min(3, Math.round(Number(sliderIdx))));
    if (!Number.isFinite(idx)) return 0;
    return DL_CONCURRENT_STOPS[idx];
  }

  function formatDlConcurrentLabel(maxConcurrent) {
    const n = Number(maxConcurrent);
    return !Number.isFinite(n) || n <= 0 ? "Ilimitado" : String(Math.round(n));
  }

  function updateDlConcurrentSliderVisual(sliderEl, labelEl, sliderIdx) {
    const raw = Number(sliderIdx);
    const idx = Number.isFinite(raw) ? Math.max(0, Math.min(3, Math.round(raw))) : 3;
    const pct = (idx / 3) * 100;
    if (sliderEl) {
      sliderEl.value = String(idx);
      sliderEl.style.setProperty("--dl-slider-pct", `${pct.toFixed(1)}%`);
    }
    if (labelEl) {
      const conc = dlSliderIdxToConcurrent(idx);
      labelEl.textContent = formatDlConcurrentLabel(conc);
      labelEl.classList.toggle("is-unlimited", conc <= 0);
    }
  }

  function dlSpeedLimitToSliderVal(speedLimitMbs) {
    const n = Number(speedLimitMbs || 0);
    if (!Number.isFinite(n) || n <= 0) return 101;
    return Math.max(1, Math.min(100, Math.round(n)));
  }

  function dlSliderValToSpeedLimit(sliderVal) {
    const n = Number(sliderVal ?? 101);
    if (!Number.isFinite(n) || n >= 101) return 0;
    return Math.max(1, Math.min(100, Math.round(n)));
  }

  function formatDlSpeedLimitLabel(speedLimitMbs) {
    const n = Number(speedLimitMbs || 0);
    return n <= 0 ? "Ilimitado" : `${n} MB/s`;
  }

  function updateDlSliderVisual(sliderEl, labelEl, sliderVal) {
    const raw = Number(sliderVal ?? 101);
    const val = Number.isFinite(raw) ? Math.max(1, Math.min(101, Math.round(raw))) : 101;
    const pct = ((val - 1) / 100) * 100;
    if (sliderEl) {
      sliderEl.value = String(val);
      sliderEl.style.setProperty("--dl-slider-pct", `${pct.toFixed(1)}%`);
    }
    if (labelEl) {
      const mbs = dlSliderValToSpeedLimit(val);
      labelEl.textContent = formatDlSpeedLimitLabel(mbs);
      labelEl.classList.toggle("is-unlimited", mbs <= 0);
    }
  }

  async function persistDownloadSettingsNow(maxConcurrent, speedLimitMbs) {
    appState.dlSettingsPendingSave = true;
    appState.downloadSettings = {
      max_concurrent: Number(maxConcurrent),
      speed_limit_mbs: Number(speedLimitMbs),
    };
    try {
      if (window.MirmidownApi && typeof window.MirmidownApi.save_download_settings === "function") {
        const res = await window.MirmidownApi.save_download_settings(
          Number(maxConcurrent),
          Number(speedLimitMbs)
        );
        if (res && res.ok) {
          appState.downloadSettings = {
            max_concurrent: Number(res.max_concurrent),
            speed_limit_mbs: Number(res.speed_limit_mbs),
          };
        } else if (res && res.message) {
          showToast(res.message, "error");
        }
      }
    } catch (_err) {
      // resiliente
    } finally {
      appState.dlSettingsPendingSave = false;
    }
    if (appState.currentSection === "downloads") {
      renderDownloadsView();
    }
  }

  function ensureDownloadsShell(view, data) {
    if (view.querySelector("#downloads-content-root")) return;

    view.innerHTML = `
      <div class="page-header" id="downloads-header">
        <h2 class="page-title"><span class="page-title-accent"></span>Downloads VOD</h2>
        <div class="inline-row">
          <button type="button" class="btn btn-secondary btn-sm" id="dl-choose-dir">
            <span class="btn-ico">${ico("folder")}</span><span>Alterar pasta</span>
          </button>
          <button type="button" class="btn btn-secondary btn-sm" id="dl-open-dir">
            <span class="btn-ico">${ico("export")}</span><span>Abrir pasta</span>
          </button>
        </div>
      </div>

      <div class="downloads-dest-bar" id="downloads-dest-bar">
        Pasta de destino: <strong id="downloads-dest-path">${esc(data?.downloads_dir || "")}</strong>
        <span id="downloads-dest-filter"></span>
      </div>

      <div id="downloads-content-root"></div>
    `;

    view.querySelector("#dl-choose-dir")?.addEventListener("click", async () => {
      const res = await window.MirmidownApi.choose_downloads_dir();
      if (res && res.ok) {
        showToast(`Pasta atualizada: ${res.path}`, "success");
        renderDownloadsView();
      }
    });
    view.querySelector("#dl-open-dir")?.addEventListener("click", () => {
      window.MirmidownApi.open_downloads_dir();
    });
  }

  function renderDownloadsFromData(data) {
    const view = document.getElementById("view-downloads");
    if (!view || appState.currentSection !== "downloads" || !data) return;
    const allTasks = data.tasks || [];
    const queueTasks = allTasks.filter((t) => !isCompletedDownloadStatus(t.status));
    const allFiles = data.local_files || [];
    const pendingBadgeCount = queueTasks.filter((t) =>
      ["downloading", "queued", "paused"].includes(String(t.status || "").trim().toLowerCase())
    ).length;
    updateDownloadsBadge(allTasks.length > 0 ? pendingBadgeCount : Number(data.active_count || 0));

    ensureDownloadsShell(view, data);

    if (data.download_settings) {
      const cfg = data.download_settings;
      appState.downloadSettings = {
        max_concurrent: Number(cfg.max_concurrent ?? 0),
        speed_limit_mbs: Number(cfg.speed_limit_mbs ?? 0),
      };
    }

    const filtered = filterDownloadsLocally(data, appState.downloadsSearchQuery);
    const tasks = filtered.tasks;
    const files = filtered.local_files;
    const hasFilter = Boolean(filtered.query);

    const destPathEl = view.querySelector("#downloads-dest-path");
    if (destPathEl) destPathEl.textContent = String(data.downloads_dir || "");
    const destFilterEl = view.querySelector("#downloads-dest-filter");
    if (destFilterEl) {
      destFilterEl.innerHTML = hasFilter
        ? ` · Filtrando por <strong>"${esc(appState.downloadsSearchQuery)}"</strong>`
        : "";
    }

    const statusLabelMap = {
      downloading: "Baixando",
      queued: "Na fila",
      paused: "Pausado",
      completed: "Concluído",
      failed: "Erro",
      error: "Erro",
      cancelled: "Cancelado",
    };

    const contentRoot = view.querySelector("#downloads-content-root");
    if (!contentRoot) return;
    contentRoot.innerHTML = `
      <div class="surface-card">
        <h3 class="section-title">Fila de Downloads (${tasks.length}${hasFilter ? ` de ${filtered.totalQueueCount}` : ""})</h3>
        ${
          tasks.length === 0
            ? `<p class="catalog-meta">${
                hasFilter
                  ? `Nenhum download encontrado na fila para "${esc(appState.downloadsSearchQuery)}".`
                  : "Nenhum download na fila no momento."
              }</p>`
            : `
          <div class="table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>Título</th>
                  <th>Status</th>
                  <th>Progresso</th>
                  <th>Velocidade</th>
                  <th>Ações</th>
                </tr>
              </thead>
              <tbody>
                ${tasks
                  .map((t) => {
                    const isErr = t.status === "failed" || t.status === "error";
                    const stCls = t.status === "completed" ? "valid" : isErr ? "error" : t.status === "downloading" ? "active" : "pending";
                    const stTxt = statusLabelMap[t.status] || t.status;
                    return `
                      <tr>
                        <td><strong>${esc(t.title)}</strong>${t.error_message ? `<div class="catalog-meta" style="color:#FCA5A5;">${esc(t.error_message)}</div>` : ""}</td>
                        <td><span class="status-badge ${stCls}">${esc(stTxt)}</span></td>
                        <td style="min-width:165px;">
                          <div class="progress-thin"><div class="progress-thin-fill" style="width:${t.progress_pct}%;"></div></div>
                          <div class="catalog-meta">${t.progress_pct}% (${fmtBytes(t.bytes_downloaded)}${t.total_bytes ? " / " + fmtBytes(t.total_bytes) : ""})</div>
                        </td>
                        <td>${fmtSpeed(t.speed_bps, t.speed_mbps)}</td>
                        <td>
                          <div class="inline-row">
                            ${t.status === "downloading" ? `<button type="button" class="btn btn-secondary btn-sm" data-dl-pause="${t.id}" title="Pausar"><span class="btn-ico">${ico("pause")}</span><span>Pausar</span></button>` : ""}
                            ${["paused", "failed", "error", "cancelled"].includes(t.status) ? `<button type="button" class="btn btn-secondary btn-sm" data-dl-resume="${t.id}" title="Retomar"><span class="btn-ico">${ico("play")}</span><span>Retomar</span></button>` : ""}
                            ${["downloading", "queued"].includes(t.status) ? `<button type="button" class="btn btn-secondary btn-sm" data-dl-cancel="${t.id}" title="Cancelar"><span class="btn-ico">${ico("cancel")}</span><span>Cancelar</span></button>` : ""}
                            ${t.status === "completed" ? `<button type="button" class="btn btn-primary btn-sm" data-dl-play="${esc(t.destination_path)}" data-dl-title="${esc(t.title)}"><span class="btn-ico">${ico("play")}</span><span>Assistir baixado</span></button>` : ""}
                            <button type="button" class="btn btn-danger btn-sm" data-dl-del="${t.id}" title="Excluir"><span class="btn-ico">${ico("delete")}</span></button>
                          </div>
                        </td>
                      </tr>
                    `;
                  })
                  .join("")}
              </tbody>
            </table>
          </div>`
        }
      </div>

      <div class="surface-card">
        <h3 class="section-title">Arquivos locais na pasta de downloads (${files.length}${hasFilter ? ` de ${allFiles.length}` : ""})</h3>
        ${
          files.length === 0
            ? `<p class="catalog-meta">${
                hasFilter
                  ? `Nenhum arquivo local encontrado para "${esc(appState.downloadsSearchQuery)}".`
                  : "Nenhum arquivo de vídeo encontrado na pasta."
              }</p>`
            : `
          <div class="history-list">
            ${files
              .map((f) => `
                <div class="history-row">
                  <div>
                    <strong>${esc(f.name)}</strong>
                    <div class="catalog-meta">${fmtBytes(f.size_bytes)}</div>
                  </div>
                  <div class="inline-row">
                    <button type="button" class="btn btn-primary btn-sm" data-dl-play="${esc(f.path)}" data-dl-title="${esc(f.name)}">
                      <span class="btn-ico">${ico("play")}</span><span>Reproduzir</span>
                    </button>
                    <button type="button" class="btn btn-danger btn-sm" data-file-del="${esc(f.path)}">
                      <span class="btn-ico">${ico("delete")}</span>
                    </button>
                  </div>
                </div>
              `)
              .join("")}
          </div>`
        }
      </div>
    `;

    contentRoot.querySelectorAll("[data-dl-pause]").forEach((b) =>
      b.addEventListener("click", async () => {
        await window.MirmidownApi.pause_download(Number(b.getAttribute("data-dl-pause")));
        renderDownloadsView();
      })
    );
    contentRoot.querySelectorAll("[data-dl-resume]").forEach((b) =>
      b.addEventListener("click", async () => {
        await window.MirmidownApi.resume_download(Number(b.getAttribute("data-dl-resume")));
        renderDownloadsView();
      })
    );
    contentRoot.querySelectorAll("[data-dl-cancel]").forEach((b) =>
      b.addEventListener("click", async () => {
        await window.MirmidownApi.cancel_download(Number(b.getAttribute("data-dl-cancel")));
        await refreshDownloadStatusMap();
        renderDownloadsView();
      })
    );
    contentRoot.querySelectorAll("[data-dl-del]").forEach((b) =>
      b.addEventListener("click", async () => {
        await window.MirmidownApi.delete_download(Number(b.getAttribute("data-dl-del")));
        await refreshDownloadStatusMap();
        renderDownloadsView();
      })
    );
    contentRoot.querySelectorAll("[data-dl-play]").forEach((b) =>
      b.addEventListener("click", () => {
        window.MirmidownPlayer.openLocalFile(b.getAttribute("data-dl-play"), b.getAttribute("data-dl-title"), "downloads");
      })
    );
    contentRoot.querySelectorAll("[data-file-del]").forEach((b) =>
      b.addEventListener("click", async () => {
        await window.MirmidownApi.delete_local_file(b.getAttribute("data-file-del"));
        await refreshDownloadStatusMap();
        renderDownloadsView();
      })
    );
  }

  async function reloadLocalFilesAfterCompletion() {
    if (appState.dlLocalRefreshInFlight) return;
    appState.dlLocalRefreshInFlight = true;
    try {
      await refreshDownloadStatusMap().catch(() => {});
      if (appState.currentSection !== "downloads") return;
      const fresh = await window.MirmidownApi.get_downloads();
      if (fresh) {
        for (const t of fresh.tasks || []) {
          if (t && t.id != null) {
            appState.prevDownloadStatusById[String(t.id)] = String(t.status || "").trim().toLowerCase();
          }
        }
        appState.downloadsDataCache = fresh;
        renderDownloadsFromData(fresh);
      }
    } catch (_err) {
      // resiliente
    } finally {
      appState.dlLocalRefreshInFlight = false;
    }
  }

  async function renderDownloadsView() {
    const view = document.getElementById("view-downloads");
    if (!view || appState.currentSection !== "downloads") return;
    const data = await window.MirmidownApi.get_downloads();
    if (data && !data.download_settings && typeof window.MirmidownApi.get_download_settings === "function") {
      try {
        const cfg = await window.MirmidownApi.get_download_settings();
        if (cfg && cfg.ok) {
          data.download_settings = {
            max_concurrent: Number(cfg.max_concurrent ?? 0),
            speed_limit_mbs: Number(cfg.speed_limit_mbs ?? 0),
          };
        }
      } catch (_err) {
        // fallback padrao
      }
    }

    // Detecta transicao de qualquer item nao-concluido -> concluido (dispara 1 unico refresh sem loop)
    let transitionedToCompleted = false;
    const nextIds = new Set();
    for (const t of data?.tasks || []) {
      if (!t || t.id == null) continue;
      const tid = String(t.id);
      nextIds.add(tid);
      const curStatus = String(t.status || "").trim().toLowerCase();
      const prevStatus = appState.prevDownloadStatusById[tid];
      if (
        prevStatus !== undefined &&
        !isCompletedDownloadStatus(prevStatus) &&
        isCompletedDownloadStatus(curStatus)
      ) {
        transitionedToCompleted = true;
      }
      appState.prevDownloadStatusById[tid] = curStatus;
    }
    Object.keys(appState.prevDownloadStatusById).forEach((k) => {
      if (!nextIds.has(k)) delete appState.prevDownloadStatusById[k];
    });

    appState.downloadsDataCache = data;
    renderDownloadsFromData(data);

    if (transitionedToCompleted) {
      await reloadLocalFilesAfterCompletion();
    }
  }

  /* =========================================================
     ANALISADOR AUTOMATICO DE PLAYLISTS (PROGRESSO EM SEGUNDO PLANO)
     ========================================================= */
  function updateAnalysisProgressUI(st) {
    const banner = document.getElementById("analysis-bg-banner");
    if (!banner) return;
    if (!st || !st.running) {
      banner.classList.add("hidden");
      return;
    }
    banner.classList.remove("hidden");
    const done = Number(st.done || 0);
    const total = Number(st.total || 0);
    const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
    const paused = Boolean(st.paused);

    const textEl = document.getElementById("analysis-bg-text");
    const barEl = document.getElementById("analysis-bg-bar");
    const spinEl = document.getElementById("analysis-bg-spinner");
    const toggleBtn = document.getElementById("analysis-bg-toggle-btn");

    if (textEl) {
      if (paused && st.pause_reason) {
        textEl.textContent = `${st.pause_reason} · ${done}/${total} (${pct}%)`;
      } else {
        textEl.textContent = `Analisando playlists: ${done}/${total} (${pct}%) · ${Number(st.succeeded || 0)} ok`;
      }
    }
    if (barEl) barEl.style.width = `${pct}%`;
    if (spinEl) spinEl.classList.toggle("animate-spin", !paused);
    if (toggleBtn) {
      toggleBtn.innerHTML = `<span class="btn-ico">${ico(paused ? "play" : "pause")}</span><span>${paused ? "Retomar" : "Pausar"}</span>`;
    }
  }

  function attachAnalysisPolling() {
    if (appState.analysisPollTimer) {
      clearInterval(appState.analysisPollTimer);
      appState.analysisPollTimer = null;
    }
    appState.analysisLastDone = Number(appState.analysisState?.done || 0);

    appState.analysisPollTimer = setInterval(async () => {
      try {
        if (!window.MirmidownApi || typeof window.MirmidownApi.get_playlist_analysis_status !== "function") {
          return;
        }
        const st = await window.MirmidownApi.get_playlist_analysis_status();
        if (!st) return;
        appState.analysisState = st;
        updateAnalysisProgressUI(st);

        const curDone = Number(st.done || 0);
        const advanced = curDone > appState.analysisLastDone;
        if (advanced && (!st.running || curDone - appState.analysisLastDone >= 3 || curDone <= 5)) {
          appState.analysisLastDone = curDone;
          await refreshSourcesState();
          if (appState.currentSection === "lists") {
            refreshSettingsTableLive();
          }
        }

        if (!st.running) {
          clearInterval(appState.analysisPollTimer);
          appState.analysisPollTimer = null;
          updateAnalysisProgressUI(st);
          await refreshSourcesState();
          if (appState.currentSection === "lists") {
            refreshSettingsTableLive();
          }
        }
      } catch (_err) {
        // mantem polling resiliente
      }
    }, 1500);
  }

  /* =========================================================
     VIEW: CONFIGURACOES E FONTES
     ========================================================= */
  const COUNTRY_NAMES_PT = {
    BR: "Brasil",
    US: "Estados Unidos",
    PT: "Portugal",
    ES: "Espanha",
    AR: "Argentina",
    MX: "México",
    GB: "Reino Unido",
    UK: "Reino Unido",
    FR: "França",
    DE: "Alemanha",
    IT: "Itália",
    CA: "Canadá",
    CO: "Colômbia",
    CL: "Chile",
    PE: "Peru",
    UY: "Uruguai",
    PY: "Paraguai",
    NL: "Holanda",
    BE: "Bélgica",
    CH: "Suíça",
    JP: "Japão",
    KR: "Coreia do Sul",
    TR: "Turquia",
    PL: "Polônia",
    RO: "Romênia",
    RU: "Rússia",
    AU: "Austrália",
    VE: "Venezuela",
    EC: "Equador",
  };

  const COUNTRY_FLAG_SVGS = {
    BR: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="16" fill="#009B3A"/><polygon points="12,2.1 21.6,8 12,13.9 2.4,8" fill="#FEDF00"/><circle cx="12" cy="8" r="3.45" fill="#002776"/><path d="M8.75 7.45 Q12 6.0 15.25 8.15" fill="none" stroke="#FFFFFF" stroke-width="0.95" stroke-linecap="round"/></svg>`,
    US: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="16" fill="#B22234"/><rect y="1.8" width="24" height="1.8" fill="#FFFFFF"/><rect y="5.4" width="24" height="1.8" fill="#FFFFFF"/><rect y="9" width="24" height="1.8" fill="#FFFFFF"/><rect y="12.6" width="24" height="1.8" fill="#FFFFFF"/><rect width="10.4" height="8.6" fill="#3C3B6E"/><circle cx="2.2" cy="2.1" r="0.6" fill="#FFFFFF"/><circle cx="5.2" cy="2.1" r="0.6" fill="#FFFFFF"/><circle cx="8.2" cy="2.1" r="0.6" fill="#FFFFFF"/><circle cx="3.7" cy="4.3" r="0.6" fill="#FFFFFF"/><circle cx="6.7" cy="4.3" r="0.6" fill="#FFFFFF"/><circle cx="2.2" cy="6.5" r="0.6" fill="#FFFFFF"/><circle cx="5.2" cy="6.5" r="0.6" fill="#FFFFFF"/><circle cx="8.2" cy="6.5" r="0.6" fill="#FFFFFF"/></svg>`,
    PT: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="9.6" height="16" fill="#006600"/><rect x="9.6" width="14.4" height="16" fill="#FF0000"/><circle cx="9.6" cy="8" r="2.9" fill="#FFCC00"/><circle cx="9.6" cy="8" r="1.6" fill="#FFFFFF"/><rect x="8.8" y="6.8" width="1.6" height="2.4" rx="0.4" fill="#003399"/></svg>`,
    ES: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="16" fill="#AA151B"/><rect y="4" width="24" height="8" fill="#F1BF00"/><rect x="5.2" y="6.2" width="2.2" height="3.2" rx="0.5" fill="#AA151B"/></svg>`,
    AR: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="16" fill="#74ACDF"/><rect y="5.33" width="24" height="5.34" fill="#FFFFFF"/><circle cx="12" cy="8" r="1.8" fill="#F6B40E"/></svg>`,
    MX: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="8" height="16" fill="#006847"/><rect x="8" width="8" height="16" fill="#FFFFFF"/><rect x="16" width="8" height="16" fill="#CE1126"/><circle cx="12" cy="8" r="1.8" fill="#8C5A2B"/></svg>`,
    GB: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="16" fill="#012169"/><path d="M0,0 L24,16 M24,0 L0,16" stroke="#FFFFFF" stroke-width="3"/><path d="M0,0 L24,16 M24,0 L0,16" stroke="#C8102E" stroke-width="1.4"/><path d="M12,0 V16 M0,8 H24" stroke="#FFFFFF" stroke-width="4.4"/><path d="M12,0 V16 M0,8 H24" stroke="#C8102E" stroke-width="2.4"/></svg>`,
    FR: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="8" height="16" fill="#0055A4"/><rect x="8" width="8" height="16" fill="#FFFFFF"/><rect x="16" width="8" height="16" fill="#EF4135"/></svg>`,
    DE: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="5.34" fill="#000000"/><rect y="5.33" width="24" height="5.34" fill="#DD0000"/><rect y="10.66" width="24" height="5.34" fill="#FFCE00"/></svg>`,
    IT: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="8" height="16" fill="#009246"/><rect x="8" width="8" height="16" fill="#FFFFFF"/><rect x="16" width="8" height="16" fill="#CE2B37"/></svg>`,
    CA: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="6" height="16" fill="#FF0000"/><rect x="6" width="12" height="16" fill="#FFFFFF"/><rect x="18" width="6" height="16" fill="#FF0000"/><polygon points="12,3.4 13.1,6.4 15.8,6 13.9,8.3 14.9,10.6 12,9.4 9.1,10.6 10.1,8.3 8.2,6 10.9,6.4" fill="#FF0000"/></svg>`,
    CO: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="8" fill="#FCD116"/><rect y="8" width="24" height="4" fill="#003893"/><rect y="12" width="24" height="4" fill="#CE1126"/></svg>`,
    CL: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="8" fill="#FFFFFF"/><rect y="8" width="24" height="8" fill="#D52B1E"/><rect width="8" height="8" fill="#0039A6"/><polygon points="4,1.8 4.6,3.4 6.3,3.4 4.9,4.4 5.4,6 4,5 2.6,6 3.1,4.4 1.7,3.4 3.4,3.4" fill="#FFFFFF"/></svg>`,
    PE: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="8" height="16" fill="#D91023"/><rect x="8" width="8" height="16" fill="#FFFFFF"/><rect x="16" width="8" height="16" fill="#D91023"/></svg>`,
    UY: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="16" fill="#FFFFFF"/><rect y="1.78" width="24" height="1.78" fill="#0038A8"/><rect y="5.33" width="24" height="1.78" fill="#0038A8"/><rect y="8.89" width="24" height="1.78" fill="#0038A8"/><rect y="12.44" width="24" height="1.78" fill="#0038A8"/><rect width="8.6" height="8.6" fill="#FFFFFF"/><circle cx="4.3" cy="4.3" r="2.1" fill="#FCD116"/></svg>`,
    PY: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="5.34" fill="#D52B1E"/><rect y="5.33" width="24" height="5.34" fill="#FFFFFF"/><rect y="10.66" width="24" height="5.34" fill="#0038A8"/><circle cx="12" cy="8" r="1.5" fill="none" stroke="#FCD116" stroke-width="0.9"/></svg>`,
    NL: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="5.34" fill="#AE1C28"/><rect y="5.33" width="24" height="5.34" fill="#FFFFFF"/><rect y="10.66" width="24" height="5.34" fill="#21468B"/></svg>`,
    BE: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="8" height="16" fill="#000000"/><rect x="8" width="8" height="16" fill="#FAE042"/><rect x="16" width="8" height="16" fill="#ED2939"/></svg>`,
    CH: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="16" fill="#D52B1E"/><rect x="10.4" y="3.2" width="3.2" height="9.6" fill="#FFFFFF"/><rect x="7.2" y="6.4" width="9.6" height="3.2" fill="#FFFFFF"/></svg>`,
    JP: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="16" fill="#FFFFFF"/><circle cx="12" cy="8" r="4.2" fill="#BC002D"/></svg>`,
    KR: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="16" fill="#FFFFFF"/><path d="M12,4 A4,4 0 0,1 12,12 A2,2 0 0,1 12,8 A2,2 0 0,0 12,4 Z" fill="#CD2E3A"/><path d="M12,4 A4,4 0 0,0 12,12 A2,2 0 0,0 12,8 A2,2 0 0,1 12,4 Z" fill="#0047A0"/></svg>`,
    TR: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="16" fill="#E30A17"/><circle cx="10.4" cy="8" r="4" fill="#FFFFFF"/><circle cx="11.5" cy="8" r="3.2" fill="#E30A17"/><polygon points="15.8,8 14.3,8.5 14.9,7.1 14.9,8.9 14.3,7.5" fill="#FFFFFF"/></svg>`,
    PL: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="8" fill="#FFFFFF"/><rect y="8" width="24" height="8" fill="#DC143C"/></svg>`,
    RO: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="8" height="16" fill="#002B7F"/><rect x="8" width="8" height="16" fill="#FCD116"/><rect x="16" width="8" height="16" fill="#CE1126"/></svg>`,
    RU: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="5.34" fill="#FFFFFF"/><rect y="5.33" width="24" height="5.34" fill="#0039A6"/><rect y="10.66" width="24" height="5.34" fill="#D52B1E"/></svg>`,
    AU: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="16" fill="#00008B"/><rect width="11" height="8" fill="#012169"/><path d="M0,0 L11,8 M11,0 L0,8" stroke="#FFFFFF" stroke-width="1.6"/><path d="M5.5,0 V8 M0,4 H11" stroke="#C8102E" stroke-width="1.3"/><circle cx="18" cy="4" r="0.9" fill="#FFFFFF"/><circle cx="19.8" cy="7.2" r="0.8" fill="#FFFFFF"/><circle cx="16.5" cy="8.2" r="0.8" fill="#FFFFFF"/><circle cx="18" cy="11.6" r="1.1" fill="#FFFFFF"/></svg>`,
    VE: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="5.34" fill="#FFCC00"/><rect y="5.33" width="24" height="5.34" fill="#00247D"/><rect y="10.66" width="24" height="5.34" fill="#CF142B"/><circle cx="9.2" cy="8.4" r="0.45" fill="#FFFFFF"/><circle cx="10.6" cy="7.4" r="0.45" fill="#FFFFFF"/><circle cx="12" cy="7" r="0.45" fill="#FFFFFF"/><circle cx="13.4" cy="7.4" r="0.45" fill="#FFFFFF"/><circle cx="14.8" cy="8.4" r="0.45" fill="#FFFFFF"/></svg>`,
    EC: `<svg class="country-flag-svg" viewBox="0 0 24 16" aria-hidden="true"><rect width="24" height="8" fill="#FFD100"/><rect y="8" width="24" height="4" fill="#0072CE"/><rect y="12" width="24" height="4" fill="#EF3340"/><circle cx="12" cy="8" r="1.5" fill="#8C5A2B"/></svg>`,
  };

  const GLOBE_FALLBACK_SVG = `<svg class="country-flag-svg country-globe-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><ellipse cx="12" cy="12" rx="4" ry="9"/><path d="M3.6 9h16.8M3.6 15h16.8"/></svg>`;

  function buildCountryBadgeHtml(src) {
    const rawCc = String(src.country_code || "UNKNOWN").trim().toUpperCase();
    const cc = rawCc === "UK" ? "GB" : rawCc;
    if (src.is_brazilian || cc === "BR") {
      return `<span class="country-badge br" data-country-code="BR" title="Brasil (BR)" aria-label="Brasil (BR)">${COUNTRY_FLAG_SVGS.BR}</span>`;
    }
    if (cc && cc !== "UNKNOWN") {
      const name = COUNTRY_NAMES_PT[cc];
      const titleText = name ? `${name} (${cc})` : `Internacional (${cc})`;
      const svg = COUNTRY_FLAG_SVGS[cc] || GLOBE_FALLBACK_SVG;
      return `<span class="country-badge intl" data-country-code="${esc(cc)}" title="${esc(titleText)}" aria-label="${esc(titleText)}">${svg}</span>`;
    }
    return `<span class="country-badge unknown" data-country-code="UNKNOWN" title="País não identificado" aria-label="País não identificado">${GLOBE_FALLBACK_SVG}</span>`;
  }

  function isBrazilianSource(src) {
    const cc = String(src?.country_code || "UNKNOWN").toUpperCase();
    return Boolean(src?.is_brazilian || cc === "BR");
  }

  function isLargeSource(src) {
    return Number(src?.item_count || 0) >= SETTINGS_LARGE_SOURCE_MIN_ITEMS;
  }

  function isValidSource(src) {
    const st = String(src?.status || "").toLowerCase();
    const ast = String(src?.analysis_status || "").toLowerCase();
    return Boolean(src?.is_active || st === "valid" || ast === "ok" || ast === "valid");
  }

  function computeSettingsSourcesViewData() {
    const allSources = Array.isArray(appState.sources) ? appState.sources : [];
    const counts = {
      all: allSources.length,
      br: 0,
      large: 0,
      valid: 0,
    };
    for (const src of allSources) {
      if (isBrazilianSource(src)) counts.br += 1;
      if (isLargeSource(src)) counts.large += 1;
      if (isValidSource(src)) counts.valid += 1;
    }

    const filterKey = appState.sourcesFilter || "all";
    const rawQuery = String(appState.sourcesQuery || "").trim();

    const filtered = allSources.filter((src) => {
      if (filterKey === "br" && !isBrazilianSource(src)) return false;
      if (filterKey === "large" && !isLargeSource(src)) return false;
      if (filterKey === "valid" && !isValidSource(src)) return false;
      if (rawQuery) {
        const hay = [
          src.custom_nickname,
          src.name,
          src.technical_profile,
          src.server,
          src.url_or_path,
          src.country_code,
        ]
          .filter(Boolean)
          .join(" ");
        if (!matchesAllSearchTokens(hay, rawQuery)) return false;
      }
      return true;
    });

    // Regra incondicional: fonte ativa ("Em uso") sempre fixada na 1a linha da tabela (indice 0), retraida ou expandida
    const activeIdx = filtered.findIndex(
      (s) => Boolean(s.is_active) || (appState.activeSource && Number(s.id) === Number(appState.activeSource.id))
    );
    const orderedFiltered =
      activeIdx > 0
        ? [filtered[activeIdx], ...filtered.slice(0, activeIdx), ...filtered.slice(activeIdx + 1)]
        : filtered;

    const limit = SETTINGS_SOURCES_COLLAPSED_LIMIT;
    const canToggle = orderedFiltered.length > limit;
    const visibleSources = !appState.sourcesExpanded && canToggle
      ? orderedFiltered.slice(0, limit)
      : orderedFiltered;

    const hiddenCount = Math.max(0, orderedFiltered.length - visibleSources.length);
    const hasActiveFilter = filterKey !== "all" || Boolean(rawQuery);
    return {
      totalAll: allSources.length,
      filteredCount: orderedFiltered.length,
      visibleSources,
      hiddenCount,
      canToggle,
      hasActiveFilter,
      counts,
    };
  }

  function buildSettingsSourcesFooterHtml(viewData) {
    if (!viewData.canToggle) {
      return "";
    }
    if (appState.sourcesExpanded) {
      return `
        <button type="button" id="btn-toggle-sources-expand" class="sources-expand-btn is-expanded">
          <span class="btn-ico">${ico("chevron_up")}</span>
          <span>Recolher para as ${SETTINGS_SOURCES_COLLAPSED_LIMIT} maiores listas</span>
        </button>
      `;
    }
    const labelNoun = viewData.hasActiveFilter ? "listas filtradas" : "listas";
    return `
      <button type="button" id="btn-toggle-sources-expand" class="sources-expand-btn">
        <span class="btn-ico">${ico("chevron_down")}</span>
        <span>Mostrar todas as ${fmtInt(viewData.filteredCount)} ${labelNoun} (ocultas: ${fmtInt(viewData.hiddenCount)})</span>
      </button>
    `;
  }

  function buildSettingsSourcesRowsHtml(viewDataArg = null) {
    const viewData = viewDataArg || computeSettingsSourcesViewData();
    if (viewData.totalAll === 0) {
      return `<tr><td colspan="8" class="catalog-meta" style="text-align:center;padding:18px;">Nenhuma fonte cadastrada.</td></tr>`;
    }
    if (viewData.visibleSources.length === 0) {
      return `<tr><td colspan="8" class="catalog-meta" style="text-align:center;padding:18px;">Nenhuma fonte corresponde ao filtro atual.</td></tr>`;
    }
    return viewData.visibleSources
      .map((src) => {
        const vis = getSourceRowVisualState(src);
        const connParts = [];
        if (src.max_connections != null) connParts.push(`${src.active_connections ?? 0}/${src.max_connections} con.`);
        if (src.expires_at) connParts.push(src.expires_at);
        const connStr = connParts.join(" · ") || "--";
        const nick = src.custom_nickname || "";

        const liveC = Number(src.live_count || 0);
        const movieC = Number(src.movie_count || 0);
        const seriesC = Number(src.series_count || 0);
        const hasBreakdown = liveC > 0 || movieC > 0 || seriesC > 0;
        const analyzedInfo = src.analyzed_at ? ` · Analisada em ${src.analyzed_at}` : "";
        const itemsTitle = hasBreakdown
          ? `Ao vivo: ${fmtInt(liveC)} | Filmes: ${fmtInt(movieC)} | Séries: ${fmtInt(seriesC)}${analyzedInfo}`
          : (src.analysis_message || (src.analyzed_at ? `Analisada em ${src.analyzed_at}` : "Aguardando análise automática"));
        const breakdownHtml = hasBreakdown
          ? `<div class="item-breakdown">${fmtInt(liveC)} TV · ${fmtInt(movieC)} F · ${fmtInt(seriesC)} S</div>`
          : "";

        const isRowActive =
          Boolean(src.is_active) || (appState.activeSource && Number(src.id) === Number(appState.activeSource.id));

        return `
          <tr class="${isRowActive ? "source-row-active" : ""}" data-src-row="${src.id}" data-country="${esc(src.country_code || "UNKNOWN")}" title="${esc(vis.tooltip)}">
            <td>
              <span class="status-badge ${vis.badgeCls}" title="${esc(vis.tooltip)}">
                ${vis.spin ? `<span class="badge-ico animate-spin">${ico("sync")}</span>` : ""}
                <span>${esc(vis.badgeTxt)}</span>
              </span>
            </td>
            <td>${buildCountryBadgeHtml(src)}</td>
            <td>
              <button type="button" class="rename-cell-btn" data-rename-src="${src.id}" title="Definir apelido personalizado">
                <span class="btn-ico">${ico("edit")}</span>
                <span>${esc(nick || "Nomear")}</span>
              </button>
            </td>
            <td>${esc(src.technical_profile || src.name)}</td>
            <td>${esc(src.server || src.url_or_path)}</td>
            <td>${esc(connStr)}</td>
            <td title="${esc(itemsTitle)}">
              <strong>${fmtInt(src.item_count)}</strong>
              ${breakdownHtml}
            </td>
            <td>
              <div class="inline-row">
                <button type="button" class="action-cell-btn ${vis.btnCls}" data-play-src="${src.id}" data-sync-state="${vis.state}" title="${esc(vis.tooltip)}" ${vis.disabled ? "disabled" : ""}>
                  <span class="btn-ico${vis.spin ? " animate-spin" : ""}">${ico(vis.btnIcon)}</span>
                  <span>${esc(vis.btnLabel)}</span>
                </button>
                <button type="button" class="source-icon-btn source-icon-btn-edit" data-edit-src="${src.id}" title="Editar fonte" aria-label="Editar fonte">
                  <span class="btn-ico">${ico("settings")}</span>
                </button>
                <button type="button" class="source-icon-btn source-icon-btn-delete" data-del-src="${src.id}" title="Excluir fonte" aria-label="Excluir fonte">
                  <span class="btn-ico">${ico("delete")}</span>
                </button>
              </div>
            </td>
          </tr>
        `;
      })
      .join("");
  }

  function bindSettingsTableRowEvents(scope) {
    if (!scope) return;
    scope.querySelectorAll("[data-rename-src]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sid = Number(btn.getAttribute("data-rename-src"));
        const src = appState.sources.find((s) => s.id === sid);
        if (src) openRenameSourceModal(src);
      });
    });

    scope.querySelectorAll("[data-play-src]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const sid = Number(btn.getAttribute("data-play-src"));
        await startSyncForSource(sid);
      });
    });

    scope.querySelectorAll("[data-edit-src]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sid = Number(btn.getAttribute("data-edit-src"));
        const src = appState.sources.find((s) => s.id === sid);
        if (src) openAddEditSourceModal(src);
      });
    });

    scope.querySelectorAll("[data-del-src]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const sid = Number(btn.getAttribute("data-del-src"));
        await window.MirmidownApi.delete_sources([sid]);
        showToast("Fonte removida.", "success");
        await refreshSourcesState();
        renderListsView();
      });
    });
  }

  function bindSettingsExpandToggle(scope) {
    const btn = scope?.querySelector("#btn-toggle-sources-expand");
    if (!btn) return;
    btn.addEventListener("click", () => {
      appState.sourcesExpanded = !appState.sourcesExpanded;
      refreshSettingsTableLive();
    });
  }

  function refreshSettingsTableLive() {
    updateActiveSourceSidebarBadge();
    const view = document.getElementById("view-lists");
    if (!view) return;
    const viewData = computeSettingsSourcesViewData();
    const titleEl = view.querySelector("#settings-sources-title");
    if (titleEl) {
      titleEl.textContent = viewData.hasActiveFilter
        ? `Gerenciamento de Fontes IPTV (${fmtInt(viewData.filteredCount)} de ${fmtInt(viewData.totalAll)})`
        : `Gerenciamento de Fontes IPTV (${fmtInt(viewData.totalAll)})`;
    }
    view.querySelectorAll(".source-filter-pill[data-src-filter]").forEach((pill) => {
      const fKey = pill.getAttribute("data-src-filter") || "all";
      pill.classList.toggle("active", fKey === (appState.sourcesFilter || "all"));
      const cntEl = pill.querySelector(".pill-count");
      if (cntEl && fKey in viewData.counts) {
        cntEl.textContent = fmtInt(viewData.counts[fKey]);
      }
    });
    const tbody = view.querySelector("#settings-sources-tbody");
    if (tbody) {
      tbody.innerHTML = buildSettingsSourcesRowsHtml(viewData);
      bindSettingsTableRowEvents(tbody);
    }
    const footer = view.querySelector("#settings-sources-footer");
    if (footer) {
      footer.innerHTML = buildSettingsSourcesFooterHtml(viewData);
      bindSettingsExpandToggle(footer);
    }
  }

  /* =========================================================
     VIEW: LISTAS IPTV (GERENCIAMENTO DE FONTES)
     ========================================================= */
  async function renderListsView() {
    const view = document.getElementById("view-lists");
    if (!view) return;
    const [sources, syncSt, batchSt, analysisSt] = await Promise.all([
      window.MirmidownApi.list_sources(),
      window.MirmidownApi.get_sync_status().catch(() => null),
      window.MirmidownApi.get_batch_import_status().catch(() => null),
      window.MirmidownApi.get_playlist_analysis_status?.().catch(() => null),
    ]);
    appState.sources = sources || [];
    appState.activeSource = appState.sources.find((s) => s.is_active) || null;
    if (batchSt) {
      appState.batchState = batchSt;
      if (batchSt.running && !appState.batchPollTimer) {
        attachBatchImportPolling();
      }
    }
    if (analysisSt) {
      appState.analysisState = analysisSt;
      if (analysisSt.running && !appState.analysisPollTimer) {
        attachAnalysisPolling();
      }
    }

    if (syncSt && syncSt.running && syncSt.source_id != null) {
      const runningSid = Number(syncSt.source_id);
      appState.syncingSourceId = runningSid;
      appState.sourceSyncFeedback[runningSid] = {
        state: "syncing",
        message: syncSt.message || "Sincronizando catálogo...",
      };
      if (!appState.syncPollTimer) {
        attachSyncPolling(runningSid);
      }
    } else if (syncSt && !syncSt.running && appState.syncingSourceId !== null && !appState.syncPollTimer) {
      appState.syncingSourceId = null;
    }

    renderSourceControls();

    const viewData = computeSettingsSourcesViewData();
    const rowsHtml = buildSettingsSourcesRowsHtml(viewData);
    const footerHtml = buildSettingsSourcesFooterHtml(viewData);
    const isBatchRunning = Boolean(appState.batchState && appState.batchState.running);
    const isAnalysisRunning = Boolean(appState.analysisState && appState.analysisState.running);
    const activeFilter = appState.sourcesFilter || "all";
    const sourcesTitleText = viewData.hasActiveFilter
      ? `Gerenciamento de Fontes IPTV (${fmtInt(viewData.filteredCount)} de ${fmtInt(viewData.totalAll)})`
      : `Gerenciamento de Fontes IPTV (${fmtInt(viewData.totalAll)})`;

    view.innerHTML = `
      <div class="page-header">
        <h2 class="page-title"><span class="page-title-accent"></span>Listas IPTV</h2>
      </div>

      <div id="settings-sources-card" class="surface-card settings-sources-card">
        <h3 id="settings-sources-title" class="section-title">${sourcesTitleText}</h3>

        <div id="batch-bg-banner" class="batch-bg-banner ${isBatchRunning ? "" : "hidden"}">
          <div class="batch-bg-top">
            <div class="batch-bg-info">
              <span class="batch-bg-spinner animate-spin">${ico("sync")}</span>
              <span id="batch-bg-text" class="batch-bg-text">Validando listas em segundo plano...</span>
            </div>
            <div class="batch-bg-actions">
              <button type="button" class="btn btn-secondary btn-sm" id="batch-bg-open-btn">
                <span class="btn-ico">${ico("info")}</span><span>Abrir detalhes</span>
              </button>
              <button type="button" class="btn btn-danger btn-sm" id="batch-bg-stop-btn">
                <span class="btn-ico">${ico("stop")}</span><span>Parar</span>
              </button>
            </div>
          </div>
          <div class="batch-bg-track">
            <div id="batch-bg-bar" class="batch-bg-fill" style="width:0%;"></div>
          </div>
        </div>

        <div id="analysis-bg-banner" class="batch-bg-banner analysis-bg-banner ${isAnalysisRunning ? "" : "hidden"}">
          <div class="batch-bg-top">
            <div class="batch-bg-info">
              <span id="analysis-bg-spinner" class="batch-bg-spinner animate-spin">${ico("sync")}</span>
              <span id="analysis-bg-text" class="batch-bg-text">Analisando e classificando playlists em segundo plano...</span>
            </div>
            <div class="batch-bg-actions">
              <button type="button" class="btn btn-secondary btn-sm" id="analysis-bg-toggle-btn">
                <span class="btn-ico">${ico("pause")}</span><span>Pausar</span>
              </button>
            </div>
          </div>
          <div class="batch-bg-track">
            <div id="analysis-bg-bar" class="batch-bg-fill" style="width:0%;"></div>
          </div>
        </div>

        <div class="toolbar-row">
          <button type="button" class="btn btn-primary" id="btn-import-file">
            <span class="btn-ico">${ico("import_file")}</span><span>Importar .txt / .m3u</span>
          </button>
          <button type="button" class="btn btn-secondary" id="btn-paste-text">
            <span class="btn-ico">${ico("paste")}</span><span>Colar Texto</span>
          </button>
          <button type="button" class="btn btn-secondary" id="btn-add-source">
            <span class="btn-ico">${ico("add")}</span><span>Adicionar fonte</span>
          </button>
          <button type="button" class="btn btn-secondary" id="btn-analyze-sources" title="Analisar playlists pendentes e ordenar Brasil no topo (Shift+Clique para reanalisar todas)">
            <span class="btn-ico">${ico("sync")}</span><span>Analisar listas</span>
          </button>
          <button type="button" class="btn btn-secondary" id="btn-export-valid">
            <span class="btn-ico">${ico("export")}</span><span>Exportar Aprovadas (.txt)</span>
          </button>
          <button type="button" class="btn btn-danger" id="btn-clean-errors">
            <span class="btn-ico">${ico("clean")}</span><span>Limpar com erro</span>
          </button>
        </div>

        <div id="sources-filter-bar" class="sources-filter-bar">
          <div class="sources-filter-pills" role="tablist" aria-label="Filtrar fontes IPTV">
            <button type="button" class="source-filter-pill ${activeFilter === "all" ? "active" : ""}" data-src-filter="all">
              <span>Todas</span>
              <span class="pill-count">${fmtInt(viewData.counts.all)}</span>
            </button>
            <button type="button" class="source-filter-pill ${activeFilter === "br" ? "active" : ""}" data-src-filter="br">
              <span>Brasileiras (BR)</span>
              <span class="pill-count">${fmtInt(viewData.counts.br)}</span>
            </button>
            <button type="button" class="source-filter-pill ${activeFilter === "large" ? "active" : ""}" data-src-filter="large">
              <span>Listas grandes</span>
              <span class="pill-count">${fmtInt(viewData.counts.large)}</span>
            </button>
            <button type="button" class="source-filter-pill ${activeFilter === "valid" ? "active" : ""}" data-src-filter="valid">
              <span>Válidas</span>
              <span class="pill-count">${fmtInt(viewData.counts.valid)}</span>
            </button>
          </div>
        </div>

        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>Status</th>
                <th>País</th>
                <th>Nomear</th>
                <th>Perfil</th>
                <th>Servidor</th>
                <th>Conexões / Validade</th>
                <th>Itens</th>
                <th>Ação</th>
              </tr>
            </thead>
            <tbody id="settings-sources-tbody">
              ${rowsHtml}
            </tbody>
          </table>
        </div>

        <div id="settings-sources-footer" class="settings-sources-footer">
          ${footerHtml}
        </div>
      </div>
    `;

    // Eventos da barra em segundo plano e tabela de fontes
    view.querySelector("#batch-bg-open-btn")?.addEventListener("click", () => {
      openBatchImportModal(appState.batchState);
    });
    view.querySelector("#batch-bg-stop-btn")?.addEventListener("click", () => {
      stopBatchImport();
    });
    if (isBatchRunning) {
      updateBatchProgressUI(appState.batchState);
    }
    if (isAnalysisRunning) {
      updateAnalysisProgressUI(appState.analysisState);
    }
    view.querySelector("#analysis-bg-toggle-btn")?.addEventListener("click", async () => {
      const paused = Boolean(appState.analysisState && appState.analysisState.paused);
      const st = paused
        ? await window.MirmidownApi.resume_playlist_analysis()
        : await window.MirmidownApi.pause_playlist_analysis();
      appState.analysisState = st;
      updateAnalysisProgressUI(st);
    });

    bindSettingsTableRowEvents(view);
    bindSettingsExpandToggle(view);

    // Barra de filtros rapidos das fontes (busca textual unificada na topbar central)
    view.querySelectorAll(".source-filter-pill[data-src-filter]").forEach((pill) => {
      pill.addEventListener("click", () => {
        appState.sourcesFilter = pill.getAttribute("data-src-filter") || "all";
        refreshSettingsTableLive();
      });
    });

    // Toolbar de fontes
    view.querySelector("#btn-add-source")?.addEventListener("click", () => openAddEditSourceModal(null));
    view.querySelector("#btn-paste-text")?.addEventListener("click", () => openPasteImportModal());
    view.querySelector("#btn-analyze-sources")?.addEventListener("click", async (ev) => {
      const forceAll = Boolean(ev.shiftKey);
      let st = await window.MirmidownApi.start_playlist_analysis(forceAll, true);
      if (st && !st.running && !forceAll) {
        st = await window.MirmidownApi.start_playlist_analysis(true, true);
      }
      appState.analysisState = st;
      updateAnalysisProgressUI(st);
      if (st && st.running) {
        attachAnalysisPolling();
        showToast(`Análise iniciada para ${fmtInt(st.total)} playlist(s) em segundo plano.`, "info");
      } else {
        showToast(st?.message || "Nenhuma playlist aprovada para analisar.", "info");
      }
    });
    view.querySelector("#btn-import-file")?.addEventListener("click", async () => {
      const res = await window.MirmidownApi.import_sources_file();
      if (res && res.ok && res.started) {
        startBatchImportTracking(res.status, true);
      } else if (res && !res.cancelled) {
        showToast(res.message || "Nenhuma fonte válida encontrada no arquivo.", "error");
      }
    });
    view.querySelector("#btn-export-valid")?.addEventListener("click", async () => {
      const res = await window.MirmidownApi.export_valid_sources(null);
      if (res && res.ok) {
        showToast(`Exportadas ${res.count} fonte(s) para ${res.path}`, "success");
      } else if (res && !res.cancelled) {
        showToast(res.message || "Nenhuma fonte aprovada para exportar.", "error");
      }
    });
    view.querySelector("#btn-clean-errors")?.addEventListener("click", async () => {
      const res = await window.MirmidownApi.clean_error_sources();
      showToast(`${res?.removed || 0} fonte(s) com erro removida(s).`, "success");
      await refreshSourcesState();
      renderListsView();
    });
  }

  const TIMESHIFT_DURATION_STEPS = [30, 60, 90, 120];
  const TIMESHIFT_MINUTES_TO_MB = { 30: 2048, 60: 4096, 90: 6144, 120: 8192 };

  function normalizeTimeshiftMinutesClient(val) {
    const n = Number(val);
    if (!Number.isFinite(n)) return 120;
    const clamped = Math.max(30, Math.min(120, n));
    return TIMESHIFT_DURATION_STEPS.reduce((best, step) => {
      const db = Math.abs(best - clamped);
      const ds = Math.abs(step - clamped);
      return ds < db || (ds === db && step > best) ? step : best;
    }, 120);
  }

  function timeshiftDiskMbToMinutesClient(diskMb) {
    const raw = Number(diskMb);
    if (!Number.isFinite(raw) || raw <= 0) return 120;
    return TIMESHIFT_DURATION_STEPS.reduce((best, step) => {
      const db = Math.abs(TIMESHIFT_MINUTES_TO_MB[best] - raw);
      const ds = Math.abs(TIMESHIFT_MINUTES_TO_MB[step] - raw);
      return ds < db || (ds === db && step > best) ? step : best;
    }, 120);
  }

  function timeshiftMinutesToDiskMbClient(minutes) {
    const norm = normalizeTimeshiftMinutesClient(minutes);
    return TIMESHIFT_MINUTES_TO_MB[norm] || 8192;
  }

  function formatTimeshiftDurationLabel(minutes) {
    const norm = normalizeTimeshiftMinutesClient(minutes);
    if (norm === 30) return "30 min";
    if (norm === 60) return "1h";
    if (norm === 90) return "1h30";
    return "2h";
  }

  function updateTimeshiftSliderVisual(sliderEl, labelEl, hintEl, minutes) {
    const norm = normalizeTimeshiftMinutesClient(minutes);
    const pct = ((norm - 30) / 90) * 100;
    if (sliderEl) {
      sliderEl.value = String(norm);
      sliderEl.style.setProperty("--dl-slider-pct", `${pct.toFixed(1)}%`);
    }
    if (labelEl) {
      labelEl.textContent = formatTimeshiftDurationLabel(norm);
    }
    if (hintEl) {
      const gb = Math.round(timeshiftMinutesToDiskMbClient(norm) / 1024);
      hintEl.textContent = `Proteção interna automática de disco: até ${gb} GB (ajustado conforme a duração).`;
    }
  }

  /* =========================================================
     VIEW: BOOSTER (DESEMPENHO, RAM, BLOATWARES, VPN OPCIONAL E DNS IPTV)
     ========================================================= */
  function fmtMb(mb) {
    const val = Number(mb || 0);
    if (val >= 1024) {
      return `${(val / 1024).toFixed(1).replace(".", ",")} GB`;
    }
    return `${Math.round(val).toLocaleString("pt-BR")} MB`;
  }

  function formatBoosterLatency(ms) {
    if (ms === null || ms === undefined || Number.isNaN(Number(ms))) return "--";
    return `${Math.round(Number(ms))} ms`;
  }

  function updateBoosterRamSection(ram) {
    const textEl = document.getElementById("booster-ram-text");
    const pctEl = document.getElementById("booster-ram-pct");
    const fillEl = document.getElementById("booster-ram-fill");
    if (!ram) return;
    const pct = Math.max(0, Math.min(100, Number(ram.percent || 0)));
    if (textEl) textEl.textContent = `${fmtMb(ram.used_mb)} / ${fmtMb(ram.total_mb)}`;
    if (pctEl) pctEl.textContent = `${Math.round(pct)}%`;
    if (fillEl) {
      fillEl.style.width = `${pct.toFixed(1)}%`;
      fillEl.classList.toggle("is-high", pct >= 80);
    }
  }

  function renderBoosterProcessList(scanData) {
    const summaryEl = document.getElementById("booster-detected-summary");
    const listEl = document.getElementById("booster-proc-list");
    const vpnHintEl = document.getElementById("booster-vpn-hint");
    const prioEl = document.getElementById("booster-priority-label");
    if (!summaryEl || !listEl) return;

    const procs = scanData?.processes || [];
    const estMb = Number(scanData?.estimated_free_mb || 0);
    if (!procs.length) {
      summaryEl.textContent = "Nenhum app pesado ou bloatware detectado no momento. A limpeza de RAM ociosa e o reforço de prioridade continuam disponíveis.";
      listEl.innerHTML = "";
      listEl.classList.add("hidden");
    } else {
      summaryEl.textContent = `${fmtInt(procs.length)} processo(s) pronto(s) para encerrar (~${fmtMb(estMb)} recuperáveis)`;
      listEl.classList.remove("hidden");
      listEl.innerHTML = procs
        .map((p) => `
          <div class="booster-proc-row">
            <div class="booster-proc-main">
              <span class="booster-proc-name">${esc(p.display_name || p.name)}</span>
              <span class="booster-proc-exe">${esc(p.name)}</span>
            </div>
            <span class="booster-proc-tag${p.is_vpn ? " is-vpn" : ""}">${esc(p.category || "")}</span>
            <span class="booster-proc-ram">${fmtMb(p.ram_mb)}</span>
          </div>
        `)
        .join("");
    }

    if (vpnHintEl) {
      const vpnCnt = Number(scanData?.vpn_detected_count || 0);
      if (vpnCnt > 0) {
        vpnHintEl.textContent = appState.boosterIncludeVpns
          ? `${fmtInt(vpnCnt)} VPN(s) em segundo plano incluída(s) no Booster.`
          : `${fmtInt(vpnCnt)} VPN(s) detectada(s) em segundo plano (mantida(s) protegida(s) enquanto a opção estiver desligada).`;
        vpnHintEl.classList.remove("hidden");
      } else {
        vpnHintEl.textContent = "Nenhuma VPN ativa detectada no momento.";
        vpnHintEl.classList.remove("hidden");
      }
    }

    if (prioEl) {
      prioEl.textContent = scanData?.priority_boosted
        ? "Prioridade do player: Acima do Normal (ativa)"
        : "Prioridade do player: Normal";
      prioEl.classList.toggle("is-active", Boolean(scanData?.priority_boosted));
    }
  }

  function renderBoosterDnsCards() {
    const status = appState.boosterDnsStatus || { adapter: "Não identificado", servers: [], active_preset: "auto" };
    const bench = appState.boosterDnsLatency || { latencies: {}, fastest_preset: null };
    const currentEl = document.getElementById("booster-dns-current");
    if (currentEl) {
      const srvText = status.servers && status.servers.length ? status.servers.join(" · ") : "Automático (DHCP)";
      currentEl.textContent = `${status.adapter || "Adaptador"} — ${srvText}`;
    }

    const activePreset = status.active_preset || "auto";
    const fastest = bench.fastest_preset || null;
    const latencies = bench.latencies || {};

    ["cloudflare", "google", "auto"].forEach((pid) => {
      const card = document.querySelector(`.booster-dns-card[data-dns-card="${pid}"]`);
      if (card) card.classList.toggle("is-active", activePreset === pid);
      const latEl = document.getElementById(`dns-lat-${pid}`);
      if (latEl) {
        latEl.textContent = pid === "auto" ? "Padrão" : formatBoosterLatency(latencies[pid]);
      }
      const fastTag = document.getElementById(`dns-fast-${pid}`);
      if (fastTag) {
        fastTag.classList.toggle("hidden", fastest !== pid);
      }
      const btn = document.querySelector(`[data-apply-dns="${pid}"]`);
      if (btn) {
        btn.disabled = appState.boosterDnsBusy || activePreset === pid;
        if (activePreset === pid) {
          btn.textContent = "Em uso";
        } else {
          btn.textContent = pid === "auto" ? "Restaurar padrão" : "Aplicar";
        }
      }
    });
  }

  async function refreshBoosterScan() {
    if (!window.MirmidownApi.booster_scan) return;
    try {
      const scan = await window.MirmidownApi.booster_scan(Boolean(appState.boosterIncludeVpns));
      appState.boosterScanData = scan;
      updateBoosterRamSection(scan?.ram);
      renderBoosterProcessList(scan);
    } catch (err) {
      showToast(`Erro ao escanear sistema: ${err?.message || err}`, "error");
    }
  }

  async function runBoosterDnsBenchmark() {
    if (!window.MirmidownApi.booster_benchmark_dns) return;
    const btn = document.getElementById("btn-booster-dns-bench");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Testando...";
    }
    try {
      const res = await window.MirmidownApi.booster_benchmark_dns();
      appState.boosterDnsLatency = res;
      renderBoosterDnsCards();
    } catch (_err) {
      // silencioso
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "Testar latência";
      }
    }
  }

  function fmtBps(bps) {
    const val = Math.max(0, Number(bps || 0));
    if (val >= 1024 * 1024) return `${(val / (1024 * 1024)).toFixed(2).replace(".", ",")} MB/s`;
    if (val >= 1024) return `${(val / 1024).toFixed(1).replace(".", ",")} KB/s`;
    return `${Math.round(val)} B/s`;
  }

  function fmtMs(ms) {
    if (ms === null || ms === undefined || Number.isNaN(Number(ms))) return "--";
    return `${Number(ms).toFixed(1).replace(".", ",")} ms`;
  }

  function renderTelemetryPingSvg(points, avgMs) {
    const svg = document.getElementById("tel-ping-svg");
    if (!svg) return;
    const W = 720;
    const H = 210;
    const padL = 48;
    const padR = 16;
    const padT = 16;
    const padB = 28;
    const innerW = W - padL - padR;
    const innerH = H - padT - padB;

    const list = Array.isArray(points) ? points : [];
    const validMs = list.filter((p) => !p.lost && p.ms !== null && p.ms !== undefined).map((p) => Number(p.ms));
    const maxData = validMs.length ? Math.max(...validMs, Number(avgMs || 0)) : 50;
    const yMax = Math.max(40, Math.ceil((maxData * 1.25) / 10) * 10);

    const gridLines = [0, 0.25, 0.5, 0.75, 1]
      .map((frac) => {
        const y = padT + innerH * (1 - frac);
        const label = Math.round(yMax * frac);
        return `
          <line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="rgba(255,255,255,0.06)" stroke-width="1"/>
          <text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="#8C82A3" font-size="10.5" font-family="Segoe UI, system-ui, sans-serif">${label} ms</text>
        `;
      })
      .join("");

    if (!list.length) {
      svg.innerHTML = `
        ${gridLines}
        <text x="${padL + innerW / 2}" y="${padT + innerH / 2}" text-anchor="middle" fill="#8C82A3" font-size="12.5" font-family="Segoe UI, system-ui, sans-serif">Coletando primeiras amostras de ping...</text>
      `;
      return;
    }

    const stepX = list.length > 1 ? innerW / (list.length - 1) : innerW;
    const coords = list.map((p, idx) => {
      const x = list.length > 1 ? padL + idx * stepX : padL + innerW / 2;
      const y = !p.lost && p.ms !== null && p.ms !== undefined
        ? padT + innerH * (1 - Math.min(1, Math.max(0, Number(p.ms) / yMax)))
        : null;
      return { x, y, lost: Boolean(p.lost), time_str: p.time_str || "" };
    });

    const validCoords = coords.filter((c) => c.y !== null);
    const polyPts = validCoords.map((c) => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
    const areaPath =
      validCoords.length >= 2
        ? `M ${validCoords[0].x.toFixed(1)},${(padT + innerH).toFixed(1)} ` +
          validCoords.map((c) => `L ${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ") +
          ` L ${validCoords[validCoords.length - 1].x.toFixed(1)},${(padT + innerH).toFixed(1)} Z`
        : "";

    let avgLineHtml = "";
    if (avgMs !== null && avgMs !== undefined && !Number.isNaN(Number(avgMs))) {
      const yAvg = padT + innerH * (1 - Math.min(1, Math.max(0, Number(avgMs) / yMax)));
      avgLineHtml = `<line x1="${padL}" y1="${yAvg.toFixed(1)}" x2="${W - padR}" y2="${yAvg.toFixed(1)}" stroke="rgba(192,132,252,0.55)" stroke-width="1.2" stroke-dasharray="5 5"/>`;
    }

    const lossDots = coords
      .filter((c) => c.lost)
      .map((c) => `<circle cx="${c.x.toFixed(1)}" cy="${(padT + innerH - 4).toFixed(1)}" r="4" fill="#EF4444"><title>Perda de pacote (${esc(c.time_str)})</title></circle>`)
      .join("");

    const xLabelIdxs = Array.from(new Set([0, Math.floor((coords.length - 1) / 2), coords.length - 1]));
    const xLabels = xLabelIdxs
      .filter((i) => coords[i] && coords[i].time_str)
      .map((i) => `<text x="${coords[i].x.toFixed(1)}" y="${H - 8}" text-anchor="${i === 0 ? "start" : i === coords.length - 1 ? "end" : "middle"}" fill="#8C82A3" font-size="10.5" font-family="Segoe UI, system-ui, sans-serif">${esc(coords[i].time_str)}</text>`)
      .join("");

    svg.innerHTML = `
      <defs>
        <linearGradient id="telPingGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#A855F7" stop-opacity="0.34"/>
          <stop offset="100%" stop-color="#A855F7" stop-opacity="0.02"/>
        </linearGradient>
      </defs>
      ${gridLines}
      ${avgLineHtml}
      ${areaPath ? `<path d="${areaPath}" fill="url(#telPingGrad)"/>` : ""}
      ${validCoords.length >= 2 ? `<polyline points="${polyPts}" fill="none" stroke="#A855F7" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>` : ""}
      ${validCoords.length === 1 ? `<circle cx="${validCoords[0].x.toFixed(1)}" cy="${validCoords[0].y.toFixed(1)}" r="3.5" fill="#A855F7"/>` : ""}
      ${lossDots}
      ${xLabels}
    `;
  }

  function renderTelemetryRouteTable(trace) {
    const tbody = document.getElementById("tel-route-tbody");
    const statusEl = document.getElementById("tel-route-status");
    const btn = document.getElementById("btn-tel-trace-refresh");
    if (!tbody) return;

    const t = trace || { running: false, hops: [], error: "", updated_at: "", target_ip: "" };
    if (btn) {
      btn.disabled = Boolean(t.running);
      btn.textContent = t.running ? "Traçando rota..." : "Atualizar rota";
    }
    if (statusEl) {
      if (t.running) {
        statusEl.textContent = `Traçando saltos até ${t.target_ip || "servidor"}...`;
      } else if (t.error) {
        statusEl.textContent = t.error;
      } else if (t.updated_at && (t.hops || []).length) {
        statusEl.textContent = `${t.hops.length} salto(s) até ${t.target_ip || ""} · Atualizado às ${t.updated_at}`;
      } else {
        statusEl.textContent = "Clique em \"Atualizar rota\" para inspecionar os saltos até o servidor IPTV.";
      }
    }

    const hops = Array.isArray(t.hops) ? t.hops : [];
    if (!hops.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="catalog-meta" style="text-align:center;padding:18px;">${t.running ? "Executando traceroute..." : "Nenhum salto carregado ainda."}</td></tr>`;
      return;
    }
    tbody.innerHTML = hops
      .map((h) => `
        <tr>
          <td class="tel-num">${h.hop}</td>
          <td class="tel-host">${esc(h.host)}</td>
          <td class="tel-num">${fmtMs(h.last_ms)}</td>
          <td class="tel-num">${fmtMs(h.avg_ms)}</td>
          <td class="tel-num">${fmtMs(h.min_ms)}</td>
          <td class="tel-num">${fmtMs(h.max_ms)}</td>
          <td class="tel-num ${Number(h.loss_pct) > 0 ? "is-loss" : ""}">${Number(h.loss_pct || 0).toFixed(0)}%</td>
        </tr>
      `)
      .join("");
  }

  function applyTelemetrySnapshot(snap) {
    if (!snap || !snap.ok) return;
    appState.telemetryData = snap;
    const g = snap.general || {};
    const p = snap.ping || {};
    const tr = snap.traffic || {};

    const setTxt = (id, txt) => {
      const el = document.getElementById(id);
      if (el) el.textContent = txt;
    };

    setTxt("tel-server-host", g.server_host || "--");
    setTxt("tel-server-ip", g.server_ip || "--");
    setTxt("tel-duration", g.duration_str || "00:00:00");
    setTxt("tel-protocol", g.protocol_label || "--");

    setTxt("tel-ping-last", fmtMs(p.last_ms));
    setTxt("tel-ping-avg", fmtMs(p.avg_ms));
    setTxt("tel-ping-max", fmtMs(p.max_ms));
    setTxt("tel-ping-min", fmtMs(p.min_ms));

    setTxt("tel-sent", `${fmtBytes(tr.sent_bytes)} (${fmtBps(tr.sent_bps)})`);
    setTxt("tel-recv", `${fmtBytes(tr.recv_bytes)} (${fmtBps(tr.recv_bps)})`);
    const lossEl = document.getElementById("tel-loss");
    if (lossEl) {
      const lp = Number(p.loss_pct || 0);
      lossEl.textContent = `${lp.toFixed(1).replace(".", ",")}%`;
      lossEl.classList.toggle("is-loss", lp > 0);
    }
    setTxt("tel-jitter", fmtMs(p.jitter_ms));

    renderTelemetryPingSvg(snap.points || [], p.avg_ms);
    renderTelemetryRouteTable(snap.trace);
  }

  async function refreshTelemetrySnapshot() {
    if (appState.currentSection !== "booster" || appState.boosterSubTab !== "telemetry") return;
    if (!window.MirmidownApi || typeof window.MirmidownApi.telemetry_snapshot !== "function") return;
    try {
      const snap = await window.MirmidownApi.telemetry_snapshot(appState.telemetryWindowSecs);
      applyTelemetrySnapshot(snap);
    } catch (_err) {
      // mantem polling resiliente
    }
  }

  async function startTelemetryPolling() {
    if (appState.telemetryPollTimer) {
      clearInterval(appState.telemetryPollTimer);
      appState.telemetryPollTimer = null;
    }
    appState.telemetryActive = true;
    try {
      if (window.MirmidownApi && typeof window.MirmidownApi.telemetry_start === "function") {
        const snap = await window.MirmidownApi.telemetry_start();
        applyTelemetrySnapshot(snap);
      }
    } catch (_err) {
      // fallback para primeiro snapshot
    }
    appState.telemetryPollTimer = setInterval(refreshTelemetrySnapshot, 1500);
  }

  async function triggerTelemetryTrace(force = false) {
    if (!window.MirmidownApi || typeof window.MirmidownApi.telemetry_trace_route !== "function") return;
    try {
      const tr = await window.MirmidownApi.telemetry_trace_route(Boolean(force));
      renderTelemetryRouteTable(tr);
    } catch (_err) {
      renderTelemetryRouteTable({ running: false, hops: [], error: "Falha ao iniciar traceroute." });
    }
  }

  async function renderBoosterView() {
    const view = document.getElementById("view-booster");
    if (!view) return;
    const isPerf = appState.boosterSubTab !== "telemetry";

    const lastRes = appState.boosterLastResult;
    const resultHtml = lastRes
      ? `
        <div id="booster-result-banner" class="booster-result-banner">
          <span><strong>Booster concluído:</strong> ${fmtMb(lastRes.freed_mb)} liberado(s) · ${fmtInt(lastRes.closed_count)} processo(s) encerrado(s)${lastRes.priority_boosted ? " · Prioridade elevada" : ""}.</span>
        </div>`
      : `<div id="booster-result-banner" class="booster-result-banner hidden"></div>`;

    view.innerHTML = `
      <div class="page-header">
        <h2 class="page-title"><span class="page-title-accent"></span>Booster</h2>
        <button type="button" class="booster-ghost-btn ${isPerf ? "" : "hidden"}" id="btn-booster-scan">Reescanear</button>
        <button type="button" class="booster-ghost-btn ${!isPerf ? "" : "hidden"}" id="btn-tel-reset-stats">Zerar estatísticas</button>
      </div>

      <div class="booster-subtabs" role="tablist" aria-label="Seções do Booster">
        <button type="button" class="booster-subtab ${isPerf ? "active" : ""}" data-booster-tab="perf" role="tab" aria-selected="${isPerf}">Desempenho &amp; DNS</button>
        <button type="button" class="booster-subtab ${!isPerf ? "active" : ""}" data-booster-tab="telemetry" role="tab" aria-selected="${!isPerf}">Detalhes da Conexão</button>
      </div>

      <div id="booster-pane-perf" class="booster-layout ${isPerf ? "" : "hidden"}">
        <section class="surface-card booster-panel" aria-label="Desempenho e Otimização">
          <div class="booster-ram-head">
            <div>
              <h3 class="section-title" style="margin:0;">Desempenho e Memória RAM</h3>
              <p class="booster-subtitle" id="booster-priority-label">Prioridade do player: Normal</p>
            </div>
            <div class="booster-ram-nums">
              <span id="booster-ram-text" class="booster-ram-text">-- / --</span>
              <span id="booster-ram-pct" class="booster-ram-pct">--%</span>
            </div>
          </div>

          <div class="booster-ram-track">
            <div id="booster-ram-fill" class="booster-ram-fill" style="width:0%;"></div>
          </div>

          <p class="booster-subtitle" id="booster-detected-summary">Analisando processos em segundo plano...</p>
          <div id="booster-proc-list" class="booster-proc-list hidden"></div>

          <div class="booster-actions-row">
            <button type="button" class="btn btn-primary booster-cta-btn" id="btn-booster-activate">
              <span class="btn-ico">${ico("rocket")}</span>
              <span>Booster</span>
            </button>
            <span class="booster-safe-note">Windows, antivírus, WebView2 e o próprio player permanecem protegidos.</span>
          </div>

          ${resultHtml}
        </section>

        <section class="surface-card booster-panel" aria-label="Encerrar VPNs em segundo plano">
          <label class="booster-toggle-row" for="booster-vpn-toggle">
            <div class="booster-toggle-copy">
              <span class="booster-toggle-title">Encerrar VPNs em segundo plano</span>
              <span class="booster-toggle-desc">
                Muitos instaladores gratuitos (como atualizadores de drivers) instalam VPNs sem você perceber, o que pode deixar a internet lenta ou bloquear canais de IPTV. Se você usa VPN propositalmente por privacidade, mantenha esta opção desligada.
              </span>
              <span id="booster-vpn-hint" class="booster-vpn-hint hidden"></span>
            </div>
            <span class="booster-switch">
              <input type="checkbox" id="booster-vpn-toggle" ${appState.boosterIncludeVpns ? "checked" : ""} />
              <span class="booster-switch-track" aria-hidden="true"></span>
            </span>
          </label>
        </section>

        <section class="surface-card booster-panel" aria-label="DNS otimizado para IPTV">
          <div class="booster-dns-head">
            <div>
              <h3 class="section-title" style="margin:0;">DNS otimizado para IPTV</h3>
              <p class="booster-subtitle" id="booster-dns-current">Consultando adaptador de rede...</p>
            </div>
            <button type="button" class="booster-ghost-btn" id="btn-booster-dns-bench">Testar latência</button>
          </div>

          <p class="booster-dns-note">
            Servidores rápidos e sem filtro de bloqueio para evitar falhas ao carregar listas IPTV. O Windows solicitará permissão de administrador (UAC) apenas ao aplicar ou restaurar.
          </p>

          <div class="booster-dns-grid">
            <div class="booster-dns-card" data-dns-card="cloudflare">
              <div class="booster-dns-card-top">
                <span class="booster-dns-name">Cloudflare</span>
                <span class="booster-dns-fastest hidden" id="dns-fast-cloudflare">Mais rápido</span>
              </div>
              <div class="booster-dns-ips">1.1.1.1 · 1.0.0.1</div>
              <div class="booster-dns-card-bottom">
                <span class="booster-dns-lat" id="dns-lat-cloudflare">--</span>
                <button type="button" class="booster-ghost-btn booster-dns-apply" data-apply-dns="cloudflare">Aplicar</button>
              </div>
            </div>

            <div class="booster-dns-card" data-dns-card="google">
              <div class="booster-dns-card-top">
                <span class="booster-dns-name">Google</span>
                <span class="booster-dns-fastest hidden" id="dns-fast-google">Mais rápido</span>
              </div>
              <div class="booster-dns-ips">8.8.8.8 · 8.8.4.4</div>
              <div class="booster-dns-card-bottom">
                <span class="booster-dns-lat" id="dns-lat-google">--</span>
                <button type="button" class="booster-ghost-btn booster-dns-apply" data-apply-dns="google">Aplicar</button>
              </div>
            </div>

            <div class="booster-dns-card" data-dns-card="auto">
              <div class="booster-dns-card-top">
                <span class="booster-dns-name">Automático (DHCP)</span>
              </div>
              <div class="booster-dns-ips">Padrão da operadora</div>
              <div class="booster-dns-card-bottom">
                <span class="booster-dns-lat" id="dns-lat-auto">Padrão</span>
                <button type="button" class="booster-ghost-btn booster-dns-apply" data-apply-dns="auto">Restaurar padrão</button>
              </div>
            </div>
          </div>

          <div id="booster-dns-feedback" class="booster-dns-feedback hidden"></div>
        </section>
      </div>

      <div id="booster-pane-telemetry" class="booster-layout ${!isPerf ? "" : "hidden"}">
        <div class="telemetry-cards-grid">
          <section class="surface-card telemetry-card" aria-label="Status Gerais">
            <h3 class="telemetry-card-title">Status Gerais</h3>
            <div class="telemetry-kv-list">
              <div class="telemetry-kv-row">
                <span class="telemetry-kv-label">Servidor IPTV</span>
                <span class="telemetry-kv-val" id="tel-server-host">--</span>
              </div>
              <div class="telemetry-kv-row">
                <span class="telemetry-kv-label">IP do servidor</span>
                <span class="telemetry-kv-val" id="tel-server-ip">--</span>
              </div>
              <div class="telemetry-kv-row">
                <span class="telemetry-kv-label">Duração</span>
                <span class="telemetry-kv-val" id="tel-duration">00:00:00</span>
              </div>
              <div class="telemetry-kv-row">
                <span class="telemetry-kv-label">Protocolo / Porta</span>
                <span class="telemetry-kv-val" id="tel-protocol">--</span>
              </div>
            </div>
          </section>

          <section class="surface-card telemetry-card" aria-label="Ping">
            <h3 class="telemetry-card-title">Ping</h3>
            <div class="telemetry-kv-list">
              <div class="telemetry-kv-row">
                <span class="telemetry-kv-label">Último ping</span>
                <span class="telemetry-kv-val" id="tel-ping-last">--</span>
              </div>
              <div class="telemetry-kv-row">
                <span class="telemetry-kv-label">Ping médio</span>
                <span class="telemetry-kv-val" id="tel-ping-avg">--</span>
              </div>
              <div class="telemetry-kv-row">
                <span class="telemetry-kv-label">Maior ping</span>
                <span class="telemetry-kv-val" id="tel-ping-max">--</span>
              </div>
              <div class="telemetry-kv-row">
                <span class="telemetry-kv-label">Menor ping</span>
                <span class="telemetry-kv-val" id="tel-ping-min">--</span>
              </div>
            </div>
          </section>

          <section class="surface-card telemetry-card" aria-label="Dados de Conexão">
            <h3 class="telemetry-card-title">Dados de Conexão</h3>
            <div class="telemetry-kv-list">
              <div class="telemetry-kv-row">
                <span class="telemetry-kv-label">Enviado</span>
                <span class="telemetry-kv-val" id="tel-sent">--</span>
              </div>
              <div class="telemetry-kv-row">
                <span class="telemetry-kv-label">Recebido</span>
                <span class="telemetry-kv-val" id="tel-recv">--</span>
              </div>
              <div class="telemetry-kv-row">
                <span class="telemetry-kv-label">Perda de pacotes</span>
                <span class="telemetry-kv-val" id="tel-loss">0,0%</span>
              </div>
              <div class="telemetry-kv-row">
                <span class="telemetry-kv-label">Instabilidade (Jitter)</span>
                <span class="telemetry-kv-val" id="tel-jitter">--</span>
              </div>
            </div>
          </section>
        </div>

        <section class="surface-card booster-panel telemetry-bottom-panel" aria-label="Histórico e Rota">
          <div class="telemetry-bottom-head">
            <div class="booster-subtabs telemetry-inner-tabs" role="tablist">
              <button type="button" id="tel-tab-chart" class="booster-subtab ${appState.telemetryBottomTab !== "route" ? "active" : ""}" data-tel-tab="chart">Gráfico de ping</button>
              <button type="button" id="tel-tab-route" class="booster-subtab ${appState.telemetryBottomTab === "route" ? "active" : ""}" data-tel-tab="route">Detalhes de Rota</button>
            </div>
            <div class="telemetry-bottom-controls">
              <div id="tel-win-group" class="telemetry-win-group ${appState.telemetryBottomTab === "route" ? "hidden" : ""}">
                <button type="button" class="telemetry-win-btn ${appState.telemetryWindowSecs === 60 ? "active" : ""}" data-tel-win="60">1 min</button>
                <button type="button" class="telemetry-win-btn ${appState.telemetryWindowSecs === 300 ? "active" : ""}" data-tel-win="300">5 min</button>
              </div>
              <button type="button" id="btn-tel-trace-refresh" class="booster-ghost-btn ${appState.telemetryBottomTab === "route" ? "" : "hidden"}">Atualizar rota</button>
            </div>
          </div>

          <div id="tel-pane-chart" class="telemetry-chart-wrap ${appState.telemetryBottomTab === "route" ? "hidden" : ""}">
            <svg id="tel-ping-svg" class="telemetry-ping-svg" viewBox="0 0 720 210" preserveAspectRatio="xMidYMid meet" role="img" aria-label="Gráfico de latência de ping"></svg>
          </div>

          <div id="tel-pane-route" class="${appState.telemetryBottomTab === "route" ? "" : "hidden"}">
            <p id="tel-route-status" class="booster-subtitle" style="margin-bottom:8px;">Clique em "Atualizar rota" para inspecionar os saltos até o servidor IPTV.</p>
            <div class="table-wrap">
              <table class="data-table telemetry-route-table">
                <thead>
                  <tr>
                    <th>Salto</th>
                    <th>IP / Host</th>
                    <th>Último</th>
                    <th>Médio</th>
                    <th>Menor</th>
                    <th>Maior</th>
                    <th>Perda</th>
                  </tr>
                </thead>
                <tbody id="tel-route-tbody">
                  <tr><td colspan="7" class="catalog-meta" style="text-align:center;padding:18px;">Nenhum salto carregado ainda.</td></tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>
      </div>
    `;

    // Alternancia de sub-abas do Booster (Desempenho & DNS | Detalhes da Conexao)
    view.querySelectorAll("[data-booster-tab]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const nextTab = btn.getAttribute("data-booster-tab") || "perf";
        if (nextTab === appState.boosterSubTab) return;
        appState.boosterSubTab = nextTab;
        const onPerf = nextTab === "perf";
        view.querySelectorAll("[data-booster-tab]").forEach((b) => {
          const active = b.getAttribute("data-booster-tab") === nextTab;
          b.classList.toggle("active", active);
          b.setAttribute("aria-selected", String(active));
        });
        view.querySelector("#booster-pane-perf")?.classList.toggle("hidden", !onPerf);
        view.querySelector("#booster-pane-telemetry")?.classList.toggle("hidden", onPerf);
        view.querySelector("#btn-booster-scan")?.classList.toggle("hidden", !onPerf);
        view.querySelector("#btn-tel-reset-stats")?.classList.toggle("hidden", onPerf);
        if (onPerf) {
          stopTelemetryPolling();
        } else {
          await startTelemetryPolling();
          if (appState.telemetryBottomTab === "route") {
            triggerTelemetryTrace(false);
          }
        }
      });
    });

    view.querySelector("#btn-tel-reset-stats")?.addEventListener("click", async () => {
      if (!window.MirmidownApi || typeof window.MirmidownApi.telemetry_reset !== "function") return;
      try {
        const snap = await window.MirmidownApi.telemetry_reset();
        if (snap) applyTelemetrySnapshot(snap);
        showToast("Estatísticas da conexão zeradas.", "info");
      } catch (_err) {
        showToast("Não foi possível zerar as estatísticas.", "error");
      }
    });

    // Alternancia de abas internas da telemetria (Grafico de ping | Detalhes de Rota)
    view.querySelectorAll("[data-tel-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const next = btn.getAttribute("data-tel-tab") || "chart";
        appState.telemetryBottomTab = next;
        const onRoute = next === "route";
        view.querySelectorAll("[data-tel-tab]").forEach((b) => {
          b.classList.toggle("active", b.getAttribute("data-tel-tab") === next);
        });
        view.querySelector("#tel-pane-chart")?.classList.toggle("hidden", onRoute);
        view.querySelector("#tel-win-group")?.classList.toggle("hidden", onRoute);
        view.querySelector("#tel-pane-route")?.classList.toggle("hidden", !onRoute);
        view.querySelector("#btn-tel-trace-refresh")?.classList.toggle("hidden", !onRoute);
        if (onRoute) {
          triggerTelemetryTrace(false);
        }
      });
    });

    // Seletor de janela (1 min / 5 min)
    view.querySelectorAll("[data-tel-win]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const secs = Number(btn.getAttribute("data-tel-win") || 60);
        appState.telemetryWindowSecs = secs >= 300 ? 300 : 60;
        view.querySelectorAll("[data-tel-win]").forEach((b) => {
          b.classList.toggle("active", Number(b.getAttribute("data-tel-win")) === appState.telemetryWindowSecs);
        });
        await refreshTelemetrySnapshot();
      });
    });

    view.querySelector("#btn-tel-trace-refresh")?.addEventListener("click", () => {
      triggerTelemetryTrace(true);
    });

    view.querySelector("#btn-booster-scan")?.addEventListener("click", () => {
      refreshBoosterScan();
    });

    view.querySelector("#booster-vpn-toggle")?.addEventListener("change", (ev) => {
      appState.boosterIncludeVpns = Boolean(ev.target.checked);
      refreshBoosterScan();
    });

    view.querySelector("#btn-booster-activate")?.addEventListener("click", async () => {
      if (appState.boosterBusy) return;
      appState.boosterBusy = true;
      const btn = view.querySelector("#btn-booster-activate");
      const labelSpan = btn?.querySelector("span:last-child");
      if (btn) btn.disabled = true;
      if (labelSpan) labelSpan.textContent = "Otimizando...";
      try {
        const res = await window.MirmidownApi.booster_activate(Boolean(appState.boosterIncludeVpns));
        appState.boosterLastResult = res;
        const banner = view.querySelector("#booster-result-banner");
        if (banner && res) {
          banner.classList.remove("hidden");
          banner.innerHTML = `<span><strong>Booster concluído:</strong> ${fmtMb(res.freed_mb)} liberado(s) · ${fmtInt(res.closed_count)} processo(s) encerrado(s)${res.priority_boosted ? " · Prioridade elevada" : ""}.</span>`;
        }
        showToast(`Booster concluído: ${fmtMb(res?.freed_mb || 0)} liberado(s).`, "success");
        await refreshBoosterScan();
      } catch (err) {
        showToast(`Falha ao ativar Booster: ${err?.message || err}`, "error");
      } finally {
        appState.boosterBusy = false;
        if (btn) btn.disabled = false;
        if (labelSpan) labelSpan.textContent = "Booster";
      }
    });

    view.querySelector("#btn-booster-dns-bench")?.addEventListener("click", () => {
      runBoosterDnsBenchmark();
    });

    view.querySelectorAll("[data-apply-dns]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (appState.boosterDnsBusy) return;
        const presetId = btn.getAttribute("data-apply-dns");
        if (!presetId) return;
        appState.boosterDnsBusy = true;
        renderBoosterDnsCards();
        const fb = view.querySelector("#booster-dns-feedback");
        if (fb) {
          fb.classList.add("hidden");
          fb.classList.remove("is-error", "is-success");
        }
        try {
          const res = await window.MirmidownApi.booster_apply_dns(presetId);
          if (res?.dns_status) {
            appState.boosterDnsStatus = res.dns_status;
          }
          if (fb) {
            fb.textContent = res?.message || (res?.ok ? "DNS atualizado." : "Não foi possível alterar o DNS.");
            fb.classList.remove("hidden");
            fb.classList.add(res?.ok ? "is-success" : "is-error");
          }
          if (res?.ok) {
            showToast(res.message || "DNS atualizado.", "success");
          } else if (res?.uac_cancelled) {
            showToast("Alteração de DNS cancelada (UAC recusado).", "info");
          } else {
            showToast(res?.message || "Falha ao alterar DNS.", "error");
          }
        } catch (err) {
          if (fb) {
            fb.textContent = `Erro ao aplicar DNS: ${err?.message || err}`;
            fb.classList.remove("hidden");
            fb.classList.add("is-error");
          }
        } finally {
          appState.boosterDnsBusy = false;
          renderBoosterDnsCards();
        }
      });
    });

    const [scanRes, dnsRes] = await Promise.all([
      window.MirmidownApi.booster_scan?.(Boolean(appState.boosterIncludeVpns)).catch(() => null),
      window.MirmidownApi.booster_get_dns_status?.().catch(() => null),
    ]);
    if (scanRes) {
      appState.boosterScanData = scanRes;
      updateBoosterRamSection(scanRes.ram);
      renderBoosterProcessList(scanRes);
    }
    if (dnsRes) {
      appState.boosterDnsStatus = dnsRes;
    }
    renderBoosterDnsCards();
    runBoosterDnsBenchmark();

    if (!isPerf) {
      await startTelemetryPolling();
      if (appState.telemetryBottomTab === "route") {
        triggerTelemetryTrace(false);
      }
    }
  }

  /* =========================================================
     VIEW: CONFIGURACOES (PLAYER + LIMITES DE DOWNLOAD)
     ========================================================= */
  async function renderSettingsView() {
    const view = document.getElementById("view-settings");
    if (!view) return;
    const [settings, dlCfg] = await Promise.all([
      window.MirmidownApi.get_settings(),
      window.MirmidownApi.get_download_settings?.().catch(() => null),
    ]);
    if (dlCfg && dlCfg.ok !== false) {
      appState.downloadSettings = {
        max_concurrent: Number(dlCfg.max_concurrent ?? 0),
        speed_limit_mbs: Number(dlCfg.speed_limit_mbs ?? 0),
      };
    }
    const initConc = Number(appState.downloadSettings.max_concurrent ?? 0);
    const initConcIdx = dlConcurrentToSliderIdx(initConc);
    const initConcEff = dlSliderIdxToConcurrent(initConcIdx);
    const initLimit = Number(appState.downloadSettings.speed_limit_mbs ?? 0);
    const initSliderVal = dlSpeedLimitToSliderVal(initLimit);
    const initTsMinutes =
      settings.timeshift_max_disk_mb != null
        ? timeshiftDiskMbToMinutesClient(settings.timeshift_max_disk_mb)
        : normalizeTimeshiftMinutesClient(settings.timeshift_max_minutes ?? 120);
    const initTsGb = Math.round(timeshiftMinutesToDiskMbClient(initTsMinutes) / 1024);
    const initTsEnabled = Boolean(settings.timeshift_enabled);

    view.innerHTML = `
      <div class="page-header">
        <h2 class="page-title"><span class="page-title-accent"></span>Configurações</h2>
        <span class="catalog-meta">libmpv: ${esc(settings.mpv_version)}</span>
      </div>

      <div id="settings-preferences-card" class="surface-card settings-preferences-card">
        <h3 class="section-title">Preferências do Player (libmpv) e Armazenamento</h3>
        <div class="form-grid">
          <div class="form-field">
            <label for="pref-hwdec">Aceleração de hardware (GPU)</label>
            <select id="pref-hwdec" class="select-native">
              <option value="auto-safe" ${settings.hwdec === "auto-safe" ? "selected" : ""}>Automático seguro (d3d11va / DXVA2)</option>
              <option value="d3d11va" ${settings.hwdec === "d3d11va" ? "selected" : ""}>Direct3D 11 (d3d11va)</option>
              <option value="auto" ${settings.hwdec === "auto" ? "selected" : ""}>Automático completo</option>
              <option value="no" ${settings.hwdec === "no" ? "selected" : ""}>Software (CPU)</option>
            </select>
          </div>
          <div class="form-field">
            <label for="pref-aspect">Proporção padrão</label>
            <select id="pref-aspect" class="select-native">
              <option value="auto" ${settings.default_aspect_ratio === "auto" ? "selected" : ""}>Automático</option>
              <option value="16:9" ${settings.default_aspect_ratio === "16:9" ? "selected" : ""}>16:9</option>
              <option value="4:3" ${settings.default_aspect_ratio === "4:3" ? "selected" : ""}>4:3</option>
              <option value="21:9" ${settings.default_aspect_ratio === "21:9" ? "selected" : ""}>21:9</option>
              <option value="stretch" ${settings.default_aspect_ratio === "stretch" ? "selected" : ""}>Preencher tela</option>
            </select>
          </div>
          <div class="form-field">
            <label for="pref-reconnect">Tentativas de reconexão</label>
            <div class="num-stepper-wrap">
              <input id="pref-reconnect" type="number" min="0" max="10" class="input num-stepper-input" value="${settings.reconnect_max_attempts}" />
              <div class="num-stepper-btns">
                <button type="button" class="num-stepper-btn" id="pref-reconnect-dec" aria-label="Diminuir tentativas de reconexão" title="Diminuir">-</button>
                <button type="button" class="num-stepper-btn" id="pref-reconnect-inc" aria-label="Aumentar tentativas de reconexão" title="Aumentar">+</button>
              </div>
            </div>
          </div>
          <div class="form-field">
            <label for="pref-cache">Buffer em memória</label>
            ${(() => {
              const presets = [0, 10, 30, 60];
              const rawNum = Number(settings.cache_secs);
              const selectedPreset = Number.isFinite(rawNum)
                ? (presets.includes(rawNum)
                    ? rawNum
                    : (rawNum <= 0
                        ? 0
                        : presets.reduce((best, p) => {
                            const db = Math.abs(best - rawNum);
                            const dp = Math.abs(p - rawNum);
                            return dp < db || (dp === db && p > best) ? p : best;
                          }, 30)))
                : 30;
              return `
                <select id="pref-cache" class="select-native">
                  <option value="0" ${selectedPreset === 0 ? "selected" : ""}>Tempo real</option>
                  <option value="10" ${selectedPreset === 10 ? "selected" : ""}>Baixa latência</option>
                  <option value="30" ${selectedPreset === 30 ? "selected" : ""}>Média latência (Recomendado)</option>
                  <option value="60" ${selectedPreset === 60 ? "selected" : ""}>Alta latência — Conexão instável</option>
                </select>
              `;
            })()}
          </div>
          <div class="form-field">
            <label for="pref-ts-enabled">Timeshift (TV ao vivo em disco)</label>
            <select id="pref-ts-enabled" class="select-native">
              <option value="1" ${initTsEnabled ? "selected" : ""}>Ativado (permite pausar e voltar ao vivo)</option>
              <option value="0" ${!initTsEnabled ? "selected" : ""}>Desativado</option>
            </select>
          </div>
          <div class="form-field ts-duration-field ${initTsEnabled ? "" : "is-disabled"}" id="pref-ts-duration-wrap">
            <div class="dl-ctrl-speed-head">
              <label class="dl-ctrl-label" for="pref-ts-duration">Duração do Timeshift</label>
            </div>
            <div class="dl-slider-wrap">
              <input id="pref-ts-duration" class="dl-speed-slider" type="range" min="30" max="120" step="30" value="${initTsMinutes}" ${initTsEnabled ? "" : "disabled"} aria-label="Duração do Timeshift" />
              <div class="dl-slider-scale">
                <span>30 min</span>
                <span>1h</span>
                <span>1h30</span>
                <span>2h</span>
              </div>
            </div>
            <span class="text-muted dl-ctrl-hint" id="pref-ts-duration-hint">Proteção interna automática de disco: até ${initTsGb} GB (ajustado conforme a duração).</span>
          </div>
        </div>

        <div class="form-field" style="margin-bottom:14px;">
          <label for="pref-dl-dir">Pasta padrão de Downloads VOD</label>
          <div class="inline-row">
            <input id="pref-dl-dir" type="text" class="input" value="${esc(settings.downloads_dir)}" readonly />
            <button type="button" class="btn btn-secondary" id="pref-choose-dl">
              <span class="btn-ico">${ico("folder")}</span><span>Escolher</span>
            </button>
          </div>
        </div>

        <div class="settings-toggle-block" id="pref-auto-boost-row">
          <label class="booster-toggle-row" for="pref-auto-boost">
            <div class="booster-toggle-copy">
              <span class="booster-toggle-title">Boost automático ao iniciar</span>
              <span class="booster-toggle-desc">Executa a otimização de RAM, prioridade do player e encerramento de bloatwares automaticamente ao abrir o app.</span>
            </div>
            <span class="booster-switch">
              <input type="checkbox" id="pref-auto-boost" ${settings.auto_boost_on_startup ? "checked" : ""} />
              <span class="booster-switch-track" aria-hidden="true"></span>
            </span>
          </label>
        </div>

        <div class="settings-toggle-block" id="pref-pip-minimize-row">
          <label class="booster-toggle-row" for="pref-pip-on-minimize">
            <div class="booster-toggle-copy">
              <span class="booster-toggle-title">Picture-in-Picture (PiP) ao minimizar</span>
              <span class="booster-toggle-desc">Mantém o vídeo em uma janela flutuante no canto da tela ao minimizar o aplicativo.</span>
            </div>
            <span class="booster-switch">
              <input type="checkbox" id="pref-pip-on-minimize" ${settings.pip_on_minimize !== false ? "checked" : ""} />
              <span class="booster-switch-track" aria-hidden="true"></span>
            </span>
          </label>
        </div>

        <div class="inline-row" style="justify-content:space-between;flex-wrap:wrap;">
          <span class="catalog-meta">Banco SQLite: ${esc(settings.db_path)}</span>
          <button type="button" class="btn btn-primary" id="pref-save-btn">
            <span class="btn-ico">${ico("check")}</span><span>Salvar preferências</span>
          </button>
        </div>
      </div>

      <section id="settings-downloads-card" class="surface-card settings-downloads-card" aria-label="Downloads VOD (Simultâneos e Velocidade)">
        <h3 class="section-title">Downloads VOD (Simultâneos e Velocidade)</h3>
        <div class="settings-downloads-grid">
          <div class="dl-ctrl-group">
            <div class="dl-ctrl-speed-head">
              <label class="dl-ctrl-label" for="dl-max-concurrent">Downloads simultâneos</label>
              <span class="dl-speed-badge ${initConcEff <= 0 ? "is-unlimited" : ""}" id="dl-max-concurrent-label">${esc(formatDlConcurrentLabel(initConcEff))}</span>
            </div>
            <div class="dl-slider-wrap">
              <input id="dl-max-concurrent" class="dl-speed-slider" type="range" min="0" max="3" step="1" value="${initConcIdx}" aria-label="Downloads simultâneos" />
              <div class="dl-slider-scale-stops" id="dl-max-concurrent-scale">
                <span>1</span>
                <span>3</span>
                <span>5</span>
                <span>Ilimitado</span>
              </div>
            </div>
            <span class="text-muted dl-ctrl-hint">Atenção: cada provedor IPTV limita o total de conexões simultâneas da conta. Alterações são aplicadas em tempo real sem reiniciar o app.</span>
          </div>

          <div class="dl-ctrl-group">
            <div class="dl-ctrl-speed-head">
              <label class="dl-ctrl-label" for="dl-speed-limit">Limite de velocidade</label>
              <span class="dl-speed-badge ${initLimit <= 0 ? "is-unlimited" : ""}" id="dl-speed-limit-label">${esc(formatDlSpeedLimitLabel(initLimit))}</span>
            </div>
            <div class="dl-slider-wrap">
              <input id="dl-speed-limit" class="dl-speed-slider" type="range" min="1" max="101" step="1" value="${initSliderVal}" aria-label="Limite de velocidade global de downloads" />
              <div class="dl-slider-scale" id="dl-speed-limit-scale">
                <span>1 MB/s</span>
                <span>Ilimitado</span>
              </div>
            </div>
            <span class="text-muted dl-ctrl-hint">Soma global entre todos os downloads ativos. Em Ilimitado, nenhum limitador é aplicado.</span>
          </div>
        </div>
      </section>

      <section id="settings-factory-reset-card" class="surface-card settings-danger-card" aria-label="Manutenção e Restauração">
        <div class="settings-danger-row">
          <div class="settings-danger-copy">
            <h3 class="section-title" style="margin:0 0 4px;">Manutenção e Restauração</h3>
            <p class="text-muted dl-ctrl-hint" style="margin:0;">
              <strong>Restaurar padrões</strong> remove todas as listas IPTV, catálogo, favoritos, histórico, caches e restaura as preferências para o padrão — mas mantém intactos os arquivos de downloads (filmes e séries) já salvos no computador.
            </p>
          </div>
          <div class="settings-danger-actions">
            <button type="button" class="btn btn-secondary" id="pref-clear-thumbs">
              <span class="btn-ico">${ico("clean")}</span><span>Limpar cache de miniaturas</span>
            </button>
            <button type="button" class="btn-danger-subtle" id="btn-factory-reset">
              Restaurar padrões
            </button>
          </div>
        </div>
        <p class="settings-thumbs-hint" id="pref-clear-thumbs-hint">
          Aviso: limpar o cache de miniaturas remove as capas salvas localmente e pode deixar o próximo carregamento temporariamente mais lento enquanto as imagens são recarregadas.
        </p>
      </section>
    `;

    // Stepper escuro de Tentativas de reconexao (#pref-reconnect)
    const reconnectInp = view.querySelector("#pref-reconnect");
    const stepReconnect = (delta) => {
      if (!reconnectInp) return;
      const minV = Number(reconnectInp.min || 0);
      const maxV = Number(reconnectInp.max || 10);
      const cur = Number.isFinite(Number(reconnectInp.value)) ? Number(reconnectInp.value) : 3;
      const next = Math.max(minV, Math.min(maxV, cur + delta));
      reconnectInp.value = String(next);
    };
    view.querySelector("#pref-reconnect-dec")?.addEventListener("click", () => stepReconnect(-1));
    view.querySelector("#pref-reconnect-inc")?.addEventListener("click", () => stepReconnect(1));

    // Slider roxo de Duracao do Timeshift (#pref-ts-duration) + estado ativado/desativado
    const tsEnabledSel = view.querySelector("#pref-ts-enabled");
    const tsWrap = view.querySelector("#pref-ts-duration-wrap");
    const tsSliderEl = view.querySelector("#pref-ts-duration");
    const tsHintEl = view.querySelector("#pref-ts-duration-hint");
    updateTimeshiftSliderVisual(tsSliderEl, null, tsHintEl, initTsMinutes);

    const syncTsEnabledVisual = () => {
      const enabled = tsEnabledSel ? tsEnabledSel.value === "1" : true;
      tsWrap?.classList.toggle("is-disabled", !enabled);
      if (tsSliderEl) tsSliderEl.disabled = !enabled;
    };
    tsEnabledSel?.addEventListener("change", syncTsEnabledVisual);
    tsSliderEl?.addEventListener("input", () => {
      updateTimeshiftSliderVisual(tsSliderEl, null, tsHintEl, tsSliderEl.value);
    });

    // Preferencias do Player
    view.querySelector("#pref-choose-dl")?.addEventListener("click", async () => {
      const res = await window.MirmidownApi.choose_downloads_dir();
      if (res && res.ok) {
        const inp = view.querySelector("#pref-dl-dir");
        if (inp) inp.value = res.path;
        showToast("Pasta de downloads atualizada.", "success");
      }
    });

    view.querySelector("#pref-clear-thumbs")?.addEventListener("click", () => {
      const root = openModal(
        "Limpar cache de miniaturas?",
        `<p style="margin:0;line-height:1.5;color:var(--text-secondary);">
          Limpar o cache remove todas as capas e logos salvos localmente. A próxima abertura ou navegação pelas abas pode ficar <strong>temporariamente mais lenta</strong> enquanto as miniaturas são recarregadas.
        </p>`,
        `
          <button type="button" class="btn btn-secondary" id="modal-cancel-clear-thumbs">Cancelar</button>
          <button type="button" class="btn btn-primary" id="modal-confirm-clear-thumbs">Limpar cache</button>
        `
      );
      root?.querySelector("#modal-cancel-clear-thumbs")?.addEventListener("click", closeModal);
      root?.querySelector("#modal-confirm-clear-thumbs")?.addEventListener("click", async () => {
        const confirmBtn = root.querySelector("#modal-confirm-clear-thumbs");
        if (confirmBtn) confirmBtn.disabled = true;
        try {
          const res = await window.MirmidownApi.clear_image_cache();
          closeModal();
          showToast(`Cache limpo (${res?.removed || 0} arquivo(s)).`, "success");
        } catch (err) {
          if (confirmBtn) confirmBtn.disabled = false;
          showToast(`Erro ao limpar cache: ${err?.message || err}`, "error");
        }
      });
    });

    view.querySelector("#btn-factory-reset")?.addEventListener("click", () => {
      const root = openModal(
        "Restaurar padrões?",
        `<p style="margin:0 0 10px;line-height:1.5;color:var(--text-secondary);">
          Esta ação não pode ser desfeita e voltará o Mirmidown IPTV ao estado inicial de primeira execução:
        </p>
        <ul style="margin:0;padding-left:18px;line-height:1.6;color:var(--text-muted);font-size:13px;">
          <li>Todas as listas/fontes IPTV e o catálogo carregado serão apagados.</li>
          <li>Favoritos, histórico de reprodução e registros da fila de downloads serão limpos.</li>
          <li>O cache de miniaturas e todas as preferências personalizadas voltarão ao padrão.</li>
          <li><strong>Os arquivos de downloads (filmes e séries) já salvos no computador permanecem intactos.</strong></li>
        </ul>`,
        `
          <button type="button" class="btn btn-secondary" id="modal-cancel-factory-reset">Cancelar</button>
          <button type="button" class="btn btn-danger" id="modal-confirm-factory-reset">Restaurar tudo</button>
        `
      );
      root?.querySelector("#modal-cancel-factory-reset")?.addEventListener("click", closeModal);
      root?.querySelector("#modal-confirm-factory-reset")?.addEventListener("click", async () => {
        const confirmBtn = root.querySelector("#modal-confirm-factory-reset");
        if (confirmBtn) {
          confirmBtn.disabled = true;
          confirmBtn.textContent = "Restaurando...";
        }
        try {
          const res = await window.MirmidownApi.factory_reset();
          if (res && res.ok === false) {
            if (confirmBtn) {
              confirmBtn.disabled = false;
              confirmBtn.textContent = "Restaurar tudo";
            }
            showToast(res.message || "Falha ao restaurar padrões de fábrica.", "error");
            return;
          }

          if (window.MirmidownPlayer && window.MirmidownPlayer.isActive()) {
            await window.MirmidownPlayer.closePlayer(false);
          }

          stopViewTimers();
          if (appState.syncPollTimer) {
            clearInterval(appState.syncPollTimer);
            appState.syncPollTimer = null;
          }
          if (appState.batchPollTimer) {
            clearInterval(appState.batchPollTimer);
            appState.batchPollTimer = null;
          }
          if (appState.analysisPollTimer) {
            clearInterval(appState.analysisPollTimer);
            appState.analysisPollTimer = null;
          }

          appState.revision = Number(res?.revision || (appState.revision + 1));
          appState.sources = [];
          appState.activeSource = null;
          appState.preloadedBundle = null;
          appState.sidebarCatalogCounts = { sourceId: null, revision: 0, live: 0, movie: 0, series: 0 };
          appState.myListCache = null;
          appState.myListSearchQuery = "";
          appState.downloadsDataCache = null;
          appState.downloadsSearchQuery = "";
          appState.sourcesQuery = "";
          appState.sourcesFilter = "all";
          appState.sourcesExpanded = false;
          appState.sourceSyncFeedback = {};
          appState.syncingSourceId = null;
          appState.downloadSettings = { max_concurrent: 0, speed_limit_mbs: 0 };
          appState.boosterLastResult = null;
          appState.loadedRevision = {
            home: 0,
            live: 0,
            movies: 0,
            series: 0,
            my_list: 0,
            downloads: 0,
            lists: 0,
            booster: 0,
            settings: 0,
          };
          ["live", "movies", "series"].forEach((k) => {
            appState.catalog[k].category = "Todas";
            appState.catalog[k].search = "";
            appState.catalog[k].categories = [];
            appState.catalog[k].items = [];
            appState.catalog[k].offset = 0;
            appState.catalog[k].hasMore = false;
            appState.catalog[k].loadingMore = false;
          });

          renderSourceControls();
          closeModal();
          await navigate("home", { forceHistoryRefresh: true });
          showToast("Aplicativo restaurado para os padrões de fábrica.", "success");
        } catch (err) {
          if (confirmBtn) {
            confirmBtn.disabled = false;
            confirmBtn.textContent = "Restaurar tudo";
          }
          showToast(`Erro na restauração: ${err?.message || err}`, "error");
        }
      });
    });

    const buildSettingsPayload = () => {
      const tsMinutes = normalizeTimeshiftMinutesClient(tsSliderEl ? tsSliderEl.value : 120);
      const tsDiskMb = timeshiftMinutesToDiskMbClient(tsMinutes);
      return {
        hwdec: view.querySelector("#pref-hwdec").value,
        default_aspect_ratio: view.querySelector("#pref-aspect").value,
        reconnect_max_attempts: Math.max(0, Math.min(10, Number(view.querySelector("#pref-reconnect").value) || 0)),
        cache_secs: Number(view.querySelector("#pref-cache").value),
        timeshift_enabled: view.querySelector("#pref-ts-enabled").value === "1",
        timeshift_max_minutes: tsMinutes,
        timeshift_max_disk_mb: tsDiskMb,
        downloads_dir: view.querySelector("#pref-dl-dir").value,
        auto_boost_on_startup: Boolean(view.querySelector("#pref-auto-boost")?.checked),
        pip_on_minimize: Boolean(view.querySelector("#pref-pip-on-minimize")?.checked),
      };
    };

    view.querySelector("#pref-auto-boost")?.addEventListener("change", async () => {
      const res = await window.MirmidownApi.save_settings(buildSettingsPayload());
      if (res && res.ok) {
        showToast(
          res.settings?.auto_boost_on_startup
            ? "Boost automático ao iniciar ativado."
            : "Boost automático ao iniciar desativado.",
          "success"
        );
      }
    });

    view.querySelector("#pref-pip-on-minimize")?.addEventListener("change", async () => {
      const res = await window.MirmidownApi.save_settings(buildSettingsPayload());
      if (res && res.ok) {
        showToast(
          res.settings?.pip_on_minimize !== false
            ? "Picture-in-Picture ao minimizar ativado."
            : "Picture-in-Picture ao minimizar desativado.",
          "success"
        );
      }
    });

    view.querySelector("#pref-save-btn")?.addEventListener("click", async () => {
      const res = await window.MirmidownApi.save_settings(buildSettingsPayload());
      if (res && res.ok) {
        showToast("Preferências salvas e aplicadas ao libmpv.", "success");
      }
    });

    // Controles em tempo real de Downloads VOD (Simultaneos + Limite de velocidade)
    const concSliderEl = view.querySelector("#dl-max-concurrent");
    const concLabelEl = view.querySelector("#dl-max-concurrent-label");
    const sliderEl = view.querySelector("#dl-speed-limit");
    const labelEl = view.querySelector("#dl-speed-limit-label");
    updateDlConcurrentSliderVisual(concSliderEl, concLabelEl, initConcIdx);
    updateDlSliderVisual(sliderEl, labelEl, initSliderVal);

    concSliderEl?.addEventListener("input", () => {
      updateDlConcurrentSliderVisual(concSliderEl, concLabelEl, concSliderEl.value);
    });
    concSliderEl?.addEventListener("change", () => {
      updateDlConcurrentSliderVisual(concSliderEl, concLabelEl, concSliderEl.value);
      const nextConc = dlSliderIdxToConcurrent(concSliderEl.value);
      const curLimit = dlSliderValToSpeedLimit(sliderEl ? sliderEl.value : 101);
      persistDownloadSettingsNow(nextConc, curLimit);
    });

    const onSliderDragStart = () => {
      appState.dlSliderDragging = true;
    };
    const onSliderCommit = () => {
      appState.dlSliderDragging = false;
      if (appState.dlSaveDebounceTimer) {
        clearTimeout(appState.dlSaveDebounceTimer);
        appState.dlSaveDebounceTimer = null;
      }
      const nextConc = dlSliderIdxToConcurrent(concSliderEl ? concSliderEl.value : 3);
      const nextLimit = dlSliderValToSpeedLimit(sliderEl ? sliderEl.value : 101);
      appState.dlSaveDebounceTimer = setTimeout(() => {
        appState.dlSaveDebounceTimer = null;
        persistDownloadSettingsNow(nextConc, nextLimit);
      }, 60);
    };

    sliderEl?.addEventListener("pointerdown", onSliderDragStart);
    sliderEl?.addEventListener("mousedown", onSliderDragStart);
    sliderEl?.addEventListener("input", () => {
      appState.dlSliderDragging = true;
      updateDlSliderVisual(sliderEl, labelEl, sliderEl.value);
    });
    sliderEl?.addEventListener("change", onSliderCommit);
    sliderEl?.addEventListener("pointerup", () => {
      appState.dlSliderDragging = false;
    });
  }

  /* =========================================================
     MODAIS DE FONTES (NOMEAR, ADICIONAR/EDITAR, COLAR E LOTE)
     ========================================================= */
  function openRenameSourceModal(src) {
    const modal = openModal(
      "Nomear fonte IPTV",
      `
        <div class="form-field">
          <label>Perfil técnico</label>
          <div class="catalog-meta">${esc(src.technical_profile || src.server)}</div>
        </div>
        <div class="form-field">
          <label for="rename-input">Apelido personalizado</label>
          <input id="rename-input" type="text" class="input" value="${esc(src.custom_nickname || "")}" placeholder="Ex.: Lista Principal 4K" />
        </div>
      `,
      `
        <button type="button" class="btn btn-secondary" id="m-cancel">Cancelar</button>
        <button type="button" class="btn btn-primary" id="m-save">Salvar nome</button>
      `
    );
    const inp = modal.querySelector("#rename-input");
    inp?.focus();
    modal.querySelector("#m-cancel")?.addEventListener("click", closeModal);
    modal.querySelector("#m-save")?.addEventListener("click", async () => {
      const newName = (inp?.value || "").trim();
      if (!newName) {
        showToast("Digite um nome para a fonte.", "error");
        return;
      }
      const res = await window.MirmidownApi.rename_source(src.id, newName);
      if (res && res.ok) {
        closeModal();
        showToast(`Fonte renomeada para "${newName}".`, "success");
        await refreshSourcesState();
        renderListsView();
      } else {
        showToast(res?.message || "Erro ao renomear.", "error");
      }
    });
  }

  function openAddEditSourceModal(existing) {
    const isEdit = Boolean(existing);
    const modal = openModal(
      isEdit ? "Editar fonte IPTV" : "Adicionar fonte IPTV",
      `
        <div class="form-field">
          <label for="src-name">Nome / Apelido</label>
          <input id="src-name" type="text" class="input" value="${esc(existing?.name || "")}" placeholder="Ex.: Lista IPTV Principal" />
        </div>
        <div class="form-field">
          <label for="src-type">Tipo</label>
          <select id="src-type" class="select-native">
            <option value="xtream" ${existing?.source_type === "xtream" ? "selected" : ""}>Xtream Codes (Servidor + Usuário + Senha)</option>
            <option value="m3u_url" ${!existing || existing.source_type === "m3u_url" ? "selected" : ""}>URL M3U / M3U8</option>
            <option value="m3u_file" ${existing?.source_type === "m3u_file" ? "selected" : ""}>Arquivo M3U local</option>
          </select>
        </div>
        <div class="form-field">
          <label for="src-url">URL do servidor / playlist</label>
          <input id="src-url" type="text" class="input" value="${esc(existing?.url_or_path || "")}" placeholder="http://servidor.com:8080" />
        </div>
        <div class="form-grid" style="margin-bottom:0;">
          <div class="form-field">
            <label for="src-user">Usuário (Xtream)</label>
            <input id="src-user" type="text" class="input" value="${esc(existing?.username || "")}" />
          </div>
          <div class="form-field">
            <label for="src-pass">Senha (Xtream)</label>
            <input id="src-pass" type="password" class="input" placeholder="${isEdit ? "Manter senha atual" : ""}" />
          </div>
        </div>
        <div class="form-field">
          <label for="src-epg">URL EPG XMLTV (opcional)</label>
          <input id="src-epg" type="text" class="input" value="${esc(existing?.epg_url || "")}" />
        </div>
        <div class="form-field" style="margin-top:6px;">
          <label style="display:flex;align-items:center;gap:8px;cursor:pointer;font-size:12.5px;opacity:0.88;">
            <input id="src-allow-insecure-tls" type="checkbox" ${!existing || existing.allow_insecure_tls !== false ? "checked" : ""} />
            <span>Permitir SSL autoassinado/expirado</span>
          </label>
        </div>
      `,
      `
        <button type="button" class="btn btn-secondary" id="m-cancel">Cancelar</button>
        <button type="button" class="btn btn-primary" id="m-save">${isEdit ? "Salvar alterações" : "Criar fonte"}</button>
      `
    );

    modal.querySelector("#m-cancel")?.addEventListener("click", closeModal);
    modal.querySelector("#m-save")?.addEventListener("click", async () => {
      const payload = {
        name: modal.querySelector("#src-name").value.trim(),
        source_type: modal.querySelector("#src-type").value,
        url_or_path: modal.querySelector("#src-url").value.trim(),
        username: modal.querySelector("#src-user").value.trim(),
        password: modal.querySelector("#src-pass").value,
        epg_url: modal.querySelector("#src-epg").value.trim(),
        allow_insecure_tls: Boolean(modal.querySelector("#src-allow-insecure-tls")?.checked),
        activate: !isEdit,
      };
      const res = isEdit
        ? await window.MirmidownApi.update_source(existing.id, payload)
        : await window.MirmidownApi.create_source(payload);
      if (res && res.ok) {
        closeModal();
        showToast(isEdit ? "Fonte atualizada." : "Fonte adicionada.", "success");
        await refreshSourcesState();
        renderListsView();
      } else {
        showToast(res?.message || "Erro ao salvar fonte.", "error");
      }
    });
  }

  function openPasteImportModal() {
    const modal = openModal(
      "Colar lista ou credenciais IPTV",
      `
        <p class="catalog-meta">Cole URLs M3U/M3U8, links get.php ou blocos Xtream (Host / User / Pass). Todas as listas serão testadas automaticamente em paralelo — somente listas válidas serão salvas e a primeira válida será ativada na hora.</p>
        <textarea id="paste-raw" class="textarea" placeholder="Cole aqui suas listas ou credenciais..."></textarea>
      `,
      `
        <button type="button" class="btn btn-secondary" id="m-cancel">Cancelar</button>
        <button type="button" class="btn btn-primary" id="m-validate-paste">
          <span class="btn-ico">${ico("bolt")}</span><span>Validar e importar</span>
        </button>
      `
    );
    modal.querySelector("#paste-raw")?.focus();
    modal.querySelector("#m-cancel")?.addEventListener("click", closeModal);
    modal.querySelector("#m-validate-paste")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      const raw = modal.querySelector("#paste-raw")?.value || "";
      if (!raw.trim()) {
        showToast("Cole pelo menos uma URL M3U ou credencial Xtream.", "error");
        return;
      }
      btn.disabled = true;
      try {
        const res = await window.MirmidownApi.import_sources_text(raw);
        if (res && res.ok && res.started) {
          closeModal();
          startBatchImportTracking(res.status, true);
        } else {
          btn.disabled = false;
          showToast(res?.message || "Nenhuma fonte válida detectada no texto colado.", "error");
        }
      } catch (err) {
        btn.disabled = false;
        showToast(`Erro ao iniciar triagem: ${err?.message || err}`, "error");
      }
    });
  }

  function openCandidatesPreviewModal(candidates, formatLabel, warnings) {
    const modal = openModal(
      `Fontes detectadas (${candidates.length})`,
      `
        <div class="catalog-meta">Formato detectado: <strong>${esc(formatLabel)}</strong></div>
        ${warnings.length ? `<div class="catalog-meta" style="color:#FCA5A5;">${esc(warnings.join(" · "))}</div>` : ""}
        <div style="max-height:220px;overflow-y:auto;display:flex;flex-direction:column;gap:6px;">
          ${candidates
            .slice(0, 60)
            .map((c) => `<div class="sdm-item"><div class="sdm-item-name">${esc(c.name)}</div><div class="sdm-item-sub">${esc(c.source_type)} · ${esc(c.url_or_path)} ${c.username ? "· " + esc(c.username) : ""}</div></div>`)
            .join("") || `<div class="catalog-meta">Nenhuma fonte válida detectada.</div>`}
          ${candidates.length > 60 ? `<div class="catalog-meta">... e mais ${candidates.length - 60} fonte(s).</div>` : ""}
        </div>
      `,
      `
        <button type="button" class="btn btn-secondary" id="m-cancel">Fechar</button>
        ${candidates.length ? `<button type="button" class="btn btn-primary" id="m-batch-test"><span class="btn-ico">${ico("bolt")}</span><span>Validar em lote e ativar</span></button>` : ""}
      `
    );

    modal.querySelector("#m-cancel")?.addEventListener("click", closeModal);
    modal.querySelector("#m-batch-test")?.addEventListener("click", async (e) => {
      e.currentTarget.disabled = true;
      const started = await window.MirmidownApi.batch_test_and_import(candidates, null);
      if (!started || !started.ok) {
        e.currentTarget.disabled = false;
        showToast(started?.message || "Erro ao iniciar teste em lote.", "error");
        return;
      }
      closeModal();
      startBatchImportTracking(started.status, true);
    });
  }

  /* =========================================================
     VIEW: AJUDA (GUIA HUMANIZADO PARA USUARIOS LEIGOS)
     ========================================================= */
  function renderHelpView() {
    const view = document.getElementById("view-help");
    if (!view) return;
    if (view.getAttribute("data-help-rendered") === "1") return;
    view.setAttribute("data-help-rendered", "1");

    view.innerHTML = `
      <div class="page-header">
        <div class="help-header-copy">
          <h2 class="page-title"><span class="page-title-accent"></span>Ajuda</h2>
          <p class="help-subtitle">Um guia direto para usar cada parte do Mirmidown IPTV sem complicação.</p>
        </div>
      </div>

      <nav class="help-quick-nav" aria-label="Atalhos dos tópicos de ajuda">
        <button type="button" class="help-pill" data-help-target="help-listas">Listas IPTV</button>
        <button type="button" class="help-pill" data-help-target="help-navegacao">Busca e Favoritos</button>
        <button type="button" class="help-pill" data-help-target="help-player">Player e Engrenagem</button>
        <button type="button" class="help-pill" data-help-target="help-timeshift">Timeshift</button>
        <button type="button" class="help-pill" data-help-target="help-downloads">Downloads</button>
        <button type="button" class="help-pill" data-help-target="help-config">Configurações</button>
        <button type="button" class="help-pill" data-help-target="help-atalhos">Atalhos</button>
        <button type="button" class="help-pill" data-help-target="help-problemas">Solução rápida</button>
      </nav>

      <div class="help-grid">
        <article id="help-listas" class="help-card">
          <div class="help-card-head">
            <span class="help-card-ico" data-icon="lists"></span>
            <h3>Como colocar e trocar suas listas IPTV</h3>
          </div>
          <p>Para assistir a qualquer canal, filme ou série, você precisa carregar pelo menos uma lista na aba <strong>Listas</strong>. Existem três caminhos:</p>
          <ul class="help-list">
            <li><strong>Importar arquivo:</strong> escolha um arquivo <code>.m3u</code>, <code>.m3u8</code> ou <code>.txt</code> salvo no seu computador.</li>
            <li><strong>Colar texto:</strong> copie links ou credenciais Xtream de uma mensagem e cole direto na caixa.</li>
            <li><strong>Adicionar manual:</strong> informe nome, servidor, usuário e senha de uma lista específica.</li>
          </ul>
          <p>Quando você importa várias listas de uma vez, o programa testa todas automaticamente. Assim que encontra a primeira lista que funciona, ele já ativa e libera o catálogo para você começar a assistir, enquanto o resto continua sendo verificado em segundo plano.</p>
          <p>Na tabela de <strong>Listas</strong>, a lista em uso fica sempre no topo. Para trocar para outra, clique no botão de reproduzir da linha desejada. Você também pode filtrar por listas brasileiras, listas grandes ou apenas listas válidas, e acompanhar o estado da lista atual no cartão <strong>Fonte Ativa</strong> no canto inferior esquerdo.</p>
        </article>

        <article id="help-navegacao" class="help-card">
          <div class="help-card-head">
            <span class="help-card-ico" data-icon="my_list"></span>
            <h3>Navegação, busca e favoritos</h3>
          </div>
          <p>A tela <strong>Início</strong> mostra o último conteúdo que você assistiu e uma fila para continuar filmes e séries exatamente de onde parou. As abas <strong>TV ao vivo</strong>, <strong>Filmes</strong> e <strong>Séries</strong> dividem o catálogo por categorias na coluna da esquerda.</p>
          <p>A barra de busca no topo se adapta à aba aberta. Nas telas de catálogo, ela procura canais, filmes e séries e já agrupa episódios dentro da série certa. Na aba <strong>Downloads</strong>, a mesma barra filtra apenas os vídeos salvos no seu computador.</p>
          <p>Para guardar o que você assiste com frequência, clique na estrela de qualquer card, na tela de detalhes ou no topo do player. Tudo o que você marcar fica reunido na aba <strong>Favoritos</strong>.</p>
        </article>

        <article id="help-player" class="help-card">
          <div class="help-card-head">
            <span class="help-card-ico" data-icon="settings"></span>
            <h3>Usando o Player e o menu da engrenagem</h3>
          </div>
          <p>Ao abrir um vídeo, os controles somem sozinhos depois de alguns segundos para não atrapalhar a imagem. Basta mexer o mouse para que eles apareçam de novo.</p>
          <p>No canto inferior direito do player fica o botão de <strong>engrenagem</strong>. Clicando nele, abre um menu translúcido com três ajustes:</p>
          <ul class="help-list">
            <li><strong>Legenda:</strong> liga, troca o idioma ou desliga as legendas disponíveis no vídeo.</li>
            <li><strong>Áudio:</strong> troca a faixa de som, útil para alternar entre dublado e original.</li>
            <li><strong>Proporção:</strong> ajusta o formato da imagem (Automático, 16:9, 4:3, 21:9 ou Preencher tela, que remove faixas pretas sem cortar a legenda).</li>
          </ul>
          <p>Quando um episódio de série chega ao fim, aparece um aviso com contagem de 5 segundos para começar o próximo sozinho. Se preferir parar ali, clique em <strong>Cancelar</strong>.</p>
        </article>

        <article id="help-timeshift" class="help-card">
          <div class="help-card-head">
            <span class="help-card-ico" data-icon="live"></span>
            <h3>Pausar e voltar TV ao vivo (Timeshift)</h3>
          </div>
          <p>Enquanto você assiste a um canal ao vivo, o Mirmidown grava os últimos minutos em uma pasta temporária do computador. Se precisar atender a porta ou pegar água, pode pausar a transmissão ou voltar na barra de tempo como se fosse um vídeo gravado.</p>
          <p>Enquanto você estiver vendo um trecho atrasado, o botão <strong>Ao vivo</strong> no canto esquerdo da barra fica cinza e o relógio à direita mostra quantos minutos atrás você está. Clicou em <strong>Ao vivo</strong>, o canal volta na hora para o tempo real e a bolinha volta a ficar vermelha.</p>
        </article>

        <article id="help-downloads" class="help-card">
          <div class="help-card-head">
            <span class="help-card-ico" data-icon="downloads"></span>
            <h3>Downloads para assistir offline</h3>
          </div>
          <p>Na página de detalhes de qualquer filme ou episódio de série, clique em <strong>Baixar</strong> para salvar o vídeo no computador. Na aba <strong>Downloads</strong>, você acompanha a barra de progresso, a velocidade atual e pode pausar, retomar ou cancelar cada item.</p>
          <p>Depois que o download termina, dá para assistir direto pela aba <strong>Downloads</strong> mesmo sem internet, ou abrir a pasta onde o arquivo foi salvo.</p>
        </article>

        <article id="help-config" class="help-card">
          <div class="help-card-head">
            <span class="help-card-ico" data-icon="bolt"></span>
            <h3>Configurações explicadas sem mistério</h3>
          </div>
          <p>Na aba <strong>Configurações</strong>, os ajustes vêm prontos para a maioria dos computadores, mas você pode mudar quando precisar:</p>
          <ul class="help-list">
            <li><strong>Aceleração de hardware (GPU):</strong> usa a placa de vídeo para deixar a reprodução mais leve. O modo <em>Automático seguro</em> costuma ser a melhor opção.</li>
            <li><strong>Proporção padrão:</strong> define o formato inicial de todo vídeo que você abrir.</li>
            <li><strong>Tentativas de reconexão e Cache de leitura:</strong> ajudam quando a internet oscila. Um cache um pouco maior dá mais folga contra travamentos, ao custo de esperar alguns segundos a mais para o canal abrir.</li>
            <li><strong>Timeshift e duração:</strong> liga ou desliga o retrocesso na TV ao vivo e escolhe quantos minutos ficarão guardados em disco.</li>
            <li><strong>Pasta de downloads e limites:</strong> escolhe onde salvar os filmes baixados, quantos baixam ao mesmo tempo e o teto de velocidade para não travar a internet da casa.</li>
            <li><strong>Limpar cache de miniaturas:</strong> apaga capas salvas em disco para liberar espaço ou corrigir imagens que ficaram desatualizadas.</li>
          </ul>
        </article>

        <article id="help-atalhos" class="help-card">
          <div class="help-card-head">
            <span class="help-card-ico" data-icon="play"></span>
            <h3>Atalhos de teclado no Player</h3>
          </div>
          <table class="help-shortcuts-table">
            <tbody>
              <tr>
                <td><kbd>Espaço</kbd></td>
                <td>Pausa ou continua o vídeo</td>
              </tr>
              <tr>
                <td><kbd>Seta esquerda</kbd> / <kbd>Seta direita</kbd></td>
                <td>Volta ou avança 10 segundos</td>
              </tr>
              <tr>
                <td><kbd>F</kbd> ou duplo clique no vídeo</td>
                <td>Entra ou sai da tela cheia</td>
              </tr>
              <tr>
                <td><kbd>M</kbd></td>
                <td>Silencia ou volta o som</td>
              </tr>
              <tr>
                <td><kbd>Esc</kbd></td>
                <td>Fecha o menu aberto, sai da tela cheia ou fecha o player</td>
              </tr>
            </tbody>
          </table>
        </article>

        <article id="help-problemas" class="help-card">
          <div class="help-card-head">
            <span class="help-card-ico" data-icon="help"></span>
            <h3>Resolução rápida de problemas</h3>
          </div>
          <ul class="help-list">
            <li><strong>O canal não abre ou trava muito:</strong> teste outra lista na aba <strong>Listas</strong> ou aumente um pouco o cache em <strong>Configurações</strong>. Se o cartão <strong>Fonte Ativa</strong> estiver em vermelho, a lista atual pode estar fora do ar.</li>
            <li><strong>Sem som ou legenda errada:</strong> clique na engrenagem do player, entre em <strong>Áudio</strong> ou <strong>Legenda</strong> e escolha outra faixa.</li>
            <li><strong>O download está lento ou dá erro ao baixar dois arquivos juntos:</strong> muitos provedores IPTV limitam cada conta a uma conexão por vez. Em <strong>Configurações</strong>, mude <strong>Downloads simultâneos</strong> para <code>1</code>.</li>
            <li><strong>Não consigo voltar a TV ao vivo:</strong> confirme em <strong>Configurações</strong> se o <strong>Timeshift</strong> está ativado e aguarde pelo menos 5 segundos após abrir o canal para o buffer começar a acumular.</li>
          </ul>
        </article>
      </div>
    `;

    window.MirmidownIcons.hydrate(view);
    view.querySelectorAll(".help-pill[data-help-target]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const targetId = btn.getAttribute("data-help-target");
        const targetEl = targetId ? document.getElementById(targetId) : null;
        if (targetEl && typeof targetEl.scrollIntoView === "function") {
          targetEl.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      });
    });
  }

  /* =========================================================
     INICIALIZACAO GLOBAL
     ========================================================= */
  function bindShellEvents() {
    window.MirmidownIcons.hydrate(document);

    // Navegacao lateral
    document.querySelectorAll(".nav-btn[data-section]").forEach((btn) => {
      btn.addEventListener("click", () => {
        navigate(btn.getAttribute("data-section"));
      });
    });

    // Atalho no indicador de status da sidebar leva para a aba Listas
    const sidebarStatusEl = document.getElementById("active-source-card");
    sidebarStatusEl?.addEventListener("click", () => {
      navigate("lists");
    });
    sidebarStatusEl?.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        navigate("lists");
      }
    });

    // Busca contextual unificada por aba na barra superior central
    const searchInput = document.getElementById("global-search-input");
    searchInput?.addEventListener("input", () => {
      const sec = appState.currentSection;
      const val = searchInput.value || "";
      if (sec === "live" || sec === "movies" || sec === "series") {
        appState.catalog[sec].search = val.trim();
        if (appState.catalogSearchDebounceTimer) {
          clearTimeout(appState.catalogSearchDebounceTimer);
        }
        appState.catalogSearchDebounceTimer = setTimeout(() => {
          appState.catalogSearchDebounceTimer = null;
          loadCatalogItems(sec);
        }, 200);
      } else if (sec === "my_list") {
        appState.myListSearchQuery = val;
        if (appState.myListCache) {
          renderMyListContent();
        } else {
          renderMyListView();
        }
      } else if (sec === "downloads") {
        appState.downloadsSearchQuery = val;
        if (appState.downloadsDataCache) {
          renderDownloadsFromData(appState.downloadsDataCache);
        } else {
          renderDownloadsView();
        }
      } else if (sec === "lists") {
        appState.sourcesQuery = val;
        refreshSettingsTableLive();
      }
    });

    document.getElementById("global-search-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const sec = appState.currentSection;
      const q = searchInput?.value || "";
      if (sec === "live" || sec === "movies" || sec === "series") {
        if (appState.catalogSearchDebounceTimer) {
          clearTimeout(appState.catalogSearchDebounceTimer);
          appState.catalogSearchDebounceTimer = null;
        }
        appState.catalog[sec].search = q.trim();
        await loadCatalogItems(sec);
        return;
      }
      if (sec === "my_list") {
        appState.myListSearchQuery = q;
        if (appState.myListCache) {
          renderMyListContent();
        } else {
          await renderMyListView();
        }
        return;
      }
      if (sec === "downloads") {
        appState.downloadsSearchQuery = q;
        if (appState.downloadsDataCache) {
          renderDownloadsFromData(appState.downloadsDataCache);
        } else {
          await renderDownloadsView();
        }
        return;
      }
      if (sec === "lists") {
        appState.sourcesQuery = q;
        refreshSettingsTableLive();
        return;
      }
      await runGlobalSearch(q);
    });

    // Eventos do modal dedicado de triagem em lote
    const batchModal = document.getElementById("batch-import-modal");
    document.getElementById("batch-continue-bg-btn")?.addEventListener("click", () => {
      minimizeBatchImportModal();
    });
    document.getElementById("batch-modal-min-x")?.addEventListener("click", () => {
      minimizeBatchImportModal();
    });
    document.getElementById("batch-stop-btn")?.addEventListener("click", () => {
      stopBatchImport();
    });
    batchModal?.addEventListener("click", (e) => {
      if (e.target === batchModal) {
        minimizeBatchImportModal();
      }
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (!document.getElementById("modal-root")?.classList.contains("hidden")) {
          closeModal();
        } else if (!document.getElementById("batch-import-modal")?.classList.contains("hidden")) {
          minimizeBatchImportModal();
        }
      }
    });

    updateTopbarSearchContext(appState.currentSection);
  }

  window.MirmidownApp = {
    navigate,
    activatePlayerView,
    returnToDetailContext,
    openMovieDetail,
    openSeriesDetail,
    showToast,
    syncFavoriteAcrossDOM,
  };

  document.addEventListener("DOMContentLoaded", () => {
    bindShellEvents();
    window.MirmidownPlayer.init();
    runStartupWithSplash();
  });
})();
