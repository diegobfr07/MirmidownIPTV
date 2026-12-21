"""Testes automatizados do agrupamento de series na busca global e roteamento para Detalhes da Serie."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from app.core.config import AppPaths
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


def _build_search_env(tmp_path: Path):
    db = Database(tmp_path / "search_series.db")
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    creds = MemoryCredentialStore()
    sm = SourceManager(srepo, mrepo, creds)
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo)
    ic = ImageCache(tmp_path / "img_cache")
    project_root = Path(__file__).resolve().parents[1]
    paths = AppPaths(
        project_root=project_root,
        data_dir=tmp_path,
        db_path=tmp_path / "search_series.db",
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
    return db, srepo, mrepo, bridge


def _seed_brooklyn_catalog(srepo: SourceRepository, mrepo: MediaRepository) -> int:
    src = srepo.create(
        SourceProfile(
            id=None,
            name="Fonte BR",
            source_type=SourceType.M3U_URL,
            url_or_path="http://br.test/list.m3u",
            is_active=True,
            last_status="ok",
        )
    )
    items = [
        # Canal ao vivo com "Nine"
        MediaItem(None, src.id, "Nine News HD", MediaType.LIVE, "Notícias", "http://br.test/live/9.ts"),
        # Filme real com "Nine"
        MediaItem(None, src.id, "District Nine (2009)", MediaType.MOVIE, "Filmes | Sci-Fi", "http://br.test/movie/d9.mp4"),
        # Episodios da Temporada 1 de Brooklyn Nine Nine (incluindo 1 sem series_title e 1 classificado como movie)
        MediaItem(None, src.id, "Brooklyn Nine Nine S01E01", MediaType.SERIES, "Séries | Comédia", "http://br.test/s/b1.mp4", logo_url="http://img.test/b99.jpg", series_title="Brooklyn Nine Nine", season_number=1, episode_number=1),
        MediaItem(None, src.id, "Brooklyn Nine Nine S01E02", MediaType.SERIES, "Séries | Comédia", "http://br.test/s/b2.mp4", logo_url="http://img.test/b99.jpg", series_title="Brooklyn Nine Nine", season_number=1, episode_number=2),
        MediaItem(None, src.id, "Brooklyn Nine Nine S01E03", MediaType.SERIES, "Séries | Comédia", "http://br.test/s/b3.mp4", logo_url="http://img.test/b99.jpg", series_title=None, season_number=None, episode_number=None),
        MediaItem(None, src.id, "Brooklyn Nine Nine S01 E04", MediaType.MOVIE, "Séries | Comédia", "http://br.test/s/b4.mp4", logo_url="http://img.test/b99.jpg"),
        # Episodios da Temporada 2
        MediaItem(None, src.id, "Brooklyn Nine Nine S02E01", MediaType.SERIES, "Séries | Comédia", "http://br.test/s/b5.mp4", logo_url="http://img.test/b99.jpg", series_title="Brooklyn Nine Nine", season_number=2, episode_number=1),
        MediaItem(None, src.id, "Brooklyn Nine Nine S02E02", MediaType.SERIES, "Séries | Comédia", "http://br.test/s/b6.mp4", logo_url="http://img.test/b99.jpg", series_title="Brooklyn Nine Nine", season_number=2, episode_number=2),
    ]
    mrepo.replace_source_items(src.id, items)
    return int(src.id)


def test_search_global_groups_series_episodes_and_counts_seasons_and_episodes(tmp_path: Path) -> None:
    db, srepo, mrepo, bridge = _build_search_env(tmp_path)
    try:
        sid = _seed_brooklyn_catalog(srepo, mrepo)

        # 1. Busca ampla por "nine" -> agrupa todos os episodios em 1 unico card "Brooklyn Nine Nine"
        res_nine = bridge.search_global("nine")
        assert len(res_nine["live"]) == 1 and res_nine["live"][0]["title"] == "Nine News HD"
        assert len(res_nine["movie"]) == 1 and res_nine["movie"][0]["title"] == "District Nine (2009)"
        assert len(res_nine["series"]) == 1

        b99 = res_nine["series"][0]
        assert b99["media_type"] == "series"
        assert b99["series_title"] == "Brooklyn Nine Nine"
        assert b99["title"] == "Brooklyn Nine Nine"
        assert b99["season_count"] == 2
        assert b99["episode_count"] == 6
        assert b99["matched_season"] is None

        # 2. Busca pelo nome completo da serie
        res_full = bridge.search_global("Brooklyn Nine Nine")
        assert len(res_full["series"]) == 1
        assert res_full["series"][0]["series_title"] == "Brooklyn Nine Nine"
        assert res_full["series"][0]["season_count"] == 2
        assert res_full["series"][0]["episode_count"] == 6

        # 3. Abertura em Detalhes da Serie carrega todas as temporadas e episodios
        detail = bridge.get_series_detail(sid, b99["series_title"])
        assert detail["series_title"] == "Brooklyn Nine Nine"
        assert len(detail["seasons"]) == 2
        assert detail["seasons"][0]["season"] == 1
        assert detail["seasons"][1]["season"] == 2
        total_eps = sum(len(s["episodes"]) for s in detail["seasons"])
        assert total_eps >= 4
    finally:
        bridge.shutdown()
        db.close()


def test_search_global_specific_episode_sets_matched_season_and_returns_full_series(tmp_path: Path) -> None:
    db, srepo, mrepo, bridge = _build_search_env(tmp_path)
    try:
        _seed_brooklyn_catalog(srepo, mrepo)

        # Busca por episodio especifico com espaco ("S02 E01") encontra serie completa e marca Temporada 2
        res_ep = bridge.search_global("Brooklyn Nine Nine S02 E01")
        assert len(res_ep["series"]) == 1
        hit = res_ep["series"][0]
        assert hit["series_title"] == "Brooklyn Nine Nine"
        assert hit["season_count"] == 2
        assert hit["episode_count"] == 6
        assert hit["matched_season"] == 2
        assert hit["matched_episode"] == 1
    finally:
        bridge.shutdown()
        db.close()


def test_frontend_search_renders_series_cards_routes_to_series_detail_and_shielding() -> None:
    root = Path(__file__).resolve().parents[1]
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")
    css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # Busca global renderiza series com seriesCardHtml (nao mediaCardHtml)
    assert 'res.series.map((s) => seriesCardHtml(s))' in app_js
    assert 'data-initial-season="' in app_js
    assert 'temporadas' in app_js and 'episódios' in app_js
    # Roteamento seguro para openSeriesDetail em cliques e guarda defensiva em openMovieDetail
    assert 'mtype === "series" || hasEpisodePatternClient(rawTitle)' in app_js
    assert 'openSeriesDetail(sid, title, returnSection, 0, targetSeason)' in app_js
    assert 'targetSeasonNumber = null' in app_js

    # Zero emojis Unicode
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(app_js) is None
    assert emoji_re.search(css) is None

    # Blindagem dos arquivos core protegidos (main.py e playback_service.py)
    expected_shielded = {
        "app/main.py": "3C1FCC25C7CB9242FDDE08907A37612EC74F4711FD8B848FCC8E4BD0542C7403",
        "app/services/playback_service.py": "043CA6ADD26130284ED03EE6551E1EC93CBA1F5EC9C6F9261620BCB3A862DF69",
    }
    for rel, sha in expected_shielded.items():
        actual = hashlib.sha256((root / rel).read_bytes()).hexdigest().upper()
        assert actual == sha, f"Arquivo blindado modificado: {rel}"
