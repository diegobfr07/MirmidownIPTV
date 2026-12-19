"""Parser de listas M3U/M3U8 com classificacao baseada em metadados reais."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from app.core.security import is_safe_http_url
from app.models.entities import MediaItem, MediaType

_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*"([^"]*)"')
_HEADER_EPG_RE = re.compile(r'(?:url-tvg|x-tvg-url)\s*=\s*"([^"]+)"', re.IGNORECASE)

_SERIES_PATTERNS = [
    re.compile(r"^(?P<show>.+?)\s*[-\u2013|:]?\s*[Ss](?P<season>\d{1,2})\s*[Ee](?P<episode>\d{1,3})\b"),
    re.compile(r"^(?P<show>.+?)\s*[-\u2013|:]?\s*[Tt](?P<season>\d{1,2})\s*[Ee](?P<episode>\d{1,3})\b"),
    re.compile(r"^(?P<show>.+?)\s*[-\u2013|:]?\s*(?P<season>\d{1,2})[xX](?P<episode>\d{1,3})\b"),
    re.compile(
        r"^(?P<show>.+?)\s*[-\u2013|:]?\s*(?:Season|Temp(?:orada)?)\s*(?P<season>\d{1,2})\s*(?:Episode|Ep\.?)\s*(?P<episode>\d{1,3})\b",
        re.IGNORECASE,
    ),
]
_YEAR_RE = re.compile(r"\((\d{4})\)")

_MOVIE_EXTENSIONS = (".mp4", ".mkv", ".avi", ".mov", ".m4v", ".webm", ".wmv", ".flv")
_MOVIE_CATEGORY_HINTS = ("filme", "filmes", "movie", "movies", "vod", "cinema", "lancamento", "lançamento")
_SERIES_CATEGORY_HINTS = ("serie", "series", "série", "séries", "novela", "novelas", "temporada")
_VALID_URL_SCHEMES = {"http", "https"}
_STREAM_URL_EXTRACT_RE = re.compile(
    r"https?://[^\s<>\"'`]+",
    re.IGNORECASE,
)


@dataclass
class PlaylistParseResult:
    items: list[MediaItem] = field(default_factory=list)
    epg_url: str | None = None
    skipped_entries: int = 0
    warnings: list[str] = field(default_factory=list)


def sanitize_stream_url(url: str) -> str | None:
    """Remove emojis ou simbolos antes do protocolo e valida esquema suportado."""
    candidate = (url or "").strip()
    if not candidate or candidate.startswith("#"):
        return None
    match = _STREAM_URL_EXTRACT_RE.search(candidate)
    if not match:
        return None
    cleaned = match.group(0).strip().rstrip(".,;)]}'\"`>")
    if is_safe_http_url(cleaned):
        return cleaned
    return None


def is_supported_stream_url(url: str) -> bool:
    return sanitize_stream_url(url) is not None


def _extract_year(title: str) -> int | None:
    match = _YEAR_RE.search(title)
    if not match:
        return None
    year = int(match.group(1))
    if 1900 <= year <= 2100:
        return year
    return None


def _extract_series_info(title: str) -> tuple[str | None, int | None, int | None]:
    for pattern in _SERIES_PATTERNS:
        match = pattern.search(title)
        if match:
            show = match.group("show").strip(" -|:\t")
            season = int(match.group("season"))
            episode = int(match.group("episode"))
            return (show or title, season, episode)
    return None, None, None


def classify_media_item(
    title: str,
    category: str,
    stream_url: str,
) -> tuple[MediaType, str | None, int | None, int | None, int | None]:
    """Classifica item entre LIVE, MOVIE e SERIES usando apenas dados presentes na fonte."""
    parsed = urlparse(stream_url)
    path_low = (parsed.path or "").lower()
    cat_low = (category or "").lower()

    series_title, season_num, episode_num = _extract_series_info(title)
    if series_title is not None:
        return MediaType.SERIES, series_title, season_num, episode_num, _extract_year(title)

    if "/series/" in path_low or any(hint in cat_low for hint in _SERIES_CATEGORY_HINTS):
        if any(path_low.endswith(ext) for ext in _MOVIE_EXTENSIONS) or "/series/" in path_low:
            return MediaType.SERIES, title, 1, None, _extract_year(title)

    if "/movie/" in path_low or "/vod/" in path_low or any(path_low.endswith(ext) for ext in _MOVIE_EXTENSIONS):
        return MediaType.MOVIE, None, None, None, _extract_year(title)

    if any(hint in cat_low for hint in _MOVIE_CATEGORY_HINTS) and not path_low.endswith(".m3u8"):
        return MediaType.MOVIE, None, None, None, _extract_year(title)

    return MediaType.LIVE, None, None, None, None


def decode_text_bytes(raw: bytes) -> str:
    """Decodifica bytes de playlist com suporte a UTF-8 BOM e fallback Latin-1."""
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_m3u(content: str, source_id: int = 0) -> PlaylistParseResult:
    """Interpreta conteudo M3U/M3U8 preservando apenas metadados reais da fonte."""
    result = PlaylistParseResult()
    if not content or not content.strip():
        result.warnings.append("Conteudo da lista vazio.")
        return result

    lines = content.splitlines()
    current_attrs: dict[str, str] = {}
    current_title: str | None = None
    current_duration: int | None = None
    current_group_override: str | None = None
    current_vlc_opts: dict[str, str] = {}
    has_extinf = False

    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("#EXTM3U"):
            epg_match = _HEADER_EPG_RE.search(line)
            if epg_match and not result.epg_url:
                result.epg_url = epg_match.group(1).strip()
            continue

        if line.startswith("#EXTINF:"):
            has_extinf = True
            current_attrs = {}
            current_vlc_opts = {}

            body = line[len("#EXTINF:") :]
            # Separa parte de metadados do titulo usando a ultima virgula fora de aspas
            comma_idx = _find_title_comma(body)
            if comma_idx != -1:
                meta_part = body[:comma_idx].strip()
                current_title = body[comma_idx + 1 :].strip()
            else:
                meta_part = body.strip()
                current_title = ""

            dur_token = meta_part.split(None, 1)[0] if meta_part else ""
            try:
                dur_val = int(float(dur_token))
                current_duration = dur_val if dur_val > 0 else None
            except ValueError:
                current_duration = None

            for key, val in _ATTR_RE.findall(meta_part):
                current_attrs[key.lower()] = val.strip()
            continue

        if line.startswith("#EXTGRP:"):
            current_group_override = line[len("#EXTGRP:") :].strip()
            continue

        if line.startswith("#EXTVLCOPT:"):
            opt = line[len("#EXTVLCOPT:") :].strip()
            if "=" in opt:
                k, v = opt.split("=", 1)
                current_vlc_opts[k.strip().lower()] = v.strip()
            continue

        if line.startswith("#"):
            continue

        cleaned_url = sanitize_stream_url(line)
        if not cleaned_url:
            result.skipped_entries += 1
            if len(result.warnings) < 10:
                result.warnings.append(f"Linha {line_no}: URL ignorada por formato invalido.")
            current_title = None
            current_attrs = {}
            current_group_override = None
            current_vlc_opts = {}
            continue

        title = (
            current_title
            or current_attrs.get("tvg-name")
            or _title_from_url(cleaned_url)
            or f"Canal {len(result.items) + 1}"
        )
        category = (
            current_group_override
            or current_attrs.get("group-title")
            or "Geral"
        ).strip() or "Geral"
        logo_url = current_attrs.get("tvg-logo") or None
        tvg_id = current_attrs.get("tvg-id") or None
        tvg_name = current_attrs.get("tvg-name") or None

        media_type, series_title, season_num, episode_num, year = classify_media_item(
            title=title,
            category=category,
            stream_url=cleaned_url,
        )

        extra: dict[str, object] = {}
        if current_vlc_opts:
            extra["vlc_opts"] = dict(current_vlc_opts)
        for extra_key in ("catchup", "catchup-days", "catchup-source", "timeshift", "tvg-shift"):
            if extra_key in current_attrs and current_attrs[extra_key]:
                extra[extra_key] = current_attrs[extra_key]

        result.items.append(
            MediaItem(
                id=None,
                source_id=source_id,
                title=title,
                media_type=media_type,
                category=category,
                stream_url=cleaned_url,
                logo_url=logo_url,
                tvg_id=tvg_id,
                tvg_name=tvg_name,
                series_title=series_title,
                season_number=season_num,
                episode_number=episode_num,
                year=year,
                duration_seconds=current_duration,
                extra_metadata=extra,
            )
        )

        current_title = None
        current_attrs = {}
        current_duration = None
        current_group_override = None
        current_vlc_opts = {}

    if not has_extinf and result.items:
        result.warnings.append("Lista sem cabecalhos #EXTINF; titulos derivados das URLs.")

    return result


def _find_title_comma(text: str) -> int:
    in_quotes = False
    last_comma = -1
    for idx, ch in enumerate(text):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            last_comma = idx
    return last_comma


def _title_from_url(url: str) -> str:
    parsed = urlparse(url)
    segment = parsed.path.rstrip("/").rsplit("/", 1)[-1]
    if segment:
        cleaned = segment.rsplit(".", 1)[0]
        if cleaned:
            return cleaned.replace("_", " ").replace("-", " ").strip()
    return parsed.hostname or ""
