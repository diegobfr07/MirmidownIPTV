"""Testes da reordenacao da aba Configuracoes (Preferencias no topo, Fontes embaixo) e recolhimento Top 15 + filtros."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


def test_settings_preferences_before_sources_contracts_and_shielding() -> None:
    root = Path(__file__).resolve().parents[1]
    html = (root / "web" / "index.html").read_text(encoding="utf-8")
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")
    css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # 1. Sidebar na ordem oficial e zero "Minha lista" visivel
    assert "Minha lista" not in html
    assert "Minha lista" not in app_js.replace("// Marca apenas Minha lista", "").replace("VIEW: MINHA LISTA", "")
    assert 'data-section="my_list"' in html
    assert '<span>Favoritos</span>' in html
    assert 'data-section="lists"' in html
    assert '<span>Listas</span>' in html

    # 2. Aba Listas contem Gerenciamento de Fontes IPTV; aba Configuracoes contem Preferencias + Downloads VOD (sem tabela de fontes)
    lists_idx = app_js.index("async function renderListsView()")
    settings_idx = app_js.index("async function renderSettingsView()")
    settings_end = app_js.index("function openRenameSourceModal(", settings_idx)
    lists_body = app_js[lists_idx:settings_idx]
    settings_body = app_js[settings_idx:settings_end]

    assert 'id="settings-sources-card"' in lists_body
    assert 'id="settings-sources-tbody"' in lists_body
    assert 'id="settings-sources-card"' not in settings_body
    assert 'id="settings-sources-tbody"' not in settings_body

    pref_pos = settings_body.index("Preferências do Player (libmpv) e Armazenamento")
    hwdec_pos = settings_body.index('id="pref-hwdec"')
    dl_card_pos = settings_body.index('id="settings-downloads-card"')
    dl_conc_pos = settings_body.index('id="dl-max-concurrent"')
    assert pref_pos < hwdec_pos < dl_card_pos < dl_conc_pos

    # 3. Todos os controles de preferencias (Configuracoes) e acoes da tabela (Listas) preservados
    for req_id in (
        'id="pref-hwdec"',
        'id="pref-aspect"',
        'id="pref-reconnect"',
        'id="pref-cache"',
        'id="pref-ts-enabled"',
        'id="pref-ts-duration"',
        'id="pref-dl-dir"',
        'id="pref-clear-thumbs"',
        'id="pref-save-btn"',
        'id="settings-downloads-card"',
        'id="dl-max-concurrent"',
        'id="dl-speed-limit"',
    ):
        assert req_id in settings_body, f"Elemento esperado ausente em Configuracoes: {req_id}"

    for req_id in (
        'id="btn-import-file"',
        'id="btn-paste-text"',
        'id="btn-add-source"',
        'id="btn-analyze-sources"',
        'id="btn-export-valid"',
        'id="btn-clean-errors"',
        'id="sources-filter-bar"',
        'id="settings-sources-footer"',
    ):
        assert req_id in lists_body, f"Elemento esperado ausente em Listas: {req_id}"
    assert 'id="sources-filter-search"' not in lists_body

    # 4. Filtros rapidos e limite padrao de 15 maiores listas
    assert "SETTINGS_SOURCES_COLLAPSED_LIMIT = 15" in app_js
    assert "sourcesExpanded: false" in app_js
    assert 'data-src-filter="all"' in lists_body
    assert 'data-src-filter="br"' in lists_body
    assert 'data-src-filter="large"' in lists_body
    assert 'data-src-filter="valid"' in lists_body
    assert "btn-toggle-sources-expand" in app_js
    assert "source-row-active" in app_js
    assert ".settings-sources-card" in css
    assert "margin-top: 20px;" in css
    assert ".sources-expand-btn" in css
    assert ".data-table tbody tr.source-row-active" in css
    assert "rgba(139, 92, 246, 0.12)" in css
    assert "inset 3px 0 0 #8B5CF6" in css

    # 5. Zero emojis Unicode
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(html) is None
    assert emoji_re.search(app_js) is None
    assert emoji_re.search(css) is None

    # 6. Blindagem absoluta dos 7 arquivos Python protegidos
    expected_shielded = {
        "app/main.py": "3C1FCC25C7CB9242FDDE08907A37612EC74F4711FD8B848FCC8E4BD0542C7403",
        "app/desktop/win32_host.py": "CD7920602C7279D3AB9164644136E43FDE8C474D89CF138F00A3A796DDEF248D",
        "app/services/playback_service.py": "A2D3E275884403A674374AF999FE9F9E6F8BAAC13821D3805203799997EC98DB",
        "app/core/security.py": "E0F8E226EB8BD7A771BD0F02E8881358BEEC1BFEB62E61B3331902F4F65BA59D",
        "app/utils/ram_watchdog.py": "4B5F5754AECABFF863D5E900070748A4A48CABA0E4114F785AFB5B3AF76F9423",
        "app/desktop/api_bridge.py": "39E9109A8D85FDAF0DE200B48D725DA464E8A7B7ECDE416DEFB4DB7DEE2E234A",
        "app/services/download_service.py": "DC489FC6A674B35DFFFD53B8BE337EE94DC14E9E9F30D359925B286D689CBEBC",
    }
    for rel, sha in expected_shielded.items():
        actual = hashlib.sha256((root / rel).read_bytes()).hexdigest().upper()
        assert actual == sha, f"Arquivo blindado modificado: {rel}"


def test_settings_top15_collapse_active_promotion_expand_and_filters_in_real_blink() -> None:
    """Executa web/js/app.js real no Microsoft Edge headless com 60 fontes simuladas validando ordem, Top 15, expand/collapse e filtros."""
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    if edge_bin is None:
        return

    root = Path(__file__).resolve().parents[1]
    html_raw = (root / "web" / "index.html").read_text(encoding="utf-8")
    theme_css = (root / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    comp_css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    icons_js = (root / "web" / "js" / "icons.js").read_text(encoding="utf-8")
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")

    # Constrói 60 fontes: 25 BR (itens 85000..13000), 25 INTL (itens 12000..1000, com a fonte ATIVA no #40), 10 UNKNOWN/error
    mock_sources = []
    for i in range(1, 26):
        mock_sources.append(
            {
                "id": i,
                "name": f"Lista BR {i}",
                "custom_nickname": f"Brasil {i}" if i == 1 else "",
                "technical_profile": f"br_user_{i}",
                "server": f"http://br{i}.iptv.local",
                "url_or_path": f"http://br{i}.iptv.local",
                "country_code": "BR",
                "is_brazilian": True,
                "is_active": False,
                "status": "valid",
                "analysis_status": "ok",
                "item_count": 88000 - i * 3000,  # i=1..25 -> 85000..13000 (todos >= 10000!)
                "live_count": 1200,
                "movie_count": 10000,
                "series_count": 2000,
            }
        )
    for j in range(1, 26):
        sid = 25 + j
        is_act = sid == 40
        mock_sources.append(
            {
                "id": sid,
                "name": f"Lista INTL {sid}",
                "custom_nickname": "Servidor Especial 42" if sid == 42 else ("Ativa Fora Top15" if is_act else ""),
                "technical_profile": f"intl_user_{sid}",
                "server": f"http://servidor-especial-{sid}.example",
                "url_or_path": f"http://servidor-especial-{sid}.example",
                "country_code": "US",
                "is_brazilian": False,
                "is_active": is_act,
                "status": "valid",
                "analysis_status": "ok",
                "item_count": 12500 - j * 400,  # alguns >= 10000, outros < 10000
                "live_count": 500,
                "movie_count": 3000,
                "series_count": 500,
            }
        )
    for k in range(1, 11):
        sid = 50 + k
        mock_sources.append(
            {
                "id": sid,
                "name": f"Lista Erro {sid}",
                "custom_nickname": "",
                "technical_profile": f"err_user_{sid}",
                "server": f"http://offline{sid}.example",
                "url_or_path": f"http://offline{sid}.example",
                "country_code": "UNKNOWN",
                "is_brazilian": False,
                "is_active": False,
                "status": "error",
                "analysis_status": "error",
                "item_count": 0,
                "live_count": 0,
                "movie_count": 0,
                "series_count": 0,
            }
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_settings_blink_"))
    try:
        probe_html = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html_raw)
        probe_html = probe_html.replace("</head>", f"<style>{theme_css}\n{comp_css}</style></head>")
        probe_html = re.sub(r'<script\s+src="[^"]+"></script>', "", probe_html)

        mock_bootstrap = f"""
        <script>
          const MOCK_SOURCES = {json.dumps(mock_sources)};
          window.MirmidownPlayer = {{
            init: () => {{}},
            isActive: () => false,
            closePlayer: async () => {{}},
          }};
          window.MirmidownApi = {{
            ready: Promise.resolve(),
            list_sources: async () => MOCK_SOURCES,
            get_settings: async () => ({{
              hwdec: "auto-safe",
              default_aspect_ratio: "auto",
              reconnect_max_attempts: 3,
              cache_secs: 30,
              timeshift_enabled: true,
              timeshift_max_disk_mb: 4096,
              downloads_dir: "C:/Videos",
              mpv_version: "0.42.0",
              db_path: "C:/temp/test.db",
            }}),
            get_sync_status: async () => ({{ running: false }}),
            activate_and_sync_source: async (sid) => {{
              MOCK_SOURCES.forEach((s) => {{ s.is_active = Number(s.id) === Number(sid); }});
              return {{ ok: true, started: true, source_id: sid }};
            }},
            get_batch_import_status: async () => ({{ running: false }}),
            get_playlist_analysis_status: async () => ({{ running: false }}),
            get_home_data: async () => ({{ active_source: MOCK_SOURCES[39], continue_watching: [], favorites: [], featured: null, counts: {{}} }}),
            get_favorites: async () => [],
            get_history: async () => [],
            get_download_settings: async () => ({{ ok: true, max_concurrent: 0, speed_limit_mbs: 0 }}),
            save_download_settings: async (mc, sl) => ({{ ok: true, max_concurrent: mc, speed_limit_mbs: sl }}),
            get_download_status_map: async () => ({{ active_count: 0, has_active: false, by_item_id: {{}}, by_url: {{}}, by_title: {{}} }}),
            get_boot_preload_status: async () => ({{ ready: true, done: true, progress: 100, has_sources: true }}),
            start_boot_preload: async () => ({{ ok: true }}),
            consume_boot_bundle: async () => null,
            demote_thumbnails: async () => ({{ ok: true }}),
          }};
        </script>
        <script>{icons_js}</script>
        <script>{app_js}</script>
        <script>
          window.addEventListener("load", async () => {{
            try {{
              // 1. Verificar ordem exata da sidebar e ausencia de "Minha lista"
              const sidebarLabels = Array.from(document.querySelectorAll(".sidebar-nav .nav-btn")).map((b) =>
                (b.querySelector("span:not(.nav-ico):not(.nav-badge)")?.textContent || "").trim()
              );
              const favBtnIcon = document.querySelector('.sidebar-nav .nav-btn[data-section="my_list"] .nav-ico')?.getAttribute("data-icon") || "";
              await window.MirmidownApp.navigate("my_list");
              const favPageTitle = (document.querySelector("#view-my_list .page-title")?.textContent || "").trim();

              // 2. Navegar para Configuracoes: contem Preferencias + Downloads VOD (sem tabela de fontes)
              await window.MirmidownApp.navigate("settings");
              const prefCard = document.querySelector("#view-settings #settings-preferences-card");
              const dlCard = document.querySelector("#view-settings #settings-downloads-card");
              const settingsHasSourcesTable = Boolean(document.querySelector("#view-settings #settings-sources-card"));
              const prefRect = prefCard.getBoundingClientRect();
              const dlRect = dlCard.getBoundingClientRect();

              // 3. Navegar para nova aba Listas: contem #settings-sources-card, Top 15, fonte ativa #40 em rows[0] e filtros
              await window.MirmidownApp.navigate("lists");
              const listsHasSourcesCard = Boolean(document.querySelector("#view-lists #settings-sources-card"));

              const getRows = () => Array.from(document.querySelectorAll("#view-lists #settings-sources-tbody tr[data-src-row]"));
              const initialRows = getRows();
              const initialFirstId = Number(initialRows[0]?.getAttribute("data-src-row"));
              const initialFirstHasActiveClass = initialRows[0]?.classList.contains("source-row-active") || false;
              const initialSecondId = Number(initialRows[1]?.getAttribute("data-src-row"));
              const initialBtnText = document.getElementById("btn-toggle-sources-expand")?.textContent?.trim() || "";

              // Expandir para todas as 60 -> fonte ativa (#40) DEVE CONTINUAR NA 1a LINHA (rows[0]) com .source-row-active!
              document.getElementById("btn-toggle-sources-expand").click();
              const expandedRows = getRows();
              const expandedRowsCount = expandedRows.length;
              const expandedFirstId = Number(expandedRows[0]?.getAttribute("data-src-row"));
              const expandedFirstHasActiveClass = expandedRows[0]?.classList.contains("source-row-active") || false;
              const expandedBtnText = document.getElementById("btn-toggle-sources-expand")?.textContent?.trim() || "";

              // Clicar em Play na fonte #2 (menos itens que #1) -> sobe IMEDIATAMENTE para rows[0] com .source-row-active!
              const playBtn2 = document.querySelector('[data-play-src="2"]');
              playBtn2.click();
              await Promise.resolve();
              await Promise.resolve();
              await Promise.resolve();
              const afterPlay2Rows = getRows();
              const afterPlay2FirstId = Number(afterPlay2Rows[0]?.getAttribute("data-src-row"));
              const afterPlay2FirstHasClass = afterPlay2Rows[0]?.classList.contains("source-row-active") || false;
              const old40StillActiveClass = Boolean(document.querySelector('tr[data-src-row="40"]')?.classList.contains("source-row-active"));

              // Recolher de volta para 15 -> nova fonte ativa (#2) permanece em rows[0]
              document.getElementById("btn-toggle-sources-expand").click();
              const recollapsedRows = getRows();
              const recollapsedRowsCount = recollapsedRows.length;
              const recollapsedFirstId = Number(recollapsedRows[0]?.getAttribute("data-src-row"));

              // Filtro Brasileiras (BR) -> 25 total, 15 visiveis no modo recolhido, todas BR
              document.querySelector('.source-filter-pill[data-src-filter="br"]').click();
              const brCollapsedRows = getRows();
              const brAllCountryBr = brCollapsedRows.every(r => r.getAttribute("data-country") === "BR");
              const brBtnText = document.getElementById("btn-toggle-sources-expand")?.textContent?.trim() || "";

              // Filtro Listas grandes (>= 10000) -> 25 BR + 6 INTL = 31 -> expande e verifica contagem exata
              document.querySelector('.source-filter-pill[data-src-filter="large"]').click();
              document.getElementById("btn-toggle-sources-expand").click();
              const largeTotalCount = getRows().length;

              // Filtro Validas (exclui as 10 com erro -> 50)
              document.querySelector('.source-filter-pill[data-src-filter="valid"]').click();
              const validTotalCount = getRows().length;

              // Busca textual no filtro "Todas" via barra unificada da topbar
              document.querySelector('.source-filter-pill[data-src-filter="all"]').click();
              const hasDuplicateSearch = Boolean(document.getElementById("sources-filter-search"));
              const searchInput = document.getElementById("global-search-input");
              searchInput.value = "servidor-especial-42";
              searchInput.dispatchEvent(new Event("input", {{ bubbles: true }}));
              const searchRows = getRows();
              const searchMatchId = Number(searchRows[0]?.getAttribute("data-src-row"));
              const searchHasExpandBtn = Boolean(document.getElementById("btn-toggle-sources-expand"));

              const out = document.createElement("pre");
              out.id = "SETTINGS_TEST_RESULT";
              out.textContent = JSON.stringify({{
                sidebarLabels,
                favBtnIcon,
                favPageTitle,
                prefTop: prefRect.top,
                dlTop: dlRect.top,
                settingsHasSourcesTable,
                listsHasSourcesCard,
                hasDuplicateSearch,
                initialCount: initialRows.length,
                initialFirstId,
                initialFirstHasActiveClass,
                initialSecondId,
                initialBtnText,
                expandedRowsCount,
                expandedFirstId,
                expandedFirstHasActiveClass,
                expandedBtnText,
                afterPlay2FirstId,
                afterPlay2FirstHasClass,
                old40StillActiveClass,
                recollapsedRowsCount,
                recollapsedFirstId,
                brCollapsedCount: brCollapsedRows.length,
                brAllCountryBr,
                brBtnText,
                largeTotalCount,
                validTotalCount,
                searchCount: searchRows.length,
                searchMatchId,
                searchHasExpandBtn,
              }});
              document.body.appendChild(out);
            }} catch (err) {{
              const out = document.createElement("pre");
              out.id = "SETTINGS_TEST_ERROR";
              out.textContent = String(err && err.stack ? err.stack : err);
              document.body.appendChild(out);
            }}
          }});
        </script>
        """
        probe_html = probe_html.replace("</body>", mock_bootstrap + "</body>")
        probe_file = tmp_dir / "settings_probe.html"
        probe_file.write_text(probe_html, encoding="utf-8")

        res = subprocess.run(
            [str(edge_bin), "--headless=new", "--disable-gpu", f"--user-data-dir={tmp_dir / 'edge_p'}", "--window-size=1360,900", "--dump-dom", probe_file.as_uri()],
            capture_output=True,
            timeout=25,
        )
        dom = res.stdout.decode("utf-8", errors="replace")
        err_m = re.search(r'<pre id="SETTINGS_TEST_ERROR">(.*?)</pre>', dom, re.S)
        assert not err_m, f"JS runtime error in settings probe:\n{err_m.group(1)}"
        m = re.search(r'<pre id="SETTINGS_TEST_RESULT">(.*?)</pre>', dom, re.S)
        assert m, "SETTINGS_TEST_RESULT not found in headless Edge DOM"
        data = json.loads(m.group(1))

        assert data["sidebarLabels"] == [
            "Início",
            "TV ao vivo",
            "Filmes",
            "Séries",
            "Favoritos",
            "Downloads",
            "Listas",
            "Booster",
            "Configurações",
            "Ajuda",
        ]
        assert data["favBtnIcon"] == "my_list"
        assert data["favPageTitle"] == "Favoritos"
        assert data["prefTop"] < data["dlTop"], f"Preferencias deve ficar acima de Downloads VOD: {data}"
        assert data["settingsHasSourcesTable"] is False
        assert data["listsHasSourcesCard"] is True
        assert data["hasDuplicateSearch"] is False
        assert data["initialCount"] == 15
        assert data["initialFirstId"] == 40  # Fonte ativa fixada em 1o lugar no modo recolhido!
        assert data["initialFirstHasActiveClass"] is True
        assert data["initialSecondId"] == 1  # Maior lista BR logo em seguida!
        assert "60" in data["initialBtnText"] and "45" in data["initialBtnText"]
        assert data["expandedRowsCount"] == 60
        assert data["expandedFirstId"] == 40  # Fonte ativa fixada em 1o lugar TAMBEM no modo expandido!
        assert data["expandedFirstHasActiveClass"] is True
        assert "Recolher" in data["expandedBtnText"] and "15" in data["expandedBtnText"]
        assert data["afterPlay2FirstId"] == 2  # Ao clicar Play em #2, sobe IMEDIATAMENTE para rows[0]!
        assert data["afterPlay2FirstHasClass"] is True
        assert data["old40StillActiveClass"] is False
        assert data["recollapsedRowsCount"] == 15
        assert data["recollapsedFirstId"] == 2
        assert data["brCollapsedCount"] == 15 and data["brAllCountryBr"] is True
        assert "25" in data["brBtnText"] and "10" in data["brBtnText"]
        assert data["largeTotalCount"] == 31
        assert data["validTotalCount"] == 50
        assert data["searchCount"] == 1 and data["searchMatchId"] == 42
        assert data["searchHasExpandBtn"] is False
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
