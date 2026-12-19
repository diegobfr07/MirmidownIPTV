"""Testes da Fase 2 do Mirmidown IPTV 2.0:
- Menus Audio/Legenda/Proporcao zero-deadlock e limpeza imediata de 'Conectando ao stream...'
- Downloads VOD ponta a ponta (redirecionamento CDN, persistencia SQLite, progresso, arquivos locais)
- Pipeline de pre-carregamento pesado na abertura (Etapas 1, 2 e 3 + skip instantaneo sem fonte)
"""

from __future__ import annotations

import io
import time
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.desktop.win32_host import NativeMpvHost
from app.models.entities import MediaItem, MediaType
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _StrictNonBlockingMpvStub:
    """Stub que falha se qualquer getter sincrono for chamado em get_player_state/get_player_menu_options."""

    def __init__(self) -> None:
        self.props: dict[str, Any] = {}
        self.aid: Any = "auto"
        self.sid: Any = "no"
        self.panscan: float = 0.0
        self.played_urls: list[str] = []

    def __setitem__(self, key: str, value: Any) -> None:
        self.props[key] = value

    def __getitem__(self, key: str) -> Any:
        raise AssertionError(f"Leitura sincrona bloqueante proibida: mpv[{key!r}]")

    @property
    def pause(self) -> bool:
        raise AssertionError("Leitura sincrona bloqueante proibida: mpv.pause")

    @pause.setter
    def pause(self, val: bool) -> None:
        self.props["pause"] = val

    @property
    def mute(self) -> bool:
        raise AssertionError("Leitura sincrona bloqueante proibida: mpv.mute")

    @mute.setter
    def mute(self, val: bool) -> None:
        self.props["mute"] = val

    @property
    def volume(self) -> float:
        raise AssertionError("Leitura sincrona bloqueante proibida: mpv.volume")

    @volume.setter
    def volume(self, val: float) -> None:
        self.props["volume"] = val

    def play(self, url: str) -> None:
        self.played_urls.append(url)

    def stop(self) -> None:
        pass

    def terminate(self) -> None:
        pass


def _build_env(
    tmp_path: Path,
    *,
    download_transport: httpx.BaseTransport | None = None,
    image_transport: httpx.BaseTransport | None = None,
) -> tuple[ApiBridge, Database, SourceManager, MediaRepository, DownloadService, ImageCache]:
    data_dir = tmp_path / "data"
    dl_dir = tmp_path / "downloads"
    paths = AppPaths(
        project_root=PROJECT_ROOT,
        data_dir=data_dir,
        db_path=data_dir / "mirmidown_iptv.db",
        log_dir=data_dir / "logs",
        image_cache_dir=data_dir / "cache" / "images",
        timeshift_cache_dir=data_dir / "timeshift_cache",
        mpv_dll_dir=PROJECT_ROOT / "libs" / "mpv",
        assets_dir=PROJECT_ROOT / "assets",
        default_downloads_dir=dl_dir,
    )
    for d in (paths.data_dir, paths.log_dir, paths.image_cache_dir, paths.timeshift_cache_dir, dl_dir):
        d.mkdir(parents=True, exist_ok=True)

    db = Database(paths.db_path)
    db.initialize()
    sr = SourceRepository(db)
    mr = MediaRepository(db)
    lr = LibraryRepository(db)
    lr.set_setting("downloads_dir", str(dl_dir))
    creds = MemoryCredentialStore()
    sm = SourceManager(sr, mr, creds)
    ms = MediaService(mr, lr)
    dl = DownloadService(db, lr, http_transport=download_transport)
    ic = ImageCache(paths.image_cache_dir, http_transport=image_transport)

    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=dl,
        image_cache=ic,
        headless_player=True,
    )
    return bridge, db, sm, mr, dl, ic


def test_player_menus_zero_deadlock_and_immediate_playing_status(tmp_path: Path) -> None:
    bridge, db, sm, mr, _dl, _ic = _build_env(tmp_path)
    try:
        created = bridge.create_source(
            {
                "name": "Fonte Player",
                "source_type": "xtream",
                "url_or_path": "http://panel.test:8080",
                "username": "u1",
                "password": "p1",
                "activate": True,
            }
        )
        sid = created["source"]["id"]
        mr.replace_source_items(
            sid,
            [
                MediaItem(
                    id=None,
                    source_id=sid,
                    title="Filme Acao 4K",
                    media_type=MediaType.MOVIE,
                    category="Ação",
                    stream_url="http://cdn.test/movie/u1/***/10.mp4",
                )
            ],
        )
        movie_id = bridge.get_movies()[0]["id"]

        assert bridge.engine is not None
        stub = _StrictNonBlockingMpvStub()
        bridge.engine._mpv = stub  # type: ignore[assignment]

        res = bridge.play_item(movie_id)
        assert res["ok"] is True
        assert bridge.get_player_state()["state"] == "loading"

        # Simula eventos assincronos do libmpv (track-list + core-idle=False + time-pos>0)
        bridge.engine._on_track_list(
            "track-list",
            [
                {"id": 1, "type": "audio", "lang": "por", "title": "Português", "codec": "aac", "selected": True},
                {"id": 2, "type": "audio", "lang": "eng", "title": "English", "codec": "ac3", "selected": False},
                {"id": 1, "type": "sub", "lang": "por", "title": "PT-BR", "selected": False},
            ],
        )
        bridge.engine._on_core_idle("core-idle", False)
        bridge.engine._on_time_pos("time-pos", 1.25)

        # Estado promove imediatamente para 'playing' (limpando 'Conectando ao stream...')
        # sem disparar nenhuma leitura sincrona no stub!
        st = bridge.get_player_state()
        assert st["state"] == "playing"
        assert st["core_idle"] is False
        assert st["position"] == 1.25

        # Consulta dos menus Audio, Legenda e Proporcao retorna instantaneamente do cache em RAM
        menu = bridge.get_player_menu_options()
        assert len(menu["tracks"]) == 3
        assert menu["aid"] == 1

        # Troca de faixa de audio, legenda e proporcao sem bloqueio
        assert bridge.set_audio_track(2)["ok"] is True
        assert stub.aid == 2
        assert bridge.get_player_menu_options()["aid"] == 2

        assert bridge.set_subtitle_track(1)["ok"] is True
        assert stub.sid == 1
        assert bridge.get_player_menu_options()["sid"] == 1

        assert bridge.set_aspect_ratio("16:9")["ok"] is True
        assert stub.props["video-aspect-override"] == "16:9"
        assert bridge.set_aspect_ratio("stretch")["ok"] is True
        assert stub.panscan == 1.0

        # NativeMpvHost mantem viewport estavel com deduplicacao de bounds identicos (sem set_cutout_rect)
        host = NativeMpvHost()
        assert not hasattr(host, "set_cutout_rect")
        host.set_viewport(0, 60, 1280, 660, visible=True)
        assert host.effective_bounds == (0, 60, 1280, 660)
        host.set_viewport(0, 60, 1280, 660, visible=True)
        assert host.effective_bounds == (0, 60, 1280, 660)
    finally:
        bridge.shutdown()
        db.close()


def test_vod_downloads_end_to_end_with_redirect_and_persistence(tmp_path: Path) -> None:
    payload = b"MIRMIDOWN_VOD_DATA_" * 4096  # ~77 KB

    def dl_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "redirect.cdn" in url:
            assert "u1/pass999/500.mp4" in url
            return httpx.Response(302, headers={"Location": "http://final.cdn/files/movie_500.mp4"})
        if "final.cdn" in url:
            if request.headers.get("range") == "bytes=0-1":
                return httpx.Response(206, content=payload[:2], headers={"Content-Range": f"bytes 0-1/{len(payload)}"})
            return httpx.Response(
                200,
                content=payload,
                headers={"Content-Length": str(len(payload)), "Content-Type": "video/mp4"},
            )
        return httpx.Response(404)

    bridge, db, sm, mr, dl, _ic = _build_env(tmp_path, download_transport=httpx.MockTransport(dl_handler))
    try:
        created = bridge.create_source(
            {
                "name": "Fonte VOD",
                "source_type": "xtream",
                "url_or_path": "http://panel.vod:8080",
                "username": "u1",
                "password": "pass999",
                "activate": True,
            }
        )
        sid = created["source"]["id"]
        mr.replace_source_items(
            sid,
            [
                MediaItem(
                    id=None,
                    source_id=sid,
                    title="Interestelar",
                    media_type=MediaType.MOVIE,
                    category="Ficção",
                    stream_url="http://redirect.cdn/movie/u1/***/500.mp4",
                )
            ],
        )
        movie_id = bridge.get_movies()[0]["id"]

        started = bridge.start_download(movie_id)
        assert started["ok"] is True
        assert started["title"] == "Interestelar"
        assert started["total_count"] == 1

        # Aguarda conclusao do worker de streaming
        assert dl.wait_all(timeout_secs=10.0) is True

        info = bridge.get_downloads()
        assert info["total_count"] == 1
        assert info["active_count"] == 0
        task = info["tasks"][0]
        assert task["status"] == "completed"
        assert task["bytes_downloaded"] == len(payload)
        assert task["total_bytes"] == len(payload)
        assert task["progress_pct"] == 100.0
        assert Path(task["destination_path"]).exists()
        assert Path(task["destination_path"]).read_bytes() == payload
        assert len(info["local_files"]) == 1
    finally:
        bridge.shutdown()
        db.close()


def test_heavy_boot_preload_pipeline_and_skip_without_sources(tmp_path: Path) -> None:
    # 1) Sem fontes cadastradas: pula etapas 2 e 3 imediatamente sem espera
    bridge_empty, db_empty, _sm0, _mr0, _dl0, _ic0 = _build_env(tmp_path / "empty")
    try:
        t0 = time.monotonic()
        st_empty = bridge_empty.run_heavy_boot_preload()
        elapsed = time.monotonic() - t0
        assert st_empty["skipped"] is True
        assert st_empty["done"] is True
        assert st_empty["progress"] == 100
        assert elapsed < 1.0
    finally:
        bridge_empty.shutdown()
        db_empty.close()

    # 2) Com fonte ativa: Etapa 1 (SQLite/indices) + Etapa 2 (4 abas em RAM) + Etapa 3 (miniaturas paralelas)
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (168, 85, 247)).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    def img_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=png_bytes, headers={"Content-Type": "image/png"})

    bridge, db, sm, mr, _dl, ic = _build_env(
        tmp_path / "populated",
        image_transport=httpx.MockTransport(img_handler),
    )
    try:
        created = bridge.create_source(
            {
                "name": "Lista Completa",
                "source_type": "xtream",
                "url_or_path": "http://panel.ok:8080",
                "username": "userok",
                "password": "secret",
                "activate": True,
            }
        )
        sid = created["source"]["id"]
        mr.replace_source_items(
            sid,
            [
                MediaItem(
                    id=None,
                    source_id=sid,
                    title="ESPN 4K",
                    media_type=MediaType.LIVE,
                    category="Esportes",
                    stream_url="http://panel.ok/live/userok/***/1.ts",
                    logo_url="http://img.preload/espn.png",
                ),
                MediaItem(
                    id=None,
                    source_id=sid,
                    title="Matrix",
                    media_type=MediaType.MOVIE,
                    category="Ficção",
                    stream_url="http://panel.ok/movie/userok/***/2.mp4",
                    logo_url="http://img.preload/matrix.png",
                ),
                MediaItem(
                    id=None,
                    source_id=sid,
                    title="Breaking Bad S01E01",
                    media_type=MediaType.SERIES,
                    category="Drama",
                    stream_url="http://panel.ok/series/userok/***/3.mp4",
                    logo_url="http://img.preload/bb.png",
                    series_title="Breaking Bad",
                    season_number=1,
                    episode_number=1,
                ),
            ],
        )
        sm._source_repo.update_status(sid, status="ok", message="OK", item_count=3)

        st = bridge.run_heavy_boot_preload(priority_thumb_timeout_secs=4.0)
        assert st["done"] is True
        assert st["skipped"] is False
        assert st["db_ready"] is True
        assert st["tabs_ready"] is True
        assert st["progress"] == 100
        assert st["thumbs_requested"] if "thumbs_requested" in st else st["thumbs_total"] >= 3
        assert st["thumbs_cached"] >= 3
        assert ic.memory_size >= 3

        # Bundle pre-montado em RAM contem todas as 4 abas prontas
        bundle = bridge.get_preloaded_catalog_bundle()
        assert bundle is not None
        assert bundle["home"]["counts"] == {"live": 1, "movie": 1, "series": 1}
        assert len(bundle["live"]["items"]) == 1
        assert len(bundle["movies"]["items"]) == 1
        assert len(bundle["series"]["items"]) == 1
    finally:
        bridge.shutdown()
        db.close()
