"""Servico de enriquecimento automatico de sinopses e metadados (Xtream Codes + Wikipedia PT-BR) com cache permanente SQLite."""

from __future__ import annotations

import logging
import re
import threading
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from app.core.config import USER_AGENT
from app.core.net_guard import build_ssrf_request_hook
from app.models.entities import MediaItem, MediaType, SourceProfile, SourceType
from app.repositories.media_repo import MediaRepository, extract_series_base_title
from app.services.source_manager import SourceManager

logger = logging.getLogger("mirmidown.metadata")

METADATA_TIMEOUT_SECS = 4.0
WIKIPEDIA_USER_AGENT = "MirmidownIPTV/1.0 (https://github.com/mirmidown-iptv; desktop-media-player) httpx/0.28"
METADATA_RECHECK_DAYS = 7
MAX_SYNOPSIS_CHARS = 580

_YEAR_RE = re.compile(r"[\(\[]?\b(19\d{2}|20\d{2})\b[\)\]]?")
_BRACKETS_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)")
_EPISODE_TAIL_RE = re.compile(
    r"(?:\bS\d{1,2}\s*[-_.]?\s*E\d{1,3}\b|\bT\d{1,2}\s*[-_.]?\s*E(?:P)?\.?\s*\d{1,3}\b|"
    r"\b\d{1,2}x\d{1,3}\b|\b(?:Temporada|Temp\.?|Season)\s*\d{1,2}\b|\b(?:Epis[oó]dio|Ep\.?)\s*\d{1,3}\b).*$",
    re.IGNORECASE,
)
_NOISE_TOKENS_RE = re.compile(
    r"\b(?:4K|UHD|FHD|FULL\s*HD|HD|SD|CAM|TS|HDR|HDR10|DOLBY|ATMOS|H\.?265|H\.?264|HEVC|X264|X265|"
    r"WEB-?DL|WEBRIP|BLURAY|BLU-RAY|BDRIP|DVDRIP|DUB|DUBLADO|DUBLADA|LEG|LEGENDADO|LEGENDADA|"
    r"DUAL|NACIONAL|PT-?BR|PORTUGUES|PORTUGU[EÊ]S|L|D|BR|LATINO|MULTI)\b",
    re.IGNORECASE,
)
_PREFIX_TAG_RE = re.compile(r"^(?:[A-Z]{2,4}\s*[:|\-]\s*|\#+\s*)")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")
_STREAM_ID_FROM_URL_RE = re.compile(r"/(?:movie|series)/[^/]+/[^/]+/(\d+)(?:\.[a-z0-9]+)?(?:\?|$)", re.IGNORECASE)

_WIKI_MEDIA_HINTS: tuple[str, ...] = (
    "filme",
    "longa-metragem",
    "curta-metragem",
    "cinema",
    "serie",
    "seriado",
    "minisserie",
    "telenovela",
    "novela",
    "animacao",
    "anime",
    "documentario",
    "temporada",
    "episodio",
    "programa de televisao",
    "programa de tv",
    "televisao",
    "emissora",
    "sitcom",
    "dirigido por",
    "realizado por",
    "protagonizado",
    "estrelado",
    "exibida",
    "exibido",
    "estreou",
    "lancado em",
    "netflix",
    "hbo",
    "disney",
    "amazon prime",
    "prime video",
    "apple tv",
    "globoplay",
    "paramount",
    "star+",
    "drama",
    "comedia",
    "ficcao cientifica",
    "suspense",
    "terror",
)


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def sanitize_media_title(raw_title: str) -> tuple[str, str | None]:
    """Limpa tags IPTV ([4K], [FHD], (2024), DUB, LEG, H265, #, S01E02, reticencias) e extrai ano."""
    text = (raw_title or "").strip()
    if not text:
        return ("", None)

    year_match = _YEAR_RE.search(text)
    extracted_year = year_match.group(1) if year_match else None

    cleaned = _EPISODE_TAIL_RE.sub("", text)
    cleaned = _PREFIX_TAG_RE.sub("", cleaned)
    cleaned = _BRACKETS_RE.sub(" ", cleaned)
    cleaned = cleaned.replace("\u2026", " ")
    cleaned = re.sub(r"\.{2,}", " ", cleaned)
    cleaned = cleaned.replace("|", " ").replace("#", " ").replace("_", " ")
    cleaned = _NOISE_TOKENS_RE.sub(" ", cleaned)
    if extracted_year:
        cleaned = re.sub(rf"\b{re.escape(extracted_year)}\b", " ", cleaned)
    cleaned = re.sub(r"[\s\-–—:./]+$", "", cleaned)
    cleaned = re.sub(r"^[\s\-–—:./]+", "", cleaned)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    return (cleaned, extracted_year)


def _trim_synopsis(text: str, max_chars: int = MAX_SYNOPSIS_CHARS) -> str:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if len(clean) <= max_chars:
        return clean
    cut = clean[:max_chars]
    last_dot = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if last_dot >= int(max_chars * 0.55):
        return cut[: last_dot + 1].strip()
    return cut.rstrip(" ,;:-") + "..."


def _format_duration_text(raw_duration: Any, raw_secs: Any = None) -> str | None:
    if isinstance(raw_duration, (int, float)) and not isinstance(raw_duration, bool):
        mins = int(round(raw_duration))
        if mins > 0:
            h, m = divmod(mins, 60)
            return f"{h}h {m:02d}min" if h > 0 else f"{m} min"
    if isinstance(raw_duration, str) and raw_duration.strip():
        txt = raw_duration.strip()
        if re.match(r"^\d{1,2}:\d{2}(:\d{2})?$", txt):
            parts = [int(p) for p in txt.split(":")]
            total_min = (parts[0] * 60 + parts[1]) if len(parts) == 3 else parts[0]
            if total_min > 0:
                h, m = divmod(total_min, 60)
                return f"{h}h {m:02d}min" if h > 0 else f"{m} min"
        if re.match(r"^\d{1,4}$", txt):
            mins = int(txt)
            if mins > 0:
                h, m = divmod(mins, 60)
                return f"{h}h {m:02d}min" if h > 0 else f"{m} min"
        if txt not in {"0", "00:00:00", "N/A", "null", "None"}:
            return txt[:32]
    try:
        secs = int(float(raw_secs)) if raw_secs not in (None, "", "0") else 0
    except (TypeError, ValueError):
        secs = 0
    if secs >= 60:
        total_min = secs // 60
        h, m = divmod(total_min, 60)
        return f"{h}h {m:02d}min" if h > 0 else f"{m} min"
    return None


def _format_rating_text(raw_rating: Any, raw_5based: Any = None) -> str | None:
    for candidate in (raw_rating, raw_5based):
        if candidate in (None, "", "0", "0.0", 0, "N/A", "null", "None"):
            continue
        try:
            num = float(str(candidate).replace(",", ".").strip())
            if num > 0:
                scale = "/10" if num > 5.0 or candidate is raw_rating else "/5"
                return f"{num:.1f}{scale}"
        except ValueError:
            continue
    return None


def _extract_year(raw_date: Any) -> str | None:
    if raw_date in (None, "", "0", "N/A", "null", "None"):
        return None
    m = _YEAR_RE.search(str(raw_date))
    return m.group(1) if m else None


def _is_recent_timestamp(ts_str: str | None, max_days: int = METADATA_RECHECK_DAYS) -> bool:
    if not ts_str:
        return False
    try:
        dt = datetime.strptime(ts_str.strip()[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt) < timedelta(days=max_days)
    except ValueError:
        return True


def _normalize_match_tokens(text: str) -> set[str]:
    low = re.sub(r"[^a-z0-9]+", " ", _strip_accents(text).lower())
    return {tok for tok in low.split() if len(tok) >= 3 or tok.isdigit()}


class MetadataService:
    """Enriquece Filmes e Series com sinopse/metadados via Xtream -> Wikipedia PT-BR e persiste no SQLite."""

    def __init__(
        self,
        media_repo: MediaRepository,
        source_manager: SourceManager,
        *,
        http_transport: httpx.BaseTransport | None = None,
        timeout_secs: float = METADATA_TIMEOUT_SECS,
    ) -> None:
        self._media_repo = media_repo
        self._source_manager = source_manager
        self._http_transport = http_transport
        self._timeout_secs = max(1.0, float(timeout_secs))
        self._in_flight_lock = threading.Lock()
        self._in_flight_keys: set[str] = set()
        self._xtream_series_index: dict[int, dict[str, str]] = {}

    def _build_client(
        self,
        *,
        user_agent: str,
        verify: bool = True,
        guard_ssrf: bool = False,
    ) -> httpx.Client:
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(
                connect=min(2.5, self._timeout_secs),
                read=self._timeout_secs,
                write=min(3.0, self._timeout_secs),
                pool=min(3.0, self._timeout_secs),
            ),
            "follow_redirects": True,
            "verify": verify,
            "headers": {"User-Agent": user_agent, "Accept": "application/json"},
        }
        if guard_ssrf:
            kwargs["event_hooks"] = {
                "request": [
                    build_ssrf_request_hook(resolve_dns=(self._http_transport is None))
                ],
            }
        if self._http_transport is not None:
            kwargs["transport"] = self._http_transport
        return httpx.Client(**kwargs)

    @staticmethod
    def _build_cache_key(media_type: MediaType, clean_title: str) -> str:
        norm = re.sub(r"\s+", " ", _strip_accents(clean_title).strip().lower())
        return f"{media_type.value}:{norm}"

    @staticmethod
    def _pack_response(
        meta: dict[str, Any],
        *,
        from_cache: bool,
        origin: str = "",
    ) -> dict[str, Any]:
        synopsis = (meta.get("synopsis") or "").strip()
        release_year = (meta.get("release_year") or "").strip()
        duration_text = (meta.get("duration_text") or "").strip()
        rating_text = (meta.get("rating_text") or "").strip()
        genre_text = (meta.get("genre_text") or "").strip()
        cast_text = (meta.get("cast_text") or "").strip()
        has_any = bool(synopsis or release_year or duration_text or rating_text or genre_text)
        return {
            "ok": True,
            "found": has_any,
            "from_cache": bool(from_cache),
            "source_origin": origin,
            "synopsis": synopsis,
            "release_year": release_year,
            "duration_text": duration_text,
            "rating_text": rating_text,
            "genre_text": genre_text,
            "cast_text": cast_text,
        }

    def get_or_fetch_media_synopsis(
        self,
        item_id: int,
        *,
        series_title: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Retorna sinopse/metadados do cache SQLite ou busca (Xtream -> Wikipedia PT-BR) e persiste."""
        item = self._media_repo.get_by_id(int(item_id))
        if item is None or item.media_type == MediaType.LIVE:
            return self._pack_response({}, from_cache=True, origin="none")

        base_raw = (
            (series_title or "").strip()
            or (item.series_title or "").strip()
            or extract_series_base_title(item.title)
            if item.media_type == MediaType.SERIES
            else item.title
        )
        clean_title, year_from_title = sanitize_media_title(base_raw)
        if not clean_title:
            clean_title = base_raw.strip()

        cache_key = self._build_cache_key(item.media_type, clean_title)

        # 1. Verifica cache direto nas colunas de media_items
        stored = self._media_repo.get_item_metadata(int(item_id)) or {}
        cached_row = self._media_repo.get_cached_metadata_by_key(cache_key) if clean_title else None

        if not force_refresh:
            if (stored.get("synopsis") or "").strip():
                return self._pack_response(stored, from_cache=True, origin="sqlite")
            # Para series, se registro antigo tem metadata_checked_at mas sinopse vazia e nao passou pelo motor v2, permite nova tentativa
            if _is_recent_timestamp(stored.get("metadata_checked_at")):
                if item.media_type != MediaType.SERIES:
                    return self._pack_response(stored, from_cache=True, origin="sqlite_checked")
                if cached_row is not None and cached_row.get("source_origin") == "series_v2_none":
                    return self._pack_response(stored, from_cache=True, origin="sqlite_checked")

        # 2. Verifica cache permanente compartilhado (media_metadata_cache) por titulo normalizado da serie/filme
        if not force_refresh and cached_row is not None:
            has_syn = bool((cached_row.get("synopsis") or "").strip())
            is_fresh_miss = _is_recent_timestamp(cached_row.get("checked_at")) and (
                item.media_type != MediaType.SERIES or cached_row.get("source_origin") == "series_v2_none"
            )
            if has_syn or is_fresh_miss:
                self._persist_to_item(item, cached_row, override_series_title=series_title)
                return self._pack_response(
                    cached_row,
                    from_cache=True,
                    origin=str(cached_row.get("source_origin") or "cache"),
                )

        result: dict[str, str | None] = {
            "synopsis": None,
            "release_year": str(item.year) if item.year else year_from_title,
            "duration_text": _format_duration_text(None, item.duration_seconds),
            "rating_text": None,
            "genre_text": None,
            "cast_text": None,
        }
        origin = "series_v2_none" if item.media_type == MediaType.SERIES else "none"

        # 3. Etapa 1: Servidor IPTV Xtream (get_vod_info / get_series_info)
        source = self._source_manager.get_source(item.source_id) if item.source_id > 0 else None
        if source is not None:
            xt_meta = self._fetch_from_xtream(item, source, clean_title=clean_title)
            if xt_meta:
                for k, v in xt_meta.items():
                    if v:
                        result[k] = v
                if result.get("synopsis"):
                    origin = "xtream"

        # 4. Etapa 2: Fallback Wikipedia PT-BR quando Xtream nao trouxe sinopse (ou lista M3U)
        if not (result.get("synopsis") or "").strip() and clean_title:
            wiki_meta = self._fetch_from_wikipedia_pt(
                clean_title,
                media_type=item.media_type,
                hint_year=result.get("release_year") or year_from_title,
            )
            if wiki_meta:
                for k, v in wiki_meta.items():
                    if v and not result.get(k):
                        result[k] = v
                if result.get("synopsis"):
                    origin = "wikipedia_pt"

        # 5. Persiste permanentemente no SQLite (media_items de toda a serie + media_metadata_cache)
        self._persist_to_item(item, result, override_series_title=series_title)
        if clean_title:
            self._media_repo.put_cached_metadata_by_key(
                cache_key,
                synopsis=result.get("synopsis"),
                release_year=result.get("release_year"),
                duration_text=result.get("duration_text"),
                rating_text=result.get("rating_text"),
                genre_text=result.get("genre_text"),
                cast_text=result.get("cast_text"),
                source_origin=origin,
            )

        return self._pack_response(result, from_cache=False, origin=origin)

    def get_or_fetch_series_synopsis(
        self,
        source_id: int,
        series_title: str,
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        episodes = self._media_repo.list_series_episodes(int(source_id), series_title)
        if not episodes or episodes[0].id is None:
            return self._pack_response({}, from_cache=True, origin="none")
        return self.get_or_fetch_media_synopsis(
            episodes[0].id,
            series_title=series_title,
            force_refresh=force_refresh,
        )

    def prewarm_home_synopses(self, items: list[MediaItem], *, max_items: int = 4) -> None:
        """Pre-aquece em background as sinopses dos principais destaques de filme/serie da Home."""
        targets = [it for it in items if it.id is not None and it.media_type != MediaType.LIVE][:max_items]
        if not targets:
            return

        def _worker() -> None:
            for it in targets:
                if it.id is None:
                    continue
                key = f"prewarm:{it.id}"
                with self._in_flight_lock:
                    if key in self._in_flight_keys:
                        continue
                    self._in_flight_keys.add(key)
                try:
                    self.get_or_fetch_media_synopsis(it.id)
                except Exception:
                    logger.debug("Aviso no pre-aquecimento de sinopse para item %s", it.id, exc_info=True)
                finally:
                    with self._in_flight_lock:
                        self._in_flight_keys.discard(key)

        threading.Thread(target=_worker, name="mirmidown2-synopsis-prewarm", daemon=True).start()

    def _persist_to_item(
        self,
        item: MediaItem,
        data: dict[str, str | None],
        *,
        override_series_title: str | None = None,
    ) -> None:
        if item.id is None:
            return
        series_key = None
        if item.media_type == MediaType.SERIES:
            series_key = (override_series_title or "").strip() or (item.series_title or "").strip() or item.title
        self._media_repo.save_item_metadata(
            item.id,
            synopsis=data.get("synopsis"),
            release_year=data.get("release_year"),
            duration_text=data.get("duration_text"),
            rating_text=data.get("rating_text"),
            genre_text=data.get("genre_text"),
            cast_text=data.get("cast_text"),
            source_id=item.source_id if series_key else None,
            series_title=series_key,
        )

    def _resolve_xtream_api_target(
        self,
        item: MediaItem,
        source: SourceProfile,
    ) -> tuple[str, dict[str, str]] | None:
        password = self._source_manager.get_source_password(source)
        if not source.username or not password:
            return None

        is_xtream = source.source_type == SourceType.XTREAM or "get.php" in (source.url_or_path or "").lower()
        if not is_xtream:
            return None

        parsed = urlparse(source.url_or_path)
        if not parsed.scheme or not parsed.netloc:
            return None
        api_url = f"{parsed.scheme}://{parsed.netloc}/player_api.php"

        extra = item.extra_metadata if isinstance(item.extra_metadata, dict) else {}
        if item.media_type == MediaType.MOVIE:
            vod_id = str(extra.get("stream_id") or extra.get("vod_id") or item.external_id or "").strip()
            if not vod_id:
                m = _STREAM_ID_FROM_URL_RE.search(item.stream_url or "")
                if m:
                    vod_id = m.group(1)
            if not vod_id.isdigit():
                return None
            return (
                api_url,
                {
                    "username": source.username,
                    "password": password,
                    "action": "get_vod_info",
                    "vod_id": vod_id,
                },
            )

        if item.media_type == MediaType.SERIES:
            series_id = str(extra.get("series_id") or "").strip()
            if not series_id.isdigit():
                ext = str(item.external_id or "").strip()
                if ext.isdigit() and extra.get("xtream_kind") == "series":
                    series_id = ext
            if not series_id.isdigit():
                return None
            return (
                api_url,
                {
                    "username": source.username,
                    "password": password,
                    "action": "get_series_info",
                    "series_id": series_id,
                },
            )

        return None

    def _lookup_xtream_series_id_by_title(
        self,
        client: httpx.Client,
        api_url: str,
        username: str,
        password: str,
        source_id: int,
        clean_title: str,
    ) -> str | None:
        if not clean_title:
            return None
        norm_target = re.sub(r"\s+", " ", _strip_accents(clean_title).lower()).strip()
        if not norm_target:
            return None

        with self._in_flight_lock:
            index = self._xtream_series_index.get(source_id)

        if index is None:
            index = {}
            try:
                resp = client.get(
                    api_url,
                    params={"username": username, "password": password, "action": "get_series"},
                )
                if resp.status_code == 200:
                    rows = resp.json()
                    if isinstance(rows, list):
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            sid_val = str(row.get("series_id") or "").strip()
                            name_val = str(row.get("name") or "").strip()
                            if sid_val.isdigit() and name_val:
                                c_name, _ = sanitize_media_title(name_val)
                                key = re.sub(r"\s+", " ", _strip_accents(c_name or name_val).lower()).strip()
                                if key and key not in index:
                                    index[key] = sid_val
            except Exception:
                pass
            with self._in_flight_lock:
                self._xtream_series_index[source_id] = index

        exact = index.get(norm_target)
        if exact:
            return exact
        # Match por prefixo para titulos truncados com reticencias (ex.: "8 regrinhas basicas")
        if len(norm_target) >= 8:
            for k, v in index.items():
                if k.startswith(norm_target) or norm_target.startswith(k):
                    return v
        return None

    def _fetch_from_xtream(
        self,
        item: MediaItem,
        source: SourceProfile,
        *,
        clean_title: str = "",
    ) -> dict[str, str | None] | None:
        target = self._resolve_xtream_api_target(item, source)
        try:
            # Xtream respeita a politica TLS configurada na fonte (padrao allow_insecure_tls=True)
            with self._build_client(
                user_agent=USER_AGENT,
                verify=(not bool(getattr(source, "allow_insecure_tls", True))),
                guard_ssrf=False,
            ) as client:
                if target is None and item.media_type == MediaType.SERIES and source.id is not None:
                    password = self._source_manager.get_source_password(source)
                    is_xt = source.source_type == SourceType.XTREAM or "get.php" in (source.url_or_path or "").lower()
                    parsed = urlparse(source.url_or_path or "")
                    if is_xt and source.username and password and parsed.scheme and parsed.netloc:
                        api_url = f"{parsed.scheme}://{parsed.netloc}/player_api.php"
                        resolved_sid = self._lookup_xtream_series_id_by_title(
                            client, api_url, source.username, password, source.id, clean_title
                        )
                        if resolved_sid:
                            target = (
                                api_url,
                                {
                                    "username": source.username,
                                    "password": password,
                                    "action": "get_series_info",
                                    "series_id": resolved_sid,
                                },
                            )
                if target is None:
                    return None
                api_url, params = target
                resp = client.get(api_url, params=params)
                if resp.status_code != 200:
                    return None
                payload = resp.json()
        except Exception as exc:
            logger.debug("Xtream metadata lookup falhou (%s): %s", item.id, exc)
            return None

        if not isinstance(payload, dict):
            return None
        info = payload.get("info")
        if not isinstance(info, dict):
            info = payload

        raw_plot = info.get("plot") or info.get("description") or info.get("overview") or ""
        synopsis = _trim_synopsis(str(raw_plot)) if str(raw_plot).strip() else None
        release_year = _extract_year(
            info.get("releasedate") or info.get("releaseDate") or info.get("release_date") or info.get("year")
        )
        duration_text = _format_duration_text(
            info.get("duration") or info.get("episode_run_time"),
            info.get("duration_secs"),
        )
        rating_text = _format_rating_text(info.get("rating"), info.get("rating_5based"))
        genre_raw = str(info.get("genre") or "").strip()
        genre_text = genre_raw[:120] if genre_raw and genre_raw.lower() not in {"null", "none", "n/a"} else None
        cast_raw = str(info.get("cast") or info.get("actors") or "").strip()
        cast_text = cast_raw[:240] if cast_raw and cast_raw.lower() not in {"null", "none", "n/a"} else None

        if not any((synopsis, release_year, duration_text, rating_text, genre_text, cast_text)):
            return None
        return {
            "synopsis": synopsis,
            "release_year": release_year,
            "duration_text": duration_text,
            "rating_text": rating_text,
            "genre_text": genre_text,
            "cast_text": cast_text,
        }

    def _fetch_from_wikipedia_pt(
        self,
        clean_title: str,
        *,
        media_type: MediaType,
        hint_year: str | None = None,
    ) -> dict[str, str | None] | None:
        title_tokens = _normalize_match_tokens(clean_title)
        if not clean_title:
            return None

        media_word = "série" if media_type == MediaType.SERIES else "filme"
        queries = [f"{clean_title} {media_word}"]
        if hint_year:
            queries.insert(0, f"{clean_title} {hint_year} {media_word}")
        queries.append(clean_title)

        try:
            # Wikipedia publica: exige TLS verificado e guarda SSRF em redirects
            with self._build_client(
                user_agent=WIKIPEDIA_USER_AGENT,
                verify=True,
                guard_ssrf=True,
            ) as client:
                candidate_titles: list[str] = []
                seen: set[str] = set()
                for q in queries:
                    resp = client.get(
                        "https://pt.wikipedia.org/w/api.php",
                        params={
                            "action": "query",
                            "list": "search",
                            "srsearch": q,
                            "srlimit": 5,
                            "format": "json",
                            "utf8": 1,
                        },
                    )
                    if resp.status_code != 200:
                        continue
                    data = resp.json()
                    hits = (data.get("query") or {}).get("search") or []
                    for hit in hits:
                        page_title = str(hit.get("title") or "").strip()
                        if not page_title or page_title in seen:
                            continue
                        seen.add(page_title)
                        snippet = str(hit.get("snippet") or "")
                        if self._is_plausible_wiki_hit(clean_title, title_tokens, page_title, snippet):
                            candidate_titles.append(page_title)
                    if candidate_titles:
                        break

                # Fallback opensearch quando list=search nao trouxe candidatos plausiveis
                if not candidate_titles:
                    try:
                        os_resp = client.get(
                            "https://pt.wikipedia.org/w/api.php",
                            params={
                                "action": "opensearch",
                                "search": clean_title,
                                "limit": 5,
                                "namespace": 0,
                                "format": "json",
                            },
                        )
                        if os_resp.status_code == 200:
                            os_data = os_resp.json()
                            if isinstance(os_data, list) and len(os_data) >= 2 and isinstance(os_data[1], list):
                                for page_title in os_data[1]:
                                    pt = str(page_title or "").strip()
                                    if pt and pt not in seen and self._is_plausible_wiki_hit(clean_title, title_tokens, pt, ""):
                                        seen.add(pt)
                                        candidate_titles.append(pt)
                    except Exception:
                        pass

                for page_title in candidate_titles[:3]:
                    extract = ""
                    desc = ""

                    summary_url = (
                        "https://pt.wikipedia.org/api/rest_v1/page/summary/"
                        + quote(page_title.replace(" ", "_"), safe="")
                    )
                    s_resp = client.get(summary_url)
                    if s_resp.status_code == 200:
                        s_data = s_resp.json()
                        if isinstance(s_data, dict):
                            if str(s_data.get("type") or "").lower() == "disambiguation":
                                continue
                            extract = str(s_data.get("extract") or "").strip()
                            desc = str(s_data.get("description") or "").strip()

                    if not extract:
                        ex_resp = client.get(
                            "https://pt.wikipedia.org/w/api.php",
                            params={
                                "action": "query",
                                "prop": "extracts",
                                "exintro": 1,
                                "explaintext": 1,
                                "titles": page_title,
                                "format": "json",
                                "utf8": 1,
                            },
                        )
                        if ex_resp.status_code == 200:
                            ex_data = ex_resp.json()
                            pages = (ex_data.get("query") or {}).get("pages") or {}
                            if isinstance(pages, dict):
                                for pg in pages.values():
                                    if isinstance(pg, dict) and pg.get("extract"):
                                        extract = str(pg["extract"]).strip()
                                        break

                    if not extract or len(extract) < 40:
                        continue
                    combined = _strip_accents(f"{page_title} {desc} {extract}").lower()
                    if not any(hint in combined for hint in _WIKI_MEDIA_HINTS):
                        continue
                    year_found = _extract_year(desc) or _extract_year(extract[:160]) or hint_year
                    return {
                        "synopsis": _trim_synopsis(extract),
                        "release_year": year_found,
                    }
        except Exception as exc:
            logger.debug("Fallback Wikipedia PT-BR falhou (%s): %s", clean_title, exc)
        return None

    @staticmethod
    def _is_plausible_wiki_hit(
        clean_title: str,
        title_tokens: set[str],
        page_title: str,
        snippet: str,
    ) -> bool:
        pt_low = _strip_accents(page_title).lower()
        ct_low = _strip_accents(clean_title).lower()
        if "desambiguacao" in pt_low or pt_low.startswith("lista de ") or re.match(r"^\d{4}\s+na\s+", pt_low):
            return False
        if ct_low in pt_low or pt_low.startswith(ct_low):
            return True
        if not title_tokens:
            return False
        page_tokens = _normalize_match_tokens(page_title)
        overlap = title_tokens & page_tokens
        ratio = len(overlap) / max(1, len(title_tokens))
        if ratio >= 0.6:
            return True

        clean_snippet = _MULTI_SPACE_RE.sub(" ", re.sub(r"<[^>]+>", "", snippet or "")).strip()
        snippet_low = _strip_accents(clean_snippet).lower()
        combined_low = f"{pt_low} {snippet_low}".strip()
        has_media_hint = any(hint in combined_low for hint in _WIKI_MEDIA_HINTS)

        if ratio >= 0.4 and has_media_hint:
            return True

        # Titulo traduzido em portugues mencionado no snippet de artigo com titulo original
        # (ex.: "8 Regrinhas Basicas" -> artigo "8 Simple Rules" na Wikipedia PT-BR)
        if has_media_hint and clean_snippet:
            if len(ct_low) >= 4 and ct_low in snippet_low:
                return True
            combined_tokens = page_tokens | _normalize_match_tokens(clean_snippet)
            combined_ratio = len(title_tokens & combined_tokens) / max(1, len(title_tokens))
            if combined_ratio >= 0.65:
                return True

        return False
