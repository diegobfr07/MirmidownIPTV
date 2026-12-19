"""Testes das 4 melhorias de UI e busca:
1. Remocao da pilula duplicada em Duracao do Timeshift (Configuracoes).
2. Aba Listas com bandeiras SVG inline (zero emojis) + globo fallback + icones de acao sem borda.
3. Busca inteligente multi-token, fora de ordem e sem diferenciar maiusculas/acentos (backend + frontend).
4. Barra de busca unica contextual por aba na topbar central (sem inputs duplicados).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database, normalize_search_text, sqlite_search_match, tokenize_search_query
from app.desktop.api_bridge import ApiBridge
from app.models.entities import MediaItem, MediaType, SourceProfile, SourceType
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache


def _build_env(tmp_path: Path):
    db_path = tmp_path / "ui_search.db"
    db = Database(db_path)
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    creds = MemoryCredentialStore()
    sm = SourceManager(srepo, mrepo, creds)
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo)
    ic = ImageCache(tmp_path / "img_cache")
    root = Path(__file__).resolve().parents[1]
    paths = AppPaths(
        project_root=root,
        data_dir=tmp_path,
        db_path=db_path,
        log_dir=tmp_path / "logs",
        image_cache_dir=tmp_path / "img_cache",
        timeshift_cache_dir=tmp_path / "ts_cache",
        default_downloads_dir=tmp_path / "downloads",
        assets_dir=root / "assets",
        mpv_dll_dir=root / "libs" / "mpv",
    )
    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=ds,
        image_cache=ic,
        headless_player=True,
    )
    return db, srepo, mrepo, bridge


def test_multitoken_accent_insensitive_search_helpers_and_readonly_sqlite(tmp_path: Path) -> None:
    assert normalize_search_text("Ação & Ficção — Brasília") == "acao & ficcao — brasilia"
    assert tokenize_search_query("  Globo   FHD  ") == ["globo", "fhd"]
    assert sqlite_search_match("Globo Brasília FHD", "globo fhd") == 1
    assert sqlite_search_match("Globo Brasília FHD", "fhd brasilia globo") == 1
    assert sqlite_search_match("Globo Brasília SD", "globo fhd") == 0
    assert sqlite_search_match("Resgate Impossível (2024) Filmes | Ação", "filme acao 2024") == 1

    db, srepo, mrepo, bridge = _build_env(tmp_path)
    try:
        src = srepo.create(
            SourceProfile(
                id=None,
                name="Lista BR",
                source_type=SourceType.M3U_URL,
                url_or_path="http://br.test/playlist.m3u",
                is_active=True,
                last_status="ok",
            )
        )
        mrepo.replace_source_items(
            src.id,
            [
                MediaItem(None, src.id, "Globo Brasilia FHD", MediaType.LIVE, "Canais | Abertos", "http://br.test/1.ts"),
                MediaItem(None, src.id, "Globo EPTV Campinas FHD", MediaType.LIVE, "Canais | Abertos", "http://br.test/2.ts"),
                MediaItem(None, src.id, "Globo SD", MediaType.LIVE, "Canais | Abertos", "http://br.test/3.ts"),
                MediaItem(None, src.id, "SBT FHD", MediaType.LIVE, "Canais | Abertos", "http://br.test/4.ts"),
                MediaItem(None, src.id, "Resgate Impossível (2024)", MediaType.MOVIE, "Filmes | Ação", "http://br.test/m1.mp4"),
                MediaItem(None, src.id, "Comédia Romântica (2024)", MediaType.MOVIE, "Filmes | Comédia", "http://br.test/m2.mp4"),
                MediaItem(None, src.id, "Crônicas de Fogo S01E01", MediaType.SERIES, "Séries | Ação", "http://br.test/s1.mp4", series_title="Crônicas de Fogo", season_number=1, episode_number=1),
                MediaItem(None, src.id, "Crônicas de Fogo S01E02", MediaType.SERIES, "Séries | Ação", "http://br.test/s2.mp4", series_title="Crônicas de Fogo", season_number=1, episode_number=2),
            ],
        )

        # 1. list_items (TV ao vivo): "Globo FHD" e "FHD Globo"
        live_fwd = mrepo.list_items(src.id, MediaType.LIVE, search="Globo FHD")
        live_rev = mrepo.list_items(src.id, MediaType.LIVE, search="fhd globo")
        assert sorted(i.title for i in live_fwd) == ["Globo Brasilia FHD", "Globo EPTV Campinas FHD"]
        assert sorted(i.title for i in live_rev) == ["Globo Brasilia FHD", "Globo EPTV Campinas FHD"]

        # 2. list_items (Filmes): multi-token + sem acento entre titulo e categoria
        mov_hits = mrepo.list_items(src.id, MediaType.MOVIE, search="filme acao 2024")
        assert [i.title for i in mov_hits] == ["Resgate Impossível (2024)"]

        # 3. list_series_summaries (Series): multi-token + sem acento
        ser_hits = mrepo.list_series_summaries(src.id, search="fogo cronicas acao")
        assert [s.series_title for s in ser_hits] == ["Crônicas de Fogo"]

        # 4. search_global e search_global_grouped
        g_flat = mrepo.search_global("globo fhd", source_id=src.id)
        assert sorted(i.title for i in g_flat) == ["Globo Brasilia FHD", "Globo EPTV Campinas FHD"]

        g_grp = bridge.search_global("fogo acao")
        assert len(g_grp["series"]) == 1
        assert g_grp["series"][0]["series_title"] == "Crônicas de Fogo"
        assert g_grp["series"][0]["episode_count"] == 2

        # 5. Conexao somente-leitura tambem registra norm_text e search_match
        with db.readonly_connection() as ro_conn:
            row = ro_conn.execute(
                "SELECT COUNT(*) AS cnt FROM media_items WHERE search_match(title || ' ' || category, ?) = 1",
                ("globo fhd",),
            ).fetchone()
            assert int(row["cnt"]) == 2
            norm_row = ro_conn.execute("SELECT norm_text('Brasília Ação') AS n").fetchone()
            assert norm_row["n"] == "brasilia acao"
    finally:
        bridge.shutdown()
        db.close()


def test_ui_refinements_flags_timeshift_and_unified_contextual_search_in_edge() -> None:
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    assert edge_bin is not None, "Microsoft Edge nao encontrado para validacao headless."

    root = Path(__file__).resolve().parents[1]
    html = (root / "web" / "index.html").read_text(encoding="utf-8")
    theme_css = (root / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    components_css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    icons_js = (root / "web" / "js" / "icons.js").read_text(encoding="utf-8")
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")

    # Zero emojis Unicode em HTML/CSS/JS
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(html) is None
    assert emoji_re.search(components_css) is None
    assert emoji_re.search(app_js) is None

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html)
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{components_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)

    mock_sources = [
        {"id": 1, "name": "Lista Brasil", "technical_profile": "BR Main", "server": "srv-br-01.iptv.test", "country_code": "BR", "is_brazilian": True, "is_active": True, "status": "valid", "item_count": 5000, "live_count": 500, "movie_count": 3000, "series_count": 1500},
        {"id": 2, "name": "Lista USA", "technical_profile": "US Main", "server": "srv-us-02.iptv.test", "country_code": "US", "is_brazilian": False, "is_active": False, "status": "valid", "item_count": 4000, "live_count": 400, "movie_count": 2600, "series_count": 1000},
        {"id": 3, "name": "Lista Portugal", "technical_profile": "PT Main", "server": "srv-pt-03.iptv.test", "country_code": "PT", "is_brazilian": False, "is_active": False, "status": "valid", "item_count": 3000},
        {"id": 4, "name": "Lista Espanha", "technical_profile": "ES Main", "server": "srv-es-04.iptv.test", "country_code": "ES", "is_brazilian": False, "is_active": False, "status": "valid", "item_count": 2500},
        {"id": 5, "name": "Lista Desconhecida", "technical_profile": "Unk 42", "server": "servidor-especial-42.test", "country_code": "UNKNOWN", "is_brazilian": False, "is_active": False, "status": "valid", "item_count": 2000},
        {"id": 6, "name": "Lista Exotica", "technical_profile": "ZZ Main", "server": "srv-zz-06.iptv.test", "country_code": "ZZ", "is_brazilian": False, "is_active": False, "status": "valid", "item_count": 1500},
    ]

    mock_script = f"""
    <script>
      window.__apiCalls = {{ live: [], movies: [], series: [], global: [] }};
      window.__mockSources = {json.dumps(mock_sources, ensure_ascii=False)};
      window.MirmidownPlayer = {{
        init: () => {{}},
        isActive: () => false,
        closePlayer: async () => {{}},
        openItem: async () => {{}},
      }};
      window.MirmidownApi = {{
        consume_boot_bundle: async () => null,
        get_preloaded_catalog_bundle: async () => null,
        demote_thumbnails: async () => ({{ ok: true }}),
        get_bootstrap: async () => ({{
          revision: 1,
          sources: window.__mockSources,
          active_source: window.__mockSources[0],
          sync_state: {{ running: false }},
          batch_state: {{ running: false }},
        }}),
        list_sources: async () => window.__mockSources,
        get_sync_status: async () => ({{ running: false }}),
        get_batch_import_status: async () => ({{ running: false }}),
        get_playlist_analysis_status: async () => ({{ running: false }}),
        get_download_status_map: async () => ({{ active_count: 0, has_active: false, by_item_id: {{}}, by_url: {{}}, by_title: {{}} }}),
        get_download_settings: async () => ({{ ok: true, max_concurrent: 0, speed_limit_mbs: 0 }}),
        get_downloads: async () => ({{ tasks: [], local_files: [], downloads_dir: "C:\\\\Videos" }}),
        get_settings: async () => ({{
          hwdec: "auto-safe",
          default_aspect_ratio: "auto",
          reconnect_max_attempts: 3,
          cache_secs: 30,
          timeshift_enabled: true,
          timeshift_max_disk_mb: 8192,
          timeshift_max_minutes: 120,
          downloads_dir: "C:\\\\Videos",
          mpv_version: "0.42.0",
          db_path: "C:\\\\temp\\\\test.db",
        }}),
        get_home_data: async () => ({{ active_source: window.__mockSources[0], counts: {{ live: 2, movie: 1, series: 0 }}, continue_watching: [], favorites: [], featured: null }}),
        get_categories: async () => [{{ name: "Todas", count: 2 }}],
        get_live_channels: async (cat, search) => {{
          window.__apiCalls.live.push({{ cat, search }});
          return [
            {{ id: 10, source_id: 1, title: "Globo Brasilia FHD", media_type: "live", category: "Abertos", thumb_url: "", is_favorite: false }},
          ];
        }},
        get_movies: async (cat, search) => {{
          window.__apiCalls.movies.push({{ cat, search }});
          return [];
        }},
        get_series: async (cat, search) => {{
          window.__apiCalls.series.push({{ cat, search }});
          return [];
        }},
        get_favorites: async () => [
          {{ id: 21, source_id: 1, title: "Resgate Impossível (2024)", media_type: "movie", category: "Filmes | Ação", thumb_url: "", is_favorite: true }},
          {{ id: 22, source_id: 1, title: "Globo SD", media_type: "live", category: "Canais", thumb_url: "", is_favorite: true }},
        ],
        get_history: async () => [],
        search_global: async (q) => {{
          window.__apiCalls.global.push(q);
          return {{ live: [], movie: [], series: [] }};
        }},
      }};
    </script>
    """

    driver = r"""
    <script>
      window.addEventListener("load", async () => {
        try {
          await new Promise((r) => setTimeout(r, 120));
          const topbar = document.getElementById("topbar");
          const searchInput = document.getElementById("global-search-input");
          const searchForm = document.getElementById("global-search-form");

          // 1. Configuracoes: sem pilula duplicada no Timeshift; pilula do Limite de velocidade mantida
          await window.MirmidownApp.navigate("settings");
          const settingsTopbarHidden = topbar.classList.contains("topbar-hidden");
          const settingsPlaceholder = searchInput.placeholder;
          const hasTsPill = Boolean(document.getElementById("pref-ts-duration-label"));
          const hasTsSlider = Boolean(document.getElementById("pref-ts-duration"));
          const hasTsHint = Boolean(document.getElementById("pref-ts-duration-hint"));
          const hasSpeedPill = Boolean(document.getElementById("dl-speed-limit-label"));
          searchInput.value = "acao global settings";
          searchForm.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
          await new Promise((r) => setTimeout(r, 80));

          // 2. Listas: bandeiras SVG inline + globo fallback + icones sem borda + busca multi-token na topbar
          await window.MirmidownApp.navigate("lists");
          const listsPlaceholder = searchInput.placeholder;
          const hasDuplicateListsSearch = Boolean(document.getElementById("sources-filter-search"));
          const rows = Array.from(document.querySelectorAll("#settings-sources-tbody tr[data-src-row]"));
          const countryBadges = rows.map((tr) => {
            const b = tr.querySelector(".country-badge");
            const svg = b ? b.querySelector("svg") : null;
            return {
              id: Number(tr.getAttribute("data-src-row")),
              cc: b?.getAttribute("data-country-code") || "",
              title: b?.getAttribute("title") || "",
              hasSvg: Boolean(svg),
              isGlobe: Boolean(svg && svg.classList.contains("country-globe-svg")),
              text: (b?.textContent || "").trim(),
            };
          });
          const editBtn = rows[0].querySelector("[data-edit-src]");
          const delBtn = rows[0].querySelector("[data-del-src]");
          const editStyle = getComputedStyle(editBtn);
          const delStyle = getComputedStyle(delBtn);
          const editBorderTop = editStyle.borderTopWidth;
          const editBg = editStyle.backgroundColor;
          const delBorderTop = delStyle.borderTopWidth;
          const delBg = delStyle.backgroundColor;

          // Busca multi-token fora de ordem na topbar dentro de Listas
          searchInput.value = "42 servidor";
          searchInput.dispatchEvent(new Event("input", { bubbles: true }));
          const filteredListsRows = Array.from(document.querySelectorAll("#settings-sources-tbody tr[data-src-row]")).map((tr) =>
            Number(tr.getAttribute("data-src-row"))
          );

          // 3. Placeholders contextuais e ausencia de inputs duplicados em live/movies/series
          const placeholders = {};
          const dupInputs = {};
          for (const sec of ["home", "live", "movies", "series", "my_list", "downloads", "lists", "settings", "help"]) {
            await window.MirmidownApp.navigate(sec);
            placeholders[sec] = searchInput.placeholder;
            if (sec === "live" || sec === "movies" || sec === "series") {
              dupInputs[sec] = Boolean(document.getElementById(`filter-${sec}`));
            }
            if (sec === "lists") {
              dupInputs.lists = Boolean(document.getElementById("sources-filter-search"));
            }
          }

          // 4. Escopo TV ao vivo: Enter chama get_live_channels (NAO search_global)
          const globalCallsBeforeLive = window.__apiCalls.global.length;
          await window.MirmidownApp.navigate("live");
          searchInput.value = "globo fhd";
          searchForm.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
          await new Promise((r) => setTimeout(r, 80));
          const globalCallsAfterLive = window.__apiCalls.global.length;
          const liveLastSearch = window.__apiCalls.live[window.__apiCalls.live.length - 1]?.search || "";

          // Troca de aba limpa o campo de busca para nao deixar filtro escondido
          await window.MirmidownApp.navigate("movies");
          const searchAfterTabSwitch = searchInput.value;

          // 5. Favoritos: filtro multi-token sem acento em tempo real
          await window.MirmidownApp.navigate("my_list");
          searchInput.value = "acao 2024";
          searchInput.dispatchEvent(new Event("input", { bubbles: true }));
          const favCards = Array.from(document.querySelectorAll("#my-list-content .media-card")).map((el) =>
            Number(el.getAttribute("data-item-id"))
          );

          // 6. Ajuda: topbar visivel e Enter dispara busca global
          await window.MirmidownApp.navigate("help");
          const helpTopbarHidden = topbar.classList.contains("topbar-hidden");
          const globalBeforeHelp = window.__apiCalls.global.length;
          searchInput.value = "globo help";
          searchForm.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
          await new Promise((r) => setTimeout(r, 80));
          const globalAfterHelp = window.__apiCalls.global.length;

          const out = document.createElement("pre");
          out.id = "UI_REF_RESULT";
          out.textContent = JSON.stringify({
            settingsTopbarHidden,
            settingsPlaceholder,
            hasTsPill,
            hasTsSlider,
            hasTsHint,
            hasSpeedPill,
            listsPlaceholder,
            hasDuplicateListsSearch,
            countryBadges,
            editBorderTop,
            editBg,
            delBorderTop,
            delBg,
            filteredListsRows,
            placeholders,
            dupInputs,
            globalCallsBeforeLive,
            globalCallsAfterLive,
            liveLastSearch,
            searchAfterTabSwitch,
            favCards,
            helpTopbarHidden,
            globalBeforeHelp,
            globalAfterHelp,
            globalQueries: window.__apiCalls.global,
          });
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "UI_REF_ERROR";
          out.textContent = String(err && err.stack ? err.stack : err);
          document.body.appendChild(out);
        }
      });
    </script>
    """

    inlined = inlined.replace("</body>", f"{mock_script}<script>{icons_js}</script><script>{app_js}</script>{driver}</body>")
    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_ui_ref_"))
    try:
        probe = tmp_dir / "ui_ref.html"
        probe.write_text(inlined, encoding="utf-8")
        proc = subprocess.run(
            [
                str(edge_bin),
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                f"--user-data-dir={tmp_dir / 'edge_p'}",
                "--window-size=1360,820",
                "--virtual-time-budget=5000",
                "--dump-dom",
                probe.as_uri(),
            ],
            capture_output=True,
            timeout=30,
        )
        dom = proc.stdout.decode("utf-8", errors="replace")
        err_m = re.search(r'<pre id="UI_REF_ERROR">(.*?)</pre>', dom, re.S)
        assert not err_m, f"JS error: {err_m.group(1)}"
        m = re.search(r'<pre id="UI_REF_RESULT">(.*?)</pre>', dom, re.S)
        assert m, "UI_REF_RESULT not found"
        data = json.loads(m.group(1))

        # 1. Timeshift sem pilula duplicada; Limite de velocidade mantem pilula
        assert data["settingsTopbarHidden"] is False
        assert data["hasTsPill"] is False
        assert data["hasTsSlider"] is True
        assert data["hasTsHint"] is True
        assert data["hasSpeedPill"] is True

        # 2. Listas: bandeiras SVG inline + globo fallback + icones sem borda
        assert data["hasDuplicateListsSearch"] is False
        by_id = {b["id"]: b for b in data["countryBadges"]}
        for cid, exp_cc, exp_globe in [
            (1, "BR", False),
            (2, "US", False),
            (3, "PT", False),
            (4, "ES", False),
            (5, "UNKNOWN", True),
            (6, "ZZ", True),
        ]:
            assert by_id[cid]["cc"] == exp_cc
            assert by_id[cid]["hasSvg"] is True
            assert by_id[cid]["isGlobe"] is exp_globe
            assert by_id[cid]["text"] == ""
            assert len(by_id[cid]["title"]) > 0

        assert data["editBorderTop"] == "0px"
        assert data["editBg"] == "rgba(0, 0, 0, 0)"
        assert data["delBorderTop"] == "0px"
        assert data["delBg"] == "rgba(0, 0, 0, 0)"
        assert data["filteredListsRows"] == [5]

        # 3. Placeholders contextuais e zero inputs duplicados
        assert data["placeholders"] == {
            "home": "Buscar",
            "live": "Buscar canais...",
            "movies": "Buscar filmes...",
            "series": "Buscar séries...",
            "my_list": "Buscar favoritos...",
            "downloads": "Buscar downloads...",
            "lists": "Buscar listas...",
            "settings": "Buscar",
            "help": "Buscar",
        }
        assert all(v is False for v in data["dupInputs"].values())

        # 4. Escopo TV ao vivo e limpeza ao trocar de aba
        assert data["globalCallsAfterLive"] == data["globalCallsBeforeLive"]
        assert data["liveLastSearch"] == "globo fhd"
        assert data["searchAfterTabSwitch"] == ""

        # 5. Favoritos com filtro multi-token sem acento
        assert data["favCards"] == [21]

        # 6. Ajuda e Configuracoes com topbar visivel + busca global no Enter
        assert data["helpTopbarHidden"] is False
        assert data["globalAfterHelp"] == data["globalBeforeHelp"] + 1
        assert "acao global settings" in data["globalQueries"]
        assert "globo help" in data["globalQueries"]
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
