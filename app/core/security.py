"""Utilitarios centralizados de seguranca: validacao estrita de URLs HTTP(S) e protecao contra Path Traversal."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse

ALLOWED_HTTP_SCHEMES: frozenset[str] = frozenset({"http", "https"})
ALLOWED_LOCAL_MEDIA_EXTENSIONS: frozenset[str] = frozenset(
    {".mp4", ".mkv", ".ts", ".m4v", ".avi", ".mov", ".webm", ".wmv", ".flv"}
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def is_safe_http_url(url: str | None) -> bool:
    """Aceita exclusivamente URLs http:// ou https:// com host valido (bloqueia file://, lua://, avdevice://, script://, data:, javascript:)."""
    if not url or not isinstance(url, str):
        return False
    clean = url.strip()
    if not clean or _CONTROL_CHARS_RE.search(clean):
        return False
    # Impede espacos crus ou injecao de multiplos esquemas
    if any(ch.isspace() for ch in clean):
        return False
    try:
        parsed = urlparse(clean)
    except ValueError:
        return False
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_HTTP_SCHEMES:
        return False
    if not parsed.netloc or not parsed.hostname:
        return False
    return True


def validate_http_url(url: str | None, *, context: str = "URL") -> str:
    """Valida e retorna URL HTTP/HTTPS limpa ou lanca ValueError detalhado."""
    clean = (url or "").strip()
    if not is_safe_http_url(clean):
        raise ValueError(
            f"{context} inválida ou protocolo não permitido. Apenas endereços http:// e https:// são aceitos."
        )
    return clean


def is_safe_local_media_path(file_path: str | None, *, require_exists: bool = False) -> bool:
    """Valida caminho local de arquivo de midia (bloqueia esquemas URI, path traversal '..' e extensoes nao-video)."""
    if not file_path or not isinstance(file_path, str):
        return False
    clean = file_path.strip()
    if not clean or _CONTROL_CHARS_RE.search(clean):
        return False
    # Nunca aceita URI (file://, lua://, avdevice://, data:, edl:, etc.) nem UNC pipe \\?\ / \\.\
    if "://" in clean or clean.startswith(("\\\\?\\", "\\\\.\\")):
        return False
    # Bloqueia dois-pontos fora de letra de unidade Windows (ex.: C:\... ou C:/...)
    rest_after_drive = clean[2:] if (len(clean) >= 3 and clean[0].isalpha() and clean[1] == ":" and clean[2] in ("\\", "/")) else clean
    if ":" in rest_after_drive:
        return False
    raw_path = Path(clean)
    if ".." in raw_path.parts:
        return False
    if raw_path.suffix.lower() not in ALLOWED_LOCAL_MEDIA_EXTENSIONS:
        return False
    if require_exists:
        try:
            resolved = raw_path.resolve(strict=True)
            if not resolved.is_file():
                return False
        except OSError:
            return False
    return True


def sanitize_safe_filename(name: str, *, fallback: str = "arquivo", max_len: int = 120) -> str:
    """Sanitiza nome de arquivo removendo separadores de diretorio, caracteres perigosos e nomes reservados do Windows."""
    raw = str(name or "").strip()
    # Remove qualquer prefixo de caminho antes de sanitizar
    raw = raw.replace("\\", "/").split("/")[-1]
    cleaned = _UNSAFE_FILENAME_RE.sub(" ", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = fallback
    stem = Path(cleaned).stem.lower()
    if stem in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    if len(cleaned) > max_len:
        p = Path(cleaned)
        ext = p.suffix[:12]
        cleaned = f"{p.stem[: max(1, max_len - len(ext))]}{ext}"
    return cleaned


def resolve_safe_path(base_dir: Path, filename_or_rel: str) -> Path:
    """Resolve caminho dentro de base_dir impedindo path traversal (.. / links / troca de unidade)."""
    base_resolved = Path(base_dir).resolve()
    raw = str(filename_or_rel or "").strip()
    if not raw or _CONTROL_CHARS_RE.search(raw):
        raise ValueError("Nome de arquivo inválido.")
    rel = Path(raw)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError("Caminho inválido: tentativa de acesso fora do diretório permitido.")
    candidate = (base_resolved / rel).resolve()
    if not candidate.is_relative_to(base_resolved):
        raise ValueError("Caminho resolvido está fora do diretório permitido.")
    return candidate
