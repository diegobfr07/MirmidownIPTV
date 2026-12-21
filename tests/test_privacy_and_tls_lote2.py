"""Testes do Lote 2 (Privacidade + Politica TLS por fonte: M-03, M-06 e A-02)."""

from __future__ import annotations

import logging
import re
import sqlite3
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

import httpx
import pytest

from app.core.config import AppPaths, USER_AGENT
from app.core.credentials import (
    MemoryCredentialStore,
    mask_password_in_stream_url,
    resolve_playable_url,
)
from app.core.database import SCHEMA_VERSION, Database
from app.desktop.api_bridge import ApiBridge
from app.models.entities import MediaItem, MediaType, SourceProfile, SourceType
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.metadata_service import WIKIPEDIA_USER_AGENT, MetadataService
from app.services.playlist_analyzer import PlaylistAnalyzer
from app.services.source_manager import SourceManager
from app.services.source_validator import SourceValidator
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OPENSSL_BIN = r"C:\Program Files\Git\usr\bin\openssl.exe"


def _build_env(tmp_path: Path, *, http_transport: httpx.BaseTransport | None = None):
    db_path = tmp_path / "lote2.db"
    db = Database(db_path)
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    creds = MemoryCredentialStore()
    sm = SourceManager(srepo, mrepo, creds, http_transport=http_transport)
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo)
    ic = ImageCache(tmp_path / "img_cache")
    paths = AppPaths(
        project_root=PROJECT_ROOT,
        data_dir=tmp_path,
        db_path=db_path,
        log_dir=tmp_path / "logs",
        image_cache_dir=tmp_path / "img_cache",
        timeshift_cache_dir=tmp_path / "ts_cache",
        default_downloads_dir=tmp_path / "downloads",
        assets_dir=PROJECT_ROOT / "assets",
        mpv_dll_dir=PROJECT_ROOT / "libs" / "mpv",
    )
    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=ds,
        image_cache=ic,
        headless_player=True,
        auto_start_telemetry=False,
    )
    return db, srepo, mrepo, lrepo, sm, ms, bridge, paths


def _start_self_signed_https_server(tmp_path: Path) -> tuple[ThreadingHTTPServer, str] | None:
    if not Path(OPENSSL_BIN).exists():
        return None
    cert_path = tmp_path / "self_cert.pem"
    key_path = tmp_path / "self_key.pem"
    proc = subprocess.run(
        [
            OPENSSL_BIN,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not cert_path.exists() or not key_path.exists():
        return None

    m3u_body = (
        "#EXTM3U\n"
        '#EXTINF:-1 group-title="Noticias",Canal TLS Teste\n'
        "https://127.0.0.1/live/user/pwd/1.ts\n"
    ).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "audio/x-mpegurl")
            self.send_header("Content-Length", str(len(m3u_body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(m3u_body)

    ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ssl_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.socket = ssl_ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, f"https://127.0.0.1:{port}"


def test_lote2_m03_masks_userinfo_in_sqlite_and_restores_preserving_ephemeral_tokens(tmp_path: Path) -> None:
    m3u_content = (
        "#EXTM3U\n"
        '#EXTINF:-1 group-title="Ao Vivo",Canal UserInfo\n'
        "http://alice:SegredoUserInfo@cdn.test:8080/live/1.ts?token=ephemeral999\n"
        '#EXTINF:-1 group-title="Ao Vivo",Canal PathAuth\n'
        "http://cdn.test/live/alice/SegredoUserInfo/2.ts?auth=temp_auth\n"
        '#EXTINF:-1 group-title="Ao Vivo",Canal OutraSenha\n'
        "http://other:OtherPass@cdn.test/live/3.ts?token=keepme\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=m3u_content, request=request)

    db, _srepo, mrepo, lrepo, sm, ms, bridge, _paths = _build_env(
        tmp_path, http_transport=httpx.MockTransport(handler)
    )
    try:
        src = sm.create_source(
            name="Fonte UserInfo",
            source_type=SourceType.M3U_URL,
            url_or_path="http://panel.test/playlist.m3u",
            username="alice",
            password="SegredoUserInfo",
            activate=True,
        )
        sync_res = sm.sync_source(src.id)
        assert sync_res.ok is True
        assert sync_res.item_count == 3

        items = mrepo.list_items(src.id, MediaType.LIVE, limit=10)
        by_title = {it.title: it for it in items}

        # SQLite media_items nao pode expor SegredoUserInfo, mas preserva tokens efemeros
        it_ui = by_title["Canal UserInfo"]
        it_path = by_title["Canal PathAuth"]
        it_other = by_title["Canal OutraSenha"]
        assert "SegredoUserInfo" not in it_ui.stream_url
        assert "{username}:{password}@cdn.test:8080" in it_ui.stream_url
        assert "token=ephemeral999" in it_ui.stream_url
        assert "SegredoUserInfo" not in it_path.stream_url
        assert "auth=temp_auth" in it_path.stream_url
        # Senha diferente da senha do cofre nao eh alterada
        assert it_other.stream_url == "http://other:OtherPass@cdn.test/live/3.ts?token=keepme"

        # Grava historico e confirma ausencia da senha tambem em playback_history
        ms.record_playback(it_ui, position_seconds=10.0, duration_seconds=60.0)
        hist = lrepo.list_history(limit=5)
        assert len(hist) == 1
        assert "SegredoUserInfo" not in hist[0].stream_url
        assert "token=ephemeral999" in hist[0].stream_url

        # resolve_playable_url restaura a credencial perfeitamente em memoria
        resolved_ui = sm.resolve_playable_url(it_ui, src)
        assert resolved_ui == "http://alice:SegredoUserInfo@cdn.test:8080/live/1.ts?token=ephemeral999"
        resolved_path = sm.resolve_playable_url(it_path, src)
        assert resolved_path == "http://cdn.test/live/alice/SegredoUserInfo/2.ts?auth=temp_auth"
        resolved_other = sm.resolve_playable_url(it_other, src)
        assert resolved_other == "http://other:OtherPass@cdn.test/live/3.ts?token=keepme"

        # IPv6 com userinfo tambem mascarado e restaurado sem quebrar
        ipv6_masked = mask_password_in_stream_url("http://alice:Segredo%401@[::1]:8080/a.ts", "alice", "Segredo@1")
        assert ipv6_masked == "http://{username}:{password}@[::1]:8080/a.ts"
        ipv6_item = MediaItem(None, src.id, "v6", MediaType.LIVE, "Geral", ipv6_masked)
        assert resolve_playable_url(ipv6_item, src, "Segredo@1") == "http://alice:Segredo%401@[::1]:8080/a.ts"
    finally:
        bridge.shutdown()
        db.close()


def test_lote2_m06_factory_reset_truncates_active_log_and_removes_rotated_without_lock_error(tmp_path: Path) -> None:
    db, _srepo, _mrepo, _lrepo, _sm, _ms, bridge, paths = _build_env(tmp_path)
    log_dir = paths.log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "mirmidown_iptv.log"
    rot1 = log_dir / "mirmidown_iptv.log.1"
    rot2 = log_dir / "mirmidown_iptv.log.2"
    rot1.write_text("old rotated log 1\n", encoding="utf-8")
    rot2.write_text("old rotated log 2\n", encoding="utf-8")

    app_logger = logging.getLogger("mirmidown")
    handler = RotatingFileHandler(log_file, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
    app_logger.addHandler(handler)
    try:
        app_logger.warning("sensivel antes do reset")
        handler.flush()
        assert log_file.stat().st_size > 0
        assert rot1.exists() and rot2.exists()

        res = bridge.factory_reset()
        assert res["ok"] is True
        assert log_file.exists()
        assert log_file.stat().st_size == 0
        assert not rot1.exists()
        assert not rot2.exists()

        # Novo log apos factory_reset deve reabrir o stream e gravar normalmente
        app_logger.warning("novo log pos reset")
        handler.flush()
        assert "novo log pos reset" in log_file.read_text(encoding="utf-8")
    finally:
        app_logger.removeHandler(handler)
        handler.close()
        bridge.shutdown()
        db.close()


def test_lote2_a02_per_source_tls_policy_real_self_signed_https_and_v5_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Migracao automatica v5 -> v6 adiciona allow_insecure_tls=1 para fontes existentes
    v5_path = tmp_path / "legacy_v5.db"
    conn = sqlite3.connect(str(v5_path))
    try:
        conn.executescript(
            """
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO schema_meta(key, value) VALUES ('version', '5');
            CREATE TABLE sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                source_type TEXT NOT NULL,
                url_or_path TEXT NOT NULL,
                username TEXT,
                credential_ref TEXT,
                epg_url TEXT,
                is_active INTEGER NOT NULL DEFAULT 1,
                last_sync_at TEXT,
                last_status TEXT,
                last_status_message TEXT,
                item_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            INSERT INTO sources(name, source_type, url_or_path, is_active, item_count)
            VALUES ('Fonte v5', 'm3u_url', 'https://legacy.test/list.m3u', 1, 1);
            """
        )
        conn.commit()
    finally:
        conn.close()

    mig_db = Database(v5_path)
    try:
        assert SCHEMA_VERSION == 6
        ver = mig_db.query_one("SELECT value FROM schema_meta WHERE key = 'version'")
        assert ver is not None and ver["value"] == "6"
        mig_srepo = SourceRepository(mig_db)
        migrated = mig_srepo.get_by_id(1)
        assert migrated is not None
        assert migrated.allow_insecure_tls is True
    finally:
        mig_db.close()

    # 2. Servidor HTTPS autoassinado real: allow_insecure_tls=0 rejeita, allow_insecure_tls=1 aceita
    started = _start_self_signed_https_server(tmp_path)
    if started is not None:
        server, https_base = started
        db, srepo, mrepo, _lrepo, sm, _ms, bridge, _paths = _build_env(tmp_path / "tls")
        try:
            r_strict = bridge.create_source(
                {
                    "name": "TLS Estrito",
                    "source_type": "m3u_url",
                    "url_or_path": f"{https_base}/list.m3u",
                    "allow_insecure_tls": False,
                    "activate": True,
                }
            )
            r_insecure = bridge.create_source(
                {
                    "name": "TLS Permissivo",
                    "source_type": "m3u_url",
                    "url_or_path": f"{https_base}/list.m3u",
                    "allow_insecure_tls": True,
                    "activate": False,
                }
            )
            assert r_strict["ok"] is True and r_strict["source"]["allow_insecure_tls"] is False
            assert r_insecure["ok"] is True and r_insecure["source"]["allow_insecure_tls"] is True

            src_strict = srepo.get_by_id(r_strict["source"]["id"])
            src_insecure = srepo.get_by_id(r_insecure["source"]["id"])
            assert src_strict is not None and src_insecure is not None

            validator = SourceValidator()
            assert validator.validate(src_strict, bypass_rate_limit=True).ok is False
            assert validator.validate(src_insecure, bypass_rate_limit=True).ok is True

            assert sm.sync_source(src_strict.id).ok is False
            sync_ok = sm.sync_source(src_insecure.id)
            assert sync_ok.ok is True and sync_ok.item_count == 1

            analyzer = PlaylistAnalyzer(srepo, mrepo, sm.get_source_password)
            res_strict = analyzer.analyze_source(src_strict.id, force_remote=True)
            res_insecure = analyzer.analyze_source(src_insecure.id, force_remote=True)
            assert res_strict.ok is False
            assert res_insecure.ok is True

            # MetadataService respeita allow_insecure_tls no Xtream e mantem verify=True na Wikipedia
            seen_tls: list[tuple[str, bool]] = []
            meta_svc = MetadataService(
                mrepo,
                sm,
                http_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}, request=req)),
            )
            orig_build = meta_svc._build_client

            def spy_build(*, user_agent: str, verify: bool = True, guard_ssrf: bool = False) -> httpx.Client:
                seen_tls.append((user_agent, verify))
                return orig_build(user_agent=user_agent, verify=verify, guard_ssrf=guard_ssrf)

            monkeypatch.setattr(meta_svc, "_build_client", spy_build)
            src_xt_strict = sm.create_source(
                name="Xtream Estrito",
                source_type=SourceType.XTREAM,
                url_or_path="https://xtream.test",
                username="u",
                password="p",
                allow_insecure_tls=False,
                activate=False,
            )
            it_xt = MediaItem(
                id=None,
                source_id=src_xt_strict.id,
                title="Filme Teste (2020)",
                media_type=MediaType.MOVIE,
                category="Filmes",
                stream_url="https://xtream.test/movie/u/p/10.mp4",
                extra_metadata={"stream_id": "10"},
            )
            mrepo.replace_source_items(src_xt_strict.id, [it_xt])
            saved_item = mrepo.list_items(src_xt_strict.id, MediaType.MOVIE, limit=1)[0]
            meta_svc.get_or_fetch_media_synopsis(saved_item.id, force_refresh=True)
            assert (USER_AGENT, True) in seen_tls
            assert (WIKIPEDIA_USER_AGENT, True) in seen_tls
        finally:
            bridge.shutdown()
            db.close()
            server.shutdown()
            server.server_close()

    # 3. UI contem checkbox discreto allow_insecure_tls e zero emojis
    app_js = (PROJECT_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")
    assert 'id="src-allow-insecure-tls"' in app_js
    assert "Permitir SSL autoassinado/expirado" in app_js
    assert "allow_insecure_tls:" in app_js
    assert re.search(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]", app_js) is None
