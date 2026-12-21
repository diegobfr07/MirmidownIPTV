"""Camada de acesso SQLite com WAL, chaves estrangeiras e gerenciamento de schema."""

from __future__ import annotations

import logging
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

logger = logging.getLogger("mirmidown.database")

SCHEMA_VERSION = 6


def normalize_search_text(value: object) -> str:
    """Normaliza texto para busca: remove acentos/diacriticos e aplica casefold."""
    if value is None:
        return ""
    text = str(value)
    if text.isascii():
        return text.lower()
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def tokenize_search_query(query: object) -> list[str]:
    """Separa o termo de busca normalizado em tokens unicos ordenados por aparicao."""
    norm = normalize_search_text(query).strip()
    if not norm:
        return []
    return [tok for tok in norm.split() if tok]


def build_media_search_norm(
    title: object,
    category: object,
    series_title: object = None,
) -> str:
    """Constroi texto pre-normalizado (sem acentos, minusculo) para media_items.search_norm."""
    parts = [str(title or ""), str(category or "")]
    if series_title:
        parts.append(str(series_title))
    return normalize_search_text(" ".join(parts))


def sqlite_search_match(haystack: object, query_norm: object) -> int:
    """Funcao escalar SQLite: retorna 1 se todos os tokens de query_norm existirem em haystack (qualquer ordem)."""
    tokens = str(query_norm or "").split()
    if not tokens:
        return 1
    norm_hay = normalize_search_text(haystack)
    return 1 if all(tok in norm_hay for tok in tokens) else 0

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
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
    detected_format TEXT,
    country_code TEXT NOT NULL DEFAULT 'UNKNOWN',
    is_brazilian INTEGER NOT NULL DEFAULT 0,
    live_count INTEGER NOT NULL DEFAULT 0,
    movie_count INTEGER NOT NULL DEFAULT 0,
    series_count INTEGER NOT NULL DEFAULT 0,
    analysis_status TEXT,
    analysis_message TEXT,
    analyzed_at TEXT,
    allow_insecure_tls INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS media_items (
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
    search_norm TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (source_id) REFERENCES sources(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_media_source_type ON media_items(source_id, media_type);
CREATE INDEX IF NOT EXISTS idx_media_source_type_cat ON media_items(source_id, media_type, category);
CREATE INDEX IF NOT EXISTS idx_media_source_type_series ON media_items(source_id, media_type, series_title);
CREATE INDEX IF NOT EXISTS idx_media_series ON media_items(source_id, media_type, series_title, season_number, episode_number);
CREATE INDEX IF NOT EXISTS idx_media_title ON media_items(title);

CREATE TABLE IF NOT EXISTS favorites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_item_id INTEGER NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (media_item_id) REFERENCES media_items(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS playback_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_item_id INTEGER,
    source_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    media_type TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'Geral',
    stream_url TEXT NOT NULL,
    logo_url TEXT,
    position_seconds REAL NOT NULL DEFAULT 0,
    duration_seconds REAL NOT NULL DEFAULT 0,
    watched_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (media_item_id) REFERENCES media_items(id) ON DELETE SET NULL,
    FOREIGN KEY (source_id) REFERENCES sources(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_history_watched ON playback_history(watched_at DESC);
CREATE INDEX IF NOT EXISTS idx_history_media ON playback_history(media_item_id);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS epg_programs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL,
    channel_tvg_id TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT,
    category TEXT,
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    FOREIGN KEY (source_id) REFERENCES sources(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_epg_channel_time ON epg_programs(channel_tvg_id, start_utc, end_utc);

CREATE TABLE IF NOT EXISTS downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_item_id INTEGER,
    title TEXT NOT NULL,
    source_url TEXT NOT NULL,
    destination_path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    bytes_downloaded INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (media_item_id) REFERENCES media_items(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS media_metadata_cache (
    cache_key TEXT PRIMARY KEY,
    synopsis TEXT,
    release_year TEXT,
    duration_text TEXT,
    rating_text TEXT,
    genre_text TEXT,
    cast_text TEXT,
    source_origin TEXT,
    checked_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS source_telemetry_stats (
    source_id INTEGER PRIMARY KEY,
    total_duration_seconds REAL NOT NULL DEFAULT 0,
    total_bytes_sent INTEGER NOT NULL DEFAULT 0,
    total_bytes_received INTEGER NOT NULL DEFAULT 0,
    ping_samples_count INTEGER NOT NULL DEFAULT 0,
    ping_sum_ms REAL NOT NULL DEFAULT 0,
    min_ping_ms REAL,
    max_ping_ms REAL,
    last_ping_ms REAL,
    probes_total INTEGER NOT NULL DEFAULT 0,
    probes_lost INTEGER NOT NULL DEFAULT 0,
    last_jitter_ms REAL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (source_id) REFERENCES sources(id) ON DELETE CASCADE
);
"""


class DatabaseError(RuntimeError):
    """Erro encapsulado de operacao SQLite."""


class Database:
    """Gerenciador central de conexoes e transacoes SQLite."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = self._open_connection()
        self.initialize()

    def _open_connection(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=15.0,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.create_function("norm_text", 1, normalize_search_text, deterministic=True)
            conn.create_function("search_match", 2, sqlite_search_match, deterministic=True)
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            conn.execute("PRAGMA temp_store = MEMORY;")
            conn.execute("PRAGMA cache_size = -65536;")
            conn.execute("PRAGMA mmap_size = 268435456;")
            return conn
        except sqlite3.Error as exc:
            logger.error("Erro ao abrir banco SQLite em %s: %s", self.db_path, exc)
            raise DatabaseError(f"Falha ao abrir banco de dados: {exc}") from exc

    def initialize(self) -> None:
        with self._lock:
            try:
                self._conn.executescript(SCHEMA_SQL)
                self._migrate_sources_columns()
                self._migrate_media_items_columns()
                self._conn.execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('version', ?)",
                    (str(SCHEMA_VERSION),),
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                self._conn.rollback()
                logger.error("Erro ao inicializar schema SQLite: %s", exc)
                raise DatabaseError(f"Falha ao inicializar banco de dados: {exc}") from exc

    def _migrate_sources_columns(self) -> None:
        """Adiciona colunas de conexoes, validade, pais e contadores de analise sem perda de dados."""
        existing_cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(sources)").fetchall()
        }
        migrations = [
            ("active_connections", "INTEGER"),
            ("max_connections", "INTEGER"),
            ("expires_at", "TEXT"),
            ("detected_format", "TEXT"),
            ("country_code", "TEXT NOT NULL DEFAULT 'UNKNOWN'"),
            ("is_brazilian", "INTEGER NOT NULL DEFAULT 0"),
            ("live_count", "INTEGER NOT NULL DEFAULT 0"),
            ("movie_count", "INTEGER NOT NULL DEFAULT 0"),
            ("series_count", "INTEGER NOT NULL DEFAULT 0"),
            ("analysis_status", "TEXT"),
            ("analysis_message", "TEXT"),
            ("analyzed_at", "TEXT"),
            ("allow_insecure_tls", "INTEGER NOT NULL DEFAULT 1"),
        ]
        for col_name, col_type in migrations:
            if col_name not in existing_cols:
                self._conn.execute(f"ALTER TABLE sources ADD COLUMN {col_name} {col_type}")

        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sources_priority "
            "ON sources(is_brazilian DESC, country_code, item_count DESC, live_count DESC, id ASC)"
        )

    def _migrate_media_items_columns(self) -> None:
        """Adiciona colunas de sinopse/metadados detalhados e cache de capa em bancos existentes sem perder dados."""
        existing_cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(media_items)").fetchall()
        }
        migrations = [
            ("synopsis", "TEXT"),
            ("release_year", "TEXT"),
            ("duration_text", "TEXT"),
            ("rating_text", "TEXT"),
            ("genre_text", "TEXT"),
            ("cast_text", "TEXT"),
            ("metadata_checked_at", "TEXT"),
            ("thumb_cached", "INTEGER NOT NULL DEFAULT 0"),
            ("search_norm", "TEXT NOT NULL DEFAULT ''"),
        ]
        for col_name, col_type in migrations:
            if col_name not in existing_cols:
                self._conn.execute(f"ALTER TABLE media_items ADD COLUMN {col_name} {col_type}")

        # B-06: remove indice duplicado legado em bancos existentes
        self._conn.execute("DROP INDEX IF EXISTS idx_media_source_cat")

        # M-05: backfill nao-destrutivo de search_norm para registros legados
        needs_backfill = self._conn.execute(
            """
            SELECT 1 FROM media_items
            WHERE search_norm = ''
              AND (COALESCE(title, '') != '' OR COALESCE(category, '') != '')
            LIMIT 1
            """
        ).fetchone()
        if needs_backfill is not None:
            self._conn.execute(
                """
                UPDATE media_items
                SET search_norm = norm_text(
                    COALESCE(title, '') || ' ' || COALESCE(category, '') ||
                    CASE WHEN COALESCE(series_title, '') != '' THEN ' ' || series_title ELSE '' END
                )
                WHERE search_norm = ''
                """
            )

        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_source_type_search "
            "ON media_items(source_id, media_type, search_norm)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_source_thumb_cached "
            "ON media_items(source_id, thumb_cached, id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_logo_url ON media_items(logo_url)"
        )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except sqlite3.Error as exc:
                self._conn.rollback()
                logger.error("Erro em transacao SQLite: %s", exc)
                raise DatabaseError(f"Erro de persistencia no banco de dados: {exc}") from exc
            except Exception:
                self._conn.rollback()
                raise

    def query_all(self, sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
        with self._lock:
            try:
                cursor = self._conn.execute(sql, params)
                return cursor.fetchall()
            except sqlite3.Error as exc:
                logger.error("Erro em query_all: %s", exc)
                raise DatabaseError(f"Erro ao consultar banco de dados: {exc}") from exc

    def query_one(self, sql: str, params: tuple | list = ()) -> sqlite3.Row | None:
        with self._lock:
            try:
                cursor = self._conn.execute(sql, params)
                return cursor.fetchone()
            except sqlite3.Error as exc:
                logger.error("Erro em query_one: %s", exc)
                raise DatabaseError(f"Erro ao consultar banco de dados: {exc}") from exc

    def open_readonly_connection(self) -> sqlite3.Connection:
        """Abre uma conexao SQLite independente em modo somente-leitura (mode=ro, query_only=ON) para workers."""
        try:
            uri = f"file:{self.db_path.resolve().as_posix()}?mode=ro"
            conn = sqlite3.connect(
                uri,
                uri=True,
                timeout=10.0,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.create_function("norm_text", 1, normalize_search_text, deterministic=True)
            conn.create_function("search_match", 2, sqlite_search_match, deterministic=True)
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            conn.execute("PRAGMA temp_store = MEMORY;")
            conn.execute("PRAGMA cache_size = -65536;")
            conn.execute("PRAGMA mmap_size = 268435456;")
            return conn
        except sqlite3.Error as exc:
            logger.error("Erro ao abrir conexao SQLite somente-leitura em %s: %s", self.db_path, exc)
            raise DatabaseError(f"Falha ao abrir conexao somente-leitura: {exc}") from exc

    def optimize_for_read_performance(self) -> dict[str, object]:
        """Valida indices compostos e aquece cache de paginas SQLite em RAM (PRAGMA cache_size / mmap_size)."""
        with self._lock:
            self._conn.execute("PRAGMA cache_size = -65536;")
            self._conn.execute("PRAGMA mmap_size = 268435456;")
            self._conn.execute("PRAGMA temp_store = MEMORY;")
            self._conn.execute("PRAGMA optimize;")
            cache_size = self._conn.execute("PRAGMA cache_size;").fetchone()[0]
            mmap_size = self._conn.execute("PRAGMA mmap_size;").fetchone()[0]
            idx_rows = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='media_items'"
            ).fetchall()
            indexes = sorted(str(r["name"]) for r in idx_rows)
            return {
                "cache_size": int(cache_size),
                "mmap_size": int(mmap_size),
                "indexes": indexes,
            }

    @contextmanager
    def readonly_connection(self) -> Iterator[sqlite3.Connection]:
        conn = self.open_readonly_connection()
        try:
            yield conn
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error as exc:
                logger.warning("Erro ao fechar conexao SQLite: %s", exc)
