"""Testes de sincronizacao do selo de status do card FONTE ATIVA (sidebar) com o estado real da aba Listas."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path


SHIELDED_PYTHON_HASHES = {
    "app/main.py": "3C1FCC25C7CB9242FDDE08907A37612EC74F4711FD8B848FCC8E4BD0542C7403",
    "app/desktop/win32_host.py": "CD7920602C7279D3AB9164644136E43FDE8C474D89CF138F00A3A796DDEF248D",
    "app/services/playback_service.py": "A2D3E275884403A674374AF999FE9F9E6F8BAAC13821D3805203799997EC98DB",
    "app/core/security.py": "E0F8E226EB8BD7A771BD0F02E8881358BEEC1BFEB62E61B3331902F4F65BA59D",
    "app/utils/ram_watchdog.py": "4B5F5754AECABFF863D5E900070748A4A48CABA0E4114F785AFB5B3AF76F9423",
    "app/core/config.py": "449E67AC0F7C87BC6792DFB134A87E49F5C3FB17DEB6075FF06DC5A3D78A3871",
    "app/services/download_service.py": "DC489FC6A674B35DFFFD53B8BE337EE94DC14E9E9F30D359925B286D689CBEBC",
    "app/desktop/api_bridge.py": "39E9109A8D85FDAF0DE200B48D725DA464E8A7B7ECDE416DEFB4DB7DEE2E234A",
}


def test_shielded_python_files_and_sidebar_badge_css() -> None:
    root = Path(__file__).resolve().parents[1]

    # 1) Blindagem integral dos 8 arquivos Python protegidos
    for rel, expected_sha in SHIELDED_PYTHON_HASHES.items():
        actual_sha = hashlib.sha256((root / rel).read_bytes()).hexdigest().upper()
        assert actual_sha == expected_sha, f"Arquivo blindado modificado: {rel}"

    # 2) Regras CSS do indicador minimalista lateral (sem caixa/borda, verde estatico, vermelho estatico, ambar pulsing, reduced-motion)
    css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    html = (root / "web" / "index.html").read_text(encoding="utf-8")
    assert "FONTE ATIVA" not in html
    assert 'id="asc-name"' not in html
    assert 'id="asc-metrics"' not in html
    assert ".asc-status.online" in css
    assert ".asc-status.offline" in css
    assert ".asc-status.is-syncing" in css
    assert "@keyframes ascDotPulse" in css
    assert "prefers-reduced-motion: reduce" in css
    assert "white-space: nowrap;" in css

    # 3) Fonte unica de verdade no app.js
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")
    assert "function updateActiveSourceSidebarBadge()" in app_js
    assert "function resolveActiveSourceForSidebar()" in app_js


def test_active_source_sidebar_badge_sync_lifecycle_in_real_edge() -> None:
    root = Path(__file__).resolve().parents[1]
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    if edge_bin is None:
        return

    html_raw = (root / "web" / "index.html").read_text(encoding="utf-8")
    theme_css = (root / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    comp_css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    icons_js = (root / "web" / "js" / "icons.js").read_text(encoding="utf-8")
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")

    mock_script = r"""
    <script>
      window.__mockSources = [
        {
          id: 1,
          name: "Lista BR Principal",
          preferred_name: "Lista BR Principal",
          technical_profile: "xtream.br.example:8080",
          server: "xtream.br.example:8080",
          source_type: "xtream",
          country_code: "BR",
          is_brazilian: true,
          is_active: true,
          last_status: "ok",
          item_count: 12000,
          live_count: 4000,
          movie_count: 6000,
          series_count: 2000,
          active_connections: 0,
          max_connections: 2,
        },
        {
          id: 2,
          name: "Lista Secundaria",
          preferred_name: "Lista Secundaria",
          technical_profile: "xtream2.example:8080",
          server: "xtream2.example:8080",
          source_type: "xtream",
          country_code: "BR",
          is_brazilian: true,
          is_active: false,
          last_status: "ok",
          item_count: 100,
          live_count: 50,
          movie_count: 30,
          series_count: 20,
          active_connections: 0,
          max_connections: 1,
        },
        {
          id: 3,
          name: "Lista Terceira",
          preferred_name: "Lista Terceira",
          technical_profile: "xtream3.example:8080",
          server: "xtream3.example:8080",
          source_type: "xtream",
          country_code: "US",
          is_brazilian: false,
          is_active: false,
          last_status: "ok",
          item_count: 500,
          live_count: 200,
          movie_count: 200,
          series_count: 100,
          active_connections: 0,
          max_connections: 1,
        },
      ];
      window.__mockSyncState = { running: false, ok: true, source_id: null };
      window.__mockRevision = 1;

      window.MirmidownPlayer = {
        init() {},
        isActive() { return false; },
        closePlayer: async () => {},
        openItem() {},
        openLocalFile() {},
      };

      window.MirmidownApi = {
        ready: Promise.resolve(),
        get_bootstrap: async () => {
          const cloned = window.__mockSources.map((s) => ({ ...s }));
          const active = cloned.find((s) => s.is_active) || null;
          return {
            revision: window.__mockRevision,
            sources: cloned,
            active_source: active,
            has_active_source: Boolean(active),
            sync_state: { ...window.__mockSyncState },
            batch_state: { running: false },
            downloads_active_count: 0,
          };
        },
        list_sources: async () => window.__mockSources.map((s) => ({ ...s })),
        get_sync_status: async () => ({ ...window.__mockSyncState }),
        get_batch_import_status: async () => ({ running: false }),
        get_playlist_analysis_status: async () => ({ running: false }),
        get_boot_preload_status: async () => ({ ready: true, done: true, progress: 100, has_sources: true }),
        start_boot_preload: async () => ({ ok: true }),
        get_preloaded_catalog_bundle: async () => null,
        demote_thumbnails: async () => ({ ok: true }),
        get_home_data: async () => ({
          active_source: window.__mockSources.find((s) => s.is_active) || null,
          counts: { live: 4000, movie: 6000, series: 2000 },
          continue_watching: [],
          favorites: [],
          live_preview: [],
          movies_preview: [],
          series_preview: [],
        }),
        get_download_status_map: async () => ({ active_count: 0, has_active: false, by_item_id: {}, by_url: {}, by_title: {} }),
        search_global: async (q) => {
          window.__lastSearchQuery = String(q || "");
          return { live: [], movie: [], series: [] };
        },
        activate_and_sync_source: async (sid) => {
          const targetId = Number(sid);
          window.__mockSources.forEach((s) => { s.is_active = Number(s.id) === targetId; });
          window.__mockSyncState = {
            running: true,
            source_id: targetId,
            message: "Sincronizando catálogo em segundo plano...",
          };
          return { ok: true, started: true, source_id: targetId };
        },
      };
    </script>
    """

    test_driver = r"""
    <script>
      function readSidebarState() {
        const card = document.getElementById("active-source-card");
        const pill = document.getElementById("asc-status-pill");
        const txt = document.getElementById("asc-status-text");
        const dot = pill?.querySelector(".asc-dot") || null;
        const cardStyle = card ? getComputedStyle(card) : null;
        const pillStyle = pill ? getComputedStyle(pill) : null;
        const dotStyle = dot ? getComputedStyle(dot) : null;
        const cardRect = card ? card.getBoundingClientRect() : null;
        return {
          text: txt ? txt.textContent.trim() : null,
          className: pill ? pill.className : null,
          whiteSpace: pillStyle ? pillStyle.whiteSpace : null,
          cardBg: cardStyle ? cardStyle.backgroundColor : null,
          cardBorder: cardStyle ? cardStyle.borderTopWidth : null,
          pillBg: pillStyle ? pillStyle.backgroundColor : null,
          pillBorder: pillStyle ? pillStyle.borderTopWidth : null,
          dotAnim: dotStyle ? dotStyle.animationName : null,
          dotColor: dotStyle ? dotStyle.backgroundColor : null,
          dotShadow: dotStyle ? dotStyle.boxShadow : null,
          cardHeight: cardRect ? Math.round(cardRect.height * 10) / 10 : null,
        };
      }

      window.addEventListener("load", async () => {
        try {
          await new Promise((r) => setTimeout(r, 200));

          // Cenario 0: Estado inicial Online na fonte #1 + valida barra de busca centralizada e layout sem bordas duras
          const s0_initial = readSidebarState();

          const topbarEl = document.getElementById("topbar");
          const formEl = document.getElementById("global-search-form");
          const inputEl = document.getElementById("global-search-input");
          const sidebarEl = document.getElementById("sidebar");
          const shellEl = document.getElementById("app-shell");
          const tbRect = topbarEl.getBoundingClientRect();
          const fmRect = formEl.getBoundingClientRect();
          const tbCenter = tbRect.left + tbRect.width / 2;
          const fmCenter = fmRect.left + fmRect.width / 2;
          const searchMetrics = {
            hasSubmitBtn: Boolean(formEl.querySelector('button[type="submit"]')),
            placeholder: inputEl.getAttribute("placeholder"),
            formWidth: Math.round(fmRect.width),
            topbarWidth: Math.round(tbRect.width),
            centerDelta: Math.abs(Math.round(fmCenter - tbCenter)),
          };
          const layoutBorders = {
            shellTop: getComputedStyle(shellEl).borderTopWidth,
            sidebarRight: getComputedStyle(sidebarEl).borderRightWidth,
            topbarBottom: getComputedStyle(topbarEl).borderBottomWidth,
          };

          // Verifica submissao da busca via Enter (sem botao lateral)
          inputEl.value = "Globo";
          formEl.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
          await new Promise((r) => setTimeout(r, 120));
          const searchedQuery = window.__lastSearchQuery || null;
          inputEl.value = "";

          // Verifica ausencia de bordas duras em .cat-sidebar e .live-card
          const tmpCat = document.createElement("div");
          tmpCat.className = "cat-sidebar";
          const tmpLive = document.createElement("div");
          tmpLive.className = "media-card live-card";
          document.body.appendChild(tmpCat);
          document.body.appendChild(tmpLive);
          const surfaceBorders = {
            catSidebarTop: getComputedStyle(tmpCat).borderTopWidth,
            liveCardTop: getComputedStyle(tmpLive).borderTopWidth,
          };
          tmpCat.remove();
          tmpLive.remove();

          // Verifica overlay transparente do player preservado (sidebar e topbar opacos #0B0712)
          document.documentElement.classList.add("player-active");
          document.body.classList.add("player-active");
          const playerOverlayCheck = {
            bodyBg: getComputedStyle(document.body).backgroundColor,
            sidebarBg: getComputedStyle(sidebarEl).backgroundColor,
            topbarBg: getComputedStyle(topbarEl).backgroundColor,
          };
          document.documentElement.classList.remove("player-active");
          document.body.classList.remove("player-active");

          // Cenario 1: Navega para Listas e inicia sync na fonte ativa (#1)
          await window.MirmidownApp.navigate("lists");
          await new Promise((r) => setTimeout(r, 150));

          const playBtn1 = document.querySelector('[data-play-src="1"]');
          playBtn1.click();
          await new Promise((r) => setTimeout(r, 120));

          const row1BadgeSyncing = document.querySelector('tr[data-src-row="1"] .status-badge')?.textContent.trim() || null;
          const s1_syncing_on_lists = readSidebarState();

          // Cenario 2: Troca para outra aba (Inicio) enquanto a sincronizacao continua ativa
          await window.MirmidownApp.navigate("home");
          await new Promise((r) => setTimeout(r, 120));
          const s2_syncing_on_home = readSidebarState();

          // Cenario 3: Sincronizacao conclui com sucesso (54.321 itens)
          window.__mockRevision = 2;
          window.__mockSources[0].item_count = 54321;
          window.__mockSources[0].last_status = "ok";
          window.__mockSyncState = {
            running: false,
            ok: true,
            source_id: 1,
            item_count: 54321,
            revision: 2,
            message: "Sincronizado (54.321 itens).",
          };
          await new Promise((r) => setTimeout(r, 650));
          const s3_after_ok = readSidebarState();

          // Cenario 4: Troca fonte ativa para #2 clicando Play -> Sincronizando imediato -> falha -> Offline (nunca Online)
          await window.MirmidownApp.navigate("lists");
          await new Promise((r) => setTimeout(r, 120));
          const playBtn2 = document.querySelector('[data-play-src="2"]');
          playBtn2.click();
          await new Promise((r) => setTimeout(r, 120));
          const s4a_switched_syncing = readSidebarState();

          window.__mockSources[1].last_status = "error";
          window.__mockSyncState = {
            running: false,
            ok: false,
            source_id: 2,
            message: "HTTP 401 Unauthorized",
          };
          await new Promise((r) => setTimeout(r, 650));
          const s4b_after_error = readSidebarState();

          // Cenario 5: Fonte #1 volta ativa Online enquanto uma fonte NAO-ATIVA (#3) esta sincronizando
          window.__mockSources[0].is_active = true;
          window.__mockSources[0].last_status = "ok";
          window.__mockSources[1].is_active = false;
          window.__mockSources[2].is_active = false;
          window.__mockSyncState = {
            running: true,
            source_id: 3,
            message: "Sincronizando fonte secundaria #3...",
          };
          await window.MirmidownApp.navigate("lists");
          await new Promise((r) => setTimeout(r, 150));
          const row3Badge = document.querySelector('tr[data-src-row="3"] .status-badge')?.textContent.trim() || null;
          const s5_non_active_sync = readSidebarState();

          // Para polling do cenario 5 antes do cenario 6
          window.__mockSyncState = { running: false, ok: true, source_id: 3 };
          await new Promise((r) => setTimeout(r, 550));

          // Cenario 6: Sem fonte ativa -> Offline
          window.__mockSources = [];
          window.__mockSyncState = { running: false };
          await window.MirmidownApp.navigate("lists");
          await new Promise((r) => setTimeout(r, 150));
          const s6_no_active = readSidebarState();

          const out = document.createElement("pre");
          out.id = "edge-result";
          out.textContent = JSON.stringify({
            hasAscName: Boolean(document.getElementById("asc-name")),
            hasAscMetrics: Boolean(document.getElementById("asc-metrics")),
            searchMetrics,
            searchedQuery,
            layoutBorders,
            surfaceBorders,
            playerOverlayCheck,
            s0_initial,
            row1BadgeSyncing,
            s1_syncing_on_lists,
            s2_syncing_on_home,
            s3_after_ok,
            s4a_switched_syncing,
            s4b_after_error,
            row3Badge,
            s5_non_active_sync,
            s6_no_active,
          });
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "edge-result";
          out.textContent = JSON.stringify({ error: String(err && err.stack ? err.stack : err) });
          document.body.appendChild(out);
        }
      });
    </script>
    """

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html_raw)
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{comp_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)
    inlined = inlined.replace(
        "</body>",
        f"{mock_script}<script>{icons_js}</script><script>{app_js}</script>{test_driver}</body>",
    )

    with tempfile.TemporaryDirectory(prefix="mirmidown_edge_sidebar_sync_") as td:
        html_file = Path(td) / "test_sidebar_sync.html"
        html_file.write_text(inlined, encoding="utf-8")
        proc = subprocess.run(
            [
                str(edge_bin),
                "--headless",
                "--disable-gpu",
                "--no-sandbox",
                f"--user-data-dir={Path(td) / 'edge_profile'}",
                "--window-size=1360,820",
                "--virtual-time-budget=12000",
                "--dump-dom",
                html_file.as_uri(),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=35,
            check=False,
        )
        m = re.search(r'<pre id="edge-result">(.*?)</pre>', proc.stdout, flags=re.S)
        assert m, f"Edge nao produziu #edge-result. stderr={proc.stderr[:400]}"
        data = json.loads(m.group(1).replace("&quot;", '"').replace("&amp;", "&"))
        assert "error" not in data, f"Erro JS no Edge: {data.get('error')}"

        # Indicador minimalista sem caixa/borda/nome/contagem
        assert data["hasAscName"] is False
        assert data["hasAscMetrics"] is False

        # Barra de busca centralizada e sem botao lateral roxo + Enter submete busca
        sm = data["searchMetrics"]
        assert sm["hasSubmitBtn"] is False
        assert sm["placeholder"] == "Buscar"
        assert sm["formWidth"] < sm["topbarWidth"] - 100
        assert sm["centerDelta"] <= 2, f"Busca nao esta centralizada: {sm}"
        assert data["searchedQuery"] == "Globo"

        # Sem linhas duras de separacao (1px solid) em shell/sidebar/topbar/categorias/cards ao vivo
        assert data["layoutBorders"] == {"shellTop": "0px", "sidebarRight": "0px", "topbarBottom": "0px"}
        assert data["surfaceBorders"] == {"catSidebarTop": "0px", "liveCardTop": "0px"}

        # Overlay transparente do player preservado: sidebar e topbar opacos (#0B0712) enquanto body e transparente
        assert data["playerOverlayCheck"] == {
            "bodyBg": "rgba(0, 0, 0, 0)",
            "sidebarBg": "rgb(11, 7, 18)",
            "topbarBg": "rgb(11, 7, 18)",
        }

        # 0) Inicial Online (sem caixa, sem borda, brilho verde estatico)
        s0 = data["s0_initial"]
        assert s0["text"] == "Online"
        assert "online" in s0["className"]
        assert s0["cardBg"] == "rgba(0, 0, 0, 0)"
        assert s0["cardBorder"] == "0px"
        assert s0["pillBg"] == "rgba(0, 0, 0, 0)"
        assert s0["pillBorder"] == "0px"
        assert s0["dotAnim"] == "none"
        assert s0["dotShadow"] != "none"

        # 1) Clicou Play na fonte ativa -> tabela + indicador lateral ambos em Sincronizando (pulso suave) + altura estavel
        assert data["row1BadgeSyncing"] == "Sincronizando"
        s1 = data["s1_syncing_on_lists"]
        assert s1["text"] == "Sincronizando"
        assert "is-syncing" in s1["className"]
        assert "online" not in s1["className"]
        assert s1["whiteSpace"] == "nowrap"
        assert s1["dotAnim"] == "ascDotPulse"
        assert abs(s1["cardHeight"] - s0["cardHeight"]) <= 1.0, f"Indicador mudou altura: {s0} vs {s1}"

        # 2) Troca para outra aba (Inicio) mantem Sincronizando
        s2 = data["s2_syncing_on_home"]
        assert s2["text"] == "Sincronizando"
        assert "is-syncing" in s2["className"]

        # 3) Ao concluir OK volta para Online (sem animacao)
        s3 = data["s3_after_ok"]
        assert s3["text"] == "Online"
        assert "online" in s3["className"]
        assert "is-syncing" not in s3["className"]
        assert s3["dotAnim"] == "none"

        # 4) Trocar para fonte #2 -> Sincronizando imediato -> erro -> Offline vermelho estatico (jamais falso Online)
        s4a = data["s4a_switched_syncing"]
        assert s4a["text"] == "Sincronizando"
        assert "is-syncing" in s4a["className"]

        s4b = data["s4b_after_error"]
        assert s4b["text"] == "Offline"
        assert "offline" in s4b["className"]
        assert "online" not in s4b["className"]
        assert s4b["dotAnim"] == "none"

        # 5) Sincronizar fonte NAO-ATIVA (#3) NAO altera o status Online da fonte ativa (#1)
        assert data["row3Badge"] == "Sincronizando"
        s5 = data["s5_non_active_sync"]
        assert s5["text"] == "Online"
        assert "online" in s5["className"]
        assert "is-syncing" not in s5["className"]

        # 6) Sem fonte ativa -> Offline estatico
        s6 = data["s6_no_active"]
        assert s6["text"] == "Offline"
        assert "offline" in s6["className"]
        assert s6["dotAnim"] == "none"
