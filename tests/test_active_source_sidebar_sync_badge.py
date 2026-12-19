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
    "app/desktop/win32_host.py": "8788505AE9F592517D425161BBB38D3578AABCBE5D0759F5177E880EB877249B",
    "app/services/playback_service.py": "A2D3E275884403A674374AF999FE9F9E6F8BAAC13821D3805203799997EC98DB",
    "app/core/security.py": "E0F8E226EB8BD7A771BD0F02E8881358BEEC1BFEB62E61B3331902F4F65BA59D",
    "app/utils/ram_watchdog.py": "4B5F5754AECABFF863D5E900070748A4A48CABA0E4114F785AFB5B3AF76F9423",
    "app/core/config.py": "615B6687CB07433E003704FA899F7C2784C059EEEE489A93E7AC6E945E95D0E9",
    "app/services/download_service.py": "DC489FC6A674B35DFFFD53B8BE337EE94DC14E9E9F30D359925B286D689CBEBC",
    "app/desktop/api_bridge.py": "2EBB75365C06B5A3F72FCB10B7EE0A15DE127957F43C42D7FC589EDA110ABE8E",
}


def test_shielded_python_files_and_sidebar_badge_css() -> None:
    root = Path(__file__).resolve().parents[1]

    # 1) Blindagem integral dos 8 arquivos Python protegidos
    for rel, expected_sha in SHIELDED_PYTHON_HASHES.items():
        actual_sha = hashlib.sha256((root / rel).read_bytes()).hexdigest().upper()
        assert actual_sha == expected_sha, f"Arquivo blindado modificado: {rel}"

    # 2) Regras CSS do selo lateral sincronizado (ambar syncing, vermelho error, nowrap, reduced-motion)
    css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    assert ".asc-pill.is-syncing" in css
    assert ".asc-pill.is-error" in css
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
        const header = card?.querySelector(".asc-header");
        const pill = document.getElementById("asc-status-pill");
        const txt = document.getElementById("asc-status-text");
        const name = document.getElementById("asc-name");
        const metrics = document.getElementById("asc-metrics");
        const pillRect = pill ? pill.getBoundingClientRect() : null;
        const headerRect = header ? header.getBoundingClientRect() : null;
        const cardRect = card ? card.getBoundingClientRect() : null;
        const pillStyle = pill ? getComputedStyle(pill) : null;
        return {
          text: txt ? txt.textContent.trim() : null,
          className: pill ? pill.className : null,
          name: name ? name.textContent.trim() : null,
          metrics: metrics ? metrics.textContent.trim() : null,
          whiteSpace: pillStyle ? pillStyle.whiteSpace : null,
          pillHeight: pillRect ? Math.round(pillRect.height * 10) / 10 : null,
          pillRight: pillRect ? Math.round(pillRect.right * 10) / 10 : null,
          headerRight: headerRect ? Math.round(headerRect.right * 10) / 10 : null,
          headerHeight: headerRect ? Math.round(headerRect.height * 10) / 10 : null,
          cardHeight: cardRect ? Math.round(cardRect.height * 10) / 10 : null,
        };
      }

      window.addEventListener("load", async () => {
        try {
          await new Promise((r) => setTimeout(r, 200));

          // Cenario 0: Estado inicial ONLINE na fonte #1
          const s0_initial = readSidebarState();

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

          // Cenario 4: Troca fonte ativa para #2 clicando Play -> SINCRONIZANDO imediato -> falha -> ERRO (nunca ONLINE)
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

          // Cenario 5: Fonte #1 volta ativa ONLINE enquanto uma fonte NAO-ATIVA (#3) esta sincronizando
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

          // Cenario 6: Sem fonte ativa -> INATIVA
          window.__mockSources = [];
          window.__mockSyncState = { running: false };
          await window.MirmidownApp.navigate("lists");
          await new Promise((r) => setTimeout(r, 150));
          const s6_no_active = readSidebarState();

          const out = document.createElement("pre");
          out.id = "edge-result";
          out.textContent = JSON.stringify({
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

        # 0) Inicial ONLINE
        s0 = data["s0_initial"]
        assert s0["text"] == "ONLINE"
        assert "online" in s0["className"]
        assert s0["name"] == "Lista BR Principal"

        # 1) Clicou Play na fonte ativa -> tabela + card lateral ambos em SINCRONIZANDO + estabilidade visual
        assert data["row1BadgeSyncing"] == "Sincronizando"
        s1 = data["s1_syncing_on_lists"]
        assert s1["text"] == "SINCRONIZANDO"
        assert "is-syncing" in s1["className"]
        assert "online" not in s1["className"]
        assert s1["whiteSpace"] == "nowrap"
        assert s1["pillHeight"] <= 22.0
        assert s1["pillRight"] <= s1["headerRight"] + 1.0, f"Selo vazou a direita: {s1}"
        assert abs(s1["headerHeight"] - s0["headerHeight"]) <= 1.0, f"Cabecalho mudou altura: {s0} vs {s1}"
        assert abs(s1["cardHeight"] - s0["cardHeight"]) <= 1.0, f"Card mudou altura: {s0} vs {s1}"

        # 2) Troca para outra aba (Inicio) mantem SINCRONIZANDO
        s2 = data["s2_syncing_on_home"]
        assert s2["text"] == "SINCRONIZANDO"
        assert "is-syncing" in s2["className"]

        # 3) Ao concluir OK volta para ONLINE e atualiza contagem de itens
        s3 = data["s3_after_ok"]
        assert s3["text"] == "ONLINE"
        assert "online" in s3["className"]
        assert "is-syncing" not in s3["className"]
        assert "54.321" in s3["metrics"]

        # 4) Trocar para fonte #2 -> SINCRONIZANDO imediato -> erro -> ERRO (jamais falso ONLINE)
        s4a = data["s4a_switched_syncing"]
        assert s4a["name"] == "Lista Secundaria"
        assert s4a["text"] == "SINCRONIZANDO"
        assert "is-syncing" in s4a["className"]

        s4b = data["s4b_after_error"]
        assert s4b["name"] == "Lista Secundaria"
        assert s4b["text"] == "ERRO"
        assert "is-error" in s4b["className"]
        assert "online" not in s4b["className"]

        # 5) Sincronizar fonte NAO-ATIVA (#3) NAO altera o selo ONLINE da fonte ativa (#1)
        assert data["row3Badge"] == "Sincronizando"
        s5 = data["s5_non_active_sync"]
        assert s5["name"] == "Lista BR Principal"
        assert s5["text"] == "ONLINE"
        assert "online" in s5["className"]
        assert "is-syncing" not in s5["className"]

        # 6) Sem fonte ativa -> INATIVA
        s6 = data["s6_no_active"]
        assert s6["text"] == "INATIVA"
        assert "offline" in s6["className"]
        assert s6["name"] == "Nenhuma fonte ativa"
