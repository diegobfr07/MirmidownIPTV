"""Testes do Lote 3 (Performance: M-05 search_norm + B-06 remocao de indice duplicado)."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from app.core.database import SCHEMA_VERSION, Database
from app.models.entities import MediaItem, MediaType, SourceProfile, SourceType
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository


def _create_source(srepo: SourceRepository, name: str = "Fonte Teste") -> int:
    src = srepo.create(
        SourceProfile(
            id=None,
            name=name,
            source_type=SourceType.M3U_URL,
            url_or_path="http://cdn.test/list.m3u",
            is_active=True,
            last_status="ok",
        )
    )
    assert src.id is not None
    return int(src.id)


def _list_media_indexes(db: Database) -> set[str]:
    rows = db.query_all(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='media_items'"
    )
    return {str(r["name"]) for r in rows}


def test_lote3_search_accents_substring_special_chars_and_series_grouping(tmp_path: Path) -> None:
    db = Database(tmp_path / "lote3_search.db")
    try:
        srepo = SourceRepository(db)
        mrepo = MediaRepository(db)
        sid = _create_source(srepo)

        mrepo.replace_source_items(
            sid,
            [
                MediaItem(None, sid, "Rede Globo HD", MediaType.LIVE, "Notícias", "http://cdn.test/1.ts"),
                MediaItem(None, sid, "100% Brasil 4K", MediaType.LIVE, "Documentários", "http://cdn.test/2.ts"),
                MediaItem(None, sid, "1000 Filmes", MediaType.MOVIE, "Geral", "http://cdn.test/3.mp4"),
                MediaItem(None, sid, "Ação Explosiva", MediaType.MOVIE, "Filmes | Ação", "http://cdn.test/4.mp4"),
                MediaItem(None, sid, "Coração Valente", MediaType.MOVIE, "Drama", "http://cdn.test/5.mp4"),
                MediaItem(
                    None,
                    sid,
                    "Brooklyn Nine Nine S01E01",
                    MediaType.SERIES,
                    "Séries | Comédia",
                    "http://cdn.test/s1.mp4",
                    series_title="Brooklyn Nine Nine",
                    season_number=1,
                    episode_number=1,
                ),
                MediaItem(
                    None,
                    sid,
                    "Brooklyn Nine Nine S02E01",
                    MediaType.SERIES,
                    "Séries | Comédia",
                    "http://cdn.test/s2.mp4",
                    series_title="Brooklyn Nine Nine",
                    season_number=2,
                    episode_number=1,
                ),
            ],
        )

        # Sem acentos e case-insensitive ("coracao" tambem contem substring "acao")
        acao_hits = mrepo.list_items(sid, MediaType.MOVIE, search="acao")
        assert [i.title for i in acao_hits] == ["Ação Explosiva", "Coração Valente"]
        assert [i.title for i in mrepo.list_items(sid, MediaType.MOVIE, search="filmes acao")] == ["Ação Explosiva"]

        coracao_hits = mrepo.search_global("CORACAO", source_id=sid)
        assert [i.title for i in coracao_hits] == ["Coração Valente"]

        # Busca por categoria sem acento
        noticias_hits = mrepo.list_items(sid, MediaType.LIVE, search="noticias")
        assert [i.title for i in noticias_hits] == ["Rede Globo HD"]

        # Substring e tokens fora de ordem (incluindo tokens curtos de 2 chars)
        assert [i.title for i in mrepo.list_items(sid, MediaType.LIVE, search="globo")] == ["Rede Globo HD"]
        assert [i.title for i in mrepo.list_items(sid, MediaType.LIVE, search="hd globo")] == ["Rede Globo HD"]
        assert [i.title for i in mrepo.list_items(sid, MediaType.LIVE, search="4k")] == ["100% Brasil 4K"]

        # Caracteres especiais LIKE (% / _) tratados literalmente com instr()
        pct_hits = mrepo.search_global("100%", source_id=sid)
        assert [i.title for i in pct_hits] == ["100% Brasil 4K"]

        # Agrupamento de series (list_series_summaries + search_global_grouped)
        summaries = mrepo.list_series_summaries(sid, search="comedia")
        assert len(summaries) == 1
        assert summaries[0].series_title == "Brooklyn Nine Nine"
        assert summaries[0].season_count == 2
        assert summaries[0].episode_count == 2

        grouped = mrepo.search_global_grouped("Brooklyn Nine Nine S02 E01", source_id=sid)
        assert len(grouped["series"]) == 1
        s_hit = grouped["series"][0]
        assert s_hit["series_title"] == "Brooklyn Nine Nine"
        assert s_hit["season_count"] == 2
        assert s_hit["episode_count"] == 2
        assert s_hit["matched_season"] == 2
        assert s_hit["matched_episode"] == 1
    finally:
        db.close()


def test_lote3_legacy_db_migration_backfills_search_norm_and_drops_duplicate_index(tmp_path: Path) -> None:
    legacy_path = tmp_path / "legacy_v4.db"
    conn = sqlite3.connect(str(legacy_path))
    try:
        conn.executescript(
            """
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO schema_meta(key, value) VALUES ('version', '4');

            CREATE TABLE sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                source_type TEXT NOT NULL,
                url_or_path TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                item_count INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO sources(name, source_type, url_or_path, is_active)
            VALUES ('Fonte Legada', 'm3u_url', 'http://legacy.test/list.m3u', 1);

            CREATE TABLE media_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id INTEGER NOT NULL,
                external_id TEXT,
                title TEXT NOT NULL,
                media_type TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'Geral',
                stream_url TEXT NOT NULL,
                logo_url TEXT,
                tvg_id TEXT,
                tvg_name TEXT,
                series_title TEXT,
                season_number INTEGER,
                episode_number INTEGER,
                year INTEGER,
                duration_seconds INTEGER,
                extra_metadata TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (source_id) REFERENCES sources(id) ON DELETE CASCADE
            );

            CREATE INDEX idx_media_source_type ON media_items(source_id, media_type);
            CREATE INDEX idx_media_source_cat ON media_items(source_id, media_type, category);
            CREATE INDEX idx_media_source_type_cat ON media_items(source_id, media_type, category);

            INSERT INTO media_items(source_id, title, media_type, category, stream_url, series_title, season_number, episode_number)
            VALUES
                (1, 'Rede Globo HD', 'live', 'Notícias', 'http://legacy.test/1.ts', NULL, NULL, NULL),
                (1, 'Ação Total', 'movie', 'Filmes | Ação', 'http://legacy.test/2.mp4', NULL, NULL, NULL),
                (1, 'Série Fúria S01E01', 'series', 'Séries | Ação', 'http://legacy.test/3.mp4', 'Série Fúria', 1, 1);
            """
        )
        conn.commit()
    finally:
        conn.close()

    # Abre via Database -> deve migrar automaticamente sem perder dados
    db = Database(legacy_path)
    try:
        ver_row = db.query_one("SELECT value FROM schema_meta WHERE key = 'version'")
        assert ver_row is not None and int(ver_row["value"]) == SCHEMA_VERSION

        indexes = _list_media_indexes(db)
        assert "idx_media_source_cat" not in indexes
        assert "idx_media_source_type_cat" in indexes
        assert "idx_media_source_type_search" in indexes

        # Todos os 3 itens preservados e backfilled
        rows = db.query_all("SELECT title, search_norm FROM media_items ORDER BY id ASC")
        assert len(rows) == 3
        assert all(str(r["search_norm"]).strip() != "" for r in rows)

        mrepo = MediaRepository(db)
        assert [i.title for i in mrepo.list_items(1, MediaType.LIVE, search="globo")] == ["Rede Globo HD"]
        assert [i.title for i in mrepo.list_items(1, MediaType.MOVIE, search="acao")] == ["Ação Total"]
        grp = mrepo.search_global_grouped("furia", source_id=1)
        assert len(grp["series"]) == 1
        assert grp["series"][0]["series_title"] == "Série Fúria"
    finally:
        db.close()


def test_lote3_new_db_indexes_explain_plan_and_scale_latency(tmp_path: Path) -> None:
    db = Database(tmp_path / "lote3_new.db")
    try:
        indexes = _list_media_indexes(db)
        assert "idx_media_source_cat" not in indexes
        assert "idx_media_source_type_cat" in indexes
        assert "idx_media_source_type_search" in indexes

        srepo = SourceRepository(db)
        mrepo = MediaRepository(db)
        sid = _create_source(srepo)
        items = [
            MediaItem(
                None,
                sid,
                f"Canal Teste {i}" if i % 100 != 0 else f"Rede Globo Especial {i}",
                MediaType.LIVE if i % 3 == 0 else MediaType.MOVIE,
                "Filmes | Ação" if i % 2 == 0 else "Notícias",
                f"http://cdn.test/{i}.ts",
            )
            for i in range(5000)
        ]
        mrepo.replace_source_items(sid, items)

        plan_rows = db.query_all(
            """
            EXPLAIN QUERY PLAN
            SELECT id FROM media_items
            WHERE source_id = ? AND media_type = 'live' AND instr(search_norm, ?) > 0
            """,
            (sid, "globo"),
        )
        plan_text = " ".join(str(r["detail"]) for r in plan_rows)
        assert "idx_media_source_type_search" in plan_text

        t0 = time.perf_counter()
        hits = mrepo.search_global("acao globo", source_id=sid, limit=120)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert len(hits) > 0
        assert elapsed_ms < 250.0
    finally:
        db.close()
