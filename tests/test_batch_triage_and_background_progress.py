"""Testes automatizados da triagem paralela em lote sem Pendentes, ativacao da 1a lista valida e progresso em segundo plano."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import httpx

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.models.entities import MediaItem, MediaType, SourceType
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.playback_service import PlaybackEngine
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent

SAMPLE_M3U = (
    "#EXTM3U\n"
    '#EXTINF:-1 tvg-id="c1" tvg-name="Canal Alpha" group-title="Noticias",Canal Alpha HD\n'
    "http://media.test/live/alpha.ts\n"
    '#EXTINF:-1 tvg-id="c2" tvg-name="Filme Beta" group-title="Filmes",Filme Beta\n'
    "http://media.test/movie/beta.mp4\n"
)


def _make_bridge_with_transport(
    tmp_path: Path,
    transport: httpx.BaseTransport,
) -> tuple[ApiBridge, Database, SourceManager, MediaRepository, ImageCache]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    paths = AppPaths(
        project_root=PROJECT_ROOT,
        data_dir=data_dir,
        db_path=data_dir / "mirmidown_iptv.db",
        log_dir=data_dir / "logs",
        image_cache_dir=data_dir / "cache" / "images",
        timeshift_cache_dir=data_dir / "timeshift_cache",
        mpv_dll_dir=PROJECT_ROOT / "libs" / "mpv",
        assets_dir=PROJECT_ROOT / "assets",
        default_downloads_dir=tmp_path / "downloads",
    )
    for d in (paths.log_dir, paths.image_cache_dir, paths.timeshift_cache_dir, paths.default_downloads_dir):
        d.mkdir(parents=True, exist_ok=True)

    db = Database(paths.db_path)
    db.initialize()
    source_repo = SourceRepository(db)
    media_repo = MediaRepository(db)
    library_repo = LibraryRepository(db)
    cred_store = MemoryCredentialStore()
    source_mgr = SourceManager(
        source_repo,
        media_repo,
        cred_store,
        http_transport=transport,
    )
    media_svc = MediaService(media_repo, library_repo)
    download_svc = DownloadService(db, library_repo)
    image_cache = ImageCache(paths.image_cache_dir)
    bridge = ApiBridge(
        paths=paths,
        source_manager=source_mgr,
        media_service=media_svc,
        download_service=download_svc,
        image_cache=image_cache,
        headless_player=True,
    )
    return bridge, db, source_mgr, media_repo, image_cache


def _wait_for_batch_finish(bridge: ApiBridge, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = bridge.get_batch_import_status()
        if not st.get("running"):
            return st
        time.sleep(0.05)
    raise AssertionError(f"Batch nao concluiu em {timeout}s: {bridge.get_batch_import_status()}")


def _wait_for_sync_finish(bridge: ApiBridge, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = bridge.get_sync_status()
        if not st.get("running"):
            return st
        time.sleep(0.05)
    raise AssertionError(f"Sync nao concluiu em {timeout}s: {bridge.get_sync_status()}")


def test_import_sources_text_filters_invalid_saves_only_valid_and_activates_first(tmp_path: Path) -> None:
    observed_statuses_during_run: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "offline.invalid" in url:
            raise httpx.ConnectError("Connection refused", request=request)
        if "unauthorized.invalid" in url:
            return httpx.Response(401, text="Unauthorized", request=request)
        if "expired.xtream.test" in url:
            return httpx.Response(
                200,
                json={"user_info": {"auth": 1, "status": "Expired", "exp_date": "1500000000"}},
                request=request,
            )
        if "valid-xtream.test" in url and "player_api.php" in url:
            return httpx.Response(
                200,
                json={
                    "user_info": {
                        "auth": 1,
                        "status": "Active",
                        "active_cons": "1",
                        "max_connections": "3",
                        "exp_date": "1893456000",
                    },
                    "server_info": {"url": "valid-xtream.test"},
                },
                request=request,
            )
        if "valid-xtream.test" in url and "get.php" in url:
            return httpx.Response(200, text=SAMPLE_M3U, request=request)
        if "media.test/live/alpha.ts" in url:
            return httpx.Response(
                206,
                content=b"\x47" * 512,
                headers={"Content-Type": "video/mp2t"},
                request=request,
            )
        if "valid-m3u.test" in url:
            time.sleep(0.08)
            return httpx.Response(200, text=SAMPLE_M3U, request=request)
        return httpx.Response(404, text="Not Found", request=request)

    bridge, db, source_mgr, _media_repo, image_cache = _make_bridge_with_transport(
        tmp_path, httpx.MockTransport(handler)
    )
    try:
        raw_text = "\n".join(
            [
                "http://offline.invalid/list1.m3u",
                "http://unauthorized.invalid/list2.m3u",
                "http://expired.xtream.test:8080/get.php?username=exp&password=123",
                "http://valid-xtream.test:8080/get.php?username=okuser&password=secret",
                "http://valid-xtream.test:8080/get.php?username=okuser&password=secret",  # duplicada
                "http://valid-m3u.test/playlist.m3u",
            ]
        )

        started = bridge.import_sources_text(raw_text, max_workers=4, timeout_secs=2.0)
        assert started["ok"] is True
        assert started["started"] is True
        # 6 linhas - 1 duplicata exata = 5 candidatos unicos
        assert started["total"] == 5

        # Monitora a tabela sources durante a execucao para garantir ZERO 'pending'
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            rows = source_mgr.list_sources()
            for row in rows:
                observed_statuses_during_run.append((row.last_status or "").lower())
            if not bridge.get_batch_import_status().get("running"):
                break
            time.sleep(0.02)

        final_st = _wait_for_batch_finish(bridge)
        _wait_for_sync_finish(bridge)

        assert "pending" not in observed_statuses_during_run
        assert final_st["running"] is False
        assert final_st["finished"] is True
        assert final_st["total"] == 5
        assert final_st["tested"] == 5
        assert final_st["approved"] == 2
        assert final_st["failed"] == 3
        assert final_st["first_activated_id"] is not None
        assert final_st["first_activated_label"] != ""

        saved = source_mgr.list_sources()
        assert len(saved) == 2
        assert all((s.last_status or "").lower() == "ok" for s in saved)

        active = source_mgr.get_active_source()
        assert active is not None
        assert active.id == final_st["first_activated_id"]
        # A 1a lista valida ja foi sincronizada automaticamente em segundo plano
        assert active.item_count == 2

        xtream_src = next(s for s in saved if "valid-xtream.test" in s.url_or_path)
        assert xtream_src.active_connections == 1
        assert xtream_src.max_connections == 3
        assert xtream_src.expires_at is not None
    finally:
        bridge.shutdown()
        image_cache.shutdown()
        db.close()


def test_import_sources_file_preserves_operational_active_source(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "good-file-list.test" in url:
            return httpx.Response(200, text=SAMPLE_M3U, request=request)
        if "media.test/live/alpha.ts" in url:
            return httpx.Response(
                200,
                content=b"\x47" * 512,
                headers={"Content-Type": "video/mp2t"},
                request=request,
            )
        return httpx.Response(500, text="Server Error", request=request)

    bridge, db, source_mgr, media_repo, image_cache = _make_bridge_with_transport(
        tmp_path, httpx.MockTransport(handler)
    )
    try:
        # Cria uma fonte ativa ja operacional (status ok + itens carregados)
        existing = source_mgr.create_source(
            name="Lista Principal",
            source_type=SourceType.M3U_URL,
            url_or_path="http://already-active.test/main.m3u",
            activate=True,
            initial_status="ok",
        )
        assert existing.id is not None
        media_repo.replace_source_items(
            existing.id,
            [
                MediaItem(
                    id=None,
                    source_id=existing.id,
                    media_type=MediaType.LIVE,
                    title="Canal Ativo",
                    category="Geral",
                    stream_url="http://already-active.test/ch1.ts",
                )
            ],
        )
        source_mgr._source_repo.update_status(existing.id, "ok", "Sincronizada", item_count=1, mark_synced=True)

        batch_file = tmp_path / "lote.txt"
        batch_file.write_text(
            "http://broken-file-list.test/bad.m3u\nhttp://good-file-list.test/ok.m3u\n",
            encoding="utf-8",
        )

        started = bridge.import_sources_file(str(batch_file), max_workers=2, timeout_secs=2.0)
        assert started["ok"] is True
        final_st = _wait_for_batch_finish(bridge)

        assert final_st["approved"] == 1
        assert final_st["failed"] == 1
        # Fonte ativa operacional existente deve continuar ativa
        active_after = source_mgr.get_active_source()
        assert active_after is not None
        assert active_after.id == existing.id

        all_sources = source_mgr.list_sources()
        assert len(all_sources) == 2
        assert all((s.last_status or "").lower() == "ok" for s in all_sources)
    finally:
        bridge.shutdown()
        image_cache.shutdown()
        db.close()


def test_cancel_batch_import_stops_remaining_candidates_cleanly(tmp_path: Path) -> None:
    started_first = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        started_first.set()
        time.sleep(0.25)
        return httpx.Response(503, text="Slow Offline", request=request)

    bridge, db, source_mgr, _media_repo, image_cache = _make_bridge_with_transport(
        tmp_path, httpx.MockTransport(handler)
    )
    try:
        urls = "\n".join(f"http://slow-{i}.invalid/list.m3u" for i in range(16))
        started = bridge.import_sources_text(urls, max_workers=2, timeout_secs=2.0)
        assert started["ok"] is True
        assert started_first.wait(timeout=3.0)

        cancel_res = bridge.cancel_batch_import()
        assert cancel_res["ok"] is True
        assert cancel_res["status"]["cancel_requested"] is True

        final_st = _wait_for_batch_finish(bridge, timeout=5.0)
        assert final_st["running"] is False
        assert final_st["cancel_requested"] is True
        assert final_st["tested"] < 16
        assert source_mgr.list_sources() == []
    finally:
        bridge.shutdown()
        image_cache.shutdown()
        db.close()


def test_frontend_batch_modal_and_background_banner_contracts() -> None:
    html = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    js = (PROJECT_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # Modal de triagem em lote no HTML
    assert 'id="batch-import-modal"' in html
    assert "Validando listas IPTV..." in html
    assert "Continuar em segundo plano" in html
    assert "Parar validação" in html
    assert "Primeira lista válida ativada!" in html
    assert "Reprovadas / Offline" in html

    # Logica de progresso em segundo plano no JS
    assert "import_sources_file" in js
    assert "import_sources_text" in js
    assert "get_batch_import_status" in js
    assert "cancel_batch_import" in js
    assert 'id="batch-bg-banner"' in js
    assert "Abrir detalhes" in js
    assert "Validando listas em segundo plano:" in js

    # Estilos do modal e da barra de progresso em segundo plano no CSS
    assert ".batch-modal-card" in css
    assert ".batch-stat-pill.approved" in css
    assert ".batch-stat-pill.failed" in css
    assert ".batch-bg-banner" in css


def test_anti401_rejects_full_account_and_401_stream_probe_approves_206_and_checks_user_agent(tmp_path: Path) -> None:
    from app.services.playback_service import IPTV_DEFAULT_USER_AGENT as PLAYBACK_UA
    from app.services.source_validator import IPTV_DEFAULT_USER_AGENT as VALIDATOR_UA

    assert VALIDATOR_UA == PLAYBACK_UA == "IPTVSmartersPlayer"

    captured_headers: list[tuple[str, str, str]] = []

    m3u_fake_401 = (
        "#EXTM3U\n"
        '#EXTINF:-1 group-title="Canais | Geral",Canal Bloqueado\n'
        "http://stream-401.test/live/ch1.ts\n"
    )
    m3u_ok_206 = (
        "#EXTM3U\n"
        '#EXTINF:-1 group-title="Canais | Brasil",Globo HD\n'
        "http://stream-ok.test/live/globo.ts\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        ua = request.headers.get("user-agent", "")
        rng = request.headers.get("range", "")
        captured_headers.append((url, ua, rng))

        # 1. Conta Xtream lotada (active_cons >= max_connections) -> deve ser rejeitada
        if "full-account.xtream.test" in url and "player_api.php" in url:
            return httpx.Response(
                200,
                json={
                    "user_info": {
                        "auth": 1,
                        "status": "Active",
                        "active_cons": "2",
                        "max_connections": "2",
                    }
                },
                request=request,
            )

        # 2. Conta Xtream com status != Active (ex: Trial) -> deve ser rejeitada
        if "nonactive.xtream.test" in url and "player_api.php" in url:
            return httpx.Response(
                200,
                json={
                    "user_info": {
                        "auth": 1,
                        "status": "TrialExpired",
                        "active_cons": "0",
                        "max_connections": "2",
                    }
                },
                request=request,
            )

        # 3. Lista M3U que abre 200 mas o stream real retorna 401 -> deve ser reprovada pela sonda
        if "false-positive.test/list.m3u" in url:
            return httpx.Response(200, text=m3u_fake_401, request=request)
        if "stream-401.test/live/ch1.ts" in url:
            return httpx.Response(401, text="Unauthorized", request=request)

        # 4. Lista M3U real que retorna 206 na sonda -> deve ser aprovada
        if "real-working.test/list.m3u" in url:
            return httpx.Response(200, text=m3u_ok_206, request=request)
        if "stream-ok.test/live/globo.ts" in url:
            return httpx.Response(
                206,
                content=b"\x47" * 256,
                headers={"Content-Type": "video/mp2t"},
                request=request,
            )

        return httpx.Response(404, text="Not Found", request=request)

    bridge, db, source_mgr, _media_repo, image_cache = _make_bridge_with_transport(
        tmp_path, httpx.MockTransport(handler)
    )
    try:
        raw_text = "\n".join(
            [
                "http://full-account.xtream.test:8080/get.php?username=full&password=123",
                "http://nonactive.xtream.test:8080/get.php?username=tri&password=123",
                "http://false-positive.test/list.m3u",
                "http://real-working.test/list.m3u",
            ]
        )
        started = bridge.import_sources_text(raw_text, max_workers=4, timeout_secs=2.0)
        assert started["ok"] is True
        final_st = _wait_for_batch_finish(bridge)
        _wait_for_sync_finish(bridge)

        assert final_st["total"] == 4
        assert final_st["approved"] == 1
        assert final_st["failed"] == 3

        saved = source_mgr.list_sources()
        assert len(saved) == 1
        assert "real-working.test" in saved[0].url_or_path
        assert saved[0].is_active is True

        # Verifica que a sonda enviou User-Agent padronizado e Range: bytes=0-2048
        probe_calls = [h for h in captured_headers if "stream-ok.test/live/globo.ts" in h[0]]
        assert len(probe_calls) >= 1
        assert probe_calls[0][1] == "IPTVSmartersPlayer"
        assert probe_calls[0][2] == "bytes=0-2048"
    finally:
        bridge.shutdown()
        image_cache.shutdown()
        db.close()


def test_brazilian_list_detection_and_auto_promotion_respects_active_playback(tmp_path: Path) -> None:
    from app.services.source_validator import detect_brazilian_content

    assert detect_brazilian_content(["Canais | Esportes", "Premiere Clubes HD"]) is True
    assert detect_brazilian_content(["Filmes | Dublado 4K"]) is True
    assert detect_brazilian_content(["BR | Globo SP"]) is True
    assert detect_brazilian_content(["UK | Sky Sports", "US | HBO Broadband Records"]) is False

    foreign_m3u = (
        "#EXTM3U\n"
        '#EXTINF:-1 group-title="UK | Sports",Sky Sports Main Event\n'
        "http://uk-stream.test/live/sky.ts\n"
    )
    br_m3u = (
        "#EXTM3U\n"
        '#EXTINF:-1 group-title="Canais | Brasil",SporTV HD\n'
        "http://br-stream.test/live/sportv.ts\n"
        '#EXTINF:-1 group-title="Filmes | Dublado",Filme Nacional\n'
        "http://br-stream.test/movie/nacional.mp4\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "uk-fast.test/list.m3u" in url:
            return httpx.Response(200, text=foreign_m3u, request=request)
        if "uk-stream.test/live/sky.ts" in url:
            return httpx.Response(200, content=b"\x47" * 256, headers={"Content-Type": "video/mp2t"}, request=request)
        if "br-slower.test/list.m3u" in url:
            # Chega depois da lista estrangeira para testar promocao automatica
            time.sleep(0.35)
            return httpx.Response(200, text=br_m3u, request=request)
        if "br-stream.test/live/sportv.ts" in url:
            return httpx.Response(206, content=b"\x47" * 256, headers={"Content-Type": "video/mp2t"}, request=request)
        return httpx.Response(404, text="Not Found", request=request)

    # Cenario 1: player ocioso -> lista estrangeira ativa 1o, mas lista BR e promovida e sincronizada automaticamente
    bridge, db, source_mgr, _media_repo, image_cache = _make_bridge_with_transport(
        tmp_path / "idle_case", httpx.MockTransport(handler)
    )
    try:
        raw_text = "http://uk-fast.test/list.m3u\nhttp://br-slower.test/list.m3u\n"
        started = bridge.import_sources_text(raw_text, max_workers=2, timeout_secs=2.5)
        assert started["ok"] is True

        final_st = _wait_for_batch_finish(bridge)
        # Aguarda tambem eventual sincronizacao enfileirada da lista BR concluir
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            sync_st = bridge.get_sync_status()
            active_now = source_mgr.get_active_source()
            if (
                not sync_st.get("running")
                and active_now is not None
                and "br-slower.test" in active_now.url_or_path
                and active_now.item_count == 2
            ):
                break
            time.sleep(0.05)

        assert final_st["approved"] == 2
        active = source_mgr.get_active_source()
        assert active is not None
        assert "br-slower.test" in active.url_or_path
        assert active.item_count == 2
    finally:
        bridge.shutdown()
        image_cache.shutdown()
        db.close()

    # Cenario 2: usuario ja assistindo (can_promote_brazilian=False) -> NAO interrompe nem troca a fonte ativa
    bridge2, db2, source_mgr2, _media_repo2, image_cache2 = _make_bridge_with_transport(
        tmp_path / "playing_case", httpx.MockTransport(handler)
    )
    try:
        from app.services.txt_importer import inspect_pasted_text

        cands = inspect_pasted_text("http://uk-fast.test/list.m3u\nhttp://br-slower.test/list.m3u\n").candidates
        res = source_mgr2.triage_and_stream_import(
            cands,
            max_workers=2,
            timeout_secs=2.5,
            can_promote_brazilian=lambda: False,
        )
        assert len(res.saved_sources) == 2
        active2 = source_mgr2.get_active_source()
        assert active2 is not None
        assert "uk-fast.test" in active2.url_or_path
    finally:
        bridge2.shutdown()
        image_cache2.shutdown()
        db2.close()
