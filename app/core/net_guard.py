"""Guardas contextuais de rede (SSRF/redirects e formatos raster) para miniaturas e metadados publicos."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from urllib.parse import urlparse

import httpx

ALLOWED_RASTER_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
    }
)

_BLOCKED_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata",
        "metadata.google.internal",
        "ip6-localhost",
        "ip6-loopback",
    }
)


class UnsafeMediaUrlError(ValueError):
    """Lancada quando uma URL ou destino de redirect aponta para loopback ou link-local."""


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Bloqueia apenas loopback, link-local e nao-especificado (preserva LAN RFC 1918)."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        if _is_blocked_ip(ip_obj.ipv4_mapped):
            return True
    return bool(ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_unspecified)


def is_safe_media_fetch_url(url: str | None, *, resolve_dns: bool = False) -> bool:
    """Valida URL HTTP/HTTPS bloqueando loopback, link-local/metadata e nao-especificado.

    Redes privadas LAN (RFC 1918: 10.x, 172.16-31.x, 192.168.x) permanecem permitidas
    para nao afetar proxies/servidores IPTV locais.
    """
    if not url or not isinstance(url, str):
        return False
    clean = url.strip()
    if not clean:
        return False
    try:
        parsed = urlparse(clean)
    except Exception:
        return False

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return False
    raw_host = parsed.hostname
    if not raw_host:
        return False

    host = raw_host.strip().lower().rstrip(".")
    if not host or host in _BLOCKED_HOSTS or host.endswith(".localhost"):
        return False

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        return not _is_blocked_ip(ip_obj)

    if not resolve_dns:
        return True

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        # Falha de resolucao DNS fica a cargo do cliente HTTP, sem falso positivo de SSRF.
        return True

    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        addr_str = str(sockaddr[0])
        try:
            resolved_ip = ipaddress.ip_address(addr_str)
        except ValueError:
            continue
        if _is_blocked_ip(resolved_ip):
            return False

    return True


def build_ssrf_request_hook(*, resolve_dns: bool = False) -> Callable[[httpx.Request], None]:
    """Cria hook de requisicao HTTPX que valida URL inicial e cada hop de redirect."""

    def _guard_request(request: httpx.Request) -> None:
        if not is_safe_media_fetch_url(str(request.url), resolve_dns=resolve_dns):
            raise UnsafeMediaUrlError(f"URL bloqueada pela politica SSRF: {request.url.host}")

    return _guard_request
