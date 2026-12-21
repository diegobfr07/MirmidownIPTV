"""Repositorio de catalogo de midias (TV ao vivo, Filmes e Series)."""

from __future__ import annotations

import json
import re
import sqlite3

from app.core.database import (
    Database,
    build_media_search_norm,
    normalize_search_text,
    tokenize_search_query,
)
from app.models.entities import MediaItem, MediaType, SeriesSummary

_SEASON_EP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bS(\d{1,2})\s*[-_.]?\s*E(\d{1,3})\b", re.IGNORECASE),
    re.compile(r"\bT(\d{1,2})\s*[-_.]?\s*E(?:P)?\.?\s*(\d{1,3})\b", re.IGNORECASE),
    re.compile(r"\b(\d{1,2})x(\d{1,3})\b", re.IGNORECASE),
    re.compile(
        r"\b(?:Temporada|Temp\.?|Season)\s*(\d{1,2})\b.*?\b(?:Epis[oó]dio|Ep\.?)\s*(\d{1,3})\b",
        re.IGNORECASE,
    ),
)
_EP_ONLY_PATTERN = re.compile(r"\b(?:Epis[oó]dio|Ep\.?)\s*(\d{1,3})\b", re.IGNORECASE)
_SERIES_TITLE_STRIP_PATTERN = re.compile(
    r"(?:\s*[-–—|:]\s*)?(?:\bS\d{1,2}\s*[-_.]?\s*E\d{1,3}\b|\bT\d{1,2}\s*[-_.]?\s*E(?:P)?\.?\s*\d{1,3}\b|"
    r"\b\d{1,2}x\d{1,3}\b|\b(?:Temporada|Temp\.?|Season)\s*\d{1,2}\b|\b(?:Epis[oó]dio|Ep\.?)\s*\d{1,3}\b).*$",
    re.IGNORECASE,
)


def parse_season_episode_from_title(title: str) -> tuple[int | None, int | None]:
    """Extrai (temporada, episodio) de padroes comuns como S01E02, 1x02, T01E02, Ep. 02, Episodio 2."""
    raw = (title or "").strip()
    if not raw:
        return (None, None)
    for pat in _SEASON_EP_PATTERNS:
        m = pat.search(raw)
        if m:
            return (int(m.group(1)), int(m.group(2)))
    m_ep = _EP_ONLY_PATTERN.search(raw)
    if m_ep:
        return (None, int(m_ep.group(1)))
    return (None, None)


def extract_series_base_title(title: str) -> str:
    """Extrai o nome base da serie removendo marcadores de temporada/episodio."""
    raw = (title or "").strip()
    if not raw:
        return ""
    cleaned = _SERIES_TITLE_STRIP_PATTERN.sub("", raw).strip(" -–—|:")
    return cleaned or raw


def has_episode_pattern(title: str) -> bool:
    """Retorna True se o titulo contiver padrao explicito de episodio (S01E02, S01 E02, 1x02, T01E02, Ep. 2)."""
    s, e = parse_season_episode_from_title(title)
    return s is not None or e is not None


def format_episode_code(season: int | None, episode: int | None, title: str = "") -> str:
    """Formata codigo compacto (ex.: S01E02) a partir dos campos estruturados ou do titulo."""
    p_season, p_ep = parse_season_episode_from_title(title)
    eff_s = season if (season is not None and season > 0) else p_season
    eff_e = episode if (episode is not None and episode > 0) else p_ep
    if eff_s is not None and eff_e is not None:
        return f"S{eff_s:02d}E{eff_e:02d}"
    if eff_e is not None:
        return f"EP {eff_e:02d}"
    return ""


def _row_to_media_item(row: sqlite3.Row) -> MediaItem:
    raw_extra = row["extra_metadata"] or "{}"
    try:
        extra = json.loads(raw_extra)
        if not isinstance(extra, dict):
            extra = {}
    except json.JSONDecodeError:
        extra = {}

    is_fav = False
    if "is_favorite" in row.keys():
        is_fav = bool(row["is_favorite"])

    return MediaItem(
        id=row["id"],
        source_id=row["source_id"],
        external_id=row["external_id"],
        title=row["title"],
        media_type=MediaType(row["media_type"]),
        category=row["category"] or "Geral",
        stream_url=row["stream_url"],
        logo_url=row["logo_url"],
        tvg_id=row["tvg_id"],
        tvg_name=row["tvg_name"],
        series_title=row["series_title"],
        season_number=row["season_number"],
        episode_number=row["episode_number"],
        year=row["year"],
        duration_seconds=row["duration_seconds"],
        extra_metadata=extra,
        is_favorite=is_fav,
    )


def _build_search_sql(tokens: list[str], col: str = "search_norm") -> tuple[str, list[str]]:
    """Monta predicado parametrizado instr(col, ?) > 0 para busca rapida sem acentos por substring."""
    if not tokens:
        return ("", [])
    return (" AND ".join(f"instr({col}, ?) > 0" for _ in tokens), list(tokens))


class MediaRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def replace_source_items(self, source_id: int, items: list[MediaItem]) -> int:
        """Substitui o catalogo da fonte em lote preservando favoritos por stream_url."""
        with self._db.transaction() as conn:
            prev_fav_rows = conn.execute(
                """
                SELECT m.stream_url
                FROM favorites f
                JOIN media_items m ON m.id = f.media_item_id
                WHERE m.source_id = ?
                """,
                (source_id,),
            ).fetchall()
            prev_fav_urls = {r["stream_url"] for r in prev_fav_rows}

            conn.execute("DELETE FROM media_items WHERE source_id = ?", (source_id,))

            rows_to_insert = [
                (
                    source_id,
                    item.external_id,
                    item.title,
                    item.media_type.value,
                    item.category or "Geral",
                    item.stream_url,
                    item.logo_url,
                    item.tvg_id,
                    item.tvg_name,
                    item.series_title,
                    item.season_number,
                    item.episode_number,
                    item.year,
                    item.duration_seconds,
                    json.dumps(item.extra_metadata, ensure_ascii=False),
                    build_media_search_norm(item.title, item.category or "Geral", item.series_title),
                )
                for item in items
            ]

            if rows_to_insert:
                conn.executemany(
                    """
                    INSERT INTO media_items (
                        source_id, external_id, title, media_type, category,
                        stream_url, logo_url, tvg_id, tvg_name, series_title,
                        season_number, episode_number, year, duration_seconds,
                        extra_metadata, search_norm
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows_to_insert,
                )

            if prev_fav_urls:
                for fav_url in prev_fav_urls:
                    row = conn.execute(
                        "SELECT id FROM media_items WHERE source_id = ? AND stream_url = ? LIMIT 1",
                        (source_id, fav_url),
                    ).fetchone()
                    if row:
                        conn.execute(
                            "INSERT OR IGNORE INTO favorites (media_item_id) VALUES (?)",
                            (row["id"],),
                        )

        return len(rows_to_insert)

    def get_by_id(self, item_id: int) -> MediaItem | None:
        row = self._db.query_one(
            """
            SELECT m.*, CASE WHEN f.id IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
            FROM media_items m
            LEFT JOIN favorites f ON f.media_item_id = m.id
            WHERE m.id = ?
            """,
            (item_id,),
        )
        return _row_to_media_item(row) if row else None

    def open_readonly_connection(self) -> sqlite3.Connection:
        return self._db.open_readonly_connection()

    def _exec_all(
        self,
        sql: str,
        params: tuple | list = (),
        *,
        conn: sqlite3.Connection | None = None,
    ) -> list[sqlite3.Row]:
        if conn is not None:
            return conn.execute(sql, params).fetchall()
        return self._db.query_all(sql, params)

    def list_categories(
        self,
        source_id: int,
        media_type: MediaType,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> list[tuple[str, int]]:
        rows = self._exec_all(
            """
            SELECT category, COUNT(*) AS cnt
            FROM media_items
            WHERE source_id = ? AND media_type = ?
            GROUP BY category
            ORDER BY lower(category) ASC
            """,
            (source_id, media_type.value),
            conn=conn,
        )
        return [(r["category"] or "Geral", int(r["cnt"])) for r in rows]

    def list_items(
        self,
        source_id: int,
        media_type: MediaType,
        *,
        category: str | None = None,
        search: str | None = None,
        limit: int = 300,
        offset: int = 0,
        conn: sqlite3.Connection | None = None,
    ) -> list[MediaItem]:
        clauses = ["m.source_id = ?", "m.media_type = ?"]
        params: list[object] = [source_id, media_type.value]

        if category and category != "Todas":
            clauses.append("m.category = ?")
            params.append(category)

        tokens = tokenize_search_query(search)
        if tokens:
            search_sql, search_params = _build_search_sql(tokens, "m.search_norm")
            clauses.append(search_sql)
            params.extend(search_params)

        params.extend([limit, offset])
        sql = f"""
            SELECT m.*, CASE WHEN f.id IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
            FROM media_items m
            LEFT JOIN favorites f ON f.media_item_id = m.id
            WHERE {' AND '.join(clauses)}
            ORDER BY lower(m.title) ASC
            LIMIT ? OFFSET ?
        """
        rows = self._exec_all(sql, params, conn=conn)
        return [_row_to_media_item(r) for r in rows]

    def list_series_summaries(
        self,
        source_id: int,
        *,
        category: str | None = None,
        search: str | None = None,
        limit: int = 200,
        offset: int = 0,
        conn: sqlite3.Connection | None = None,
    ) -> list[SeriesSummary]:
        clauses = ["source_id = ?", "media_type = ?"]
        params: list[object] = [source_id, MediaType.SERIES.value]

        if category and category != "Todas":
            clauses.append("category = ?")
            params.append(category)

        tokens = tokenize_search_query(search)
        if tokens:
            search_sql, search_params = _build_search_sql(tokens, "search_norm")
            clauses.append(search_sql)
            params.extend(search_params)

        params.extend([limit, offset])
        sql = f"""
            SELECT
                source_id,
                COALESCE(NULLIF(series_title, ''), title) AS grp_title,
                MIN(category) AS category,
                MAX(logo_url) AS poster_url,
                COUNT(DISTINCT COALESCE(season_number, 1)) AS season_count,
                COUNT(*) AS episode_count
            FROM media_items
            WHERE {' AND '.join(clauses)}
            GROUP BY COALESCE(NULLIF(series_title, ''), title)
            ORDER BY lower(grp_title) ASC
            LIMIT ? OFFSET ?
        """
        rows = self._exec_all(sql, params, conn=conn)
        return [
            SeriesSummary(
                source_id=int(r["source_id"]),
                series_title=r["grp_title"],
                category=r["category"] or "Geral",
                poster_url=r["poster_url"],
                season_count=int(r["season_count"] or 1),
                episode_count=int(r["episode_count"] or 0),
            )
            for r in rows
        ]

    def list_series_episodes(self, source_id: int, series_title: str) -> list[MediaItem]:
        clean_target = (series_title or "").strip()
        rows = self._db.query_all(
            """
            SELECT m.*, CASE WHEN f.id IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
            FROM media_items m
            LEFT JOIN favorites f ON f.media_item_id = m.id
            WHERE m.source_id = ?
              AND m.media_type = ?
              AND COALESCE(NULLIF(m.series_title, ''), m.title) = ?
            ORDER BY
                COALESCE(m.season_number, 1) ASC,
                COALESCE(m.episode_number, 0) ASC,
                lower(m.title) ASC
            """,
            (source_id, MediaType.SERIES.value, clean_target),
        )
        items = [_row_to_media_item(r) for r in rows]
        if items:
            return sorted(items, key=self._episode_sort_key)

        # Fallback: agrupa episodios sem series_title preenchido ou com titulo base equivalente
        base_target = extract_series_base_title(clean_target)
        if not base_target:
            return []
        like = f"{base_target}%"
        cand_rows = self._db.query_all(
            """
            SELECT m.*, CASE WHEN f.id IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
            FROM media_items m
            LEFT JOIN favorites f ON f.media_item_id = m.id
            WHERE m.source_id = ?
              AND (
                  lower(COALESCE(m.series_title, '')) = lower(?)
                  OR m.title LIKE ?
              )
            """,
            (source_id, base_target, like),
        )
        base_low = base_target.lower()
        matched: list[MediaItem] = []
        seen_ids: set[int] = set()
        for r in cand_rows:
            cand = _row_to_media_item(r)
            if cand.media_type != MediaType.SERIES and not has_episode_pattern(cand.title):
                continue
            cand_base = extract_series_base_title((cand.series_title or "").strip() or cand.title)
            if cand_base.lower() == base_low:
                if cand.id is not None:
                    if cand.id in seen_ids:
                        continue
                    seen_ids.add(cand.id)
                matched.append(cand)
        return sorted(matched, key=self._episode_sort_key)

    @staticmethod
    def _episode_sort_key(ep: MediaItem) -> tuple[int, int, str, int]:
        parsed_s, parsed_e = parse_season_episode_from_title(ep.title)
        eff_season = ep.season_number if (ep.season_number is not None and ep.season_number > 0) else (parsed_s or 1)
        eff_episode = ep.episode_number if (ep.episode_number is not None and ep.episode_number > 0) else (parsed_e or 0)
        return (int(eff_season), int(eff_episode), (ep.title or "").lower(), int(ep.id or 0))

    def get_next_series_episode(self, item_id: int) -> MediaItem | None:
        """Retorna o proximo episodio da mesma serie (incluindo virada de temporada S01E10 -> S02E01)."""
        current = self.get_by_id(item_id)
        if current is None or current.media_type != MediaType.SERIES:
            return None

        base_title = (current.series_title or "").strip() or extract_series_base_title(current.title)
        if not base_title:
            return None

        episodes = self.list_series_episodes(current.source_id, base_title)

        # Fallback caso series_title nao tenha sido preenchido no banco mas os titulos compartilhem o nome base
        if len(episodes) <= 1:
            like = f"{base_title}%"
            rows = self._db.query_all(
                """
                SELECT m.*, CASE WHEN f.id IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
                FROM media_items m
                LEFT JOIN favorites f ON f.media_item_id = m.id
                WHERE m.source_id = ?
                  AND m.media_type = ?
                  AND (COALESCE(m.series_title, '') = ? OR m.title LIKE ?)
                """,
                (current.source_id, MediaType.SERIES.value, base_title, like),
            )
            by_id: dict[int, MediaItem] = {}
            base_low = base_title.lower()
            for row in rows:
                cand = _row_to_media_item(row)
                cand_base = (cand.series_title or "").strip() or extract_series_base_title(cand.title)
                if cand_base.lower() == base_low and cand.id is not None:
                    by_id[cand.id] = cand
            if by_id:
                episodes = list(by_id.values())

        if not episodes:
            return None

        ordered = sorted(episodes, key=self._episode_sort_key)

        cur_idx: int | None = None
        for idx, ep in enumerate(ordered):
            if current.id is not None and ep.id == current.id:
                cur_idx = idx
                break
        if cur_idx is None:
            for idx, ep in enumerate(ordered):
                if ep.stream_url == current.stream_url:
                    cur_idx = idx
                    break

        if cur_idx is None or cur_idx + 1 >= len(ordered):
            return None
        return ordered[cur_idx + 1]

    def search_global(
        self,
        query: str,
        *,
        source_id: int | None = None,
        limit: int = 120,
    ) -> list[MediaItem]:
        tokens = tokenize_search_query(query)
        if not tokens:
            return []
        search_sql, search_params = _build_search_sql(tokens, "m.search_norm")
        if source_id is not None:
            sql = f"""
                SELECT m.*, CASE WHEN f.id IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
                FROM media_items m
                LEFT JOIN favorites f ON f.media_item_id = m.id
                WHERE m.source_id = ?
                  AND {search_sql}
                ORDER BY
                    CASE m.media_type WHEN 'live' THEN 0 WHEN 'movie' THEN 1 ELSE 2 END,
                    lower(m.title) ASC
                LIMIT ?
            """
            rows = self._db.query_all(sql, (source_id, *search_params, limit))
        else:
            sql = f"""
                SELECT m.*, CASE WHEN f.id IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
                FROM media_items m
                LEFT JOIN favorites f ON f.media_item_id = m.id
                WHERE {search_sql}
                ORDER BY
                    CASE m.media_type WHEN 'live' THEN 0 WHEN 'movie' THEN 1 ELSE 2 END,
                    lower(m.title) ASC
                LIMIT ?
            """
            rows = self._db.query_all(sql, (*search_params, limit))
        return [_row_to_media_item(r) for r in rows]

    def search_global_grouped(
        self,
        query: str,
        *,
        source_id: int | None = None,
        live_limit: int = 60,
        movie_limit: int = 60,
        series_limit: int = 60,
    ) -> dict[str, list]:
        """Busca global agrupando episodios sob o card principal da serie com contagem total de temporadas/episodios."""
        cleaned = (query or "").strip()
        raw_tokens = tokenize_search_query(cleaned)
        if not raw_tokens:
            return {"live": [], "movie": [], "series": []}

        q_season, q_ep = parse_season_episode_from_title(cleaned)
        base_query = extract_series_base_title(cleaned) if (q_season is not None or q_ep is not None) else cleaned
        base_query = base_query.strip() or cleaned

        raw_norm = " ".join(raw_tokens)
        base_tokens = tokenize_search_query(base_query) or raw_tokens
        base_norm = " ".join(base_tokens) or raw_norm
        raw_sql_m, raw_params = _build_search_sql(raw_tokens, "m.search_norm")

        # 1. Canais ao vivo
        if source_id is not None:
            live_rows = self._db.query_all(
                f"""
                SELECT m.*, CASE WHEN f.id IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
                FROM media_items m
                LEFT JOIN favorites f ON f.media_item_id = m.id
                WHERE m.source_id = ? AND m.media_type = 'live'
                  AND {raw_sql_m}
                ORDER BY lower(m.title) ASC
                LIMIT ?
                """,
                (source_id, *raw_params, live_limit),
            )
        else:
            live_rows = self._db.query_all(
                f"""
                SELECT m.*, CASE WHEN f.id IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
                FROM media_items m
                LEFT JOIN favorites f ON f.media_item_id = m.id
                WHERE m.media_type = 'live'
                  AND {raw_sql_m}
                ORDER BY lower(m.title) ASC
                LIMIT ?
                """,
                (*raw_params, live_limit),
            )
        live_items = [_row_to_media_item(r) for r in live_rows]

        # 2. Filmes (desvia itens com padrao explicito de episodio S01E02/1x02 para agrupamento de series)
        if source_id is not None:
            movie_rows = self._db.query_all(
                f"""
                SELECT m.*, CASE WHEN f.id IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
                FROM media_items m
                LEFT JOIN favorites f ON f.media_item_id = m.id
                WHERE m.source_id = ? AND m.media_type = 'movie'
                  AND {raw_sql_m}
                ORDER BY lower(m.title) ASC
                LIMIT ?
                """,
                (source_id, *raw_params, movie_limit * 2),
            )
        else:
            movie_rows = self._db.query_all(
                f"""
                SELECT m.*, CASE WHEN f.id IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
                FROM media_items m
                LEFT JOIN favorites f ON f.media_item_id = m.id
                WHERE m.media_type = 'movie'
                  AND {raw_sql_m}
                ORDER BY lower(m.title) ASC
                LIMIT ?
                """,
                (*raw_params, movie_limit * 2),
            )

        movies_out: list[MediaItem] = []
        extra_series_seeds: list[tuple[int, str, str, str | None, int | None]] = []
        for r in movie_rows:
            it = _row_to_media_item(r)
            if has_episode_pattern(it.title):
                ep_s, _ = parse_season_episode_from_title(it.title)
                extra_series_seeds.append(
                    (it.source_id, extract_series_base_title(it.title), it.category, it.logo_url, ep_s)
                )
            elif len(movies_out) < movie_limit:
                movies_out.append(it)

        # 3. Series agrupadas pelo titulo base (suporta busca por nome da serie OU por episodio especifico)
        raw_sql_s, raw_params_s = _build_search_sql(raw_tokens, "search_norm")
        series_params: list[object] = []
        if source_id is not None:
            src_clause = "source_id = ? AND media_type = 'series'"
            series_params.append(source_id)
        else:
            src_clause = "media_type = 'series'"

        if base_norm != raw_norm:
            base_sql_s, base_params_s = _build_search_sql(base_tokens, "search_norm")
            where_series = f"{src_clause} AND (({raw_sql_s}) OR ({base_sql_s}))"
            series_params.extend(raw_params_s)
            series_params.extend(base_params_s)
        else:
            where_series = f"{src_clause} AND {raw_sql_s}"
            series_params.extend(raw_params_s)

        series_params.append(series_limit * 4)
        grp_rows = self._db.query_all(
            f"""
            SELECT
                source_id,
                COALESCE(NULLIF(series_title, ''), title) AS raw_group,
                MIN(category) AS category,
                MAX(logo_url) AS poster_url,
                COUNT(DISTINCT COALESCE(season_number, 1)) AS matched_seasons,
                COUNT(*) AS matched_episodes,
                MIN(season_number) AS min_season
            FROM media_items
            WHERE {where_series}
            GROUP BY source_id, COALESCE(NULLIF(series_title, ''), title)
            ORDER BY lower(raw_group) ASC
            LIMIT ?
            """,
            series_params,
        )

        # Normaliza e deduplica pelo titulo base (ex.: "Brooklyn Nine Nine S01E01" -> "Brooklyn Nine Nine")
        grouped_map: dict[tuple[int, str], dict[str, object]] = {}
        for r in grp_rows:
            sid = int(r["source_id"])
            raw_grp = str(r["raw_group"] or "").strip()
            clean_base = extract_series_base_title(raw_grp) or raw_grp
            key = (sid, clean_base.lower())
            entry = grouped_map.get(key)
            if entry is None:
                entry = {
                    "source_id": sid,
                    "series_title": clean_base,
                    "raw_keys": set(),
                    "category": r["category"] or "Séries",
                    "poster_url": r["poster_url"],
                    "matched_season": q_season,
                    "matched_episode": q_ep,
                }
                grouped_map[key] = entry
            entry["raw_keys"].add(raw_grp)  # type: ignore[union-attr]
            if not entry["poster_url"] and r["poster_url"]:
                entry["poster_url"] = r["poster_url"]

        for sid, clean_base, cat, logo, ep_s in extra_series_seeds:
            if not clean_base:
                continue
            key = (sid, clean_base.lower())
            if key not in grouped_map:
                grouped_map[key] = {
                    "source_id": sid,
                    "series_title": clean_base,
                    "raw_keys": {clean_base},
                    "category": cat or "Séries",
                    "poster_url": logo,
                    "matched_season": q_season or ep_s,
                    "matched_episode": q_ep,
                }

        # Recalcula contagem COMPLETA (todas as temporadas e episodios) de cada serie encontrada
        q_low = normalize_search_text(base_query)
        ordered_entries = sorted(
            grouped_map.values(),
            key=lambda e: (
                0 if normalize_search_text(e["series_title"]) == q_low else (1 if normalize_search_text(e["series_title"]).startswith(q_low) else 2),
                normalize_search_text(e["series_title"]),
            ),
        )[:series_limit]

        series_out: list[dict[str, object]] = []
        for entry in ordered_entries:
            sid = int(entry["source_id"])  # type: ignore[arg-type]
            clean_base = str(entry["series_title"])
            raw_keys = list(entry["raw_keys"])  # type: ignore[arg-type]

            ep_rows = self._db.query_all(
                """
                SELECT title, media_type, category, logo_url, series_title, season_number
                FROM media_items
                WHERE source_id = ?
                  AND (
                      lower(COALESCE(series_title, '')) = lower(?)
                      OR title LIKE ?
                  )
                """,
                (sid, clean_base, f"{clean_base}%"),
            )

            seasons_set: set[int] = set()
            ep_count = 0
            best_poster = entry["poster_url"]
            best_cat = str(entry["category"] or "Séries")
            base_low = clean_base.lower()

            for er in ep_rows:
                mtype_str = str(er["media_type"] or "")
                er_title = str(er["title"] or "")
                if mtype_str != MediaType.SERIES.value and not has_episode_pattern(er_title):
                    continue
                er_base = extract_series_base_title(str(er["series_title"] or "").strip() or er_title)
                if er_base.lower() != base_low:
                    continue
                ep_count += 1
                s_num = er["season_number"]
                if s_num is None or int(s_num) <= 0:
                    p_s, _ = parse_season_episode_from_title(er_title)
                    s_num = p_s or 1
                seasons_set.add(int(s_num))
                if not best_poster and er["logo_url"]:
                    best_poster = er["logo_url"]
                if best_cat in {"", "Geral", "Séries"} and er["category"]:
                    best_cat = str(er["category"])

            if ep_count == 0 and raw_keys:
                placeholders = ",".join("?" for _ in raw_keys)
                fb_row = self._db.query_one(
                    f"""
                    SELECT
                        COUNT(DISTINCT COALESCE(season_number, 1)) AS sc,
                        COUNT(*) AS ec,
                        MAX(logo_url) AS poster_url,
                        MIN(category) AS category
                    FROM media_items
                    WHERE source_id = ? AND media_type = 'series'
                      AND COALESCE(NULLIF(series_title, ''), title) IN ({placeholders})
                    """,
                    [sid, *raw_keys],
                )
                if fb_row:
                    ep_count = int(fb_row["ec"] or 0)
                    sc = int(fb_row["sc"] or 1)
                    seasons_set = set(range(1, max(1, sc) + 1))
                    if not best_poster and fb_row["poster_url"]:
                        best_poster = fb_row["poster_url"]
                    if fb_row["category"]:
                        best_cat = str(fb_row["category"])

            matched_season = entry["matched_season"]
            if matched_season is not None and seasons_set and int(matched_season) not in seasons_set:
                matched_season = min(seasons_set)

            series_out.append(
                {
                    "source_id": sid,
                    "media_type": MediaType.SERIES.value,
                    "series_title": clean_base,
                    "title": clean_base,
                    "category": best_cat or "Séries",
                    "poster_url": best_poster or "",
                    "season_count": max(1, len(seasons_set)) if ep_count > 0 else 0,
                    "episode_count": ep_count,
                    "matched_season": int(matched_season) if matched_season is not None else None,
                    "matched_episode": int(entry["matched_episode"]) if entry["matched_episode"] is not None else None,
                }
            )

        return {
            "live": live_items,
            "movie": movies_out,
            "series": series_out,
        }

    def count_by_type(self, source_id: int) -> dict[MediaType, int]:
        rows = self._db.query_all(
            "SELECT media_type, COUNT(*) AS cnt FROM media_items WHERE source_id = ? GROUP BY media_type",
            (source_id,),
        )
        counts = {MediaType.LIVE: 0, MediaType.MOVIE: 0, MediaType.SERIES: 0}
        for row in rows:
            try:
                counts[MediaType(row["media_type"])] = int(row["cnt"])
            except ValueError:
                pass
        return counts

    # --- Metadados detalhados / Sinopse permanente ---

    def get_item_metadata(self, item_id: int) -> dict[str, str | None] | None:
        row = self._db.query_one(
            """
            SELECT synopsis, release_year, duration_text, rating_text, genre_text, cast_text, metadata_checked_at
            FROM media_items
            WHERE id = ?
            """,
            (item_id,),
        )
        if row is None:
            return None
        return {
            "synopsis": row["synopsis"],
            "release_year": row["release_year"],
            "duration_text": row["duration_text"],
            "rating_text": row["rating_text"],
            "genre_text": row["genre_text"],
            "cast_text": row["cast_text"],
            "metadata_checked_at": row["metadata_checked_at"],
        }

    def save_item_metadata(
        self,
        item_id: int,
        *,
        synopsis: str | None = None,
        release_year: str | None = None,
        duration_text: str | None = None,
        rating_text: str | None = None,
        genre_text: str | None = None,
        cast_text: str | None = None,
        source_id: int | None = None,
        series_title: str | None = None,
    ) -> None:
        with self._db.transaction() as conn:
            if source_id is not None and series_title:
                conn.execute(
                    """
                    UPDATE media_items
                    SET synopsis = ?,
                        release_year = ?,
                        duration_text = ?,
                        rating_text = ?,
                        genre_text = ?,
                        cast_text = ?,
                        metadata_checked_at = datetime('now')
                    WHERE source_id = ?
                      AND media_type = 'series'
                      AND COALESCE(NULLIF(series_title, ''), title) = ?
                    """,
                    (
                        synopsis,
                        release_year,
                        duration_text,
                        rating_text,
                        genre_text,
                        cast_text,
                        int(source_id),
                        series_title,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE media_items
                    SET synopsis = ?,
                        release_year = ?,
                        duration_text = ?,
                        rating_text = ?,
                        genre_text = ?,
                        cast_text = ?,
                        metadata_checked_at = datetime('now')
                    WHERE id = ?
                    """,
                    (
                        synopsis,
                        release_year,
                        duration_text,
                        rating_text,
                        genre_text,
                        cast_text,
                        int(item_id),
                    ),
                )

    def get_cached_metadata_by_key(self, cache_key: str) -> dict[str, str | None] | None:
        row = self._db.query_one(
            """
            SELECT synopsis, release_year, duration_text, rating_text, genre_text, cast_text, source_origin, checked_at
            FROM media_metadata_cache
            WHERE cache_key = ?
            """,
            (cache_key,),
        )
        if row is None:
            return None
        return {
            "synopsis": row["synopsis"],
            "release_year": row["release_year"],
            "duration_text": row["duration_text"],
            "rating_text": row["rating_text"],
            "genre_text": row["genre_text"],
            "cast_text": row["cast_text"],
            "source_origin": row["source_origin"],
            "checked_at": row["checked_at"],
        }

    def put_cached_metadata_by_key(
        self,
        cache_key: str,
        *,
        synopsis: str | None = None,
        release_year: str | None = None,
        duration_text: str | None = None,
        rating_text: str | None = None,
        genre_text: str | None = None,
        cast_text: str | None = None,
        source_origin: str = "",
    ) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO media_metadata_cache (
                    cache_key, synopsis, release_year, duration_text, rating_text,
                    genre_text, cast_text, source_origin, checked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                """,
                (
                    cache_key,
                    synopsis,
                    release_year,
                    duration_text,
                    rating_text,
                    genre_text,
                    cast_text,
                    source_origin,
                ),
            )

    # --- Controle acumulativo de cache de miniaturas em SSD (thumb_cached) ---

    def list_uncached_thumb_batch(
        self,
        source_id: int,
        *,
        limit: int = 100,
        after_id: int = 0,
    ) -> list[tuple[int, str]]:
        """Retorna proximo lote paginado de itens da fonte com thumb_cached = 0 (ORDER BY id ASC)."""
        rows = self._db.query_all(
            """
            SELECT id, logo_url
            FROM media_items
            WHERE source_id = ?
              AND thumb_cached = 0
              AND id > ?
              AND logo_url IS NOT NULL
              AND (logo_url LIKE 'http://%' OR logo_url LIKE 'https://%')
            ORDER BY id ASC
            LIMIT ?
            """,
            (int(source_id), int(after_id), max(1, int(limit))),
        )
        return [(int(r["id"]), str(r["logo_url"]).strip()) for r in rows if r["logo_url"]]

    def mark_thumb_cached_by_url(self, logo_url: str, *, source_id: int | None = None) -> int:
        clean = (logo_url or "").strip()
        if not clean:
            return 0
        with self._db.transaction() as conn:
            if source_id is not None:
                cur = conn.execute(
                    "UPDATE media_items SET thumb_cached = 1 WHERE source_id = ? AND logo_url = ? AND thumb_cached = 0",
                    (int(source_id), clean),
                )
            else:
                cur = conn.execute(
                    "UPDATE media_items SET thumb_cached = 1 WHERE logo_url = ? AND thumb_cached = 0",
                    (clean,),
                )
            return int(cur.rowcount or 0)

    def reset_thumb_cached_flags(self, source_id: int | None = None) -> int:
        with self._db.transaction() as conn:
            if source_id is not None:
                cur = conn.execute(
                    "UPDATE media_items SET thumb_cached = 0 WHERE source_id = ? AND thumb_cached = 1",
                    (int(source_id),),
                )
            else:
                cur = conn.execute("UPDATE media_items SET thumb_cached = 0 WHERE thumb_cached = 1")
            return int(cur.rowcount or 0)

    def count_thumb_cache_progress(self, source_id: int) -> dict[str, int]:
        row = self._db.query_one(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN thumb_cached = 1 THEN 1 ELSE 0 END) AS cached
            FROM media_items
            WHERE source_id = ?
              AND logo_url IS NOT NULL
              AND (logo_url LIKE 'http://%' OR logo_url LIKE 'https://%')
            """,
            (int(source_id),),
        )
        if row is None:
            return {"total": 0, "cached": 0, "pending": 0}
        total = int(row["total"] or 0)
        cached = int(row["cached"] or 0)
        return {"total": total, "cached": cached, "pending": max(0, total - cached)}
