"""Importacao e reconhecimento de formatos de arquivos TXT, M3U, M3U8 e texto colado."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from app.core.credentials import (
    build_friendly_source_name,
    clean_http_url,
    extract_credentials_from_url,
)
from app.models.entities import ImportPreviewResult, ParsedSourceCandidate, SourceType
from app.services.playlist_parser import decode_text_bytes, parse_m3u

_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_KV_LINE_RE = re.compile(r"^[\W_]*([A-Za-zÀ-ÿ0-9_\- ]{2,28})\s*[:=]\s*(.+?)\s*$")
_HOST_VALUE_RE = re.compile(r"^[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?::\d{2,5})?(?:/.*)?$")

# Dominios tipicos de spam/redes sociais/encurtadores presentes em mensagens do Telegram
_NON_IPTV_DOMAINS = {
    "t.me",
    "telegram.me",
    "telegram.org",
    "wa.me",
    "whatsapp.com",
    "chat.whatsapp.com",
    "instagram.com",
    "facebook.com",
    "fb.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "discord.gg",
    "discord.com",
    "bit.ly",
    "tinyurl.com",
    "linktr.ee",
    "google.com",
    "play.google.com",
    "apps.apple.com",
    "github.com",
}

_KEY_ALIASES: dict[str, str] = {
    "name": "name",
    "nome": "name",
    "perfil": "name",
    "profile": "name",
    "titulo": "name",
    "title": "name",
    "url": "url",
    "link": "url",
    "m3u": "url",
    "m3u8": "url",
    "playlist": "url",
    "lista": "url",
    "host": "server",
    "server": "server",
    "servidor": "server",
    "portal": "server",
    "dns": "server",
    "endereco": "server",
    "endereço": "server",
    "user": "username",
    "username": "username",
    "usuario": "username",
    "usuário": "username",
    "login": "username",
    "pass": "password",
    "password": "password",
    "senha": "password",
    "epg": "epg_url",
    "epg_url": "epg_url",
    "xmltv": "epg_url",
    "type": "source_type",
    "tipo": "source_type",
}


def is_iptv_source_url(url: str, *, has_explicit_credentials: bool = False) -> bool:
    """Identifica se uma URL tem estrutura de fonte IPTV/playlist e descarta links promocionais."""
    cleaned = clean_http_url(url)
    if not cleaned:
        return False

    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return False

    # Sempre descarta links de redes sociais, canais do Telegram e encurtadores
    if host in _NON_IPTV_DOMAINS or any(host.endswith(f".{d}") for d in _NON_IPTV_DOMAINS):
        return False

    if has_explicit_credentials:
        return True

    path_low = (parsed.path or "").lower()
    qs = {k.lower(): v for k, v in parse_qs(parsed.query).items()}

    if any(
        token in path_low
        for token in (
            "get.php",
            "player_api.php",
            "xmltv.php",
            ".m3u8",
            ".m3u",
            "/live/",
            "/movie/",
            "/series/",
            ".ts",
            ".mpd",
            "playlist",
        )
    ):
        return True

    if ("username" in qs or "user" in qs) and ("password" in qs or "pass" in qs or "type" in qs):
        return True

    if "type" in qs and any("m3u" in v.lower() for v in qs["type"]):
        return True

    return False


def _sanitize_profile_name(
    raw_name: str | None,
    url: str,
    username: str | None,
    fallback: str = "Fonte IPTV",
) -> str:
    """Garante nome curto e legivel sem URLs brutas, query strings, senhas ou emojis soltos."""
    friendly = build_friendly_source_name(url, username, fallback=fallback)
    if not raw_name:
        return friendly

    clean = raw_name.strip()
    # Se parecer URL, query string, senha ou texto muito longo/sujo, usa o padrao 'dominio · usuario'
    low = clean.lower()
    if (
        not clean
        or "http://" in low
        or "https://" in low
        or "get.php" in low
        or "password=" in low
        or "username=" in low
        or len(clean) > 48
        or low in _KEY_ALIASES
    ):
        return friendly

    # Remove emojis/simbolos nas extremidades do nome informado manualmente
    clean = re.sub(r"^[^\wÀ-ÿ]+|[^\wÀ-ÿ)\]]+$", "", clean).strip()
    if not clean or clean.lower() in _KEY_ALIASES or len(clean) < 2:
        return friendly
    return clean


def inspect_import_file(file_path: str | Path) -> ImportPreviewResult:
    """Le e analisa arquivo TXT, M3U ou M3U8 retornando previa para confirmacao do usuario."""
    path = Path(file_path)
    if not path.exists() or not path.is_file():
        return ImportPreviewResult(
            file_path=str(path),
            detected_format="Arquivo não encontrado",
            is_recognized=False,
            candidates=[],
            raw_lines=[],
            warnings=[f"Arquivo não encontrado: {path}"],
        )

    raw_bytes = path.read_bytes()
    text = decode_text_bytes(raw_bytes)
    all_lines = [ln.rstrip("\r\n") for ln in text.splitlines()]
    non_empty = [ln.strip() for ln in all_lines if ln.strip()]
    preview_lines = all_lines[:200]

    if not non_empty:
        return ImportPreviewResult(
            file_path=str(path),
            detected_format="Arquivo vazio",
            is_recognized=False,
            candidates=[],
            raw_lines=preview_lines,
            warnings=["O arquivo selecionado está vazio."],
        )

    ext = path.suffix.lower()

    # 1. Arquivo M3U / M3U8 (ou TXT contendo cabecalho #EXTM3U / #EXTINF)
    if ext in {".m3u", ".m3u8"} or _looks_like_m3u(non_empty):
        parsed = parse_m3u(text)
        item_count = len(parsed.items)
        candidate = ParsedSourceCandidate(
            name=path.stem,
            source_type=SourceType.M3U_FILE,
            url_or_path=str(path.resolve()),
            epg_url=parsed.epg_url,
            format_label="Playlist M3U/M3U8 local",
            confidence="alta",
            notes=f"{item_count} itens detectados na lista local.",
            raw_line=non_empty[0][:140],
        )
        warnings = list(parsed.warnings)
        if item_count == 0:
            warnings.append("Nenhum fluxo válido foi encontrado dentro do arquivo M3U.")
        return ImportPreviewResult(
            file_path=str(path),
            detected_format="Playlist M3U/M3U8",
            is_recognized=item_count > 0 or non_empty[0].startswith("#EXTM3U"),
            candidates=[candidate],
            raw_lines=preview_lines,
            warnings=warnings,
        )

    return _analyze_text_content(
        text=text,
        source_label=str(path),
        combine_mixed=True,
    )


def inspect_pasted_text(text: str) -> ImportPreviewResult:
    """Analisa texto colado (mensagens, links M3U/get.php e blocos Host/Usuario/Senha) removendo duplicados e spam."""
    if not text or not text.strip():
        return ImportPreviewResult(
            file_path="Texto colado",
            detected_format="Texto vazio",
            is_recognized=False,
            candidates=[],
            raw_lines=[],
            warnings=["Cole um texto contendo URLs M3U/M3U8 ou blocos de Host/Usuário/Senha."],
        )

    return _analyze_text_content(
        text=text,
        source_label="Texto colado",
        combine_mixed=True,
    )


def _analyze_text_content(
    *,
    text: str,
    source_label: str,
    combine_mixed: bool,
) -> ImportPreviewResult:
    all_lines = [ln.rstrip("\r\n") for ln in text.splitlines()]
    non_empty = [ln.strip() for ln in all_lines if ln.strip()]
    preview_lines = all_lines[:200]
    warnings: list[str] = []

    delim_result = _parse_delimited_with_header(non_empty)
    if delim_result is not None and not _has_kv_blocks(all_lines):
        delim, candidates = delim_result
        return ImportPreviewResult(
            file_path=source_label,
            detected_format=f"Tabela Delimitada ('{delim}')",
            is_recognized=True,
            candidates=_deduplicate_candidates(candidates),
            raw_lines=preview_lines,
            delimiter_hint=delim,
        )

    kv_candidates = _parse_key_value_blocks(all_lines)
    delim_candidates = delim_result[1] if delim_result else []
    url_candidates, ignored_promo = _parse_url_lines(non_empty)

    if ignored_promo > 0:
        warnings.append(
            f"{ignored_promo} link(s) promocional(is) ou sem estrutura IPTV ignorado(s) automaticamente."
        )

    combined = _deduplicate_candidates([*kv_candidates, *delim_candidates, *url_candidates])
    if combined:
        parts: list[str] = []
        if kv_candidates:
            parts.append("Blocos Chave/Valor")
        if delim_candidates:
            parts.append("Tabela")
        if url_candidates:
            parts.append("URLs M3U/M3U8")
        fmt_label = " + ".join(parts) if len(parts) > 1 else (parts[0] if parts else "Fontes IPTV")
        prefix = "Texto colado" if source_label == "Texto colado" else "Arquivo TXT"
        return ImportPreviewResult(
            file_path=source_label,
            detected_format=f"{prefix} ({fmt_label})",
            is_recognized=True,
            candidates=combined,
            raw_lines=preview_lines,
            delimiter_hint=delim_result[0] if delim_result else _guess_delimiter(non_empty[:20]),
            warnings=warnings,
        )

    warnings.append(
        "Formato não reconhecido automaticamente. Utilize o mapeamento manual de campos abaixo."
    )
    return ImportPreviewResult(
        file_path=source_label,
        detected_format="Formato desconhecido (mapeamento manual)",
        is_recognized=False,
        candidates=[],
        raw_lines=preview_lines,
        delimiter_hint=_guess_delimiter(non_empty[:20]),
        warnings=warnings,
    )


def deduplicate_candidates(candidates: list[ParsedSourceCandidate]) -> list[ParsedSourceCandidate]:
    """Remove candidatos duplicados preservando a entrada mais completa."""
    return _deduplicate_candidates(candidates)


def _deduplicate_candidates(candidates: list[ParsedSourceCandidate]) -> list[ParsedSourceCandidate]:
    ordered_keys: list[tuple[str, str]] = []
    by_key: dict[tuple[str, str], ParsedSourceCandidate] = {}
    urls_with_credentials: set[str] = set()

    for cand in candidates:
        norm_url = _normalize_url_key(cand.url_or_path)
        norm_user = (cand.username or "").strip().lower()
        if norm_user:
            urls_with_credentials.add(norm_url)
        key = (norm_url, norm_user)
        existing = by_key.get(key)
        if existing is None:
            ordered_keys.append(key)
            by_key[key] = cand
            continue

        if _candidate_richness(cand) > _candidate_richness(existing):
            by_key[key] = cand

    result: list[ParsedSourceCandidate] = []
    for key in ordered_keys:
        norm_url, norm_user = key
        if not norm_user and norm_url in urls_with_credentials:
            continue
        result.append(by_key[key])
    return result


def _normalize_url_key(url: str) -> str:
    clean = (clean_http_url(url) or url.strip()).rstrip("/")
    parsed = urlparse(clean)
    if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}{('?' + parsed.query) if parsed.query else ''}"
    return clean.lower()


def _candidate_richness(cand: ParsedSourceCandidate) -> int:
    score = 0
    if cand.password:
        score += 4
    if cand.username:
        score += 2
    if cand.epg_url:
        score += 1
    if cand.confidence == "alta":
        score += 2
    if cand.source_type == SourceType.XTREAM:
        score += 1
    return score


def apply_manual_mapping(
    raw_lines: list[str],
    *,
    delimiter: str,
    column_map: dict[str, int],
    default_source_type: SourceType = SourceType.M3U_URL,
    skip_header: bool = False,
) -> list[ParsedSourceCandidate]:
    """Constroi candidatos de fontes a partir do mapeamento manual definido pelo usuario."""
    candidates: list[ParsedSourceCandidate] = []
    non_empty = [ln.strip() for ln in raw_lines if ln.strip() and not ln.strip().startswith("#")]
    if skip_header and non_empty:
        non_empty = non_empty[1:]

    url_col = column_map.get("url", -1)
    if url_col < 0:
        return candidates

    for idx, line in enumerate(non_empty, start=1):
        if delimiter == "none":
            parts = [line]
        else:
            reader = csv.reader(io.StringIO(line), delimiter=delimiter)
            parts = [cell.strip() for cell in next(reader, [])]

        if url_col >= len(parts):
            continue

        raw_url = parts[url_col].strip()
        cleaned_url = clean_http_url(raw_url)
        if not cleaned_url:
            continue

        name_col = column_map.get("name", -1)
        user_col = column_map.get("username", -1)
        pass_col = column_map.get("password", -1)
        epg_col = column_map.get("epg_url", -1)

        raw_name = parts[name_col] if 0 <= name_col < len(parts) and parts[name_col] else None
        username = parts[user_col] if 0 <= user_col < len(parts) and parts[user_col] else None
        password = parts[pass_col] if 0 <= pass_col < len(parts) and parts[pass_col] else None
        epg_url = parts[epg_col] if 0 <= epg_col < len(parts) and parts[epg_col] else None

        sanitized_url, url_user, url_pass = extract_credentials_from_url(cleaned_url)
        final_user = username or url_user
        final_pass = password or url_pass
        name = _sanitize_profile_name(raw_name, sanitized_url, final_user, fallback=f"Fonte {idx}")

        inferred_type = default_source_type
        if inferred_type == SourceType.M3U_URL and final_user and final_pass and "get.php" not in cleaned_url.lower():
            parsed = urlparse(sanitized_url)
            if not parsed.path or parsed.path in {"/", "/player_api.php"}:
                inferred_type = SourceType.XTREAM

        candidates.append(
            ParsedSourceCandidate(
                name=name,
                source_type=inferred_type,
                url_or_path=sanitized_url,
                username=final_user,
                password=final_pass,
                epg_url=clean_http_url(epg_url) if epg_url else None,
                format_label="Mapeamento manual",
                confidence="manual",
                notes="Campos definidos manualmente pelo usuário.",
                raw_line=line[:140],
            )
        )

    return _deduplicate_candidates(candidates)


def _looks_like_m3u(lines: list[str]) -> bool:
    first_five = lines[:5]
    return any(ln.startswith("#EXTM3U") or ln.startswith("#EXTINF:") for ln in first_five)


def _has_kv_blocks(lines: list[str]) -> bool:
    hits = 0
    for raw in lines[:60]:
        m = _KV_LINE_RE.match(raw.strip())
        if m and m.group(1).strip().lower() in _KEY_ALIASES:
            hits += 1
    return hits >= 2


def _normalize_server_value(raw_val: str) -> str | None:
    cleaned = clean_http_url(raw_val)
    if cleaned:
        return cleaned
    stripped = raw_val.strip().strip("`\"'<>")
    if stripped and _HOST_VALUE_RE.match(stripped):
        return clean_http_url(f"http://{stripped}")
    return None


def _parse_key_value_blocks(all_lines: list[str]) -> list[ParsedSourceCandidate]:
    blocks: list[dict[str, str]] = []
    current: dict[str, str] = {}

    def flush() -> None:
        nonlocal current
        if current:
            blocks.append(current)
            current = {}

    for raw in all_lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("---") or stripped.startswith("==="):
            flush()
            continue
        if stripped.startswith("#") or stripped.startswith("//"):
            continue
        match = _KV_LINE_RE.match(stripped)
        if not match:
            continue
        raw_key = match.group(1).strip().lower()
        val = match.group(2).strip()
        canonical = _KEY_ALIASES.get(raw_key)
        if not canonical:
            continue
        if canonical in current and canonical in {"name", "url", "server"}:
            flush()
        current[canonical] = val

    flush()

    candidates: list[ParsedSourceCandidate] = []
    for idx, blk in enumerate(blocks, start=1):
        raw_target = blk.get("url") or blk.get("server")
        if not raw_target:
            continue
        target = _normalize_server_value(raw_target)
        if not target:
            continue

        sanitized_url, url_user, url_pass = extract_credentials_from_url(target)
        username = (blk.get("username") or "").strip() or url_user
        password = (blk.get("password") or "").strip() or url_pass

        if not is_iptv_source_url(sanitized_url, has_explicit_credentials=bool(username and password)):
            continue

        source_type = _infer_source_type(
            sanitized_url,
            explicit_type=blk.get("source_type"),
            has_server_key="server" in blk and "url" not in blk,
            has_credentials=bool(username),
        )
        name = _sanitize_profile_name(blk.get("name"), sanitized_url, username, fallback=f"Fonte {idx}")

        candidates.append(
            ParsedSourceCandidate(
                name=name,
                source_type=source_type,
                url_or_path=sanitized_url,
                username=username,
                password=password,
                epg_url=clean_http_url(blk.get("epg_url")),
                format_label="Bloco Chave=Valor",
                confidence="alta",
                notes="Perfil reconhecido a partir de campos rotulados.",
                raw_line=sanitized_url[:140],
            )
        )
    return candidates


def _parse_delimited_with_header(non_empty: list[str]) -> tuple[str, list[ParsedSourceCandidate]] | None:
    if len(non_empty) < 2:
        return None
    header_line = non_empty[0]
    for delim in ("|", ";", "\t", ","):
        if delim not in header_line:
            continue
        headers = [h.strip().lower() for h in next(csv.reader(io.StringIO(header_line), delimiter=delim), [])]
        mapped_cols: dict[str, int] = {}
        for idx, h in enumerate(headers):
            canonical = _KEY_ALIASES.get(h)
            if canonical:
                mapped_cols[canonical] = idx
        if "url" not in mapped_cols and "server" not in mapped_cols:
            continue

        url_col = mapped_cols.get("url", mapped_cols.get("server", -1))
        col_map = {
            "url": url_col,
            "name": mapped_cols.get("name", -1),
            "username": mapped_cols.get("username", -1),
            "password": mapped_cols.get("password", -1),
            "epg_url": mapped_cols.get("epg_url", -1),
        }
        default_type = (
            SourceType.XTREAM
            if "server" in mapped_cols and "username" in mapped_cols
            else SourceType.M3U_URL
        )
        candidates = apply_manual_mapping(
            non_empty,
            delimiter=delim,
            column_map=col_map,
            default_source_type=default_type,
            skip_header=True,
        )
        for c in candidates:
            c.format_label = f"Tabela ({delim})"
            c.confidence = "alta"
            c.notes = "Cabeçalho reconhecido automaticamente."
        if candidates:
            return delim, candidates
    return None


def _parse_url_lines(non_empty: list[str]) -> tuple[list[ParsedSourceCandidate], int]:
    candidates: list[ParsedSourceCandidate] = []
    ignored_promo = 0
    idx_counter = 0

    for line in non_empty:
        if line.startswith("#"):
            continue
        matches = _URL_RE.findall(line)
        if not matches:
            continue

        for raw_match in matches:
            cleaned_url = clean_http_url(raw_match)
            if not cleaned_url:
                continue

            if not is_iptv_source_url(cleaned_url):
                ignored_promo += 1
                continue

            sanitized, username, password = extract_credentials_from_url(cleaned_url)
            idx_counter += 1

            # Sempre gera nome curto e legivel 'dominio · usuario' (evitando URL bruta ou spam no nome)
            name = build_friendly_source_name(sanitized, username, fallback=f"Lista {idx_counter}")
            source_type = _infer_source_type(sanitized, has_credentials=bool(username))

            notes = "URL IPTV higienizada."
            if password:
                notes += " Credencial protegida no cofre do Windows."

            candidates.append(
                ParsedSourceCandidate(
                    name=name,
                    source_type=source_type,
                    url_or_path=sanitized,
                    username=username,
                    password=password,
                    format_label="URL M3U/M3U8",
                    confidence="alta",
                    notes=notes,
                    raw_line=sanitized[:140],
                )
            )
    return candidates, ignored_promo


def _infer_source_type(
    url: str,
    *,
    explicit_type: str | None = None,
    has_server_key: bool = False,
    has_credentials: bool = False,
) -> SourceType:
    if explicit_type:
        low_t = explicit_type.strip().lower()
        if "xtream" in low_t or "api" in low_t:
            return SourceType.XTREAM
        if "direct" in low_t or "stream" in low_t:
            return SourceType.DIRECT_STREAM
        if "file" in low_t or "local" in low_t:
            return SourceType.M3U_FILE
        if "m3u" in low_t:
            return SourceType.M3U_URL

    low = url.lower()
    parsed = urlparse(url)
    if "player_api.php" in low:
        return SourceType.XTREAM
    if "get.php" in low or ".m3u" in low:
        return SourceType.M3U_URL
    if has_server_key and has_credentials:
        return SourceType.XTREAM
    if parsed.path.lower().endswith((".ts", ".mp4", ".mkv", ".mpd")):
        return SourceType.DIRECT_STREAM
    return SourceType.M3U_URL


def _guess_delimiter(sample_lines: list[str]) -> str | None:
    scores: dict[str, int] = {}
    for delim in ("|", ";", "\t", ","):
        counts = [ln.count(delim) for ln in sample_lines if delim in ln]
        if len(counts) >= max(1, len(sample_lines) // 2) and min(counts) >= 1:
            scores[delim] = sum(counts)
    if not scores:
        return None
    return max(scores, key=lambda d: scores[d])
