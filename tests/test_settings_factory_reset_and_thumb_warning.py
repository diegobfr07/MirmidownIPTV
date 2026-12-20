"""Testes do aviso de limpeza de cache de miniaturas e da Restauracao de fabrica em Configuracoes.

Todos os testes usam exclusivamente diretorio/banco temporarios isolados (tmp_path),
sem nunca tocar nos dados reais do usuario.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from app.core.config import AppPaths, DEFAULT_BUFFER_SECS, DEFAULT_TIMESHIFT_MAX_DISK_MB
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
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
    db_path = tmp_path / "factory_reset.db"
    db = Database(db_path)
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    creds = MemoryCredentialStore()
    sm = SourceManager(srepo, mrepo, creds)
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo)
    default_dl = tmp_path / "default_downloads"
    default_dl.mkdir(parents=True, exist_ok=True)
    ds.set_downloads_dir(default_dl)
    img_dir = tmp_path / "img_cache"
    thumbs_dir = tmp_path / "thumbs_cache"
    ts_dir = tmp_path / "ts_cache"
    for d in (img_dir, thumbs_dir, ts_dir):
        d.mkdir(parents=True, exist_ok=True)
    ic = ImageCache(img_dir)
    root = Path(__file__).resolve().parents[1]
    paths = AppPaths(
        project_root=root,
        data_dir=tmp_path,
        db_path=db_path,
        log_dir=tmp_path / "logs",
        image_cache_dir=img_dir,
        timeshift_cache_dir=ts_dir,
        default_downloads_dir=default_dl,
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
    return db, srepo, mrepo, lrepo, ds, bridge, paths


def test_factory_reset_clears_all_data_caches_and_restores_defaults(tmp_path: Path) -> None:
    db, srepo, mrepo, lrepo, ds, bridge, paths = _build_env(tmp_path)
    try:
        # Popula fonte, itens, favorito, historico, download, configuracoes e arquivos de cache
        src = srepo.create(
            SourceProfile(
                id=None,
                name="Lista Teste",
                source_type=SourceType.M3U_URL,
                url_or_path="http://iptv.test/list.m3u",
                is_active=True,
                last_status="ok",
            )
        )
        mrepo.replace_source_items(
            src.id,
            [
                MediaItem(None, src.id, "Canal 1 HD", MediaType.LIVE, "Abertos", "http://iptv.test/live/1.ts"),
                MediaItem(None, src.id, "Filme Teste (2024)", MediaType.MOVIE, "Ação", "http://iptv.test/movie/1.mp4"),
            ],
        )
        items = mrepo.list_items(src.id, MediaType.MOVIE)
        movie = items[0]
        lrepo.toggle_favorite(movie.id)
        lrepo.record_playback(
            movie,
            position_seconds=120.0,
            duration_seconds=3600.0,
        )
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO downloads (media_item_id, title, source_url, destination_path, status) VALUES (?, ?, ?, ?, ?)",
                (movie.id, movie.title, movie.stream_url, str(tmp_path / "custom_dl" / "filme.mp4"), "paused"),
            )

        custom_dl = tmp_path / "custom_dl"
        custom_dl.mkdir(parents=True, exist_ok=True)
        bridge.save_settings({
            "hwdec": "no",
            "default_aspect_ratio": "4:3",
            "reconnect_max_attempts": 7,
            "cache_secs": 60,
            "timeshift_enabled": False,
            "timeshift_max_disk_mb": 2048,
            "timeshift_max_minutes": 30,
            "downloads_dir": str(custom_dl),
        })
        ds.set_max_concurrent(1, persist=True)
        ds.set_speed_limit_mbs(15, persist=True)
        bridge._media_service.set_setting("volume", "42")

        fake_img = paths.image_cache_dir / "cover1.bin"
        fake_thumb = paths.data_dir / "thumbs_cache" / "thumb1.webp"
        fake_ts = paths.timeshift_cache_dir / "ts.bin"
        for fp in (fake_img, fake_thumb, fake_ts):
            fp.write_bytes(b"cachedata")

        # Executa restauracao de fabrica
        res = bridge.factory_reset()
        assert res["ok"] is True

        # Verifica limpeza total dos dados do usuario
        assert srepo.list_all() == []
        assert mrepo.list_items(src.id, MediaType.LIVE) == []
        assert mrepo.list_items(src.id, MediaType.MOVIE) == []
        assert lrepo.list_favorites() == []
        assert lrepo.list_history() == []
        assert ds.list_tasks() == []
        assert not fake_thumb.exists()
        assert not fake_ts.exists()

        # Verifica restauracao dos padroes de fabrica
        st = bridge.get_settings()
        assert st["hwdec"] == "auto-safe"
        assert st["default_aspect_ratio"] == "auto"
        assert st["reconnect_max_attempts"] == 3
        assert st["cache_secs"] == DEFAULT_BUFFER_SECS
        assert st["timeshift_enabled"] is True
        assert st["timeshift_max_disk_mb"] == DEFAULT_TIMESHIFT_MAX_DISK_MB
        assert st["volume"] == 80
        assert Path(st["downloads_dir"]) == paths.default_downloads_dir

        dl_st = ds.get_download_settings()
        assert dl_st["max_concurrent"] == 0
        assert dl_st["speed_limit_mbs"] == 0

        # Home volta ao estado limpo de primeira execucao
        home = bridge.get_home_data()
        assert home["featured"] is None
        assert home["counts"] == {"live": 0, "movie": 0, "series": 0}
    finally:
        bridge.shutdown()
        db.close()


def test_settings_thumb_warning_and_factory_reset_ui_in_edge() -> None:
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

    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(html) is None
    assert emoji_re.search(components_css) is None
    assert emoji_re.search(app_js) is None

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html)
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{components_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)

    mock_script = r"""
    <script>
      window.__resetCalls = { clearThumbs: 0, factoryReset: 0 };
      window.__didReset = false;
      window.MirmidownPlayer = { init: () => {}, isActive: () => false, closePlayer: async () => {}, openItem: async () => {} };
      window.MirmidownApi = {
        consume_boot_bundle: async () => null,
        get_preloaded_catalog_bundle: async () => null,
        demote_thumbnails: async () => ({ ok: true }),
        get_bootstrap: async () => ({
          revision: window.__didReset ? 2 : 1,
          sources: window.__didReset ? [] : [{ id: 1, name: "Lista BR", is_active: true, last_status: "ok", item_count: 500, live_count: 100, movie_count: 250, series_count: 150 }],
          active_source: window.__didReset ? null : { id: 1, name: "Lista BR", is_active: true, last_status: "ok", item_count: 500, live_count: 100, movie_count: 250, series_count: 150 },
          sync_state: { running: false },
          batch_state: { running: false },
        }),
        get_download_status_map: async () => ({ active_count: 0, has_active: false, by_item_id: {}, by_url: {}, by_title: {} }),
        get_download_settings: async () => ({ ok: true, max_concurrent: 0, speed_limit_mbs: 0 }),
        get_settings: async () => ({
          hwdec: "auto-safe",
          default_aspect_ratio: "auto",
          reconnect_max_attempts: 3,
          cache_secs: 30,
          timeshift_enabled: true,
          timeshift_max_disk_mb: 8192,
          timeshift_max_minutes: 120,
          downloads_dir: "C:\\Videos",
          mpv_version: "0.42.0",
          db_path: "C:\\temp\\test.db",
        }),
        get_home_data: async () => ({
          active_source: null,
          counts: { live: 0, movie: 0, series: 0 },
          continue_watching: [],
          favorites: [],
          featured: null,
          live_preview: [],
          movies_preview: [],
          series_preview: [],
        }),
        clear_image_cache: async () => {
          window.__resetCalls.clearThumbs += 1;
          return { ok: true, removed: 15 };
        },
        factory_reset: async () => {
          window.__resetCalls.factoryReset += 1;
          window.__didReset = true;
          return { ok: true, revision: 2, message: "Restauração de fábrica concluída." };
        },
      };
    </script>
    """

    driver = r"""
    <script>
      window.addEventListener("load", async () => {
        try {
          await new Promise((r) => setTimeout(r, 180));
          await window.MirmidownApp.navigate("settings");
          await new Promise((r) => setTimeout(r, 140));

          const prefCard = document.getElementById("settings-preferences-card");
          const maintCard = document.getElementById("settings-factory-reset-card");
          const bufferLabel = document.querySelector('label[for="pref-cache"]')?.textContent?.trim() || "";
          const bufferOptions = Array.from(document.querySelectorAll("#pref-cache option")).map((o) => o.textContent.trim());
          const autoBoostDesc = document.querySelector("#pref-auto-boost-row .booster-toggle-desc")?.textContent?.trim() || "";
          const prefHasClearBtn = Boolean(prefCard?.querySelector("#pref-clear-thumbs"));
          const prefHasSaveBtn = Boolean(prefCard?.querySelector("#pref-save-btn"));
          const maintTitle = maintCard?.querySelector(".section-title")?.textContent?.trim() || "";
          const maintHasClearBtn = Boolean(maintCard?.querySelector("#pref-clear-thumbs"));
          const maintHasResetBtn = Boolean(maintCard?.querySelector("#btn-factory-reset"));
          const maintResetBtnText = maintCard?.querySelector("#btn-factory-reset")?.textContent?.trim() || "";
          const maintCardText = maintCard?.textContent || "";
          const hintText = document.getElementById("pref-clear-thumbs-hint")?.textContent?.trim() || "";
          const hasFactoryCard = Boolean(maintCard);

          // 1. Limpar cache de miniaturas abre modal com aviso antes de limpar
          document.getElementById("pref-clear-thumbs").click();
          const thumbsModalText = document.getElementById("modal-root").textContent || "";
          document.getElementById("modal-confirm-clear-thumbs").click();
          await new Promise((r) => setTimeout(r, 80));

          // 2. Restauracao de fabrica abre modal de confirmacao -> confirma -> volta para Home limpa + sidebar Offline sem contadores
          document.getElementById("btn-factory-reset").click();
          const resetModalText = document.getElementById("modal-root").textContent || "";
          document.getElementById("modal-confirm-factory-reset").click();
          await new Promise((r) => setTimeout(r, 220));

          const sidebarStatus = document.getElementById("asc-status-text")?.textContent?.trim() || "";
          const countsHidden = document.getElementById("sidebar-catalog-counts")?.classList.contains("hidden") || false;
          const homeActive = document.getElementById("view-home")?.classList.contains("active") || false;
          const homeTitle = document.querySelector("#view-home .hero-title")?.textContent?.trim() || "";

          const out = document.createElement("pre");
          out.id = "RESET_UI_RESULT";
          out.textContent = JSON.stringify({
            bufferLabel,
            bufferOptions,
            autoBoostDesc,
            prefHasClearBtn,
            prefHasSaveBtn,
            maintTitle,
            maintHasClearBtn,
            maintHasResetBtn,
            maintResetBtnText,
            maintCardText,
            hintText,
            hasFactoryCard,
            thumbsModalText,
            resetModalText,
            sidebarStatus,
            countsHidden,
            homeActive,
            homeTitle,
            calls: window.__resetCalls,
          });
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "RESET_UI_ERROR";
          out.textContent = String(err && err.stack ? err.stack : err);
          document.body.appendChild(out);
        }
      });
    </script>
    """

    inlined = inlined.replace("</body>", f"{mock_script}<script>{icons_js}</script><script>{app_js}</script>{driver}</body>")
    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_reset_ui_"))
    try:
        probe = tmp_dir / "reset_ui.html"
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
        err_m = re.search(r'<pre id="RESET_UI_ERROR">(.*?)</pre>', dom, re.S)
        assert not err_m, f"JS error: {err_m.group(1)}"
        m = re.search(r'<pre id="RESET_UI_RESULT">(.*?)</pre>', dom, re.S)
        assert m, "RESET_UI_RESULT not found"
        data = json.loads(m.group(1))

        assert data["bufferLabel"] == "Buffer em memória"
        assert data["bufferOptions"] == [
            "Tempo real",
            "Baixa latência",
            "Média latência (Recomendado)",
            "Alta latência — Conexão instável",
        ]
        assert data["autoBoostDesc"] == (
            "Executa a otimização de RAM, prioridade do player e encerramento de bloatwares automaticamente ao abrir o app."
        )
        assert data["prefHasClearBtn"] is False
        assert data["prefHasSaveBtn"] is True
        assert data["maintTitle"] == "Manutenção e Restauração"
        assert data["maintHasClearBtn"] is True
        assert data["maintHasResetBtn"] is True
        assert data["maintResetBtnText"] == "Restaurar padrões"
        assert "mantém intactos os arquivos de downloads" in data["maintCardText"]
        assert "mais lento" in data["hintText"].lower()
        assert "temporariamente" in data["hintText"].lower()
        assert data["hasFactoryCard"] is True
        assert "mais lenta" in data["thumbsModalText"].lower()
        assert "não pode ser desfeita" in data["resetModalText"].lower()
        assert data["calls"] == {"clearThumbs": 1, "factoryReset": 1}
        assert data["sidebarStatus"] == "Offline"
        assert data["countsHidden"] is True
        assert data["homeActive"] is True
        assert "Bem-vindo ao Mirmidown IPTV" in data["homeTitle"]
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
