"""Configuracao de logging estruturado com mascaramento de credenciais."""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:password|pass|pwd|token|auth|api_key)=)([^&\s]+)",
    re.IGNORECASE,
)
_USERINFO_URL_RE = re.compile(r"(https?://[^:@/\s]+:)([^@/\s]+)(@)", re.IGNORECASE)
_XTREAM_PATH_RE = re.compile(
    r"(https?://[^/\s]+/(?:live|movie|series)/[^/\s]+/)([^/\s]+)(/[^/\s]+)",
    re.IGNORECASE,
)
_XTREAM_SHORT_PATH_RE = re.compile(
    r"(https?://[^/\s]+/[^/\s]+/)([^/\s]+)(/\d+(?:\.[a-z0-9]{2,5})?(?:[?#\s]|$))",
    re.IGNORECASE,
)


def sanitize_log_text(text: str) -> str:
    """Remove senhas e tokens de URLs (query, userinfo e rotas Xtream) antes de gravar em log."""
    cleaned = _SENSITIVE_QUERY_RE.sub(r"\1***", text)
    cleaned = _USERINFO_URL_RE.sub(r"\1***\3", cleaned)
    cleaned = _XTREAM_PATH_RE.sub(r"\1***\3", cleaned)
    cleaned = _XTREAM_SHORT_PATH_RE.sub(r"\1***\3", cleaned)
    return cleaned


class _SanitizingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = sanitize_log_text(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    sanitize_log_text(arg) if isinstance(arg, str) else arg
                    for arg in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: sanitize_log_text(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
        return True


def setup_logging(log_dir: Path, level: int = logging.INFO) -> logging.Logger:
    """Inicializa logger raiz da aplicacao Mirmidown IPTV com rotacao em disco."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "mirmidown_iptv.log"

    root_logger = logging.getLogger("mirmidown")
    root_logger.setLevel(level)
    root_logger.propagate = False

    if root_logger.handlers:
        return root_logger

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    sanitizing_filter = _SanitizingFilter()

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=3 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.addFilter(sanitizing_filter)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.addFilter(sanitizing_filter)

    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)
    return root_logger
