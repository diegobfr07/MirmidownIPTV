"""Repositorio de perfis de fontes de conteudo."""

from __future__ import annotations

import sqlite3

from app.core.database import Database
from app.models.entities import SourceProfile, SourceType


def _row_to_source(row: sqlite3.Row) -> SourceProfile:
    keys = row.keys()
    raw_country = (row["country_code"] if "country_code" in keys else None) or "UNKNOWN"
    country_code = str(raw_country).strip().upper() or "UNKNOWN"
    is_br = bool(row["is_brazilian"]) if "is_brazilian" in keys else (country_code == "BR")
    if is_br and country_code in {"", "UNKNOWN"}:
        country_code = "BR"
    return SourceProfile(
        id=row["id"],
        name=row["name"],
        source_type=SourceType(row["source_type"]),
        url_or_path=row["url_or_path"],
        username=row["username"],
        credential_ref=row["credential_ref"],
        epg_url=row["epg_url"],
        is_active=bool(row["is_active"]),
        last_sync_at=row["last_sync_at"],
        last_status=row["last_status"],
        last_status_message=row["last_status_message"],
        item_count=int(row["item_count"] or 0),
        active_connections=row["active_connections"] if "active_connections" in keys else None,
        max_connections=row["max_connections"] if "max_connections" in keys else None,
        expires_at=row["expires_at"] if "expires_at" in keys else None,
        detected_format=row["detected_format"] if "detected_format" in keys else None,
        country_code=country_code,
        is_brazilian=is_br,
        live_count=int(row["live_count"] or 0) if "live_count" in keys else 0,
        movie_count=int(row["movie_count"] or 0) if "movie_count" in keys else 0,
        series_count=int(row["series_count"] or 0) if "series_count" in keys else 0,
        analysis_status=row["analysis_status"] if "analysis_status" in keys else None,
        analysis_message=row["analysis_message"] if "analysis_message" in keys else None,
        analyzed_at=row["analyzed_at"] if "analyzed_at" in keys else None,
        allow_insecure_tls=(
            bool(row["allow_insecure_tls"])
            if "allow_insecure_tls" in keys and row["allow_insecure_tls"] is not None
            else True
        ),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


_PRIORITY_ORDER_SQL = """
    CASE
        WHEN is_brazilian = 1 OR upper(coalesce(country_code, '')) = 'BR' THEN 0
        WHEN upper(coalesce(country_code, '')) NOT IN ('', 'UNKNOWN') THEN 1
        ELSE 2
    END ASC,
    item_count DESC,
    live_count DESC,
    id ASC
"""


class SourceRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def list_all(self) -> list[SourceProfile]:
        """Lista todas as fontes em ordem estrita: Brasil (total DESC) -> Internacional (total DESC) -> Nao identificado (total DESC)."""
        rows = self._db.query_all(f"SELECT * FROM sources ORDER BY {_PRIORITY_ORDER_SQL}")
        return [_row_to_source(r) for r in rows]

    def list_needing_analysis(
        self,
        *,
        include_zero_counts: bool = True,
        force_all: bool = False,
    ) -> list[SourceProfile]:
        """Retorna fontes aprovadas pendentes de analise (ou com contadores zerados), priorizando backfill local e Xtream."""
        base_filter = "(lower(coalesce(last_status, '')) = 'ok' OR is_active = 1)"
        if force_all:
            where_sql = base_filter
        elif include_zero_counts:
            where_sql = (
                f"{base_filter} AND ("
                "analyzed_at IS NULL "
                "OR (item_count <= 0 AND coalesce(analysis_status, '') NOT IN ('ok', 'empty'))"
                ")"
            )
        else:
            where_sql = f"{base_filter} AND analyzed_at IS NULL"

        rows = self._db.query_all(
            f"""
            SELECT s.*
            FROM sources s
            WHERE {where_sql}
            ORDER BY
                CASE WHEN EXISTS (SELECT 1 FROM media_items m WHERE m.source_id = s.id LIMIT 1) THEN 0 ELSE 1 END ASC,
                CASE
                    WHEN s.source_type = 'xtream' OR lower(s.url_or_path) LIKE '%get.php%' THEN 0
                    WHEN s.source_type = 'm3u_file' THEN 1
                    ELSE 2
                END ASC,
                s.is_active DESC,
                s.id ASC
            """
        )
        return [_row_to_source(r) for r in rows]

    def get_by_id(self, source_id: int) -> SourceProfile | None:
        row = self._db.query_one("SELECT * FROM sources WHERE id = ?", (source_id,))
        return _row_to_source(row) if row else None

    def get_active(self) -> SourceProfile | None:
        row = self._db.query_one("SELECT * FROM sources WHERE is_active = 1 LIMIT 1")
        if row:
            return _row_to_source(row)
        first = self._db.query_one("SELECT * FROM sources ORDER BY id ASC LIMIT 1")
        return _row_to_source(first) if first else None

    def create(self, source: SourceProfile) -> SourceProfile:
        with self._db.transaction() as conn:
            if source.is_active:
                conn.execute("UPDATE sources SET is_active = 0")
            country = (source.country_code or "UNKNOWN").strip().upper() or "UNKNOWN"
            is_br = 1 if (source.is_brazilian or country == "BR") else 0
            if is_br and country == "UNKNOWN":
                country = "BR"
            cursor = conn.execute(
                """
                INSERT INTO sources (
                    name, source_type, url_or_path, username, credential_ref,
                    epg_url, is_active, last_sync_at, last_status,
                    last_status_message, item_count,
                    detected_format, country_code, is_brazilian,
                    live_count, movie_count, series_count,
                    analysis_status, analysis_message, analyzed_at,
                    allow_insecure_tls
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source.name.strip(),
                    source.source_type.value,
                    source.url_or_path.strip(),
                    source.username,
                    source.credential_ref,
                    source.epg_url,
                    1 if source.is_active else 0,
                    source.last_sync_at,
                    source.last_status,
                    source.last_status_message,
                    source.item_count,
                    source.detected_format,
                    country,
                    is_br,
                    int(source.live_count or 0),
                    int(source.movie_count or 0),
                    int(source.series_count or 0),
                    source.analysis_status,
                    source.analysis_message,
                    source.analyzed_at,
                    1 if source.allow_insecure_tls else 0,
                ),
            )
            source_id = int(cursor.lastrowid)
        created = self.get_by_id(source_id)
        if created is None:
            raise RuntimeError(f"Fonte {source_id} nao encontrada apos criacao.")
        return created

    def update(self, source: SourceProfile) -> SourceProfile:
        if source.id is None:
            raise ValueError("SourceProfile.id e obrigatorio para atualizacao.")
        with self._db.transaction() as conn:
            if source.is_active:
                conn.execute("UPDATE sources SET is_active = 0 WHERE id != ?", (source.id,))
            conn.execute(
                """
                UPDATE sources
                SET name = ?,
                    source_type = ?,
                    url_or_path = ?,
                    username = ?,
                    credential_ref = ?,
                    epg_url = ?,
                    is_active = ?,
                    allow_insecure_tls = ?,
                    updated_at = datetime('now')
                WHERE id = ?
                """,
                (
                    source.name.strip(),
                    source.source_type.value,
                    source.url_or_path.strip(),
                    source.username,
                    source.credential_ref,
                    source.epg_url,
                    1 if source.is_active else 0,
                    1 if source.allow_insecure_tls else 0,
                    source.id,
                ),
            )
        updated = self.get_by_id(source.id)
        if updated is None:
            raise RuntimeError(f"Fonte {source.id} nao encontrada apos atualizacao.")
        return updated

    def set_active(self, source_id: int) -> SourceProfile | None:
        with self._db.transaction() as conn:
            conn.execute("UPDATE sources SET is_active = 0")
            conn.execute(
                "UPDATE sources SET is_active = 1, updated_at = datetime('now') WHERE id = ?",
                (source_id,),
            )
        return self.get_by_id(source_id)

    def update_status(
        self,
        source_id: int,
        status: str,
        message: str,
        *,
        item_count: int | None = None,
        mark_synced: bool = False,
        active_connections: int | None = None,
        max_connections: int | None = None,
        expires_at: str | None = None,
        country_code: str | None = None,
        is_brazilian: bool | None = None,
    ) -> None:
        sets = [
            "last_status = ?",
            "last_status_message = ?",
            "updated_at = datetime('now')",
        ]
        params: list[object] = [status, message]

        if item_count is not None:
            sets.append("item_count = ?")
            params.append(int(item_count))
        if mark_synced:
            sets.append("last_sync_at = datetime('now')")
        if active_connections is not None:
            sets.append("active_connections = ?")
            params.append(int(active_connections))
        if max_connections is not None:
            sets.append("max_connections = ?")
            params.append(int(max_connections))
        if expires_at is not None:
            sets.append("expires_at = ?")
            params.append(expires_at)
        if country_code is not None:
            sets.append("country_code = ?")
            params.append(str(country_code).strip().upper() or "UNKNOWN")
        if is_brazilian is not None:
            sets.append("is_brazilian = ?")
            params.append(1 if is_brazilian else 0)

        params.append(source_id)
        with self._db.transaction() as conn:
            conn.execute(f"UPDATE sources SET {', '.join(sets)} WHERE id = ?", params)

    def update_analysis(
        self,
        source_id: int,
        *,
        detected_format: str | None = None,
        country_code: str | None = None,
        is_brazilian: bool | None = None,
        live_count: int | None = None,
        movie_count: int | None = None,
        series_count: int | None = None,
        item_count: int | None = None,
        analysis_status: str = "ok",
        analysis_message: str = "",
        active_connections: int | None = None,
        max_connections: int | None = None,
        expires_at: str | None = None,
        analyzed_at: str | None = None,
    ) -> None:
        """Persiste resultado da analise automatica (formato, pais, contadores e data)."""
        sets = [
            "analysis_status = ?",
            "analysis_message = ?",
            "updated_at = datetime('now')",
        ]
        params: list[object] = [analysis_status, analysis_message]

        if analyzed_at is not None:
            sets.append("analyzed_at = ?")
            params.append(analyzed_at)
        else:
            sets.append("analyzed_at = datetime('now')")

        if detected_format is not None:
            sets.append("detected_format = ?")
            params.append(detected_format)

        if country_code is not None:
            norm_country = str(country_code).strip().upper() or "UNKNOWN"
            sets.append("country_code = ?")
            params.append(norm_country)
            if is_brazilian is None:
                is_brazilian = norm_country == "BR"

        if is_brazilian is not None:
            sets.append("is_brazilian = ?")
            params.append(1 if is_brazilian else 0)

        if live_count is not None:
            sets.append("live_count = ?")
            params.append(max(0, int(live_count)))
        if movie_count is not None:
            sets.append("movie_count = ?")
            params.append(max(0, int(movie_count)))
        if series_count is not None:
            sets.append("series_count = ?")
            params.append(max(0, int(series_count)))
        if item_count is not None:
            sets.append("item_count = ?")
            params.append(max(0, int(item_count)))
        if active_connections is not None:
            sets.append("active_connections = ?")
            params.append(int(active_connections))
        if max_connections is not None:
            sets.append("max_connections = ?")
            params.append(int(max_connections))
        if expires_at is not None:
            sets.append("expires_at = ?")
            params.append(expires_at)

        params.append(source_id)
        with self._db.transaction() as conn:
            conn.execute(f"UPDATE sources SET {', '.join(sets)} WHERE id = ?", params)

    def delete(self, source_id: int) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
