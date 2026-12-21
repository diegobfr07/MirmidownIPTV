"""Testes automatizados (12 cenarios) do PlaylistAnalyzer e priorizacao estrita Brasil > Internacional > Nao identificado."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import SCHEMA_VERSION, Database
from app.desktop.api_bridge import ApiBridge
from app.models.entities import MediaItem, MediaType, SourceProfile, SourceType
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.playlist_analyzer import (
    PlaylistAnalyzer,
    detect_playlist_country,
    detect_playlist_format,
)
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache


def _build_env(tmp_path: Path, transport: httpx.BaseTransport | None = None):
    db = Database(tmp_path / "test_analyzer.db")
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    creds = MemoryCredentialStore()
    sm = SourceManager(srepo, mrepo, creds, http_transport=transport)
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo)
    ic = ImageCache(tmp_path / "img_cache", http_transport=transport)
    project_root = Path(__file__).resolve().parents[1]
    paths = AppPaths(
        project_root=project_root,
        data_dir=tmp_path,
        db_path=tmp_path / "test_analyzer.db",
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
    return db, srepo, mrepo, sm, bridge


def test_01_schema_v4_migration_preserves_existing_sources(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v3.db"
    # Simula banco v3 existente sem colunas de analise/pais/contadores discriminados
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO schema_meta VALUES ('version', '3');
        CREATE TABLE sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            source_type TEXT NOT NULL,
            url_or_path TEXT NOT NULL,
            username TEXT,
            credential_ref TEXT,
            epg_url TEXT,
            is_active INTEGER NOT NULL DEFAULT 0,
            last_sync_at TEXT,
            last_status TEXT,
            last_status_message TEXT,
            item_count INTEGER NOT NULL DEFAULT 0,
            active_connections INTEGER,
            max_connections INTEGER,
            expires_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        INSERT INTO sources (name, source_type, url_or_path, is_active, last_status, item_count)
        VALUES ('Legacy BR', 'm3u_url', 'http://example.test/legacy.m3u', 1, 'ok', 0);
        """
    )
    con.commit()
    con.close()

    db = Database(db_path)
    try:
        assert SCHEMA_VERSION >= 4
        ver = db.query_one("SELECT value FROM schema_meta WHERE key = 'version'")
        assert ver is not None and ver["value"] == str(SCHEMA_VERSION)
        cols = {r["name"] for r in db.query_all("PRAGMA table_info(sources)")}
        for required in (
            "detected_format",
            "country_code",
            "is_brazilian",
            "live_count",
            "movie_count",
            "series_count",
            "analysis_status",
            "analysis_message",
            "analyzed_at",
        ):
            assert required in cols

        repo = SourceRepository(db)
        rows = repo.list_all()
        assert len(rows) == 1
        assert rows[0].name == "Legacy BR"
        assert rows[0].country_code == "UNKNOWN"
        assert rows[0].is_brazilian is False
        assert rows[0].live_count == 0
        assert rows[0].analyzed_at is None
    finally:
        db.close()


def test_02_strict_3_tier_ordering_br_intl_unknown_and_active_not_pinned(tmp_path: Path) -> None:
    db, srepo, _mrepo, _sm, bridge = _build_env(tmp_path)
    try:
        # Cria fontes fora de ordem com fonte ATIVA sendo UNKNOWN (nao deve ser fixada no topo!)
        s_unk_active = srepo.create(
            SourceProfile(
                id=None,
                name="Ativa Sem Pais",
                source_type=SourceType.M3U_URL,
                url_or_path="http://unk1.test/list.m3u",
                is_active=True,
                last_status="ok",
                country_code="UNKNOWN",
                is_brazilian=False,
                item_count=500,
                live_count=500,
            )
        )
        s_intl_small = srepo.create(
            SourceProfile(
                id=None,
                name="USA Small",
                source_type=SourceType.M3U_URL,
                url_or_path="http://us1.test/list.m3u",
                is_active=False,
                last_status="ok",
                country_code="US",
                is_brazilian=False,
                item_count=1200,
                live_count=800,
            )
        )
        s_br_small = srepo.create(
            SourceProfile(
                id=None,
                name="BR Small",
                source_type=SourceType.M3U_URL,
                url_or_path="http://br1.test/list.m3u",
                is_active=False,
                last_status="ok",
                country_code="BR",
                is_brazilian=True,
                item_count=900,
                live_count=400,
            )
        )
        s_intl_big = srepo.create(
            SourceProfile(
                id=None,
                name="INTL Big",
                source_type=SourceType.M3U_URL,
                url_or_path="http://intl.test/list.m3u",
                is_active=False,
                last_status="ok",
                country_code="INTL",
                is_brazilian=False,
                item_count=9000,
                live_count=1000,
            )
        )
        s_br_big = srepo.create(
            SourceProfile(
                id=None,
                name="BR Big",
                source_type=SourceType.M3U_URL,
                url_or_path="http://br2.test/list.m3u",
                is_active=False,
                last_status="ok",
                country_code="BR",
                is_brazilian=True,
                item_count=5000,
                live_count=1200,
            )
        )
        s_br_tie_more_live = srepo.create(
            SourceProfile(
                id=None,
                name="BR Tie More Live",
                source_type=SourceType.M3U_URL,
                url_or_path="http://br3.test/list.m3u",
                is_active=False,
                last_status="ok",
                country_code="BR",
                is_brazilian=True,
                item_count=5000,
                live_count=2000,
            )
        )
        s_unk_zero = srepo.create(
            SourceProfile(
                id=None,
                name="Unk Zero",
                source_type=SourceType.M3U_URL,
                url_or_path="http://unk2.test/list.m3u",
                is_active=False,
                last_status="ok",
                country_code="UNKNOWN",
                is_brazilian=False,
                item_count=0,
                live_count=0,
            )
        )

        expected_order = [
            s_br_tie_more_live.id,  # Tier 1 BR, 5000 itens, 2000 live
            s_br_big.id,            # Tier 1 BR, 5000 itens, 1200 live
            s_br_small.id,          # Tier 1 BR, 900 itens
            s_intl_big.id,          # Tier 2 INTL, 9000 itens
            s_intl_small.id,        # Tier 2 US, 1200 itens
            s_unk_active.id,        # Tier 3 UNKNOWN, 500 itens (ATIVA, mantida na ordem estrita!)
            s_unk_zero.id,          # Tier 3 UNKNOWN, 0 itens
        ]

        repo_ids = [s.id for s in srepo.list_all()]
        assert repo_ids == expected_order

        bridge_rows = bridge.list_sources()
        assert [r["id"] for r in bridge_rows] == expected_order
        active_rows = [r for r in bridge_rows if r["is_active"]]
        assert len(active_rows) == 1 and active_rows[0]["id"] == s_unk_active.id
    finally:
        bridge.shutdown()
        db.close()


def test_03_detect_playlist_format_all_types() -> None:
    assert detect_playlist_format(SourceProfile(None, "A", SourceType.XTREAM, "http://srv.test:8080")) == "xtream_api"
    assert (
        detect_playlist_format(
            SourceProfile(None, "B", SourceType.M3U_URL, "http://srv.test/get.php?username=u&type=m3u_plus")
        )
        == "xtream_m3u"
    )
    assert detect_playlist_format(SourceProfile(None, "C", SourceType.M3U_URL, "https://site.test/live.m3u8")) == "m3u8_url"
    assert detect_playlist_format(SourceProfile(None, "D", SourceType.M3U_URL, "https://site.test/list.m3u")) == "m3u_url"
    assert detect_playlist_format(SourceProfile(None, "E", SourceType.M3U_FILE, r"C:\tmp\brasil.m3u")) == "m3u_file"
    assert detect_playlist_format(SourceProfile(None, "F", SourceType.DIRECT_STREAM, "http://srv.test/live.ts")) == "direct_stream"


def test_04_detect_playlist_country_br_foreign_intl_unknown() -> None:
    assert detect_playlist_country(url_or_path="https://iptv-org.github.io/iptv/countries/br.m3u") == ("BR", True)
    assert detect_playlist_country(url_or_path="https://iptv-org.github.io/iptv/countries/us.m3u") == ("US", False)
    assert detect_playlist_country(
        url_or_path="https://iptv-org.github.io/iptv/categories/news.m3u",
        sample_texts=["CNN US", "BBC News UK", "GloboNews BR", "France 24 FR", "ARD DE", "RAI IT"],
    ) == ("INTL", False)
    assert detect_playlist_country(
        url_or_path="http://panel.test/get.php?username=u",
        sample_texts=["Canais | Globo HD", "Canais | SporTV", "Filmes | Dublados 2024", "US | ESPN"],
    ) == ("BR", True)
    assert detect_playlist_country(
        url_or_path="http://eu.test/list.m3u",
        tvg_countries=["PT", "PT", "PT", "ES"],
    ) == ("PT", False)
    assert detect_playlist_country(
        url_or_path=r"C:\Downloads\brasil.m3u",
        name="brasil",
        sample_texts=["Canal 1", "Canal 2"],
    ) == ("BR", True)
    assert detect_playlist_country(
        url_or_path="http://generic.test/playlist.m3u",
        name="Generic",
        sample_texts=["Channel 1", "Channel 2"],
    ) == ("UNKNOWN", False)


def test_05_xtream_native_analysis_counts_live_movie_series_without_video_download(tmp_path: Path) -> None:
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path + "?" + str(request.url.query))
        assert "/live/" not in request.url.path
        assert "/movie/" not in request.url.path
        assert "/series/" not in request.url.path
        if request.url.path.endswith("/player_api.php"):
            action = request.url.params.get("action")
            if not action:
                return httpx.Response(
                    200,
                    json={
                        "user_info": {
                            "auth": 1,
                            "status": "Active",
                            "active_cons": "0",
                            "max_connections": "2",
                            "exp_date": "1893456000",
                        }
                    },
                )
            if action == "get_live_categories":
                return httpx.Response(
                    200,
                    json=[
                        {"category_id": "1", "category_name": "Canais | Globo"},
                        {"category_id": "2", "category_name": "Canais | Esportes BR"},
                    ],
                )
            if action == "get_live_streams":
                return httpx.Response(
                    200,
                    json=[{"stream_id": i, "name": f"Globo {i}"} for i in range(1, 6)],
                )
            if action == "get_vod_streams":
                return httpx.Response(
                    200,
                    json=[{"stream_id": i, "name": f"Filme Dublado {i}"} for i in range(1, 11)],
                )
            if action == "get_series":
                return httpx.Response(
                    200,
                    json=[{"series_id": i, "name": f"Serie BR {i}"} for i in range(1, 5)],
                )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    db, srepo, mrepo, sm, bridge = _build_env(tmp_path, transport=transport)
    try:
        src = sm.create_source(
            name="Xtream BR",
            source_type=SourceType.M3U_URL,
            url_or_path="http://xt.test/get.php?username=u1&password=p1&type=m3u_plus",
            activate=True,
            initial_status="ok",
        )
        analyzer = PlaylistAnalyzer(
            srepo,
            mrepo,
            sm.get_source_password,
            http_transport=transport,
        )
        res = analyzer.analyze_source(src.id, force_remote=True, persist=True)
        assert res.ok is True
        assert res.available is True
        assert res.detected_format == "xtream_m3u"
        assert res.country_code == "BR" and res.is_brazilian is True
        assert res.live_count == 5
        assert res.movie_count == 10
        assert res.series_count == 4
        assert res.total_count == 19
        assert res.active_connections == 0 and res.max_connections == 2
        assert res.expires_at is not None

        persisted = srepo.get_by_id(src.id)
        assert persisted is not None
        assert persisted.item_count == 19
        assert persisted.live_count == 5
        assert persisted.movie_count == 10
        assert persisted.series_count == 4
        assert persisted.country_code == "BR"
        assert persisted.is_brazilian is True
        assert persisted.analyzed_at is not None
        assert all("/live/" not in p and "/movie/" not in p for p in requested_paths)
    finally:
        bridge.shutdown()
        db.close()


def test_06_m3u_url_streaming_analysis_counts_categories_and_rejects_html_or_401(tmp_path: Path) -> None:
    m3u_body = (
        "#EXTM3U\n"
        '#EXTINF:-1 tvg-country="US" group-title="US | News",CNN US HD\n'
        "http://cdn.test/live/cnn.ts\n"
        '#EXTINF:-1 tvg-country="US" group-title="Movies",Action Movie (2024)\n'
        "http://cdn.test/movie/action.mp4\n"
        '#EXTINF:-1 tvg-country="US" group-title="Series",Show Name S01E01\n'
        "http://cdn.test/series/show_s01e01.mp4\n"
        '#EXTINF:-1 tvg-country="US" group-title="Series",Show Name S01E02\n'
        "http://cdn.test/series/show_s01e02.mp4\n"
    )
    hls_body = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nseg1.ts\n"

    def handler(request: httpx.Request) -> httpx.Response:
        assert not request.url.path.endswith((".mp4", ".ts"))
        if request.url.path == "/us.m3u":
            return httpx.Response(200, text=m3u_body, headers={"content-type": "audio/x-mpegurl"})
        if request.url.path == "/hls.m3u8":
            return httpx.Response(200, text=hls_body, headers={"content-type": "application/vnd.apple.mpegurl"})
        if request.url.path == "/auth.m3u":
            return httpx.Response(401)
        if request.url.path == "/html.m3u":
            return httpx.Response(200, text="<!DOCTYPE html><html><body>Error</body></html>", headers={"content-type": "text/html"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    db, srepo, mrepo, sm, bridge = _build_env(tmp_path, transport=transport)
    try:
        analyzer = PlaylistAnalyzer(srepo, mrepo, sm.get_source_password, http_transport=transport)

        s_us = sm.create_source(name="US List", source_type=SourceType.M3U_URL, url_or_path="http://m3u.test/us.m3u", initial_status="ok")
        r_us = analyzer.analyze_source(s_us.id)
        assert r_us.ok is True
        assert r_us.country_code == "US" and r_us.is_brazilian is False
        assert (r_us.live_count, r_us.movie_count, r_us.series_count, r_us.total_count) == (1, 1, 2, 4)

        s_hls = sm.create_source(name="HLS", source_type=SourceType.M3U_URL, url_or_path="http://m3u.test/hls.m3u8", initial_status="ok")
        r_hls = analyzer.analyze_source(s_hls.id)
        assert r_hls.ok is True and r_hls.detected_format == "hls_stream" and r_hls.total_count == 1

        s_401 = sm.create_source(name="AuthFail", source_type=SourceType.M3U_URL, url_or_path="http://m3u.test/auth.m3u", initial_status="ok")
        r_401 = analyzer.analyze_source(s_401.id)
        assert r_401.ok is False and r_401.status == "auth_failed"

        s_html = sm.create_source(name="HtmlFail", source_type=SourceType.M3U_URL, url_or_path="http://m3u.test/html.m3u", initial_status="ok")
        r_html = analyzer.analyze_source(s_html.id)
        assert r_html.ok is False and r_html.status == "incompatible"
    finally:
        bridge.shutdown()
        db.close()


def test_07_m3u_file_local_analysis_and_missing_file(tmp_path: Path) -> None:
    local_file = tmp_path / "brasil.m3u"
    local_file.write_text(
        "#EXTM3U\n"
        '#EXTINF:-1 group-title="Canais | Abertos",Globo SP\nhttp://ex.test/globo.m3u8\n'
        '#EXTINF:-1 group-title="Canais | Abertos",SBT HD\nhttp://ex.test/sbt.m3u8\n'
        '#EXTINF:-1 group-title="Filmes | Acao",Tropa de Elite (2007)\nhttp://ex.test/tropa.mp4\n',
        encoding="utf-8",
    )
    db, srepo, mrepo, sm, bridge = _build_env(tmp_path)
    try:
        analyzer = PlaylistAnalyzer(srepo, mrepo, sm.get_source_password)
        s_ok = sm.create_source(name="brasil", source_type=SourceType.M3U_FILE, url_or_path=str(local_file), initial_status="ok")
        res = analyzer.analyze_source(s_ok.id)
        assert res.ok is True
        assert res.detected_format == "m3u_file"
        assert res.country_code == "BR" and res.is_brazilian is True
        assert (res.live_count, res.movie_count, res.series_count, res.total_count) == (2, 1, 0, 3)

        s_miss = sm.create_source(name="missing", source_type=SourceType.M3U_FILE, url_or_path=str(tmp_path / "nope.m3u"), initial_status="ok")
        res_miss = analyzer.analyze_source(s_miss.id)
        assert res_miss.ok is False and res_miss.status == "not_found"
    finally:
        bridge.shutdown()
        db.close()


def test_08_sqlite_instant_backfill_for_already_synced_sources(tmp_path: Path) -> None:
    http_calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(500)

    transport = httpx.MockTransport(handler)
    db, srepo, mrepo, sm, bridge = _build_env(tmp_path, transport=transport)
    try:
        src = sm.create_source(name="Synced BR", source_type=SourceType.M3U_URL, url_or_path="http://synced.test/list.m3u", initial_status="ok")
        mrepo.replace_source_items(
            src.id,
            [
                MediaItem(None, src.id, "Globo HD", MediaType.LIVE, "Canais | Abertos", "http://s.test/1.ts"),
                MediaItem(None, src.id, "SporTV", MediaType.LIVE, "Canais | Esportes", "http://s.test/2.ts"),
                MediaItem(None, src.id, "Filme Dublado", MediaType.MOVIE, "Filmes | Acao", "http://s.test/3.mp4"),
                MediaItem(None, src.id, "Serie S01E01", MediaType.SERIES, "Series | Drama", "http://s.test/4.mp4", series_title="Serie", season_number=1, episode_number=1),
            ],
        )
        analyzer = PlaylistAnalyzer(srepo, mrepo, sm.get_source_password, http_transport=transport)
        res = analyzer.analyze_source(src.id, force_remote=False, persist=True)
        assert res.ok is True
        assert res.origin == "sqlite_items"
        assert http_calls == 0
        assert res.country_code == "BR" and res.is_brazilian is True
        assert (res.live_count, res.movie_count, res.series_count, res.total_count) == (2, 1, 1, 4)
    finally:
        bridge.shutdown()
        db.close()


def test_09_initial_maintenance_analyzes_legacy_zero_count_approved_sources(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/countries/br.m3u"):
            body = "#EXTM3U\n" + "".join(
                f'#EXTINF:-1 group-title="Canais | BR",Globo {i}\nhttp://br.test/{i}.ts\n' for i in range(12)
            )
            return httpx.Response(200, text=body)
        if request.url.path.endswith("/countries/us.m3u"):
            body = "#EXTM3U\n" + "".join(
                f'#EXTINF:-1 group-title="US | News",Fox {i}\nhttp://us.test/{i}.ts\n' for i in range(25)
            )
            return httpx.Response(200, text=body)
        if request.url.path.endswith("/generic.m3u"):
            body = "#EXTM3U\n#EXTINF:-1,Chan 1\nhttp://g.test/1.ts\n"
            return httpx.Response(200, text=body)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    db, srepo, mrepo, sm, bridge = _build_env(tmp_path, transport=transport)
    try:
        # 3 playlists antigas aprovadas com item_count=0 + 1 fonte com erro (nao deve ser analisada)
        s_gen = sm.create_source(name="Gen Zero", source_type=SourceType.M3U_URL, url_or_path="http://x.test/generic.m3u", initial_status="ok")
        s_us = sm.create_source(name="US Zero", source_type=SourceType.M3U_URL, url_or_path="https://iptv-org.github.io/iptv/countries/us.m3u", initial_status="ok")
        s_br = sm.create_source(name="BR Zero", source_type=SourceType.M3U_URL, url_or_path="https://iptv-org.github.io/iptv/countries/br.m3u", initial_status="ok")
        s_err = sm.create_source(name="Err Ignored", source_type=SourceType.M3U_URL, url_or_path="http://x.test/err.m3u", activate=False, initial_status="error")

        analyzer = PlaylistAnalyzer(srepo, mrepo, sm.get_source_password, max_workers=3, http_transport=transport)
        st = analyzer.start_background_analysis(include_zero_counts=True)
        assert st["running"] is True and st["total"] == 3

        deadline = time.time() + 10.0
        while time.time() < deadline and analyzer.get_status()["running"]:
            time.sleep(0.05)
        final_st = analyzer.get_status()
        assert final_st["running"] is False
        assert final_st["succeeded"] == 3 and final_st["failed"] == 0

        # Ordem estrita apos analise inicial: BR (12) > US (25) > UNKNOWN (1) > Err (0)
        ordered = srepo.list_all()
        assert [s.id for s in ordered[:3]] == [s_br.id, s_us.id, s_gen.id]
        assert ordered[0].item_count == 12 and ordered[0].country_code == "BR"
        assert ordered[1].item_count == 25 and ordered[1].country_code == "US"
        assert ordered[2].item_count == 1 and ordered[2].country_code == "UNKNOWN"
        assert srepo.get_by_id(s_err.id).analyzed_at is None
    finally:
        bridge.shutdown()
        db.close()


def test_10_background_analyzer_pauses_during_active_libmpv_playback_and_resumes(tmp_path: Path) -> None:
    playing_flag = {"active": True}
    http_hits = {"count": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        http_hits["count"] += 1
        return httpx.Response(200, text='#EXTM3U\n#EXTINF:-1 group-title="Canais | BR",Globo\nhttp://a.test/1.ts\n')

    transport = httpx.MockTransport(handler)
    db, srepo, mrepo, sm, bridge = _build_env(tmp_path, transport=transport)
    try:
        sm.create_source(name="P1", source_type=SourceType.M3U_URL, url_or_path="http://p.test/1.m3u", initial_status="ok")
        sm.create_source(name="P2", source_type=SourceType.M3U_URL, url_or_path="http://p.test/2.m3u", initial_status="ok")

        analyzer = PlaylistAnalyzer(
            srepo,
            mrepo,
            sm.get_source_password,
            is_playback_active=lambda: playing_flag["active"],
            max_workers=2,
            http_transport=transport,
        )
        analyzer.start_background_analysis(include_zero_counts=True)
        time.sleep(0.45)

        paused_st = analyzer.get_status()
        assert paused_st["running"] is True
        assert paused_st["paused"] is True
        assert "libmpv" in paused_st["pause_reason"].lower()
        assert http_hits["count"] == 0

        # Libera reproducao -> analise retoma e conclui
        playing_flag["active"] = False
        deadline = time.time() + 8.0
        while time.time() < deadline and analyzer.get_status()["running"]:
            time.sleep(0.05)

        done_st = analyzer.get_status()
        assert done_st["running"] is False
        assert done_st["succeeded"] == 2
        assert http_hits["count"] == 2
        analyzer.shutdown()
    finally:
        bridge.shutdown()
        db.close()


def test_11_sync_source_and_bridge_controls_update_counts_and_shutdown_cleanly(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/br_sync.m3u":
            return httpx.Response(
                200,
                text=(
                    "#EXTM3U\n"
                    '#EXTINF:-1 group-title="Canais | Globo",Globo RJ\nhttp://s.test/g.ts\n'
                    '#EXTINF:-1 group-title="Filmes | Dublados",Cidade de Deus (2002)\nhttp://s.test/f.mp4\n'
                    '#EXTINF:-1 group-title="Series | BR",Sintonia S01E01\nhttp://s.test/s1.mp4\n'
                ),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    db, srepo, _mrepo, sm, bridge = _build_env(tmp_path, transport=transport)
    try:
        src = sm.create_source(name="SyncTest", source_type=SourceType.M3U_URL, url_or_path="http://sync.test/br_sync.m3u", initial_status="ok")
        sync_res = sm.sync_source(src.id)
        assert sync_res.ok is True and sync_res.item_count == 3

        updated = srepo.get_by_id(src.id)
        assert updated is not None
        assert updated.country_code == "BR" and updated.is_brazilian is True
        assert (updated.live_count, updated.movie_count, updated.series_count, updated.item_count) == (1, 1, 1, 3)
        assert updated.analyzed_at is not None

        # Testa metodos da ApiBridge
        single = bridge.analyze_source(src.id, force_remote=True)
        assert single["ok"] is True
        assert single["source"]["country_code"] == "BR"
        assert single["source"]["live_count"] == 1
        assert single["source"]["movie_count"] == 1
        assert single["source"]["series_count"] == 1

        boot = bridge.get_bootstrap()
        assert "analysis_state" in boot

        bridge.shutdown()
        alive_anl = [t for t in threading.enumerate() if "playlist-analyzer" in t.name or "mirmidown2-anl" in t.name]
        assert alive_anl == []
    finally:
        bridge.shutdown()
        db.close()


def test_12_frontend_settings_country_badges_breakdown_zero_emojis_and_shielding() -> None:
    root = Path(__file__).resolve().parents[1]
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")
    css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # Contratos de UI na aba Configuracoes
    assert "buildCountryBadgeHtml" in app_js
    assert '<th>País</th>' in app_js
    assert 'class="country-badge br"' in app_js
    assert 'class="country-badge intl"' in app_js
    assert 'class="country-badge unknown"' in app_js
    assert 'class="item-breakdown"' in app_js
    assert 'id="analysis-bg-banner"' in app_js
    assert 'id="btn-analyze-sources"' in app_js
    assert ".country-badge.br" in css
    assert ".item-breakdown" in css

    # Zero emojis Unicode (incluindo bandeirinhas U+1F1E6..U+1F1FF)
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(app_js) is None, "Emoji encontrado em web/js/app.js"
    assert emoji_re.search(css) is None, "Emoji encontrado em web/styles/components.css"

    # Verifica que os arquivos core blindados (main.py e playback_service.py) nao foram alterados
    expected_shielded = {
        "app/main.py": "3C1FCC25C7CB9242FDDE08907A37612EC74F4711FD8B848FCC8E4BD0542C7403",
        "app/services/playback_service.py": "A2D3E275884403A674374AF999FE9F9E6F8BAAC13821D3805203799997EC98DB",
    }
    for rel, sha in expected_shielded.items():
        actual = hashlib.sha256((root / rel).read_bytes()).hexdigest().upper()
        assert actual == sha, f"Arquivo blindado modificado: {rel}"


def test_playlist_analyzer_shutdown_blocks_late_restart_and_catches_executor_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.services.playlist_analyzer as pa_mod

    db, srepo, mrepo, sm, bridge = _build_env(tmp_path)
    try:
        src = sm.create_source(
            name="Playlist Late Shutdown",
            source_type=SourceType.M3U_URL,
            url_or_path="http://example.com/list.m3u",
            activate=False,
            initial_status="ok",
        )
        assert src is not None

        analyzer = PlaylistAnalyzer(srepo, mrepo, sm.get_source_password, max_workers=2)

        # 1. Apos shutdown(), start_background_analysis() e no-op e nao limpa _stop_event nem cria thread
        analyzer.shutdown()
        assert analyzer._shutdown_requested.is_set() is True
        assert analyzer._stop_event.is_set() is True
        late_state = analyzer.start_background_analysis(include_zero_counts=True)
        assert late_state["running"] is False
        assert analyzer._stop_event.is_set() is True
        assert analyzer._bg_thread is None

        # 2. _run_background_loop trata RuntimeError do executor.submit sem excecao nao tratada
        analyzer2 = PlaylistAnalyzer(srepo, mrepo, sm.get_source_password, max_workers=2)

        class _ShutdownExecutor:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            def submit(self, *args: object, **kwargs: object) -> object:
                raise RuntimeError("cannot schedule new futures after interpreter shutdown")

            def shutdown(self, *args: object, **kwargs: object) -> None:
                pass

        monkeypatch.setattr(pa_mod, "ThreadPoolExecutor", _ShutdownExecutor)
        captured_errors: list[object] = []
        orig_excepthook = threading.excepthook

        def _capture(args: threading.ExceptHookArgs) -> None:
            captured_errors.append(args.exc_value)

        threading.excepthook = _capture
        try:
            t = threading.Thread(
                target=analyzer2._run_background_loop,
                args=([src], False),
                name="test-playlist-analyzer-shutdown",
            )
            t.start()
            t.join(timeout=2.0)
            assert not t.is_alive()
            assert captured_errors == []
            st = analyzer2.get_status()
            assert st["running"] is False
            assert st["finished"] is True
        finally:
            threading.excepthook = orig_excepthook

        # 3. shutdown() acorda thread pausada imediatamente (< 1.0s) sem excecoes
        paused_analyzer = PlaylistAnalyzer(
            srepo,
            mrepo,
            sm.get_source_password,
            is_playback_active=lambda: True,
            max_workers=1,
        )
        paused_st = paused_analyzer.start_background_analysis(include_zero_counts=True)
        assert paused_st["running"] is True
        deadline = time.monotonic() + 1.5
        while not paused_analyzer.get_status()["paused"] and time.monotonic() < deadline:
            time.sleep(0.02)
        assert paused_analyzer.get_status()["paused"] is True

        t0 = time.monotonic()
        paused_analyzer.shutdown()
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
        assert paused_analyzer.get_status()["running"] is False
    finally:
        bridge.shutdown()
        db.close()
