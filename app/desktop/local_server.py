"""Servidor HTTP local rapido (127.0.0.1) para servir frontend web/, assets/ e miniaturas do ImageCache."""

from __future__ import annotations

import base64
import logging
import mimetypes
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from app.core.net_guard import ALLOWED_RASTER_MIME_TYPES, is_safe_media_fetch_url
from app.core.security import is_safe_http_url
from app.utils.image_cache import ImageCache

logger = logging.getLogger("mirmidown.local_server")

mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")


def encode_thumb_url(remote_url: str | None) -> str | None:
    """Codifica uma URL remota em rota local /thumb?u=<base64url> servida pelo ImageCache."""
    if not remote_url:
        return None
    clean = remote_url.strip()
    if not clean.startswith(("http://", "https://")):
        return None
    token = base64.urlsafe_b64encode(clean.encode("utf-8")).decode("ascii").rstrip("=")
    return f"/thumb?u={token}"


def decode_thumb_token(token: str) -> str | None:
    if not token:
        return None
    try:
        padded = token + "=" * ((4 - len(token) % 4) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except Exception:
        return None


class LocalAssetServer:
    """Servidor HTTP local thread-safe (127.0.0.1:0) que atende web/, assets/ e /thumb."""

    def __init__(self, web_dir: Path, assets_dir: Path, image_cache: ImageCache) -> None:
        self._web_dir = Path(web_dir).resolve()
        self._assets_dir = Path(assets_dir).resolve()
        self._image_cache = image_cache
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._base_url: str = ""

    @property
    def base_url(self) -> str:
        return self._base_url

    def start(self) -> str:
        if self._server is not None:
            return self._base_url

        web_dir = self._web_dir
        assets_dir = self._assets_dir
        image_cache = self._image_cache
        bound_port: list[int] = [0]

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return  # Evita poluir stdout/stderr com logs de cada asset

            def _is_allowed_host(self) -> bool:
                host = (self.headers.get("Host") or "").strip().lower()
                if not host:
                    return False
                port = bound_port[0]
                if port <= 0:
                    return False
                allowed = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
                if port == 80:
                    allowed.update({"127.0.0.1", "localhost", "[::1]"})
                return host in allowed

            def do_GET(self) -> None:  # noqa: N802
                if not self._is_allowed_host():
                    self._send_empty(HTTPStatus.FORBIDDEN)
                    return

                parsed = urlparse(self.path)
                rel_path = unquote(parsed.path)

                if rel_path == "/thumb":
                    params = parse_qs(parsed.query)
                    token = (params.get("u") or [""])[0]
                    remote = decode_thumb_token(token)
                    if (
                        not remote
                        or not is_safe_http_url(remote)
                        or not is_safe_media_fetch_url(remote, resolve_dns=False)
                    ):
                        self._send_empty(HTTPStatus.BAD_REQUEST)
                        return
                    result = image_cache.fetch_bytes(remote, timeout_secs=5.5)
                    if result is None:
                        self._send_empty(HTTPStatus.NOT_FOUND)
                        return
                    data, mime = result
                    mime_base = (mime or "").split(";")[0].strip().lower()
                    if mime_base not in ALLOWED_RASTER_MIME_TYPES:
                        self._send_empty(HTTPStatus.NOT_FOUND)
                        return
                    self._send_bytes(
                        data,
                        mime_base,
                        cache_control="public, max-age=86400",
                        extra_headers={
                            "X-Content-Type-Options": "nosniff",
                            "Content-Security-Policy": "sandbox",
                        },
                    )
                    return

                if rel_path.startswith("/assets/"):
                    sub = rel_path[len("/assets/"):].lstrip("/")
                    target = (assets_dir / sub).resolve()
                    if not target.is_relative_to(assets_dir) or not target.is_file():
                        self._send_empty(HTTPStatus.NOT_FOUND)
                        return
                    self._serve_file(target, cache_control="public, max-age=3600")
                    return

                if rel_path in {"", "/"}:
                    rel_path = "/index.html"
                sub = rel_path.lstrip("/")
                target = (web_dir / sub).resolve()
                if not target.is_relative_to(web_dir) or not target.is_file():
                    self._send_empty(HTTPStatus.NOT_FOUND)
                    return
                self._serve_file(target, cache_control="no-cache")

            def _serve_file(self, path: Path, *, cache_control: str) -> None:
                try:
                    data = path.read_bytes()
                except OSError:
                    self._send_empty(HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                mime, _ = mimetypes.guess_type(str(path))
                self._send_bytes(
                    data,
                    mime or "application/octet-stream",
                    cache_control=cache_control,
                    extra_headers={"X-Content-Type-Options": "nosniff"},
                )

            def _send_bytes(
                self,
                data: bytes,
                content_type: str,
                *,
                cache_control: str,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                try:
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", cache_control)
                    if extra_headers:
                        for header_name, header_val in extra_headers.items():
                            self.send_header(header_name, header_val)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def _send_empty(self, status: HTTPStatus) -> None:
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.daemon_threads = True
        port = server.server_address[1]
        bound_port[0] = port
        self._server = server
        self._base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=server.serve_forever, name="mirmidown2-http", daemon=True)
        self._thread.start()
        logger.info("Servidor local web/miniaturas iniciado em %s", self._base_url)
        return self._base_url

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
            self._thread = None
