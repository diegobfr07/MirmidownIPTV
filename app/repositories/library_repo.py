"""Repositorio de favoritos, historico de reproducao e configuracoes do usuario."""

from __future__ import annotations

from app.core.config import DEFAULT_SETTINGS
from app.core.database import Database
from app.models.entities import HistoryEntry, MediaItem, MediaType
from app.repositories.media_repo import _row_to_media_item


class LibraryRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    # --- Favoritos ---

    def is_favorite(self, media_item_id: int) -> bool:
        row = self._db.query_one(
            "SELECT 1 FROM favorites WHERE media_item_id = ?",
            (media_item_id,),
        )
        return row is not None

    def toggle_favorite(self, media_item_id: int) -> bool:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT id FROM favorites WHERE media_item_id = ?",
                (media_item_id,),
            ).fetchone()
            if row:
                conn.execute("DELETE FROM favorites WHERE media_item_id = ?", (media_item_id,))
                return False
            conn.execute(
                "INSERT INTO favorites (media_item_id) VALUES (?)",
                (media_item_id,),
            )
            return True

    def list_favorites(self, source_id: int | None = None, limit: int = 200) -> list[MediaItem]:
        if source_id is not None:
            rows = self._db.query_all(
                """
                SELECT m.*, 1 AS is_favorite
                FROM favorites f
                JOIN media_items m ON m.id = f.media_item_id
                WHERE m.source_id = ?
                ORDER BY f.created_at DESC
                LIMIT ?
                """,
                (source_id, limit),
            )
        else:
            rows = self._db.query_all(
                """
                SELECT m.*, 1 AS is_favorite
                FROM favorites f
                JOIN media_items m ON m.id = f.media_item_id
                ORDER BY f.created_at DESC
                LIMIT ?
                """,
                (limit,),
            )
        return [_row_to_media_item(r) for r in rows]

    # --- Historico ---

    def record_playback(
        self,
        item: MediaItem,
        *,
        position_seconds: float = 0.0,
        duration_seconds: float = 0.0,
    ) -> None:
        with self._db.transaction() as conn:
            if item.id is not None:
                existing = conn.execute(
                    "SELECT id FROM playback_history WHERE media_item_id = ?",
                    (item.id,),
                ).fetchone()
            else:
                existing = conn.execute(
                    "SELECT id FROM playback_history WHERE source_id = ? AND stream_url = ?",
                    (item.source_id, item.stream_url),
                ).fetchone()

            if existing:
                conn.execute(
                    """
                    UPDATE playback_history
                    SET title = ?,
                        category = ?,
                        logo_url = ?,
                        position_seconds = ?,
                        duration_seconds = ?,
                        watched_at = datetime('now')
                    WHERE id = ?
                    """,
                    (
                        item.title,
                        item.category,
                        item.logo_url,
                        max(0.0, float(position_seconds)),
                        max(0.0, float(duration_seconds)),
                        existing["id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO playback_history (
                        media_item_id, source_id, title, media_type, category,
                        stream_url, logo_url, position_seconds, duration_seconds
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.id,
                        item.source_id,
                        item.title,
                        item.media_type.value,
                        item.category,
                        item.stream_url,
                        item.logo_url,
                        max(0.0, float(position_seconds)),
                        max(0.0, float(duration_seconds)),
                    ),
                )

    def list_history(self, source_id: int | None = None, limit: int = 100) -> list[HistoryEntry]:
        if source_id is not None:
            rows = self._db.query_all(
                """
                SELECT * FROM playback_history
                WHERE source_id = ?
                ORDER BY watched_at DESC
                LIMIT ?
                """,
                (source_id, limit),
            )
        else:
            rows = self._db.query_all(
                """
                SELECT * FROM playback_history
                ORDER BY watched_at DESC
                LIMIT ?
                """,
                (limit,),
            )
        return [
            HistoryEntry(
                id=r["id"],
                media_item_id=r["media_item_id"],
                source_id=r["source_id"],
                title=r["title"],
                media_type=MediaType(r["media_type"]),
                category=r["category"] or "Geral",
                stream_url=r["stream_url"],
                logo_url=r["logo_url"],
                position_seconds=float(r["position_seconds"] or 0.0),
                duration_seconds=float(r["duration_seconds"] or 0.0),
                watched_at=r["watched_at"],
            )
            for r in rows
        ]

    def get_resume_position(self, media_item_id: int) -> float:
        row = self._db.query_one(
            "SELECT position_seconds, duration_seconds FROM playback_history WHERE media_item_id = ?",
            (media_item_id,),
        )
        if not row:
            return 0.0
        pos = float(row["position_seconds"] or 0.0)
        dur = float(row["duration_seconds"] or 0.0)
        if dur > 0 and pos / dur >= 0.95:
            return 0.0
        return pos

    def remove_history_entry(self, history_id: int) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM playback_history WHERE id = ?", (history_id,))

    def clear_history(self) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM playback_history")

    # --- Configuracoes ---

    def get_setting(self, key: str, default: str | None = None) -> str:
        row = self._db.query_one("SELECT value FROM app_settings WHERE key = ?", (key,))
        if row:
            return str(row["value"])
        if default is not None:
            return default
        return DEFAULT_SETTINGS.get(key, "")

    def set_setting(self, key: str, value: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
                (key, str(value)),
            )

    def get_all_settings(self) -> dict[str, str]:
        merged = dict(DEFAULT_SETTINGS)
        rows = self._db.query_all("SELECT key, value FROM app_settings")
        for row in rows:
            merged[str(row["key"])] = str(row["value"])
        return merged
