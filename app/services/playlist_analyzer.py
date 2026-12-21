"""Analisador inteligente e classificacao automatica de playlists (formato, pais, contadores e priorizacao)."""

from __future__ import annotations

import logging
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, urlparse

import httpx

from app.core.config import USER_AGENT
from app.core.credentials import build_authenticated_url, clean_http_url
from app.models.entities import MediaType, SourceProfile, SourceType
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.playlist_parser import (
    classify_media_item,
    decode_text_bytes,
    sanitize_stream_url,
)
from app.services.source_validator import _BRAZILIAN_PATTERN, _XTREAM_NAME_RE

logger = logging.getLogger("mirmidown.playlist_analyzer")

MAX_ANALYZER_WORKERS = 3
DEFAULT_CONNECT_TIMEOUT_SECS = 3.0
DEFAULT_READ_TIMEOUT_SECS = 8.0
MAX_XTREAM_JSON_BYTES = 64 * 1024 * 1024  # 64 MB teto de leitura em streaming
MAX_M3U_STREAM_BYTES = 64 * 1024 * 1024
XTREAM_SAMPLE_CAPTURE_BYTES = 128 * 1024

_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*"([^"]*)"')
_URL_COUNTRY_RE = re.compile(
    r"/(?:countries|country|subdivisions)/([a-z]{2})(?:[-_][a-z0-9]+)?\.m3u8?(?:\?|$)",
    re.IGNORECASE,
)
_URL_LANG_RE = re.compile(r"/languages/([a-z]{2,3})\.m3u8?(?:\?|$)", re.IGNORECASE)
_BR_NAME_HINT_RE = re.compile(r"(?:\bbrasil\b|\bbrazil\b|\bpt[-_]?br\b|\bbr[-_]?iptv\b)", re.IGNORECASE)
_EXTRA_BR_PATTERN = re.compile(
    r"(?:\bnovelas?\b|\bgloboplay\b|\bcnn\s*brasil\b|\bjovem\s*pan\b|\bespn\s*brasil\b|"
    r"\btnt\s*sports\s*br\b|\bcanal\s*off\b|\bgnt\b|\bviva\b|\bcurta!\b|\bfutura\b|"
    r"\btv\s*cultura\b|\btv\s*brasil\b|\bcanais\s*abertos\b|\b24\s*horas\b|\bdesenhos\b|"
    r"\blan[cç]amentos\b|\bfaroeste\b|\bnacional\b)",
    re.IGNORECASE,
)

# Padroes de paises estrangeiros comuns em listas IPTV internacionais
_FOREIGN_COUNTRY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("US", re.compile(r"(?:\busa?\s*[\|:\-\]]|\[\s*us\s*\]|\(\s*us\s*\)|\bunited\s+states\b|\bamerican\b|\bfox\s+news\b|\babc\s+news\b|\bcbs\b|\bnbc\b)", re.IGNORECASE)),
    ("GB", re.compile(r"(?:\buk\s*[\|:\-\]]|\bgb\s*[\|:\-\]]|\[\s*uk\s*\]|\bbbc\b|\bitv\s*\d\b|\bsky\s+sports\s+uk\b)", re.IGNORECASE)),
    ("PT", re.compile(r"(?:\bpt\s*[\|:\-\]]|\[\s*pt\s*\]|\bportugal\b|\brtp\s*\d\b|\bsic\s+not[ií]cias\b|\btvi\b|\bsport\s*tv\s*pt\b)", re.IGNORECASE)),
    ("ES", re.compile(r"(?:\bes\s*[\|:\-\]]|\besp\s*[\|:\-\]]|\[\s*es\s*\]|\bespa[nñ]a\b|\bmovistar\b|\bantena\s*3\b|\btelecinco\b)", re.IGNORECASE)),
    ("FR", re.compile(r"(?:\bfr\s*[\|:\-\]]|\[\s*fr\s*\]|\bfrance\b|\btf1\b|\bcanal\+\s*fr\b|\bfrance\s*2\b)", re.IGNORECASE)),
    ("DE", re.compile(r"(?:\bde\s*[\|:\-\]]|\[\s*de\s*\]|\bdeutsch(?:land)?\b|\bgermany\b|\bzdf\b|\bard\b|\brtl\s*de\b)", re.IGNORECASE)),
    ("IT", re.compile(r"(?:\bit\s*[\|:\-\]]|\[\s*it\s*\]|\bitali[ae]\b|\brai\s*\d\b|\bcanale\s*5\b|\bsky\s+italia\b)", re.IGNORECASE)),
    ("AR", re.compile(r"(?:\bar\s*[\|:\-\]]|\[\s*ar\s*\]|\bargentina\b|\btelefe\b|\btyc\s+sports\b|\btodo\s+noticias\b)", re.IGNORECASE)),
    ("MX", re.compile(r"(?:\bmx\s*[\|:\-\]]|\[\s*mx\s*\]|\bm[eé]xico\b|\btelevisa\b|\bazteca\b|\btudn\b)", re.IGNORECASE)),
    ("CA", re.compile(r"(?:\bca\s*[\|:\-\]]|\[\s*ca\s*\]|\bcanada\b|\bcbc\b|\btsn\b|\bsportsnet\b)", re.IGNORECASE)),
    ("TR", re.compile(r"(?:\btr\s*[\|:\-\]]|\[\s*tr\s*\]|\bturkey\b|\bt[uü]rkiye\b|\btrt\s*\d\b)", re.IGNORECASE)),
    ("RU", re.compile(r"(?:\bru\s*[\|:\-\]]|\[\s*ru\s*\]|\brussia\b|\brossiya\b)", re.IGNORECASE)),
    ("IN", re.compile(r"(?:\bin\s*[\|:\-\]]|\[\s*in\s*\]|\bindia\b|\bhindi\b|\bbollywood\b)", re.IGNORECASE)),
    ("JP", re.compile(r"(?:\bjp\s*[\|:\-\]]|\[\s*jp\s*\]|\bjapan\b|\bnhk\b)", re.IGNORECASE)),
    ("KR", re.compile(r"(?:\bkr\s*[\|:\-\]]|\[\s*kr\s*\]|\bkorea\b|\bkbs\b)", re.IGNORECASE)),
    ("INTL", re.compile(r"(?:\blatino\b|\barabic\b|\beurope\b|\bafrica\b|\basia\b|\binternational\b|\benglish\b|\bspanish\b|\bfrench\b)", re.IGNORECASE)),
)

_LANG_TO_COUNTRY: dict[str, str] = {
    "eng": "INTL",
    "spa": "ES",
    "fra": "FR",
    "fre": "FR",
    "deu": "DE",
    "ger": "DE",
    "ita": "IT",
    "rus": "RU",
    "tur": "TR",
    "jpn": "JP",
    "kor": "KR",
    "ara": "INTL",
    "hin": "IN",
    "zho": "CN",
    "chi": "CN",
}

_VALID_ISO_2_RE = re.compile(r"^[A-Z]{2}$")


@dataclass
class PlaylistAnalysisResult:
    """Resultado consolidado da analise automatica de uma playlist."""

    source_id: int | None
    ok: bool
    available: bool
    status: str
    message: str
    detected_format: str = "unknown"
    country_code: str = "UNKNOWN"
    is_brazilian: bool = False
    live_count: int = 0
    movie_count: int = 0
    series_count: int = 0
    total_count: int = 0
    analyzed_at: str = ""
    active_connections: int | None = None
    max_connections: int | None = None
    expires_at: str | None = None
    origin: str = "remote"


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def detect_playlist_format(source: SourceProfile) -> str:
    """Identifica o formato tecnico principal da playlist a partir do perfil."""
    if source.source_type == SourceType.M3U_FILE:
        return "m3u_file"
    if source.source_type == SourceType.DIRECT_STREAM:
        return "direct_stream"
    if source.source_type == SourceType.XTREAM:
        return "xtream_api"
    parsed = urlparse((source.url_or_path or "").strip())
    path_low = (parsed.path or "").lower()
    if "get.php" in path_low:
        return "xtream_m3u"
    if path_low.endswith(".m3u8"):
        return "m3u8_url"
    return "m3u_url"


def detect_playlist_country(
    *,
    url_or_path: str = "",
    name: str = "",
    sample_texts: Iterable[str] = (),
    tvg_countries: Iterable[str] = (),
) -> tuple[str, bool]:
    """Identifica o pais de origem da playlist (BR, codigo ISO internacional, INTL ou UNKNOWN).

    Retorna tupla (country_code, is_brazilian). Nunca retorna emojis.
    """
    raw_url = (url_or_path or "").strip()
    raw_name = (name or "").strip()
    low_url = raw_url.lower()

    # 1. URL explicita de pais (ex.: iptv-org.github.io/iptv/countries/br.m3u ou /countries/us.m3u)
    m_url_country = _URL_COUNTRY_RE.search(raw_url)
    if m_url_country:
        code = m_url_country.group(1).upper()
        if code == "UK":
            code = "GB"
        return (code, code == "BR")

    # 2. URL de idioma em repositorios padronizados (ex.: /languages/spa.m3u)
    m_lang = _URL_LANG_RE.search(raw_url)
    lang_hint = m_lang.group(1).lower() if m_lang else ""

    # 3. Sinais de tvg-country presentes nos atributos #EXTINF
    tvg_counter: Counter[str] = Counter()
    for raw_cc in tvg_countries:
        for part in re.split(r"[,;/\s]+", str(raw_cc or "").strip().upper()):
            if part == "UK":
                part = "GB"
            if _VALID_ISO_2_RE.match(part):
                tvg_counter[part] += 1

    # 4. Sinais de conteudo em categorias e titulos
    br_hits = 0
    foreign_counter: Counter[str] = Counter()
    total_samples = 0

    for text in sample_texts:
        s = (text or "").strip()
        if not s:
            continue
        total_samples += 1
        if _BRAZILIAN_PATTERN.search(s) or _EXTRA_BR_PATTERN.search(s):
            br_hits += 1
        for f_code, f_pat in _FOREIGN_COUNTRY_PATTERNS:
            if f_pat.search(s):
                foreign_counter[f_code] += 1

    # Nome da fonte / nome do arquivo local indicando Brasil (ex.: brasil.m3u)
    name_or_file = f"{raw_name} {Path(raw_url).name if raw_url else ''}"
    has_br_name_hint = bool(_BR_NAME_HINT_RE.search(name_or_file))

    # Contagem consolidada de tvg-country
    if tvg_counter:
        top_cc, top_cnt = tvg_counter.most_common(1)[0]
        total_tvg = sum(tvg_counter.values())
        if top_cc == "BR" and (top_cnt / max(1, total_tvg)) >= 0.35:
            return ("BR", True)
        if len(tvg_counter) >= 4 and (top_cnt / max(1, total_tvg)) < 0.45:
            return ("INTL", False)
        if top_cc != "BR" and (top_cnt / max(1, total_tvg)) >= 0.50:
            return (top_cc, False)

    # Listas globais multi-pais do iptv-org (categories/*.m3u, index.*.m3u)
    is_iptv_org_multi = (
        "iptv-org.github.io" in low_url
        and ("/categories/" in low_url or "/index." in low_url)
    )

    foreign_total = sum(foreign_counter.values())

    if is_iptv_org_multi:
        # So classifica lista de categoria iptv-org como BR se houver predominancia real de BR
        if br_hits >= 5 and br_hits >= foreign_total * 2:
            return ("BR", True)
        return ("INTL", False)

    # Decisao ponderada entre Brasil vs Internacional
    if has_br_name_hint and foreign_total <= br_hits * 2:
        return ("BR", True)

    if lang_hint == "por":
        if foreign_counter.get("PT", 0) > br_hits and br_hits == 0:
            return ("PT", False)
        return ("BR", True)

    if br_hits > 0:
        if foreign_total == 0:
            return ("BR", True)
        br_share = br_hits / float(br_hits + foreign_total)
        # Listas IPTV brasileiras frequentemente incluem alguns canais/categorias US/LATINO
        if br_hits >= 2 and br_share >= 0.25:
            return ("BR", True)
        if br_hits == 1 and foreign_total <= 2:
            return ("BR", True)

    if foreign_total > 0:
        top_f, top_fcnt = foreign_counter.most_common(1)[0]
        if top_f != "INTL" and (top_fcnt / float(foreign_total)) >= 0.50:
            return (top_f, False)
        return ("INTL", False)

    if lang_hint and lang_hint in _LANG_TO_COUNTRY:
        code = _LANG_TO_COUNTRY[lang_hint]
        return (code, code == "BR")

    if "iptv-org.github.io" in low_url:
        return ("INTL", False)

    return ("UNKNOWN", False)


def _count_json_array_stream(
    resp: httpx.Response,
    *,
    max_bytes: int = MAX_XTREAM_JSON_BYTES,
    cancel_event: threading.Event | None = None,
) -> tuple[int, list[str]]:
    """Conta objetos no array JSON raiz em streaming O(1) de memoria e extrai amostra de nomes."""
    in_string = False
    escaped = False
    seen_array = False
    brace_depth = 0
    item_count = 0
    read_bytes = 0
    sample_buf = bytearray()

    for chunk in resp.iter_bytes(chunk_size=32768):
        if cancel_event is not None and cancel_event.is_set():
            break
        if not chunk:
            continue
        read_bytes += len(chunk)
        if len(sample_buf) < XTREAM_SAMPLE_CAPTURE_BYTES:
            remaining = XTREAM_SAMPLE_CAPTURE_BYTES - len(sample_buf)
            sample_buf.extend(chunk[:remaining])

        for b in chunk:
            if in_string:
                if escaped:
                    escaped = False
                elif b == 92:  # '\\'
                    escaped = True
                elif b == 34:  # '"'
                    in_string = False
                continue

            if b == 34:  # '"'
                in_string = True
            elif not seen_array:
                if b == 91:  # '['
                    seen_array = True
                elif b == 123:  # '{' antes de '[' indica objeto/erro, nao lista
                    return (0, [])
            else:
                if b == 123:  # '{'
                    if brace_depth == 0:
                        item_count += 1
                    brace_depth += 1
                elif b == 125:  # '}'
                    if brace_depth > 0:
                        brace_depth -= 1
                elif b == 93 and brace_depth == 0:  # ']' fecha array raiz
                    break

        if read_bytes >= max_bytes:
            break

    sample_text = decode_text_bytes(bytes(sample_buf))
    samples = _XTREAM_NAME_RE.findall(sample_text)[:120]
    return (item_count, samples)


def _find_title_comma(body: str) -> int:
    in_quotes = False
    for idx, ch in enumerate(body):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            return idx
    return body.rfind(",")


def _count_m3u_lines(
    lines_iter: Iterable[str],
    *,
    max_bytes: int = MAX_M3U_STREAM_BYTES,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Contabiliza itens M3U/M3U8 em streaming linha a linha sem alocar lista de MediaItem."""
    live_count = 0
    movie_count = 0
    series_count = 0
    sample_texts: list[str] = []
    tvg_countries: list[str] = []
    is_hls_manifest = False
    is_html = False
    saw_extm3u = False
    bytes_seen = 0
    line_idx = 0

    current_title: str | None = None
    current_category = "Geral"

    for raw_line in lines_iter:
        if cancel_event is not None and cancel_event.is_set():
            break
        line_idx += 1
        bytes_seen += len(raw_line) + 1
        line = raw_line.strip()
        if not line:
            if bytes_seen >= max_bytes:
                break
            continue

        if line_idx <= 12:
            low_head = line.lower()
            if low_head.startswith(("<!doctype html", "<html")):
                is_html = True
                break
            if line.startswith("#EXT-X-STREAM-INF") or line.startswith("#EXT-X-TARGETDURATION"):
                is_hls_manifest = True
                break

        if line.startswith("#EXTM3U"):
            saw_extm3u = True
            continue

        if line.startswith("#EXTINF:"):
            body = line[len("#EXTINF:") :]
            comma_idx = _find_title_comma(body)
            if comma_idx != -1:
                meta_part = body[:comma_idx].strip()
                current_title = body[comma_idx + 1 :].strip()
            else:
                meta_part = body.strip()
                current_title = ""

            attrs = {k.lower(): v.strip() for k, v in _ATTR_RE.findall(meta_part)}
            current_category = attrs.get("group-title") or "Geral"
            tvg_c = attrs.get("tvg-country") or ""
            if tvg_c and len(tvg_countries) < 200:
                tvg_countries.append(tvg_c)
            continue

        if line.startswith("#EXTGRP:"):
            grp = line[len("#EXTGRP:") :].strip()
            if grp:
                current_category = grp
            continue

        if line.startswith("#"):
            continue

        stream_url = sanitize_stream_url(line)
        if not stream_url:
            current_title = None
            current_category = "Geral"
            continue

        title = current_title or stream_url.rsplit("/", 1)[-1] or "Item"
        mtype, _, _, _, _ = classify_media_item(title, current_category, stream_url)
        if mtype == MediaType.LIVE:
            live_count += 1
        elif mtype == MediaType.MOVIE:
            movie_count += 1
        else:
            series_count += 1

        if len(sample_texts) < 200:
            sample_texts.append(f"{current_category} {title}")

        current_title = None
        current_category = "Geral"

        if bytes_seen >= max_bytes:
            break

    return {
        "is_html": is_html,
        "is_hls_manifest": is_hls_manifest,
        "saw_extm3u": saw_extm3u,
        "live_count": live_count,
        "movie_count": movie_count,
        "series_count": series_count,
        "total_count": live_count + movie_count + series_count,
        "sample_texts": sample_texts,
        "tvg_countries": tvg_countries,
    }


def _parse_optional_int(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _format_expiry(raw_exp: Any) -> str | None:
    if raw_exp is None:
        return None
    text = str(raw_exp).strip()
    if not text or text.lower() in {"null", "none", "0", "unlimited"}:
        return "Ilimitada" if text.lower() == "unlimited" else None
    if text.isdigit():
        try:
            ts = int(text)
            if ts > 1_000_000_000:
                dt = datetime.fromtimestamp(ts, tz=timezone.utc)
                return dt.strftime("%d/%m/%Y")
        except (OSError, ValueError, OverflowError):
            return None
    return text[:20]


class PlaylistAnalyzer:
    """Modulo independente de analise, contagem e classificacao de playlists sem interferir no libmpv."""

    def __init__(
        self,
        source_repo: SourceRepository,
        media_repo: MediaRepository,
        get_source_password: Callable[[SourceProfile], str | None],
        *,
        is_playback_active: Callable[[], bool] | None = None,
        is_busy_cb: Callable[[], bool] | None = None,
        on_source_analyzed: Callable[[SourceProfile, PlaylistAnalysisResult], None] | None = None,
        max_workers: int = MAX_ANALYZER_WORKERS,
        connect_timeout_secs: float = DEFAULT_CONNECT_TIMEOUT_SECS,
        read_timeout_secs: float = DEFAULT_READ_TIMEOUT_SECS,
        http_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._source_repo = source_repo
        self._media_repo = media_repo
        self._get_source_password = get_source_password
        self._is_playback_active = is_playback_active
        self._is_busy_cb = is_busy_cb
        self._on_source_analyzed = on_source_analyzed
        self._max_workers = max(1, min(MAX_ANALYZER_WORKERS, int(max_workers or MAX_ANALYZER_WORKERS)))
        self._connect_timeout = max(0.5, float(connect_timeout_secs))
        self._read_timeout = max(1.0, float(read_timeout_secs))
        self._http_transport = http_transport

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._shutdown_requested = threading.Event()
        self._user_pause_event = threading.Event()
        self._bg_thread: threading.Thread | None = None
        self._state: dict[str, Any] = {
            "running": False,
            "paused": False,
            "pause_reason": "",
            "done": 0,
            "total": 0,
            "succeeded": 0,
            "failed": 0,
            "current_name": "",
            "finished": False,
            "message": "",
        }

    def _build_client(self, *, verify: bool = False) -> httpx.Client:
        timeout = httpx.Timeout(
            connect=self._connect_timeout,
            read=self._read_timeout,
            write=min(5.0, self._read_timeout),
            pool=min(5.0, self._read_timeout),
        )
        return httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            max_redirects=5,
            verify=verify,
            headers={"User-Agent": USER_AGENT},
            transport=self._http_transport,
        )

    def _get_pause_reason(self) -> str | None:
        if self._user_pause_event.is_set():
            return "Pausada pelo usuário"
        if self._is_playback_active is not None:
            try:
                if self._is_playback_active():
                    return "Pausada durante reprodução de vídeo (libmpv)"
            except Exception:
                pass
        if self._is_busy_cb is not None:
            try:
                if self._is_busy_cb():
                    return "Aguardando sincronização ou importação ativa"
            except Exception:
                pass
        return None

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def pause(self) -> dict[str, Any]:
        self._user_pause_event.set()
        with self._lock:
            if self._state["running"]:
                self._state["paused"] = True
                self._state["pause_reason"] = "Pausada pelo usuário"
            return dict(self._state)

    def resume(self) -> dict[str, Any]:
        self._user_pause_event.clear()
        with self._lock:
            if self._state["running"]:
                self._state["paused"] = False
                self._state["pause_reason"] = ""
            return dict(self._state)

    def _is_stopping(self) -> bool:
        return self._stop_event.is_set() or self._shutdown_requested.is_set() or sys.is_finalizing()

    def shutdown(self) -> None:
        """Encerra de forma limpa e deterministica qualquer analise em andamento."""
        self._shutdown_requested.set()
        self._stop_event.set()
        self._user_pause_event.clear()
        t = self._bg_thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        with self._lock:
            self._state["running"] = False
            self._state["paused"] = False
            self._state["pause_reason"] = ""

    # --- Analise de uma playlist individual ---

    def analyze_source(
        self,
        source_id: int,
        *,
        force_remote: bool = False,
        persist: bool = True,
    ) -> PlaylistAnalysisResult:
        """Analisa uma playlist cadastrada, contabiliza seus conteudos sem reproduzir video e persiste."""
        source = self._source_repo.get_by_id(int(source_id))
        if source is None:
            return PlaylistAnalysisResult(
                source_id=source_id,
                ok=False,
                available=False,
                status="not_found",
                message="Playlist não encontrada no banco de dados.",
                analyzed_at=_utc_now_str(),
            )
        return self.analyze_profile(source, force_remote=force_remote, persist=persist)

    def analyze_profile(
        self,
        source: SourceProfile,
        *,
        force_remote: bool = False,
        persist: bool = True,
    ) -> PlaylistAnalysisResult:
        """Executa analise nativa completa para um SourceProfile."""
        fmt = detect_playlist_format(source)

        # Caminho rapido 0: se ja existem itens sincronizados em media_items, deriva contagens/pais do SQLite
        if not force_remote and source.id is not None:
            local_res = self._try_analyze_from_sqlite_items(source, fmt)
            if local_res is not None:
                if persist:
                    self._persist_result(source, local_res)
                return local_res

        if source.source_type == SourceType.M3U_FILE:
            res = self._analyze_m3u_file(source)
        elif source.source_type == SourceType.DIRECT_STREAM:
            res = self._analyze_direct_stream(source)
        elif source.source_type == SourceType.XTREAM:
            res = self._analyze_xtream_native(source, detected_format="xtream_api")
        else:
            # M3U_URL: se for get.php com credenciais, tenta metadados nativos player_api.php primeiro
            if fmt == "xtream_m3u":
                xt_res = self._analyze_xtream_native(source, detected_format="xtream_m3u")
                if xt_res.ok and xt_res.total_count > 0:
                    res = xt_res
                elif xt_res.status in {"auth_failed"}:
                    res = xt_res
                else:
                    # Fallback streaming M3U quando servidor get.php nao expoe player_api.php ou retornou vazio
                    res = self._analyze_m3u_url_streaming(source, fallback_format=fmt)
            else:
                res = self._analyze_m3u_url_streaming(source, fallback_format=fmt)

        if persist and source.id is not None:
            self._persist_result(source, res)
        return res

    def _try_analyze_from_sqlite_items(
        self,
        source: SourceProfile,
        detected_format: str,
    ) -> PlaylistAnalysisResult | None:
        if source.id is None:
            return None
        try:
            count_rows = self._media_repo._db.query_all(
                "SELECT media_type, COUNT(*) AS cnt FROM media_items WHERE source_id = ? GROUP BY media_type",
                (source.id,),
            )
        except Exception:
            return None
        counts_map = {str(r["media_type"]).lower(): int(r["cnt"] or 0) for r in count_rows}
        live_c = counts_map.get(MediaType.LIVE.value, 0)
        movie_c = counts_map.get(MediaType.MOVIE.value, 0)
        series_c = counts_map.get(MediaType.SERIES.value, 0)
        total = live_c + movie_c + series_c
        if total <= 0:
            return None

        # Amostra leve de categorias/titulos ja presentes no SQLite para identificar pais
        sample_texts: list[str] = []
        try:
            rows = self._media_repo._db.query_all(
                """
                SELECT category, title
                FROM media_items
                WHERE source_id = ?
                LIMIT 220
                """,
                (source.id,),
            )
            sample_texts = [f"{r['category']} {r['title']}" for r in rows]
        except Exception:
            sample_texts = []

        country_code, is_br = detect_playlist_country(
            url_or_path=source.url_or_path,
            name=source.name,
            sample_texts=sample_texts,
        )
        return PlaylistAnalysisResult(
            source_id=source.id,
            ok=True,
            available=True,
            status="ok",
            message=f"Contabilizado via catálogo local ({total} itens).",
            detected_format=detected_format,
            country_code=country_code,
            is_brazilian=is_br,
            live_count=live_c,
            movie_count=movie_c,
            series_count=series_c,
            total_count=total,
            analyzed_at=_utc_now_str(),
            origin="sqlite_items",
        )

    def _resolve_xtream_credentials(self, source: SourceProfile) -> tuple[str, str, str] | None:
        raw = clean_http_url(source.url_or_path)
        if not raw:
            return None
        parsed = urlparse(raw)
        if not parsed.scheme or not parsed.netloc:
            return None
        qs = parse_qs(parsed.query)
        user = (source.username or "").strip() or (qs.get("username", [""])[0]).strip()
        pwd = self._get_source_password(source) or (qs.get("password", [""])[0]).strip()
        if not user or not pwd:
            return None
        base_root = f"{parsed.scheme}://{parsed.netloc}"
        api_url = f"{base_root}/player_api.php"
        return (api_url, user, pwd)

    def _analyze_xtream_native(
        self,
        source: SourceProfile,
        *,
        detected_format: str,
    ) -> PlaylistAnalysisResult:
        creds = self._resolve_xtream_credentials(source)
        if creds is None:
            return PlaylistAnalysisResult(
                source_id=source.id,
                ok=False,
                available=False,
                status="incompatible",
                message="Credenciais Xtream ausentes para consulta nativa.",
                detected_format=detected_format,
                analyzed_at=_utc_now_str(),
                origin="xtream_api",
            )
        api_url, username, password = creds
        auth_params = {"username": username, "password": password}

        try:
            with self._build_client(verify=(not source.allow_insecure_tls)) as client:
                info_resp = client.get(api_url, params=auth_params)
                if info_resp.status_code in {401, 403, 458}:
                    return PlaylistAnalysisResult(
                        source_id=source.id,
                        ok=False,
                        available=False,
                        status="auth_failed",
                        message=f"Acesso recusado pelo servidor (HTTP {info_resp.status_code}).",
                        detected_format=detected_format,
                        analyzed_at=_utc_now_str(),
                        origin="xtream_api",
                    )
                if info_resp.status_code == 404:
                    return PlaylistAnalysisResult(
                        source_id=source.id,
                        ok=False,
                        available=False,
                        status="not_found",
                        message="Endpoint player_api.php não encontrado (HTTP 404).",
                        detected_format=detected_format,
                        analyzed_at=_utc_now_str(),
                        origin="xtream_api",
                    )
                if info_resp.status_code >= 400:
                    return PlaylistAnalysisResult(
                        source_id=source.id,
                        ok=False,
                        available=False,
                        status="unreachable",
                        message=f"Servidor retornou HTTP {info_resp.status_code}.",
                        detected_format=detected_format,
                        analyzed_at=_utc_now_str(),
                        origin="xtream_api",
                    )

                try:
                    info_data = info_resp.json()
                except ValueError:
                    return PlaylistAnalysisResult(
                        source_id=source.id,
                        ok=False,
                        available=False,
                        status="incompatible",
                        message="Resposta inválida do endpoint player_api.php.",
                        detected_format=detected_format,
                        analyzed_at=_utc_now_str(),
                        origin="xtream_api",
                    )

                user_info = info_data.get("user_info") if isinstance(info_data, dict) else None
                if not isinstance(user_info, dict):
                    return PlaylistAnalysisResult(
                        source_id=source.id,
                        ok=False,
                        available=False,
                        status="incompatible",
                        message="Estrutura user_info ausente na resposta Xtream.",
                        detected_format=detected_format,
                        analyzed_at=_utc_now_str(),
                        origin="xtream_api",
                    )

                auth_val = user_info.get("auth")
                if str(auth_val) != "1" and auth_val is not True:
                    return PlaylistAnalysisResult(
                        source_id=source.id,
                        ok=False,
                        available=False,
                        status="auth_failed",
                        message="Credenciais Xtream recusadas pelo servidor.",
                        detected_format=detected_format,
                        analyzed_at=_utc_now_str(),
                        origin="xtream_api",
                    )

                acc_status = str(user_info.get("status") or "").strip().lower()
                if acc_status and acc_status != "active":
                    return PlaylistAnalysisResult(
                        source_id=source.id,
                        ok=False,
                        available=False,
                        status="auth_failed",
                        message=f"Conta Xtream não ativa (status: {acc_status}).",
                        detected_format=detected_format,
                        analyzed_at=_utc_now_str(),
                        origin="xtream_api",
                    )

                active_cons = _parse_optional_int(user_info.get("active_cons"))
                max_cons = _parse_optional_int(user_info.get("max_connections"))
                expires_at = _format_expiry(user_info.get("exp_date"))

                sample_texts: list[str] = []

                # 1. Categorias ao vivo (muito leve) para deteccao de pais
                try:
                    cat_resp = client.get(api_url, params={**auth_params, "action": "get_live_categories"})
                    if cat_resp.status_code == 200:
                        cats = cat_resp.json()
                        if isinstance(cats, list):
                            for c in cats[:150]:
                                if isinstance(c, dict) and c.get("category_name"):
                                    sample_texts.append(str(c["category_name"]))
                except Exception:
                    pass

                # 2. Contagem nativa em streaming dos 3 catalogos (sem baixar videos)
                live_count = 0
                movie_count = 0
                series_count = 0

                for action_name, target_field in (
                    ("get_live_streams", "live"),
                    ("get_vod_streams", "movie"),
                    ("get_series", "series"),
                ):
                    if self._stop_event.is_set():
                        break
                    try:
                        with client.stream("GET", api_url, params={**auth_params, "action": action_name}) as s_resp:
                            if s_resp.status_code == 200:
                                cnt, names = _count_json_array_stream(s_resp, cancel_event=self._stop_event)
                                if target_field == "live":
                                    live_count = cnt
                                elif target_field == "movie":
                                    movie_count = cnt
                                else:
                                    series_count = cnt
                                if names and len(sample_texts) < 220:
                                    sample_texts.extend(names[: 220 - len(sample_texts)])
                    except Exception:
                        pass

                total_count = live_count + movie_count + series_count
                country_code, is_br = detect_playlist_country(
                    url_or_path=source.url_or_path,
                    name=source.name,
                    sample_texts=sample_texts,
                )
                status_str = "ok" if total_count > 0 else "empty"
                return PlaylistAnalysisResult(
                    source_id=source.id,
                    ok=True,
                    available=True,
                    status=status_str,
                    message=(
                        f"Xtream analisada: {live_count} TV · {movie_count} filmes · {series_count} séries."
                    ),
                    detected_format=detected_format,
                    country_code=country_code,
                    is_brazilian=is_br,
                    live_count=live_count,
                    movie_count=movie_count,
                    series_count=series_count,
                    total_count=total_count,
                    analyzed_at=_utc_now_str(),
                    active_connections=active_cons,
                    max_connections=max_cons,
                    expires_at=expires_at,
                    origin="xtream_api",
                )
        except httpx.TimeoutException:
            return PlaylistAnalysisResult(
                source_id=source.id,
                ok=False,
                available=False,
                status="timeout",
                message="Tempo limite esgotado ao consultar metadados Xtream.",
                detected_format=detected_format,
                analyzed_at=_utc_now_str(),
                origin="xtream_api",
            )
        except httpx.HTTPError as exc:
            return PlaylistAnalysisResult(
                source_id=source.id,
                ok=False,
                available=False,
                status="unreachable",
                message=f"Erro de conexão na análise Xtream: {exc}",
                detected_format=detected_format,
                analyzed_at=_utc_now_str(),
                origin="xtream_api",
            )

    def _analyze_m3u_url_streaming(
        self,
        source: SourceProfile,
        *,
        fallback_format: str = "m3u_url",
    ) -> PlaylistAnalysisResult:
        password = self._get_source_password(source)
        target_url = build_authenticated_url(source.url_or_path, source.username, password)
        if not clean_http_url(target_url):
            return PlaylistAnalysisResult(
                source_id=source.id,
                ok=False,
                available=False,
                status="incompatible",
                message="URL M3U inválida.",
                detected_format=fallback_format,
                analyzed_at=_utc_now_str(),
                origin="m3u_stream",
            )

        try:
            with self._build_client(verify=(not source.allow_insecure_tls)) as client:
                with client.stream("GET", target_url) as resp:
                    if resp.status_code in {401, 403, 458}:
                        return PlaylistAnalysisResult(
                            source_id=source.id,
                            ok=False,
                            available=False,
                            status="auth_failed",
                            message=f"Acesso recusado (HTTP {resp.status_code}).",
                            detected_format=fallback_format,
                            analyzed_at=_utc_now_str(),
                            origin="m3u_stream",
                        )
                    if resp.status_code == 404:
                        return PlaylistAnalysisResult(
                            source_id=source.id,
                            ok=False,
                            available=False,
                            status="not_found",
                            message="Playlist não encontrada (HTTP 404).",
                            detected_format=fallback_format,
                            analyzed_at=_utc_now_str(),
                            origin="m3u_stream",
                        )
                    if resp.status_code >= 400:
                        return PlaylistAnalysisResult(
                            source_id=source.id,
                            ok=False,
                            available=False,
                            status="unreachable",
                            message=f"Servidor retornou HTTP {resp.status_code}.",
                            detected_format=fallback_format,
                            analyzed_at=_utc_now_str(),
                            origin="m3u_stream",
                        )

                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "text/html" in ctype:
                        return PlaylistAnalysisResult(
                            source_id=source.id,
                            ok=False,
                            available=False,
                            status="incompatible",
                            message="Servidor retornou HTML em vez de playlist M3U.",
                            detected_format=fallback_format,
                            analyzed_at=_utc_now_str(),
                            origin="m3u_stream",
                        )
                    # Nunca baixa arquivos binarios de video completos caso a URL aponte para um MP4/MKV/TS
                    if ctype.startswith(("video/", "audio/")) and "mpegurl" not in ctype:
                        country_code, is_br = detect_playlist_country(
                            url_or_path=source.url_or_path,
                            name=source.name,
                        )
                        return PlaylistAnalysisResult(
                            source_id=source.id,
                            ok=True,
                            available=True,
                            status="ok",
                            message="Fluxo direto de mídia identificado (1 item).",
                            detected_format="direct_stream",
                            country_code=country_code,
                            is_brazilian=is_br,
                            live_count=1,
                            movie_count=0,
                            series_count=0,
                            total_count=1,
                            analyzed_at=_utc_now_str(),
                            origin="direct_stream",
                        )

                    def _iter_decoded_lines() -> Iterable[str]:
                        buf = b""
                        for chunk in resp.iter_bytes(chunk_size=32768):
                            if self._stop_event.is_set():
                                break
                            if not chunk:
                                continue
                            buf += chunk
                            parts = buf.split(b"\n")
                            buf = parts.pop()
                            for p in parts:
                                yield decode_text_bytes(p)
                        if buf:
                            yield decode_text_bytes(buf)

                    stats = _count_m3u_lines(_iter_decoded_lines(), cancel_event=self._stop_event)

            if stats["is_html"]:
                return PlaylistAnalysisResult(
                    source_id=source.id,
                    ok=False,
                    available=False,
                    status="incompatible",
                    message="Conteúdo HTML detectado em vez de playlist M3U.",
                    detected_format=fallback_format,
                    analyzed_at=_utc_now_str(),
                    origin="m3u_stream",
                )

            if stats["is_hls_manifest"]:
                country_code, is_br = detect_playlist_country(
                    url_or_path=source.url_or_path,
                    name=source.name,
                )
                return PlaylistAnalysisResult(
                    source_id=source.id,
                    ok=True,
                    available=True,
                    status="ok",
                    message="Manifesto HLS direto (1 canal).",
                    detected_format="hls_stream",
                    country_code=country_code,
                    is_brazilian=is_br,
                    live_count=1,
                    movie_count=0,
                    series_count=0,
                    total_count=1,
                    analyzed_at=_utc_now_str(),
                    origin="hls_stream",
                )

            country_code, is_br = detect_playlist_country(
                url_or_path=source.url_or_path,
                name=source.name,
                sample_texts=stats["sample_texts"],
                tvg_countries=stats["tvg_countries"],
            )
            total = int(stats["total_count"])
            live_c = int(stats["live_count"])
            movie_c = int(stats["movie_count"])
            series_c = int(stats["series_count"])
            status_str = "ok" if total > 0 else "empty"
            return PlaylistAnalysisResult(
                source_id=source.id,
                ok=True,
                available=True,
                status=status_str,
                message=f"M3U analisada: {live_c} TV · {movie_c} filmes · {series_c} séries.",
                detected_format=fallback_format,
                country_code=country_code,
                is_brazilian=is_br,
                live_count=live_c,
                movie_count=movie_c,
                series_count=series_c,
                total_count=total,
                analyzed_at=_utc_now_str(),
                origin="m3u_stream",
            )
        except httpx.TimeoutException:
            return PlaylistAnalysisResult(
                source_id=source.id,
                ok=False,
                available=False,
                status="timeout",
                message="Tempo limite esgotado ao ler metadados da playlist M3U.",
                detected_format=fallback_format,
                analyzed_at=_utc_now_str(),
                origin="m3u_stream",
            )
        except httpx.HTTPError as exc:
            return PlaylistAnalysisResult(
                source_id=source.id,
                ok=False,
                available=False,
                status="unreachable",
                message=f"Erro de conexão ao analisar playlist M3U: {exc}",
                detected_format=fallback_format,
                analyzed_at=_utc_now_str(),
                origin="m3u_stream",
            )

    def _analyze_m3u_file(self, source: SourceProfile) -> PlaylistAnalysisResult:
        path = Path(source.url_or_path)
        if not path.exists() or not path.is_file():
            return PlaylistAnalysisResult(
                source_id=source.id,
                ok=False,
                available=False,
                status="not_found",
                message=f"Arquivo local não encontrado: {path.name}",
                detected_format="m3u_file",
                analyzed_at=_utc_now_str(),
                origin="m3u_file",
            )
        try:
            with path.open("rb") as fh:
                def _iter_file_lines() -> Iterable[str]:
                    for raw_line in fh:
                        if self._stop_event.is_set():
                            break
                        yield decode_text_bytes(raw_line)

                stats = _count_m3u_lines(_iter_file_lines(), cancel_event=self._stop_event)
        except OSError as exc:
            return PlaylistAnalysisResult(
                source_id=source.id,
                ok=False,
                available=False,
                status="unreachable",
                message=f"Erro ao ler arquivo local: {exc}",
                detected_format="m3u_file",
                analyzed_at=_utc_now_str(),
                origin="m3u_file",
            )

        country_code, is_br = detect_playlist_country(
            url_or_path=source.url_or_path,
            name=source.name,
            sample_texts=stats["sample_texts"],
            tvg_countries=stats["tvg_countries"],
        )
        total = int(stats["total_count"])
        live_c = int(stats["live_count"])
        movie_c = int(stats["movie_count"])
        series_c = int(stats["series_count"])
        return PlaylistAnalysisResult(
            source_id=source.id,
            ok=True,
            available=True,
            status="ok" if total > 0 else "empty",
            message=f"Arquivo M3U analisado: {live_c} TV · {movie_c} filmes · {series_c} séries.",
            detected_format="m3u_file",
            country_code=country_code,
            is_brazilian=is_br,
            live_count=live_c,
            movie_count=movie_c,
            series_count=series_c,
            total_count=total,
            analyzed_at=_utc_now_str(),
            origin="m3u_file",
        )

    def _analyze_direct_stream(self, source: SourceProfile) -> PlaylistAnalysisResult:
        url = clean_http_url(source.url_or_path)
        if not url:
            return PlaylistAnalysisResult(
                source_id=source.id,
                ok=False,
                available=False,
                status="incompatible",
                message="URL de fluxo direto inválida.",
                detected_format="direct_stream",
                analyzed_at=_utc_now_str(),
                origin="direct_stream",
            )
        try:
            with self._build_client(verify=(not source.allow_insecure_tls)) as client:
                with client.stream(
                    "GET",
                    url,
                    headers={"User-Agent": USER_AGENT, "Range": "bytes=0-511", "Connection": "close"},
                ) as resp:
                    if not (200 <= resp.status_code < 300):
                        return PlaylistAnalysisResult(
                            source_id=source.id,
                            ok=False,
                            available=False,
                            status="auth_failed" if resp.status_code in {401, 403, 458} else "unreachable",
                            message=f"Fluxo direto retornou HTTP {resp.status_code}.",
                            detected_format="direct_stream",
                            analyzed_at=_utc_now_str(),
                            origin="direct_stream",
                        )
        except httpx.TimeoutException:
            return PlaylistAnalysisResult(
                source_id=source.id,
                ok=False,
                available=False,
                status="timeout",
                message="Tempo limite esgotado ao verificar fluxo direto.",
                detected_format="direct_stream",
                analyzed_at=_utc_now_str(),
                origin="direct_stream",
            )
        except httpx.HTTPError as exc:
            return PlaylistAnalysisResult(
                source_id=source.id,
                ok=False,
                available=False,
                status="unreachable",
                message=f"Erro ao verificar fluxo direto: {exc}",
                detected_format="direct_stream",
                analyzed_at=_utc_now_str(),
                origin="direct_stream",
            )

        country_code, is_br = detect_playlist_country(
            url_or_path=source.url_or_path,
            name=source.name,
        )
        return PlaylistAnalysisResult(
            source_id=source.id,
            ok=True,
            available=True,
            status="ok",
            message="Fluxo direto disponível (1 canal).",
            detected_format="direct_stream",
            country_code=country_code,
            is_brazilian=is_br,
            live_count=1,
            movie_count=0,
            series_count=0,
            total_count=1,
            analyzed_at=_utc_now_str(),
            origin="direct_stream",
        )

    def _persist_result(self, source: SourceProfile, res: PlaylistAnalysisResult) -> None:
        if source.id is None or self._is_stopping():
            return
        try:
            if res.ok:
                self._source_repo.update_analysis(
                    source.id,
                    detected_format=res.detected_format,
                    country_code=res.country_code,
                    is_brazilian=res.is_brazilian,
                    live_count=res.live_count,
                    movie_count=res.movie_count,
                    series_count=res.series_count,
                    item_count=res.total_count,
                    analysis_status=res.status,
                    analysis_message=res.message,
                    active_connections=res.active_connections,
                    max_connections=res.max_connections,
                    expires_at=res.expires_at,
                    analyzed_at=res.analyzed_at or _utc_now_str(),
                )
            else:
                # Em falha temporaria/offline, registra data/erro da analise sem apagar contadores ja existentes
                self._source_repo.update_analysis(
                    source.id,
                    detected_format=res.detected_format,
                    analysis_status=res.status,
                    analysis_message=res.message,
                    analyzed_at=res.analyzed_at or _utc_now_str(),
                )
        except Exception:
            if self._is_stopping():
                logger.debug("Persistencia ignorada durante encerramento do analisador", exc_info=True)
                return
            raise

        if self._on_source_analyzed is not None and not self._is_stopping():
            try:
                updated = self._source_repo.get_by_id(source.id) or source
                self._on_source_analyzed(updated, res)
            except Exception:
                logger.debug("Callback on_source_analyzed falhou", exc_info=True)

    # --- Execucao automatica em segundo plano (analise inicial + manutencao) ---

    def start_background_analysis(
        self,
        *,
        include_zero_counts: bool = True,
        force_all: bool = False,
        source_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        """Inicia analise em segundo plano das playlists aprovadas pendentes (com pausa automatica no libmpv)."""
        with self._lock:
            if self._shutdown_requested.is_set() or sys.is_finalizing():
                self._state["running"] = False
                self._state["paused"] = False
                self._state["pause_reason"] = ""
                return dict(self._state)
            if self._state["running"]:
                return dict(self._state)

            if source_ids is not None:
                targets = []
                for sid in source_ids:
                    s = self._source_repo.get_by_id(int(sid))
                    if s is not None:
                        targets.append(s)
            else:
                targets = self._source_repo.list_needing_analysis(
                    include_zero_counts=include_zero_counts,
                    force_all=force_all,
                )

            if not targets:
                self._state.update(
                    {
                        "running": False,
                        "paused": False,
                        "pause_reason": "",
                        "done": 0,
                        "total": 0,
                        "succeeded": 0,
                        "failed": 0,
                        "current_name": "",
                        "finished": True,
                        "message": "Todas as playlists aprovadas já estão analisadas.",
                    }
                )
                return dict(self._state)

            self._stop_event.clear()
            self._user_pause_event.clear()
            self._state = {
                "running": True,
                "paused": False,
                "pause_reason": "",
                "done": 0,
                "total": len(targets),
                "succeeded": 0,
                "failed": 0,
                "current_name": targets[0].name,
                "finished": False,
                "message": f"Analisando 0/{len(targets)} playlists...",
            }

            t = threading.Thread(
                target=self._run_background_loop,
                args=(targets, force_all),
                name="mirmidown2-playlist-analyzer",
                daemon=True,
            )
            self._bg_thread = t
            t.start()
            return dict(self._state)

    def _run_background_loop(self, targets: list[SourceProfile], force_remote: bool) -> None:
        total = len(targets)
        done = 0
        succeeded = 0
        failed = 0
        cursor = 0
        in_flight: dict[object, SourceProfile] = {}

        executor = ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="mirmidown2-anl",
        )
        try:
            while cursor < total or in_flight:
                if self._is_stopping():
                    for fut in list(in_flight.keys()):
                        fut.cancel()
                    break

                # Pausa cooperativa durante reproducao no libmpv, sync/triagem ativa ou pausa manual
                pause_reason = self._get_pause_reason()
                if pause_reason is not None and not in_flight:
                    with self._lock:
                        self._state["paused"] = True
                        self._state["pause_reason"] = pause_reason
                        self._state["message"] = f"{pause_reason} ({done}/{total})"
                    self._stop_event.wait(0.25)
                    continue

                if pause_reason is None:
                    with self._lock:
                        if self._state["paused"]:
                            self._state["paused"] = False
                            self._state["pause_reason"] = ""

                    while cursor < total and len(in_flight) < self._max_workers:
                        if self._is_stopping() or self._get_pause_reason() is not None:
                            break
                        src = targets[cursor]
                        cursor += 1
                        try:
                            fut = executor.submit(
                                self.analyze_profile,
                                src,
                                force_remote=force_remote,
                                persist=True,
                            )
                        except RuntimeError as exc:
                            logger.debug("Analisador de playlists interrompido durante encerramento: %s", exc)
                            self._stop_event.set()
                            break
                        in_flight[fut] = src

                    if self._is_stopping():
                        for fut in list(in_flight.keys()):
                            fut.cancel()
                        break

                if not in_flight:
                    continue

                try:
                    done_set, _ = wait_futures(
                        list(in_flight.keys()),
                        timeout=0.2,
                        return_when=FIRST_COMPLETED,
                    )
                except RuntimeError as exc:
                    logger.debug("Espera do analisador interrompida durante encerramento: %s", exc)
                    self._stop_event.set()
                    break
                for fut in done_set:
                    src = in_flight.pop(fut)
                    try:
                        res = fut.result()
                        if res.ok:
                            succeeded += 1
                        else:
                            failed += 1
                    except Exception as exc:
                        logger.debug("Erro ao analisar playlist %s: %s", src.id, exc)
                        failed += 1
                    done += 1
                    with self._lock:
                        self._state["done"] = done
                        self._state["succeeded"] = succeeded
                        self._state["failed"] = failed
                        self._state["current_name"] = src.name
                        self._state["message"] = (
                            f"Analisadas {done}/{total} playlists ({succeeded} ok · {failed} erro)"
                        )
        finally:
            try:
                executor.shutdown(wait=not self._is_stopping(), cancel_futures=True)
            except Exception as exc:
                logger.debug("Aviso ao encerrar executor do analisador: %s", exc)
            with self._lock:
                self._state["running"] = False
                self._state["paused"] = False
                self._state["pause_reason"] = ""
                self._state["finished"] = True
                self._state["current_name"] = ""
                if self._is_stopping():
                    self._state["message"] = f"Análise interrompida em {done}/{total} playlists."
                else:
                    self._state["message"] = (
                        f"Análise concluída: {succeeded}/{total} playlists atualizadas"
                        + (f" ({failed} indisponíveis)" if failed else "")
                        + "."
                    )
