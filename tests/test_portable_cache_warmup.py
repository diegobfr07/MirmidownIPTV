"""Testes de persistencia portatil (Dados/), pre-aquecimento de miniaturas no primeiro sync e script de build."""

from __future__ import annotations

import base64
import threading
import time
from pathlib import Path

import httpx
import pytest

from app.core.config import build_app_paths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.models.entities import SourceType
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import MAX_MEMORY_BYTES, ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# PNG 1x1 valido
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _open_portable_session(
    portable_root: Path,
    transport: httpx.BaseTransport,
) -> tuple[Database, ApiBridge, ImageCache]:
    paths = build_app_paths(executable_dir=portable_root, auto_migrate_legacy=False)
    db = Database(paths.db_path)
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    sm = SourceManager(srepo, mrepo, MemoryCredentialStore())
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo)
    ic = ImageCache(paths.image_cache_dir, http_transport=transport)
    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=ds,
        image_cache=ic,
        headless_player=True,
    )
    return db, bridge, ic


def test_portable_mode_persists_db_settings_and_thumb_cache_across_restarts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MIRMIDOWN_DATA_DIR", raising=False)
    monkeypatch.delenv("MIRMIDONW_DATA_DIR", raising=False)

    portable_root = tmp_path / "MirmidownIPTV_Portatil"
    dados_dir = portable_root / "Dados"
    dados_dir.mkdir(parents=True, exist_ok=True)

    # Sessao 1: cria banco, salva configuracao e adiciona fonte
    paths1 = build_app_paths(executable_dir=portable_root)
    assert paths1.data_dir == dados_dir
    assert paths1.db_path == dados_dir / "mirmidown_iptv.db"
    assert paths1.image_cache_dir.is_relative_to(dados_dir)
    assert paths1.timeshift_cache_dir.is_relative_to(dados_dir)

    db1 = Database(paths1.db_path)
    db1.initialize()
    try:
        lrepo1 = LibraryRepository(db1)
        lrepo1.set_setting("default_aspect_ratio", "16:9")
        lrepo1.set_setting("volume", "63")
        sm1 = SourceManager(SourceRepository(db1), MediaRepository(db1), MemoryCredentialStore())
        m3u_file = tmp_path / "portable.m3u"
        m3u_file.write_text("#EXTM3U\n#EXTINF:-1,Canal Portatil\nhttp://127.0.0.1:1/live.ts\n", encoding="utf-8")
        res = sm1.create_source(
            name="Lista Portatil",
            source_type=SourceType.M3U_FILE,
            url_or_path=str(m3u_file),
            activate=True,
        )
        assert res.id is not None
    finally:
        db1.close()

    # Sessao 2: reabre apenas apontando para a mesma pasta portatil
    paths2 = build_app_paths(executable_dir=portable_root)
    assert paths2.data_dir == dados_dir
    assert paths2.db_path.exists()
    db2 = Database(paths2.db_path)
    db2.initialize()
    try:
        lrepo2 = LibraryRepository(db2)
        assert lrepo2.get_setting("default_aspect_ratio") == "16:9"
        assert lrepo2.get_setting("volume") == "63"
        sources2 = SourceRepository(db2).list_all()
        assert len(sources2) == 1
        assert sources2[0].name == "Lista Portatil"
    finally:
        db2.close()


def test_first_sync_warms_thumbs_to_disk_and_next_boot_reads_from_disk_zero_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MIRMIDOWN_DATA_DIR", raising=False)
    monkeypatch.delenv("MIRMIDONW_DATA_DIR", raising=False)

    portable_root = tmp_path / "MirmidownIPTV_Portatil"
    dados_dir = portable_root / "Dados"
    dados_dir.mkdir(parents=True, exist_ok=True)

    m3u_file = tmp_path / "catalogo.m3u"
    m3u_file.write_text(
        "\n".join(
            [
                "#EXTM3U",
                '#EXTINF:-1 group-title="Canais" tvg-logo="http://cdn.test/live1.png",Canal Um HD',
                "http://127.0.0.1:1/live1.ts",
                '#EXTINF:-1 group-title="Filmes" tvg-logo="http://cdn.test/movie1.png",Filme Teste (2025)',
                "http://127.0.0.1:1/movie1.mp4",
                '#EXTINF:-1 group-title="Series" tvg-logo="http://cdn.test/series1.png",Serie Teste S01E01',
                "http://127.0.0.1:1/series1.mp4",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    counter_lock = threading.Lock()
    http_calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        with counter_lock:
            http_calls.append(str(request.url))
        return httpx.Response(200, content=_TINY_PNG, headers={"Content-Type": "image/png"})

    transport = httpx.MockTransport(_handler)

    # Sessao 1: primeira carga de uma lista recem-adicionada aquece miniaturas em disco
    db1, bridge1, ic1 = _open_portable_session(portable_root, transport)
    try:
        created = bridge1.create_source(
            {
                "name": "Lista Teste Cache",
                "source_type": SourceType.M3U_FILE.value,
                "url_or_path": str(m3u_file),
                "activate": False,
            }
        )
        assert created["ok"] is True
        sid = int(created["source"]["id"])

        started = bridge1.activate_and_sync_source(sid)
        assert started["ok"] is True

        deadline = time.monotonic() + 8.0
        st = bridge1.get_sync_status()
        while st.get("running") and time.monotonic() < deadline:
            time.sleep(0.05)
            st = bridge1.get_sync_status()
        assert st["running"] is False
        assert st["ok"] is True

        # Aguarda workers em background assentarem
        ic1.wait_for_idle(timeout_ms=2500)
        thumbs_dir = dados_dir / "thumbs_cache"
        cached_files = [p for p in thumbs_dir.iterdir() if p.is_file()] if thumbs_dir.exists() else []
        assert len(cached_files) >= 3
        with counter_lock:
            assert len(http_calls) >= 3
        assert ic1.memory_bytes <= MAX_MEMORY_BYTES
    finally:
        bridge1.shutdown()
        db1.close()

    # Sessao 2: nova abertura (RAM zerada, mesmo Dados/ em disco) -> ZERO downloads HTTP!
    with counter_lock:
        http_calls.clear()

    db2, bridge2, ic2 = _open_portable_session(portable_root, transport)
    try:
        boot_res = bridge2.run_heavy_boot_preload(priority_per_tab=18, priority_thumb_timeout_secs=3.0)
        assert boot_res["done"] is True
        assert boot_res["thumbs_cached"] >= 3
        assert ic2.disk_hits >= 3

        # enqueue_background_urls deve ignorar URLs ja presentes no thumbs_cache
        queued_again = ic2.enqueue_background_urls(
            [
                "http://cdn.test/live1.png",
                "http://cdn.test/movie1.png",
                "http://cdn.test/series1.png",
            ]
        )
        assert queued_again == 0

        ic2.wait_for_idle(timeout_ms=1500)
        with counter_lock:
            assert http_calls == [], f"Esperava zero requisicoes HTTP no segundo boot, recebeu: {http_calls}"
    finally:
        bridge2.shutdown()
        db2.close()


def test_build_spec_and_script_produce_clean_portable_bundle() -> None:
    spec_text = (PROJECT_ROOT / "mirmidown_iptv.spec").read_text(encoding="utf-8")
    for forbidden in (".db", "mirmidown_iptv.db", "thumbs_cache", "LOCALAPPDATA", '"Dados"'):
        assert forbidden not in spec_text, f"Spec nao deve empacotar dados pessoais: {forbidden}"

    script_text = (PROJECT_ROOT / "scripts" / "build_windows.ps1").read_text(encoding="utf-8")
    assert "MirmidownIPTV_Portatil" in script_text
    assert "Dados" in script_text
    assert "DataEntries.Count -ne 0" in script_text
