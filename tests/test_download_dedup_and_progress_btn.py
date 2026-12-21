"""Testes automatizados de protecao contra download duplicado e botao com progresso circular SVG + visto verde."""

from __future__ import annotations

import hashlib
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.models.entities import MediaItem, MediaType, SourceProfile, SourceType
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService, normalize_download_title
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache


def _build_download_env(tmp_path: Path, transport: httpx.BaseTransport):
    db = Database(tmp_path / "dl_dedup.db")
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    creds = MemoryCredentialStore()
    sm = SourceManager(srepo, mrepo, creds, http_transport=transport)
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo, http_transport=transport)
    dl_dir = tmp_path / "videos_dl"
    ds.set_downloads_dir(dl_dir)
    ic = ImageCache(tmp_path / "img_cache", http_transport=transport)
    project_root = Path(__file__).resolve().parents[1]
    paths = AppPaths(
        project_root=project_root,
        data_dir=tmp_path,
        db_path=tmp_path / "dl_dedup.db",
        log_dir=tmp_path / "logs",
        image_cache_dir=tmp_path / "img_cache",
        timeshift_cache_dir=tmp_path / "ts_cache",
        default_downloads_dir=dl_dir,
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
    return db, srepo, mrepo, ds, dl_dir, bridge


def test_double_click_and_retry_after_completion_block_duplicates(tmp_path: Path) -> None:
    release_evt = threading.Event()
    payload = b"FAKE_MP4_DATA_" * 4096

    class SlowStream(httpx.SyncByteStream):
        def __iter__(self):
            yield payload[:4096]
            release_evt.wait(timeout=3.0)
            yield payload[4096:]

    def handler(request: httpx.Request) -> httpx.Response:
        # resolve_vod_redirect_url usa Range: bytes=0-1
        if request.headers.get("range") == "bytes=0-1":
            return httpx.Response(206, content=payload[:2], headers={"content-length": "2"})
        return httpx.Response(
            200,
            stream=SlowStream(),
            headers={"content-length": str(len(payload)), "content-type": "video/mp4"},
        )

    transport = httpx.MockTransport(handler)
    db, srepo, mrepo, ds, _dl_dir, bridge = _build_download_env(tmp_path, transport)
    try:
        src = srepo.create(
            SourceProfile(
                id=None,
                name="Fonte A",
                source_type=SourceType.M3U_URL,
                url_or_path="http://a.test/list.m3u",
                is_active=True,
                last_status="ok",
            )
        )
        mrepo.replace_source_items(
            src.id,
            [
                MediaItem(
                    id=None,
                    source_id=src.id,
                    title="Filme Teste Acao (2024)",
                    media_type=MediaType.MOVIE,
                    category="Filmes",
                    stream_url="http://cdn.test/movie/101.mp4",
                )
            ],
        )
        item = mrepo.list_items(src.id, MediaType.MOVIE)[0]

        # Simula 5 cliques simultaneos (duplo-clique rapido)
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda _: bridge.start_download(item.id), range(5)))

        started = [r for r in results if r.get("ok") is True]
        blocked = [r for r in results if r.get("already_exists") is True]
        assert len(started) == 1
        assert len(blocked) == 4
        assert all("andamento" in (r.get("message") or "").lower() for r in blocked)
        assert len(ds.list_tasks()) == 1

        # Mapa de status durante download ativo
        mid_map = bridge.get_download_status_map()
        assert mid_map["has_active"] is True
        assert mid_map["by_item_id"][str(item.id)]["status"] in {"queued", "downloading"}

        # Libera stream e aguarda conclusao
        release_evt.set()
        assert ds.wait_all(timeout_secs=8.0) is True
        tasks = ds.list_tasks()
        assert len(tasks) == 1 and tasks[0].status == "completed"

        # Nova tentativa apos conclusao deve ser bloqueada sem criar registro duplicado
        again = bridge.start_download(item.id)
        assert again["ok"] is False
        assert again["already_exists"] is True
        assert again["status"] == "completed"
        assert again["message"] == "Este arquivo já foi baixado."
        assert len(ds.list_tasks()) == 1

        done_map = bridge.get_download_status_map()
        assert done_map["has_active"] is False
        assert done_map["by_item_id"][str(item.id)]["status"] == "completed"
        assert done_map["by_item_id"][str(item.id)]["progress"] == 100.0
        assert done_map["by_title"][normalize_download_title(item.title)]["status"] == "completed"
    finally:
        release_evt.set()
        bridge.shutdown()
        db.close()


def test_cross_list_dedup_by_normalized_title_and_existing_disk_file(tmp_path: Path) -> None:
    payload = b"VIDEO_BYTES_" * 512

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("range") == "bytes=0-1":
            return httpx.Response(206, content=payload[:2], headers={"content-length": "2"})
        return httpx.Response(200, content=payload, headers={"content-length": str(len(payload))})

    transport = httpx.MockTransport(handler)
    db, srepo, mrepo, ds, dl_dir, bridge = _build_download_env(tmp_path, transport)
    try:
        # Lista A e Lista B com URLs totalmente diferentes mas mesmo episodio (variacao de pontuacao/espaco)
        src_a = srepo.create(
            SourceProfile(None, "Lista A", SourceType.M3U_URL, "http://a.test/a.m3u", is_active=True, last_status="ok")
        )
        src_b = srepo.create(
            SourceProfile(None, "Lista B", SourceType.M3U_URL, "http://b.test/b.m3u", is_active=False, last_status="ok")
        )
        mrepo.replace_source_items(
            src_a.id,
            [
                MediaItem(
                    None,
                    src_a.id,
                    "9mm: São Paulo S01 E01",
                    MediaType.SERIES,
                    "Séries",
                    "http://server-a.test/series/99901.mp4",
                    series_title="9mm: São Paulo",
                    season_number=1,
                    episode_number=1,
                )
            ],
        )
        mrepo.replace_source_items(
            src_b.id,
            [
                MediaItem(
                    None,
                    src_b.id,
                    "9mm_ Sao Paulo S01E01",
                    MediaType.SERIES,
                    "Séries BR",
                    "http://server-b.test/vod/different_id_777.mp4",
                    series_title="9mm: São Paulo",
                    season_number=1,
                    episode_number=1,
                ),
                MediaItem(
                    None,
                    src_b.id,
                    "Matrix Reloaded (2003)",
                    MediaType.MOVIE,
                    "Filmes",
                    "http://server-b.test/movie/matrix2.mp4",
                ),
            ],
        )
        ep_a = mrepo.list_items(src_a.id, MediaType.SERIES)[0]
        ep_b = mrepo.list_items(src_b.id, MediaType.SERIES)[0]
        movie_disk = mrepo.list_items(src_b.id, MediaType.MOVIE)[0]

        assert normalize_download_title(ep_a.title) == normalize_download_title(ep_b.title) == "9mm sao paulo s01e01"

        # 1. Baixa pela Lista A
        r_a = bridge.start_download(ep_a.id)
        assert r_a["ok"] is True
        assert ds.wait_all(timeout_secs=8.0) is True
        assert len(ds.list_tasks()) == 1

        # 2. Tenta baixar o mesmo episodio pela Lista B (URL e ID diferentes) -> bloqueado!
        r_b = bridge.start_download(ep_b.id)
        assert r_b["ok"] is False
        assert r_b["already_exists"] is True
        assert r_b["status"] == "completed"
        assert r_b["message"] == "Este arquivo já foi baixado."
        assert len(ds.list_tasks()) == 1

        # 3. Arquivo ja existente no disco sem registro no banco -> tambem bloqueado e marcado no status map!
        pre_file = dl_dir / "Matrix Reloaded (2003).mp4"
        pre_file.write_bytes(b"EXISTING_LOCAL_MOVIE_DATA")
        smap = bridge.get_download_status_map()
        assert smap["by_title"][normalize_download_title(movie_disk.title)]["status"] == "completed"

        r_disk = bridge.start_download(movie_disk.id)
        assert r_disk["ok"] is False
        assert r_disk["already_exists"] is True
        assert r_disk["status"] == "completed"
        assert len(ds.list_tasks()) == 1
    finally:
        bridge.shutdown()
        db.close()


def test_delete_download_or_failed_allows_redownload(tmp_path: Path) -> None:
    fail_once = {"fail": True}
    payload = b"MOVIE_OK_" * 512

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("range") == "bytes=0-1":
            return httpx.Response(206, content=payload[:2], headers={"content-length": "2"})
        if fail_once["fail"]:
            return httpx.Response(500)
        return httpx.Response(200, content=payload, headers={"content-length": str(len(payload))})

    transport = httpx.MockTransport(handler)
    db, srepo, mrepo, ds, _dl_dir, bridge = _build_download_env(tmp_path, transport)
    try:
        src = srepo.create(
            SourceProfile(None, "Fonte", SourceType.M3U_URL, "http://f.test/f.m3u", is_active=True, last_status="ok")
        )
        mrepo.replace_source_items(
            src.id,
            [MediaItem(None, src.id, "Filme Rebaixavel", MediaType.MOVIE, "Filmes", "http://f.test/m1.mp4")],
        )
        item = mrepo.list_items(src.id, MediaType.MOVIE)[0]

        # 1. Primeira tentativa falha (HTTP 500) -> deve permitir tentar novamente
        r1 = bridge.start_download(item.id)
        assert r1["ok"] is True
        assert ds.wait_all(timeout_secs=8.0) is True
        assert ds.list_tasks()[0].status == "failed"

        fail_once["fail"] = False
        r2 = bridge.start_download(item.id)
        assert r2["ok"] is True and r2["already_exists"] is False
        assert ds.wait_all(timeout_secs=8.0) is True
        completed_task = next(t for t in ds.list_tasks() if t.status == "completed")

        # 2. Exclui o download concluido -> libera novamente para baixar
        bridge.delete_download(completed_task.id)
        smap = bridge.get_download_status_map()
        assert str(item.id) not in smap["by_item_id"]
        assert normalize_download_title(item.title) not in smap["by_title"]

        r3 = bridge.start_download(item.id)
        assert r3["ok"] is True and r3["already_exists"] is False
        assert ds.wait_all(timeout_secs=8.0) is True
        assert any(t.id == r3["task_id"] and t.status == "completed" for t in ds.list_tasks())
    finally:
        bridge.shutdown()
        db.close()


def test_frontend_circular_progress_svg_green_check_zero_emojis_and_shielding() -> None:
    root = Path(__file__).resolve().parents[1]
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")
    css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # Contratos de anel circular SVG (0-100%) e visto verde concluido
    assert 'viewBox="0 0 36 36"' in app_js
    assert "stroke-dashoffset" in app_js
    assert "dl-ring-fill" in app_js
    assert "dl-check-svg" in app_js
    assert "get_download_status_map" in app_js
    assert "already_exists" in app_js
    assert 'aria-disabled' in app_js
    assert 'id="det-dl-btn"' in app_js and 'data-dl-variant="full"' in app_js
    assert 'data-dl-ep="' in app_js and 'data-dl-variant="icon"' in app_js

    assert ".dl-ring-fill" in css
    assert "#A855F7" in css
    assert ".dl-check-wrap" in css
    assert "#22C55E" in css
    assert ".btn-dl-progress.is-completed" in css
    assert "transition: stroke-dashoffset" in css

    # Zero emojis Unicode
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(app_js) is None
    assert emoji_re.search(css) is None

    # Blindagem estrita dos arquivos core protegidos (main.py e playback_service.py)
    expected_shielded = {
        "app/main.py": "3C1FCC25C7CB9242FDDE08907A37612EC74F4711FD8B848FCC8E4BD0542C7403",
        "app/services/playback_service.py": "043CA6ADD26130284ED03EE6551E1EC93CBA1F5EC9C6F9261620BCB3A862DF69",
    }
    for rel, sha in expected_shielded.items():
        actual = hashlib.sha256((root / rel).read_bytes()).hexdigest().upper()
        assert actual == sha, f"Arquivo blindado modificado: {rel}"
