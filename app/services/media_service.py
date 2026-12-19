"""Servico de organizacao, cache de pre-aquecimento e consulta assincrona de conteudos para a interface."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any

from app.models.entities import HistoryEntry, MediaItem, MediaType, SeriesSummary
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository, parse_season_episode_from_title


@dataclass
class HomeDashboardData:
    featured_item: MediaItem | None = None
    continue_watching: list[HistoryEntry] = field(default_factory=list)
    favorites: list[MediaItem] = field(default_factory=list)
    live_preview: list[MediaItem] = field(default_factory=list)
    movies_preview: list[MediaItem] = field(default_factory=list)
    series_preview: list[SeriesSummary] = field(default_factory=list)
    counts: dict[MediaType, int] = field(default_factory=dict)


@dataclass
class SectionPrewarmData:
    """Snapshot pre-aquecido em memoria de categorias e lote inicial de uma aba."""

    source_id: int
    media_type: MediaType
    categories: list[tuple[str, int]] = field(default_factory=list)
    initial_items: list[Any] = field(default_factory=list)


class MediaService:
    def __init__(
        self,
        media_repo: MediaRepository,
        library_repo: LibraryRepository,
    ) -> None:
        self._media_repo = media_repo
        self._library_repo = library_repo
        self._cache_lock = threading.RLock()
        self._section_cache: dict[tuple[int, MediaType], SectionPrewarmData] = {}
        self._home_cache: dict[int, HomeDashboardData] = {}

    # --- Cache em memoria e pre-aquecimento para troca instantanea de abas ---

    def invalidate_cache(self, source_id: int | None = None) -> None:
        """Limpa snapshots em memoria quando o catalogo, favoritos ou historico mudam."""
        with self._cache_lock:
            if source_id is None:
                self._section_cache.clear()
                self._home_cache.clear()
                return
            self._home_cache.pop(source_id, None)
            stale_keys = [k for k in self._section_cache if k[0] == source_id]
            for k in stale_keys:
                self._section_cache.pop(k, None)

    def get_cached_section(self, source_id: int, media_type: MediaType) -> SectionPrewarmData | None:
        with self._cache_lock:
            return self._section_cache.get((source_id, media_type))

    def prewarm_section(
        self,
        source_id: int,
        media_type: MediaType,
        *,
        conn=None,
    ) -> SectionPrewarmData:
        """Executa consulta SQLite em conexao somente-leitura independente e armazena em cache de memoria."""
        owns_conn = conn is None
        ro_conn = self._media_repo.open_readonly_connection() if owns_conn else conn
        try:
            categories = self._media_repo.list_categories(source_id, media_type, conn=ro_conn)
            if media_type == MediaType.LIVE:
                items: list[Any] = self._media_repo.list_items(
                    source_id, MediaType.LIVE, category="Todas", search="", limit=300, conn=ro_conn
                )
            elif media_type == MediaType.MOVIE:
                items = self._media_repo.list_items(
                    source_id, MediaType.MOVIE, category="Todas", search="", limit=240, conn=ro_conn
                )
            else:
                items = self._media_repo.list_series_summaries(
                    source_id, category="Todas", search="", limit=200, conn=ro_conn
                )
        finally:
            if owns_conn and ro_conn is not None:
                try:
                    ro_conn.close()
                except Exception:
                    pass

        entry = SectionPrewarmData(
            source_id=source_id,
            media_type=media_type,
            categories=categories,
            initial_items=items,
        )
        with self._cache_lock:
            self._section_cache[(source_id, media_type)] = entry
        return entry

    def prewarm_all_sections(self, source_id: int) -> dict[MediaType, SectionPrewarmData]:
        """Pre-aquece em RAM todas as 4 abas (Inicio, TV ao vivo, Filmes e Series) sem travar a UI."""
        results: dict[MediaType, SectionPrewarmData] = {}
        ro_conn = self._media_repo.open_readonly_connection()
        try:
            for mtype in (MediaType.LIVE, MediaType.MOVIE, MediaType.SERIES):
                results[mtype] = self.prewarm_section(source_id, mtype, conn=ro_conn)
        finally:
            try:
                ro_conn.close()
            except Exception:
                pass
        # Pre-aquece tambem os dados completos da aba Inicio em RAM
        try:
            self.get_home_data(source_id, use_cache=False)
        except Exception:
            pass
        return results

    def collect_thumbnail_preload_targets(
        self,
        source_id: int,
        *,
        live_limit: int = 120,
        movie_limit: int = 120,
        series_limit: int = 100,
        prewarmed: dict[MediaType, SectionPrewarmData] | None = None,
    ) -> list[tuple[str, tuple[int, int]]]:
        """Coleta URLs de capas/logos dos destaques e lotes iniciais usando cache ou conexao SQLite somente-leitura."""
        targets: list[tuple[str, tuple[int, int]]] = []
        seen: set[tuple[str, tuple[int, int]]] = set()

        def _add(url: str | None, size: tuple[int, int]) -> None:
            if not url:
                return
            clean = url.strip()
            if not clean.startswith(("http://", "https://")):
                return
            key = (clean, size)
            if key not in seen:
                seen.add(key)
                targets.append(key)

        with self._cache_lock:
            home = self._home_cache.get(source_id)
            cached_live = (prewarmed or {}).get(MediaType.LIVE) or self._section_cache.get((source_id, MediaType.LIVE))
            cached_movies = (prewarmed or {}).get(MediaType.MOVIE) or self._section_cache.get((source_id, MediaType.MOVIE))
            cached_series = (prewarmed or {}).get(MediaType.SERIES) or self._section_cache.get((source_id, MediaType.SERIES))

        if home is not None:
            if home.featured_item is not None:
                _add(home.featured_item.logo_url, (240, 184))
            for entry in home.continue_watching[:12]:
                _add(entry.logo_url, (211, 132))
            for item in home.favorites[:14]:
                size = (154, 226) if item.media_type != MediaType.LIVE else (194, 112)
                _add(item.logo_url, size)
            for item in home.live_preview:
                _add(item.logo_url, (194, 112))
            for item in home.movies_preview:
                _add(item.logo_url, (154, 226))
            for series in home.series_preview:
                _add(series.poster_url, (154, 226))

        need_ro = (
            (cached_live is None and live_limit > 0)
            or (cached_movies is None and movie_limit > 0)
            or (cached_series is None and series_limit > 0)
        )
        ro_conn = self._media_repo.open_readonly_connection() if need_ro else None
        try:
            if live_limit > 0:
                live_items = (
                    list(cached_live.initial_items[:live_limit])
                    if cached_live is not None
                    else self._media_repo.list_items(
                        source_id, MediaType.LIVE, category="Todas", search="", limit=live_limit, conn=ro_conn
                    )
                )
                for item in live_items:
                    _add(item.logo_url, (194, 112))

            if movie_limit > 0:
                movie_items = (
                    list(cached_movies.initial_items[:movie_limit])
                    if cached_movies is not None
                    else self._media_repo.list_items(
                        source_id, MediaType.MOVIE, category="Todas", search="", limit=movie_limit, conn=ro_conn
                    )
                )
                for item in movie_items:
                    _add(item.logo_url, (154, 226))

            if series_limit > 0:
                series_items = (
                    list(cached_series.initial_items[:series_limit])
                    if cached_series is not None
                    else self._media_repo.list_series_summaries(
                        source_id, category="Todas", search="", limit=series_limit, conn=ro_conn
                    )
                )
                for series in series_items:
                    _add(series.poster_url, (154, 226))
        finally:
            if ro_conn is not None:
                try:
                    ro_conn.close()
                except Exception:
                    pass

        return targets

    def get_home_data(self, source_id: int | None, *, use_cache: bool = False) -> HomeDashboardData:
        if source_id is None:
            return HomeDashboardData()

        if use_cache:
            with self._cache_lock:
                cached = self._home_cache.get(source_id)
                if cached is not None:
                    return cached

        history = self._library_repo.list_history(source_id=source_id, limit=12)
        favorites = self._library_repo.list_favorites(source_id=source_id, limit=16)
        live = self._media_repo.list_items(source_id, MediaType.LIVE, limit=18)
        movies = self._media_repo.list_items(source_id, MediaType.MOVIE, limit=18)
        series = self._media_repo.list_series_summaries(source_id, limit=18)
        counts = self._media_repo.count_by_type(source_id)

        featured: MediaItem | None = None
        if history and history[0].media_item_id is not None:
            featured = self._media_repo.get_by_id(history[0].media_item_id)
        if featured is None and movies:
            featured = movies[0]
        if featured is None and live:
            featured = live[0]
        if featured is None and favorites:
            featured = favorites[0]

        data = HomeDashboardData(
            featured_item=featured,
            continue_watching=history,
            favorites=favorites,
            live_preview=live,
            movies_preview=movies,
            series_preview=series,
            counts=counts,
        )
        with self._cache_lock:
            self._home_cache[source_id] = data
        return data

    def get_categories(self, source_id: int, media_type: MediaType) -> list[tuple[str, int]]:
        return self._media_repo.list_categories(source_id, media_type)

    def get_live_channels(
        self,
        source_id: int,
        *,
        category: str | None = None,
        search: str | None = None,
        limit: int = 300,
        offset: int = 0,
    ) -> list[MediaItem]:
        return self._media_repo.list_items(
            source_id,
            MediaType.LIVE,
            category=category,
            search=search,
            limit=limit,
            offset=offset,
        )

    def get_movies(
        self,
        source_id: int,
        *,
        category: str | None = None,
        search: str | None = None,
        limit: int = 240,
        offset: int = 0,
    ) -> list[MediaItem]:
        return self._media_repo.list_items(
            source_id,
            MediaType.MOVIE,
            category=category,
            search=search,
            limit=limit,
            offset=offset,
        )

    def get_series(
        self,
        source_id: int,
        *,
        category: str | None = None,
        search: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[SeriesSummary]:
        return self._media_repo.list_series_summaries(
            source_id,
            category=category,
            search=search,
            limit=limit,
            offset=offset,
        )

    def get_series_seasons(self, source_id: int, series_title: str) -> dict[int, list[MediaItem]]:
        episodes = self._media_repo.list_series_episodes(source_id, series_title)
        seasons: dict[int, list[MediaItem]] = {}
        for ep in episodes:
            season_num = ep.season_number
            if season_num is None or season_num <= 0:
                parsed_s, _ = parse_season_episode_from_title(ep.title)
                season_num = parsed_s if (parsed_s is not None and parsed_s > 0) else 1
            seasons.setdefault(int(season_num), []).append(ep)
        return dict(sorted(seasons.items()))

    def get_item(self, item_id: int) -> MediaItem | None:
        return self._media_repo.get_by_id(item_id)

    def get_next_series_episode(self, item_id: int) -> MediaItem | None:
        return self._media_repo.get_next_series_episode(item_id)

    def search_global(self, query: str, source_id: int | None = None) -> dict[MediaType, list[MediaItem]]:
        items = self._media_repo.search_global(query, source_id=source_id, limit=120)
        grouped: dict[MediaType, list[MediaItem]] = {
            MediaType.LIVE: [],
            MediaType.MOVIE: [],
            MediaType.SERIES: [],
        }
        for item in items:
            grouped[item.media_type].append(item)
        return grouped

    def search_global_grouped(self, query: str, source_id: int | None = None) -> dict[str, list]:
        return self._media_repo.search_global_grouped(query, source_id=source_id)

    def toggle_favorite(self, media_item_id: int) -> bool:
        result = self._library_repo.toggle_favorite(media_item_id)
        self.invalidate_cache()
        return result

    def list_favorites(self, source_id: int | None = None) -> list[MediaItem]:
        return self._library_repo.list_favorites(source_id=source_id)

    def record_playback(
        self,
        item: MediaItem,
        *,
        position_seconds: float = 0.0,
        duration_seconds: float = 0.0,
    ) -> None:
        self._library_repo.record_playback(
            item,
            position_seconds=position_seconds,
            duration_seconds=duration_seconds,
        )
        self._home_cache.pop(item.source_id, None)

    def list_history(self, source_id: int | None = None) -> list[HistoryEntry]:
        return self._library_repo.list_history(source_id=source_id)

    def get_resume_position(self, media_item_id: int | None) -> float:
        if media_item_id is None:
            return 0.0
        return self._library_repo.get_resume_position(media_item_id)

    def remove_history_entry(self, history_id: int) -> None:
        self._library_repo.remove_history_entry(history_id)
        self._home_cache.clear()

    def clear_history(self) -> None:
        self._library_repo.clear_history()
        self._home_cache.clear()

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        return self._library_repo.get_setting(key, default)

    def set_setting(self, key: str, value: str) -> None:
        self._library_repo.set_setting(key, value)

    def get_all_settings(self) -> dict[str, str]:
        return self._library_repo.get_all_settings()
