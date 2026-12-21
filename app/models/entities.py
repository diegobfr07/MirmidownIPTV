"""Entidades e enums de dominio do Mirmidown IPTV."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class SourceType(StrEnum):
    M3U_URL = "m3u_url"
    M3U_FILE = "m3u_file"
    XTREAM = "xtream"
    DIRECT_STREAM = "direct_stream"


class MediaType(StrEnum):
    LIVE = "live"
    MOVIE = "movie"
    SERIES = "series"


class ValidationStatus(StrEnum):
    OK = "ok"
    UNREACHABLE = "unreachable"
    TIMEOUT = "timeout"
    TLS_ERROR = "tls_error"
    AUTH_FAILED = "auth_failed"
    NOT_FOUND = "not_found"
    INCOMPATIBLE = "incompatible"
    INVALID_INPUT = "invalid_input"
    RATE_LIMITED = "rate_limited"
    UNKNOWN = "unknown"


@dataclass
class SourceProfile:
    id: int | None
    name: str
    source_type: SourceType
    url_or_path: str
    username: str | None = None
    credential_ref: str | None = None
    epg_url: str | None = None
    is_active: bool = False
    last_sync_at: str | None = None
    last_status: str | None = None
    last_status_message: str | None = None
    item_count: int = 0
    active_connections: int | None = None
    max_connections: int | None = None
    expires_at: str | None = None
    detected_format: str | None = None
    country_code: str = "UNKNOWN"
    is_brazilian: bool = False
    live_count: int = 0
    movie_count: int = 0
    series_count: int = 0
    analysis_status: str | None = None
    analysis_message: str | None = None
    analyzed_at: str | None = None
    allow_insecure_tls: bool = True
    created_at: str | None = None
    updated_at: str | None = None


@dataclass
class MediaItem:
    id: int | None
    source_id: int
    title: str
    media_type: MediaType
    category: str
    stream_url: str
    logo_url: str | None = None
    tvg_id: str | None = None
    tvg_name: str | None = None
    external_id: str | None = None
    series_title: str | None = None
    season_number: int | None = None
    episode_number: int | None = None
    year: int | None = None
    duration_seconds: int | None = None
    extra_metadata: dict[str, Any] = field(default_factory=dict)
    is_favorite: bool = False


@dataclass
class SeriesSummary:
    source_id: int
    series_title: str
    category: str
    poster_url: str | None
    season_count: int
    episode_count: int


@dataclass
class HistoryEntry:
    id: int | None
    media_item_id: int | None
    source_id: int
    title: str
    media_type: MediaType
    category: str
    stream_url: str
    logo_url: str | None = None
    position_seconds: float = 0.0
    duration_seconds: float = 0.0
    watched_at: str | None = None


@dataclass
class ValidationResult:
    ok: bool
    status: ValidationStatus
    message: str
    http_status: int | None = None
    latency_ms: int | None = None
    detected_format: str | None = None
    item_preview_count: int = 0
    active_connections: int | None = None
    max_connections: int | None = None
    account_status: str | None = None
    expires_at: str | None = None
    is_brazilian: bool = False
    probed_stream_url: str | None = None


@dataclass
class ParsedSourceCandidate:
    """Registro detectado em um arquivo importado antes de confirmacao do usuario."""

    name: str
    source_type: SourceType
    url_or_path: str
    username: str | None = None
    password: str | None = None
    epg_url: str | None = None
    format_label: str = "desconhecido"
    confidence: str = "media"
    notes: str = ""
    raw_line: str = ""
    selected: bool = True


@dataclass
class ImportPreviewResult:
    file_path: str
    detected_format: str
    is_recognized: bool
    candidates: list[ParsedSourceCandidate]
    raw_lines: list[str]
    delimiter_hint: str | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class EpgProgram:
    channel_tvg_id: str
    title: str
    start_utc: str
    end_utc: str
    description: str | None = None
    category: str | None = None


@dataclass
class DownloadTask:
    id: int | None
    media_item_id: int | None
    title: str
    source_url: str
    destination_path: str
    status: str = "queued"
    bytes_downloaded: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    error_message: str | None = None
    created_at: str | None = None

    @property
    def progress_pct(self) -> float:
        if self.status == "completed":
            return 100.0
        if self.total_bytes > 0:
            return min(100.0, max(0.0, (self.bytes_downloaded / self.total_bytes) * 100.0))
        return 0.0
