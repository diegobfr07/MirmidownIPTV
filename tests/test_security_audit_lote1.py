"""Testes de regressao de seguranca do Lote 1 (Zero Risco IPTV)."""

from __future__ import annotations

import http.client
import io
import logging
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest
from PIL import Image

from app.core.config import USER_AGENT
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.core.logging_config import _SanitizingFilter, sanitize_log_text
from app.core.net_guard import is_safe_media_fetch_url
from app.desktop.local_server import LocalAssetServer, encode_thumb_url
from app.models.entities import MediaItem, MediaType, SourceType
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.metadata_service import WIKIPEDIA_USER_AGENT, MetadataService
from app.services.source_manager import SourceManager
from app.services.thumb_cache_service import MAX_THUMB_PIXELS, ThumbCacheService
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_png_bytes(width: int = 40, height: int = 40, color: tuple[int, int, int] = (124, 58, 237)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_large_dim_png_bytes(width: int = 6000, height: int = 5000) -> bytes:
    """Gera PNG leve em bytes mas acima de 25 MP para validar protecao anti-decompression-bomb."""
    buf = io.BytesIO()
    Image.new("1", (width, height), 0).save(buf, format="PNG")
    return buf.getvalue()


def _http_get(base_url: str, path: str, *, host_header: str | None = None) -> tuple[int, dict[str, str], bytes]:
    parsed = urlparse(base_url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        conn.putrequest("GET", path, skip_host=True)
        if host_header is not None:
            conn.putheader("Host", host_header)
        conn.putheader("Connection", "close")
        conn.endheaders()
        resp = conn.getresponse()
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, headers, body
    finally:
        conn.close()


def test_lote1_a01_thumb_blocks_svg_sets_headers_and_prevents_redownload_loop(tmp_path: Path) -> None:
    png_bytes = _make_png_bytes()
    svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><rect width="10" height="10"/></svg>'
    html_svg_bytes = b'<!doctype html><html><body><svg onload="alert(1)"></svg></body></html>'

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if url.endswith("evil.svg"):
            return httpx.Response(200, content=svg_bytes, headers={"Content-Type": "image/svg+xml"}, request=request)
        if url.endswith("html_svg.png"):
            return httpx.Response(200, content=html_svg_bytes, headers={"Content-Type": "image/png"}, request=request)
        if url.endswith("fake_ct.bin"):
            return httpx.Response(200, content=b"not an image", headers={"Content-Type": "image/svg+xml"}, request=request)
        return httpx.Response(200, content=png_bytes, headers={"Content-Type": "image/png"}, request=request)

    ic = ImageCache(tmp_path / "img_cache", http_transport=httpx.MockTransport(handler))
    server = LocalAssetServer(web_dir=PROJECT_ROOT / "web", assets_dir=PROJECT_ROOT / "assets", image_cache=ic)
    base_url = server.start()
    try:
        # SVG puro, HTML+SVG e Content-Type SVG sao bloqueados (404)
        for bad_url in (
            "http://cdn.test/evil.svg",
            "http://cdn.test/html_svg.png",
            "http://cdn.test/fake_ct.bin",
        ):
            status, _headers, _body = _http_get(base_url, encode_thumb_url(bad_url) or "", host_header=urlparse(base_url).netloc)
            assert status == 404, f"Esperado 404 para {bad_url}, veio {status}"

        # Anti-loop: repetir requisicoes para SVG nao dispara novos downloads
        svg_calls_before = calls.count("http://cdn.test/evil.svg")
        assert svg_calls_before == 1
        for _ in range(3):
            assert ic.fetch_bytes("http://cdn.test/evil.svg") is None
            status, _h, _b = _http_get(base_url, encode_thumb_url("http://cdn.test/evil.svg") or "", host_header=urlparse(base_url).netloc)
            assert status == 404
        assert calls.count("http://cdn.test/evil.svg") == 1

        # Arquivo legado SVG no disco eh removido e nao entra em loop
        legacy_url = "http://cdn.test/legacy_logo.svg"
        legacy_path = ic._disk_path(legacy_url)
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_bytes(svg_bytes)
        assert ic.fetch_bytes(legacy_url) is None
        assert not legacy_path.exists()
        assert ic.fetch_bytes(legacy_url) is None
        assert calls.count(legacy_url) == 0

        # PNG valido retorna 200 com nosniff e CSP sandbox em /thumb
        good_url = "http://cdn.test/ok.png"
        status, headers, body = _http_get(base_url, encode_thumb_url(good_url) or "", host_header=urlparse(base_url).netloc)
        assert status == 200
        assert body == png_bytes
        assert headers.get("x-content-type-options") == "nosniff"
        assert headers.get("content-security-policy") == "sandbox"
    finally:
        server.stop()
        ic.shutdown(1000)


def test_lote1_a01_thumb_cache_service_blocks_svg_legacy_and_anti_loop(tmp_path: Path) -> None:
    svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="5"/></svg>'
    html_svg = b'<!DOCTYPE html><html><svg></svg></html>'
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "html" in str(request.url):
            return httpx.Response(200, content=html_svg, headers={"Content-Type": "image/png"}, request=request)
        return httpx.Response(200, content=svg_bytes, headers={"Content-Type": "image/svg+xml"}, request=request)

    cache_dir = tmp_path / "thumbs_cache"
    svc = ThumbCacheService(cache_dir=cache_dir, http_transport=httpx.MockTransport(handler), max_workers=2)
    try:
        svg_url = "http://cdn.test/logo.svg"
        # Simula .svg legado em disco
        legacy_svg = cache_dir / f"{ThumbCacheService.url_hash(svg_url)}.svg"
        legacy_svg.write_bytes(svg_bytes)
        assert svc.find_cached_file(svg_url) is None

        # 3 tentativas consecutivas: apenas 1 download HTTP (cache negativo ativo) e .svg legado removido
        assert svc.fetch_and_cache(svg_url, mark_db=False) is None
        assert svc.fetch_and_cache(svg_url, mark_db=False) is None
        assert svc.fetch_and_cache(svg_url, mark_db=False) is None
        assert calls.count(svg_url) == 1
        assert not legacy_svg.exists()

        # HTML+SVG tambem rejeitado com cache negativo
        html_url = "http://cdn.test/html_disguise.png"
        assert svc.fetch_and_cache(html_url, mark_db=False) is None
        assert svc.fetch_and_cache(html_url, mark_db=False) is None
        assert calls.count(html_url) == 1

        # Integracao com ImageCache anexado ao ThumbCacheService tambem mantem anti-loop
        ic = ImageCache(tmp_path / "img_cache_ssd", http_transport=httpx.MockTransport(handler))
        ic.attach_ssd_cache(svc)
        try:
            assert ic.fetch_bytes(svg_url) is None
            assert ic.fetch_bytes(svg_url) is None
            assert calls.count(svg_url) == 1
        finally:
            ic.shutdown(1000)
    finally:
        svc.shutdown()


def test_lote1_m02_local_server_validates_host_header(tmp_path: Path) -> None:
    ic = ImageCache(tmp_path / "img_cache")
    server = LocalAssetServer(web_dir=PROJECT_ROOT / "web", assets_dir=PROJECT_ROOT / "assets", image_cache=ic)
    base_url = server.start()
    try:
        port = urlparse(base_url).port
        assert port is not None

        for allowed_host in (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"):
            status, headers, _body = _http_get(base_url, "/", host_header=allowed_host)
            assert status == 200, f"Host legitimo {allowed_host} foi bloqueado"
            assert headers.get("x-content-type-options") == "nosniff"

        thumb_path = encode_thumb_url("http://cdn.test/ok.png") or "/thumb"
        for evil_path in ("/", "/assets/logo_mirmidown.png", thumb_path):
            status, _h, _b = _http_get(base_url, evil_path, host_header=f"evil.com:{port}")
            assert status == 403, f"DNS rebinding nao bloqueado em {evil_path}"

        status_missing, _h, _b = _http_get(base_url, "/", host_header=None)
        assert status_missing == 403
    finally:
        server.stop()
        ic.shutdown(1000)


def test_lote1_m04_thumb_cache_rejects_image_over_25mp_without_crashing(tmp_path: Path) -> None:
    bomb_png = _make_large_dim_png_bytes(6000, 5000)  # 30 MP > 25 MP
    assert 6000 * 5000 > MAX_THUMB_PIXELS
    good_png = _make_png_bytes(48, 48)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "bomb" in url:
            return httpx.Response(200, content=bomb_png, headers={"Content-Type": "image/png"}, request=request)
        return httpx.Response(200, content=good_png, headers={"Content-Type": "image/png"}, request=request)

    svc = ThumbCacheService(cache_dir=tmp_path / "thumbs", http_transport=httpx.MockTransport(handler), max_workers=2)
    try:
        bomb_url = "http://cdn.test/bomb.png"
        assert svc.fetch_and_cache(bomb_url, mark_db=False) is None
        assert svc.fetch_and_cache(bomb_url, mark_db=False) is None
        assert calls.count(bomb_url) == 1

        # Worker permanece saudavel e baixa imagem valida seguinte
        ok = svc.fetch_and_cache("http://cdn.test/good.png", mark_db=False)
        assert ok is not None
        assert ok[1] in {"image/webp", "image/png", "image/jpeg"}
    finally:
        svc.shutdown()


def test_lote1_m01_ssrf_blocks_loopback_linklocal_and_redirects_preserves_lan(tmp_path: Path) -> None:
    blocked_urls = (
        "http://127.0.0.1:8080/a.png",
        "http://127.0.0.2/a.png",
        "http://localhost/a.png",
        "http://sub.localhost/a.png",
        "http://[::1]/a.png",
        "http://169.254.169.254/latest/meta-data",
        "http://0.0.0.0/a.png",
        "http://[::ffff:127.0.0.1]/a.png",
        "http://[::ffff:169.254.169.254]/latest",
    )
    for u in blocked_urls:
        assert is_safe_media_fetch_url(u, resolve_dns=False) is False, f"Deveria bloquear {u}"

    # LAN privada RFC 1918 permanece permitida (proxies IPTV locais)
    for ok_url in (
        "http://192.168.1.50:8080/logo.png",
        "http://10.0.0.5/logo.png",
        "http://172.16.0.10/logo.png",
        "https://cdn.example.com/poster.png",
    ):
        assert is_safe_media_fetch_url(ok_url, resolve_dns=False) is True, f"Nao deveria bloquear {ok_url}"

    png_bytes = _make_png_bytes()
    seen_targets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_targets.append(url)
        if url.endswith("redir_loopback.png"):
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:9999/secret"}, request=request)
        if url.endswith("redir_metadata.png"):
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"}, request=request)
        if url.endswith("redir_lan.png"):
            return httpx.Response(302, headers={"Location": "http://192.168.1.50:8080/lan_logo.png"}, request=request)
        return httpx.Response(200, content=png_bytes, headers={"Content-Type": "image/png"}, request=request)

    ic = ImageCache(tmp_path / "ic", http_transport=httpx.MockTransport(handler))
    svc = ThumbCacheService(cache_dir=tmp_path / "tc", http_transport=httpx.MockTransport(handler))
    server = LocalAssetServer(web_dir=PROJECT_ROOT / "web", assets_dir=PROJECT_ROOT / "assets", image_cache=ic)
    base_url = server.start()
    try:
        netloc = urlparse(base_url).netloc
        # /thumb bloqueia direto (400) sem chamar rede
        for u in blocked_urls:
            status, _h, _b = _http_get(base_url, encode_thumb_url(u) or "", host_header=netloc)
            assert status == 400
            assert ic.fetch_bytes(u) is None
            assert svc.fetch_and_cache(u, mark_db=False) is None

        # Redirects para loopback / metadata sao barrados ANTES do hop efetivo
        assert ic.fetch_bytes("http://cdn.test/redir_loopback.png") is None
        assert ic.fetch_bytes("http://cdn.test/redir_metadata.png") is None
        assert svc.fetch_and_cache("http://cdn.test/redir_loopback.png", mark_db=False) is None
        assert svc.fetch_and_cache("http://cdn.test/redir_metadata.png", mark_db=False) is None
        assert not any("127.0.0.1:9999" in t or "169.254.169.254" in t for t in seen_targets)

        # Redirect e acesso direto para LAN privada funcionam normalmente
        assert ic.fetch_bytes("http://cdn.test/redir_lan.png") is not None
        assert svc.fetch_and_cache("http://192.168.1.50:8080/lan_logo.png", mark_db=False) is not None
    finally:
        server.stop()
        ic.shutdown(1000)
        svc.shutdown()


def test_lote1_a03_sanitize_log_text_masks_all_xtream_credential_formats() -> None:
    samples = [
        ("http://panel.test:8080/live/joao/segredo123/456.ts", "segredo123"),
        ("https://panel.test/movie/maria/minhasenha/789.mp4", "minhasenha"),
        ("http://panel.test/series/pedro/pass999/111.mkv", "pass999"),
        ("http://panel.test:8080/joao/curta123/12345.ts", "curta123"),
        ("https://panel.test/joao/curta456/67890.m3u8", "curta456"),
        ("http://panel.test/joao/curta789/55555", "curta789"),
        ("http://panel.test/joao/curta000/55555?type=m3u", "curta000"),
        ("http://panel.test/get.php?username=u&password=querysecret&type=m3u_plus", "querysecret"),
        ("http://panel.test/api?token=tokensecret&x=1", "tokensecret"),
        ("http://user:userinfosecret@panel.test:8080/list.m3u", "userinfosecret"),
    ]
    for raw, secret in samples:
        sanitized = sanitize_log_text(raw)
        assert secret not in sanitized, f"Segredo vazou em: {sanitized}"
        assert "***" in sanitized

    # Sem falso positivo em URLs comuns
    wiki_url = "https://pt.wikipedia.org/api/rest_v1/page/summary/Matrix"
    logo_url = "http://cdn.test/logos/hd/globo.png"
    assert sanitize_log_text(wiki_url) == wiki_url
    assert sanitize_log_text(logo_url) == logo_url


def test_lote1_a02_metadata_service_tls_split_and_wiki_ssrf_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = Database(tmp_path / "meta.db")
    db.initialize()
    sr = SourceRepository(db)
    mr = MediaRepository(db)
    sm = SourceManager(sr, mr, MemoryCredentialStore())
    captured_calls: list[dict[str, object]] = []
    seen_targets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_targets.append(url)
        if "pt.wikipedia.org" in url:
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:9999/internal"}, request=request)
        return httpx.Response(200, json={"info": {}}, request=request)

    try:
        src = sm.create_source(
            name="Xtream Painel",
            source_type=SourceType.XTREAM,
            url_or_path="http://xtream.test:8080/get.php?username=usr&password=pwd",
            username="usr",
            password="pwd",
            activate=True,
            initial_status="ok",
        )
        assert src.id is not None
        mr.replace_source_items(
            src.id,
            [
                MediaItem(
                    id=None,
                    source_id=src.id,
                    title="Matrix (1999)",
                    media_type=MediaType.MOVIE,
                    category="Filmes",
                    stream_url="http://xtream.test:8080/movie/usr/pwd/101.mp4",
                    extra_metadata={"stream_id": "101"},
                )
            ],
        )
        item = mr.list_items(src.id, MediaType.MOVIE, limit=1)[0]
        svc = MetadataService(mr, sm, http_transport=httpx.MockTransport(handler))

        orig_build = svc._build_client

        def spy_build_client(*, user_agent: str, verify: bool = True, guard_ssrf: bool = False) -> httpx.Client:
            captured_calls.append({"user_agent": user_agent, "verify": verify, "guard_ssrf": guard_ssrf})
            return orig_build(user_agent=user_agent, verify=verify, guard_ssrf=guard_ssrf)

        monkeypatch.setattr(svc, "_build_client", spy_build_client)
        svc.get_or_fetch_media_synopsis(item.id, force_refresh=True)

        assert len(captured_calls) >= 2
        xt_call = next(c for c in captured_calls if c["user_agent"] == USER_AGENT)
        wiki_call = next(c for c in captured_calls if c["user_agent"] == WIKIPEDIA_USER_AGENT)
        assert xt_call["verify"] is False
        assert xt_call["guard_ssrf"] is False
        assert wiki_call["verify"] is True
        assert wiki_call["guard_ssrf"] is True
        assert not any("127.0.0.1:9999" in t for t in seen_targets)
    finally:
        db.close()


def test_lote1_b01_is_safe_img_src_blocks_protocol_relative() -> None:
    app_js = (PROJECT_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")
    m = re.search(r"function isSafeImgSrc\(url\)\s*\{[^}]+\}", app_js)
    assert m is not None, "Funcao isSafeImgSrc nao encontrada em web/js/app.js"
    fn_src = m.group(0)
    assert r"\/(?!\/)" in fn_src

    blocked = [
        "",
        "   ",
        "//evil.com/tracker.png",
        "///evil.com/tracker.png",
        "javascript:alert(1)",
        "data:image/svg+xml,<svg/>",
        "file:///c:/windows/win.ini",
    ]
    allowed = [
        "/thumb?u=abc123",
        "/assets/logo_mirmidown.png",
        "http://cdn.test/poster.png",
        "https://cdn.test/poster.png",
        "HTTPS://cdn.test/poster.png",
    ]

    node_bin = shutil.which("node")
    if node_bin:
        import json

        script = (
            f"{fn_src}\n"
            f"const blocked = {json.dumps(blocked)};\n"
            f"const allowed = {json.dumps(allowed)};\n"
            "for (const u of blocked) { if (isSafeImgSrc(u)) { console.error('ALLOWED:', u); process.exit(1); } }\n"
            "for (const u of allowed) { if (!isSafeImgSrc(u)) { console.error('BLOCKED:', u); process.exit(2); } }\n"
        )
        proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"Falha ao validar isSafeImgSrc no Node: {proc.stderr}"
    else:
        pattern = re.compile(r"^(?:https?://|/(?!\/))", re.IGNORECASE)
        for u in blocked:
            assert not pattern.search(u.strip()), f"Deveria bloquear {u!r}"
        for u in allowed:
            assert pattern.search(u.strip()), f"Deveria permitir {u!r}"


def _make_memory_logger(name: str) -> tuple[logging.Logger, io.StringIO, io.StringIO]:
    log = logging.getLogger(name)
    log.handlers.clear()
    log.setLevel(logging.DEBUG)
    log.propagate = False
    filt = _SanitizingFilter()
    fmt = logging.Formatter("%(levelname)s | %(message)s")
    buf1 = io.StringIO()
    buf2 = io.StringIO()
    for buf in (buf1, buf2):
        h = logging.StreamHandler(buf)
        h.setFormatter(fmt)
        h.addFilter(filt)
        log.addHandler(h)
    return log, buf1, buf2


def test_sanitizing_filter_all_7_scenarios() -> None:
    log, buf1, buf2 = _make_memory_logger("mirmidown.test.sanitize_filter")
    try:
        # 1. URL Xtream completa passada diretamente ao logger
        log.info("http://panel.test:8080/live/usr1/FullLiveSecret/101.ts")
        log.info("Abrindo %s", "http://panel.test:8080/usr1/FullShortSecret/102.m3u8")

        # 2. URL dividida entre record.msg e record.args
        log.info("URL: %s/xtuser/SenHa123/1001.ts", "http://host:8080")
        log.info("Auth: http://user:SplitUserPass@%s/stream/a.ts", "host:8080")

        # 3. Senhas em /live/, /movie/, /series/ e rotas curtas (com e sem extensao)
        log.info("Live: %s/live/u/LivePwd/1.ts", "http://srv:8080")
        log.info("Movie: %s/movie/u/MoviePwd/2.mp4", "http://srv:8080")
        log.info("Series: %s/series/u/SeriesPwd/3.mkv", "http://srv:8080")
        log.info("ShortNoExt: %s/u/ShortNoExtPwd/4444", "http://srv:8080")

        # 4. Userinfo e query params (incluindo %20 para validar idempotencia entre 2 handlers)
        log.info("Userinfo: http://alice:AlicePass@panel.test/lista%20vip.m3u")
        log.info("Query: %s/get.php?username=alice&password=QueryPwd&token=TokPwd&name=meu%%20canal", "http://panel.test")

        # 5. Mensagens sem URLs permanecem inalteradas
        log.info("Sincronizacao concluida com sucesso em modo local.")

        # 6. Argumentos de formatacao nao relacionados a credenciais (%s, %d, %.2f)
        log.info("Canal %s id=%d dur=%.2fs", "Globo HD", 42, 12.5)

        # 7. Excecoes e logs com traceback (logger.exception e exc_info=True)
        exc_secret_url = "http://panel.test:8080/xtuser/" + "ExcTbPwd" + "/999.ts"
        try:
            raise RuntimeError(f"Erro ao conectar em {exc_secret_url}")
        except RuntimeError:
            log.exception("Falha ao abrir %s/xtuser/ExcMsgPwd/999.ts", "http://panel.test:8080")

        exc_token_url = "http://panel.test/api?token=" + "ExcInfoTok"
        try:
            raise ValueError(f"Token invalido: {exc_token_url}")
        except ValueError:
            log.error("Erro HTTP", exc_info=True)

        # Fallback seguro caso formatacao falhe (mismatch de placeholders): filtro nao lanca excecao
        bad_record = logging.LogRecord(
            name=log.name,
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="Mensagem com %s e %s",
            args=("http://srv:8080/u/BadFmtPwd/1.ts",),
            exc_info=None,
        )
        assert _SanitizingFilter().filter(bad_record) is True
        assert "BadFmtPwd" not in bad_record.args[0]

        out1 = buf1.getvalue()
        out2 = buf2.getvalue()
        assert out1 == out2

        for secret in (
            "FullLiveSecret",
            "FullShortSecret",
            "SenHa123",
            "SplitUserPass",
            "LivePwd",
            "MoviePwd",
            "SeriesPwd",
            "ShortNoExtPwd",
            "AlicePass",
            "QueryPwd",
            "TokPwd",
            "ExcTbPwd",
            "ExcMsgPwd",
            "ExcInfoTok",
            "BadFmtPwd",
        ):
            assert secret not in out1, f"Credencial vazou no log: {secret}\n{out1}"

        assert "INFO | Sincronizacao concluida com sucesso em modo local." in out1
        assert "INFO | Canal Globo HD id=42 dur=12.50s" in out1
        assert "http://host:8080/xtuser/***/1001.ts" in out1
        assert "http://user:***@host:8080/stream/a.ts" in out1
        assert "http://srv:8080/live/u/***/1.ts" in out1
        assert "http://srv:8080/movie/u/***/2.mp4" in out1
        assert "http://srv:8080/series/u/***/3.mkv" in out1
        assert "http://srv:8080/u/***/4444" in out1
        assert "http://alice:***@panel.test/lista%20vip.m3u" in out1
        assert "password=***&token=***" in out1
        assert "Traceback (most recent call last):" in out1
        assert "RuntimeError: Erro ao conectar em http://panel.test:8080/xtuser/***/999.ts" in out1
        assert "ValueError: Token invalido: http://panel.test/api?token=***" in out1
    finally:
        log.handlers.clear()
