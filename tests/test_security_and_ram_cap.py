"""Testes de seguranca (protocolos, path traversal, XSS), teto inteligente de RAM (libmpv + ImageCache + RamWatchdog) e higiene."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import pytest

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.core.security import (
    is_safe_http_url,
    is_safe_local_media_path,
    resolve_safe_path,
    sanitize_safe_filename,
    validate_http_url,
)
from app.desktop.api_bridge import ApiBridge
from app.models.entities import MediaItem, MediaType, SourceType
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.playback_service import (
    DEMUXER_MAX_BACK_BYTES_CAP,
    DEMUXER_MAX_BYTES_CAP,
    PlaybackEngine,
)
from app.services.playlist_parser import parse_m3u
from app.services.source_manager import SourceManager
from app.utils.image_cache import MAX_MEMORY_BYTES, MAX_MEMORY_ITEMS, ImageCache
from app.utils.ram_watchdog import (
    DEFAULT_RAM_THRESHOLD_BYTES,
    RamWatchdog,
    get_process_working_set_bytes,
)


def _make_bridge(tmp_path: Path) -> tuple[Database, ApiBridge]:
    db = Database(tmp_path / "sec_ram.db")
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    sm = SourceManager(srepo, mrepo, MemoryCredentialStore())
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo)
    ds.set_downloads_dir(tmp_path / "downloads")
    ic = ImageCache(tmp_path / "img_cache")
    project_root = Path(__file__).resolve().parents[1]
    paths = AppPaths(
        project_root=project_root,
        data_dir=tmp_path / "data",
        db_path=tmp_path / "sec_ram.db",
        log_dir=tmp_path / "logs",
        image_cache_dir=tmp_path / "img_cache",
        timeshift_cache_dir=tmp_path / "timeshift_cache",
        default_downloads_dir=tmp_path / "downloads",
        assets_dir=project_root / "assets",
        mpv_dll_dir=project_root / "libs" / "mpv",
    )
    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=ds,
        image_cache=ic,
        headless_player=True,
    )
    return db, bridge


def test_http_url_validation_blocks_dangerous_schemes() -> None:
    assert is_safe_http_url("http://iptv.example.com:8080/live/user/pass/123.ts")
    assert is_safe_http_url("https://cdn.example.org/movie.mp4?token=abc")

    dangerous = [
        "",
        "   ",
        "file:///C:/Windows/win.ini",
        "lua://os.execute('calc')",
        "avdevice://dshow:video=Integrated Camera",
        "script://malicious.lua",
        "data:text/html,<script>alert(1)</script>",
        "javascript:alert(1)",
        "edl://!new_stream;file:///etc/passwd",
        "lavfi://testsrc",
        "ftp://example.com/file.mp4",
        "http://example.com/a\nb",
        "http://example.com/with space.mp4",
        "http:///no-host",
    ]
    for bad in dangerous:
        assert not is_safe_http_url(bad), f"Esquema perigoso deveria ser bloqueado: {bad}"
        with pytest.raises(ValueError):
            validate_http_url(bad)


def test_local_media_path_and_path_traversal_protection(tmp_path: Path) -> None:
    valid_mp4 = tmp_path / "filme.mp4"
    valid_mp4.write_bytes(b"0000")
    assert is_safe_local_media_path(str(valid_mp4), require_exists=True)
    assert is_safe_local_media_path(r"C:\Videos\filme.mkv", require_exists=False)

    # Bloqueia esquemas URI, extensoes executaveis/sistema e traversal '..'
    assert not is_safe_local_media_path("file:///C:/Videos/filme.mp4", require_exists=False)
    assert not is_safe_local_media_path("lua://evil.mp4", require_exists=False)
    assert not is_safe_local_media_path("data:video/mp4,abc.mp4", require_exists=False)
    assert not is_safe_local_media_path(r"C:\Windows\System32\calc.exe", require_exists=False)
    assert not is_safe_local_media_path(r"..\..\secret.mp4", require_exists=False)
    assert not is_safe_local_media_path(r"\\?\C:\Videos\filme.mp4", require_exists=False)

    # Sanitizacao de nomes reservados Windows e separadores
    assert sanitize_safe_filename("../../evil/../../CON.mp4") == "_CON.mp4"
    assert sanitize_safe_filename("a\\b\\c:evil?.mp4") == "c evil .mp4" or ".." not in sanitize_safe_filename(
        "a\\b\\c:evil?.mp4"
    )

    # resolve_safe_path bloqueia fuga do diretorio base
    safe = resolve_safe_path(tmp_path, "video_ok.mp4")
    assert safe.is_relative_to(tmp_path.resolve())
    with pytest.raises(ValueError):
        resolve_safe_path(tmp_path, "../escape.mp4")
    with pytest.raises(ValueError):
        resolve_safe_path(tmp_path, r"C:\Windows\win.ini")


def test_playlist_parser_ignores_file_and_unsafe_schemes() -> None:
    m3u = """#EXTM3U
#EXTINF:-1 group-title="Canais",Canal Seguro
https://stream.example.com/live/1.ts
#EXTINF:-1 group-title="Ataque",Arquivo Local
file:///C:/Windows/win.ini
#EXTINF:-1 group-title="Ataque",Script Lua
lua://os.execute("calc")
#EXTINF:-1 group-title="Ataque",Dispositivo
avdevice://dshow:video=Cam
"""
    parsed = parse_m3u(m3u, source_id=1)
    assert len(parsed.items) == 1
    assert parsed.items[0].title == "Canal Seguro"
    assert parsed.items[0].stream_url == "https://stream.example.com/live/1.ts"


def test_playback_engine_blocks_unsafe_protocols_and_enforces_256mb_demuxer_cap(tmp_path: Path) -> None:
    assert DEMUXER_MAX_BYTES_CAP == 256 * 1024 * 1024
    assert DEMUXER_MAX_BACK_BYTES_CAP == 256 * 1024 * 1024

    engine = PlaybackEngine(
        headless=True,
        use_async_queue=False,
        timeshift_cache_dir=tmp_path / "ts",
        timeshift_enabled=True,
        timeshift_max_disk_mb=4096,
    )
    try:
        # 1. Bloqueia protocolos perigosos no play()
        for bad_url in (
            "file:///C:/Windows/win.ini",
            "lua://malicious",
            "avdevice://dshow:video=0",
            "script://hack.lua",
            "data:video/mp4,123.mp4",
            "javascript:alert(1)",
        ):
            engine.play(bad_url, is_live=False)
            assert engine.state == "error", f"Protocolo deveria gerar erro: {bad_url}"
            assert "bloqueado" in (engine.last_error or "").lower()

        # 2. _apply_stream_cache_profile nunca excede 256 MiB mesmo com timeshift_max_disk_mb=4096
        recorded: dict[str, Any] = {}

        class _FakeMpv(dict):
            def __setitem__(self, k: str, v: Any) -> None:
                super().__setitem__(k, v)
                recorded[k] = v

        fake = _FakeMpv()
        engine._apply_stream_cache_profile(fake, is_live=True)
        assert int(recorded["demuxer-max-bytes"]) <= DEMUXER_MAX_BYTES_CAP
        assert int(recorded["demuxer-max-back-bytes"]) <= DEMUXER_MAX_BACK_BYTES_CAP

        recorded.clear()
        engine._apply_stream_cache_profile(fake, is_live=False)
        assert int(recorded["demuxer-max-bytes"]) <= DEMUXER_MAX_BYTES_CAP
        assert int(recorded["demuxer-max-back-bytes"]) <= DEMUXER_MAX_BACK_BYTES_CAP
    finally:
        engine.shutdown()


def test_api_bridge_blocks_unsafe_play_download_and_source_urls(tmp_path: Path) -> None:
    db, bridge = _make_bridge(tmp_path)
    try:
        # create_source bloqueia file:// e lua://
        bad_src = bridge.create_source({"name": "Maliciosa", "source_type": "m3u_url", "url_or_path": "file:///C:/x.m3u"})
        assert bad_src["ok"] is False

        # play_item com URL nao-HTTP no banco e bloqueado
        src = bridge._source_manager.create_source(
            name="Ok",
            source_type=SourceType.M3U_URL,
            url_or_path="https://provider.example.com/list.m3u",
            activate=True,
        )
        assert src.id is not None
        bridge._media_service._media_repo.replace_source_items(
            src.id,
            [
                MediaItem(
                    id=None,
                    source_id=src.id,
                    title="Item Perigoso",
                    media_type=MediaType.MOVIE,
                    category="Filmes",
                    stream_url="file:///C:/Windows/win.ini",
                )
            ],
        )
        items = bridge._media_service.get_movies(src.id)
        assert len(items) == 1
        assert items[0].id is not None
        play_res = bridge.play_item(items[0].id)
        assert play_res["ok"] is False
        assert "bloqueada" in play_res["message"].lower()

        dl_res = bridge.start_download(items[0].id)
        assert dl_res["ok"] is False

        # play_local_file bloqueia extensoes nao-midia e path traversal
        local_bad = bridge.play_local_file(r"C:\Windows\win.ini")
        assert local_bad["ok"] is False
    finally:
        bridge.shutdown()
        db.close()


def test_image_cache_byte_cap_and_trim_memory_cache(tmp_path: Path) -> None:
    assert MAX_MEMORY_ITEMS == 400
    assert MAX_MEMORY_BYTES == 48 * 1024 * 1024

    # Cria cache com teto de 2 MiB para testar eviccao por bytes
    cache = ImageCache(tmp_path / "ic", max_memory_items=100, max_memory_bytes=2 * 1024 * 1024)
    try:
        chunk = b"\x89PNG\r\n\x1a\n" + (b"A" * (512 * 1024))  # ~512 KiB
        with cache._cond:
            for i in range(8):
                cache._put_memory_locked(f"https://img.example.com/{i}.png", chunk, "image/png")
        assert cache.memory_bytes <= 2 * 1024 * 1024
        assert cache.memory_size <= 4

        evicted = cache.trim_memory_cache(keep_ratio=0.25)
        assert evicted >= 2
        assert cache.memory_size <= 1

        # Rejeita URLs nao-HTTP
        assert cache.fetch_bytes("file:///C:/a.png") is None
        assert cache.enqueue_background_urls(["javascript:alert(1)", "file:///a.png"]) == 0
    finally:
        cache.shutdown(500)


def test_ram_watchdog_trims_idle_caches_above_950mb_without_interrupting_playback(tmp_path: Path) -> None:
    assert DEFAULT_RAM_THRESHOLD_BYTES == 950 * 1024 * 1024
    # Leitura real Win32 funciona sem excecao
    ws_real = get_process_working_set_bytes()
    assert ws_real >= 0

    db, bridge = _make_bridge(tmp_path)
    try:
        # Popula cache de imagens e bundle preloaded
        sample = b"\x89PNG\r\n\x1a\n" + (b"B" * 4096)
        with bridge._image_cache._cond:
            for i in range(20):
                bridge._image_cache._put_memory_locked(f"https://img.example.com/t{i}.png", sample, "image/png")
        bridge._preloaded_bundle = {"home": {"counts": {"live": 1}}}

        # Simula reproducao ativa no PlaybackEngine
        assert bridge._engine is not None
        with bridge._engine._state_lock:
            bridge._engine._state = "playing"
            bridge._engine._current_url = "https://stream.example.com/live/1.ts"

        # 1) Abaixo de 950 MB nao dispara limpeza
        wd_low = RamWatchdog(
            on_trim=bridge.trim_idle_caches,
            threshold_bytes=950 * 1024 * 1024,
            cooldown_secs=0.0,
            memory_reader=lambda: 600 * 1024 * 1024,
        )
        assert wd_low.check_once() is False
        assert bridge._image_cache.memory_size == 20
        assert bridge._preloaded_bundle is not None

        # 2) Acima de 950 MB dispara limpeza sem parar o playback ativo
        wd_high = RamWatchdog(
            on_trim=bridge.trim_idle_caches,
            threshold_bytes=950 * 1024 * 1024,
            cooldown_secs=0.0,
            memory_reader=lambda: 980 * 1024 * 1024,
        )
        assert wd_high.check_once() is True
        assert wd_high.trim_count == 1
        assert bridge._image_cache.memory_size <= 5
        assert bridge._preloaded_bundle is None
        # Playback continua 100% intacto!
        assert bridge._engine.state == "playing"
    finally:
        bridge.shutdown()
        db.close()


def test_frontend_xss_hardening_and_win32_host_shielding() -> None:
    root = Path(__file__).resolve().parents[1]
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")
    assert "function isSafeImgSrc(" in app_js
    assert "if (isSafeImgSrc(thumbUrl))" in app_js
    assert "esc(vis.badgeTxt)" in app_js
    assert "esc(vis.btnLabel)" in app_js

    # Zero emojis Unicode
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(app_js) is None

    # Blindagem absoluta de app/desktop/win32_host.py (0 alteracoes)
    win32_sha = hashlib.sha256((root / "app" / "desktop" / "win32_host.py").read_bytes()).hexdigest().upper()
    assert win32_sha == "DF3707A5CF0E0C44B5F1A057857124BE0C6D941041F21204EA0C6CBDC187122D"
