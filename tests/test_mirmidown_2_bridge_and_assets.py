"""Suite de testes automatizados do Mirmidown IPTV 2.0 (ApiBridge, ImageCache, LocalServer, Playback VOD/Live e Assets)."""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any
from urllib.request import urlopen

import httpx
import pytest
from PIL import Image

from app.core.config import AppPaths, get_data_dir
from app.core.credentials import MemoryCredentialStore, resolve_playable_url
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.desktop.local_server import LocalAssetServer, encode_thumb_url
from app.desktop.win32_host import (
    DWM_BORDER_COLOR_BGR,
    DWM_CAPTION_COLOR_BGR,
    apply_windows_dwm_chrome,
)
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

FORBIDDEN_EMOJIS = (
    "\u26a1",  # zap
    "\U0001f4be",  # floppy
    "\u25b6",  # play triangle
    "\u23ed",  # next track
    "\u23f3",  # hourglass
    "\u2713",  # check
    "\u2715",  # cross
    "\u25cf",  # black circle
    "\u2605",  # star
    "\U0001f4fa",  # tv
    "\U0001f3ac",  # clapper
    "\u2b07",  # down arrow
    "\u23f8",  # pause
    "\U0001f50d",  # magnifier
    "\U0001f4c1",  # folder
)


class _DummyMpv:
    """Stub leve do mpv.MPV para testar propriedades de playback VOD vs Live sem abrir janela/rede."""

    def __init__(self) -> None:
        self.mpv_version = "mpv-test-stub"
        self.props: dict[str, Any] = {
            "cache-on-disk": False,
            "demuxer-cache-dir": "",
        }
        self.volume = 80
        self.mute = False
        self.pause = False
        self.hwdec = "auto-safe"
        self.video_aspect_override = "-1"
        self.keepaspect = True
        self.played_urls: list[str] = []
        self.stopped = False

    def __setitem__(self, key: str, value: Any) -> None:
        self.props[key] = value

    def __getitem__(self, key: str) -> Any:
        return self.props.get(key)

    @property
    def cache_on_disk(self) -> Any:
        return self.props.get("cache-on-disk")

    @property
    def demuxer_cache_dir(self) -> Any:
        return self.props.get("demuxer-cache-dir")

    def play(self, url: str) -> None:
        self.played_urls.append(url)
        self.stopped = False

    def command(self, name: str, *args: Any) -> None:
        if name == "stop":
            self.stopped = True

    def terminate(self) -> None:
        pass


def _make_bridge(tmp_path: Path) -> tuple[ApiBridge, Database, SourceManager, MediaRepository, ImageCache]:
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
    creds = MemoryCredentialStore()
    sm = SourceManager(source_repo, media_repo, creds)
    ms = MediaService(media_repo, library_repo)
    dl = DownloadService(db, library_repo)
    ic = ImageCache(paths.image_cache_dir)

    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=dl,
        image_cache=ic,
        headless_player=True,
    )
    return bridge, db, sm, media_repo, ic


def _seed_source_and_catalog(
    bridge: ApiBridge,
    media_repo: MediaRepository,
    sm: SourceManager,
) -> tuple[int, dict[str, int]]:
    created = bridge.create_source(
        {
            "name": "panel.example.com • usuario01",
            "source_type": "xtream",
            "url_or_path": "http://panel.example.com:8080",
            "username": "usuario01",
            "password": "secret123",
            "activate": True,
        }
    )
    assert created["ok"] is True
    sid = created["source"]["id"]

    items = [
        MediaItem(
            id=None,
            source_id=sid,
            title="CNN BRASIL 4K",
            media_type=MediaType.LIVE,
            category="Notícias",
            stream_url="http://cdn.external.lat:8080/live/usuario01/***/1001.ts",
            logo_url="http://img.test/cnn.png",
        ),
        MediaItem(
            id=None,
            source_id=sid,
            title="Duna Parte Dois",
            media_type=MediaType.MOVIE,
            category="Ficção",
            stream_url="http://gratomuito.lat:80/movie/usuario01/***/2001.mp4",
            logo_url="http://img.test/duna.jpg",
            year=2024,
        ),
        MediaItem(
            id=None,
            source_id=sid,
            title="Dark S01E01",
            media_type=MediaType.SERIES,
            category="Suspense",
            stream_url="http://gratomuito.lat:80/series/usuario01/***/3001.mkv",
            logo_url="http://img.test/dark.jpg",
            series_title="Dark",
            season_number=1,
            episode_number=1,
        ),
        MediaItem(
            id=None,
            source_id=sid,
            title="Dark S01E02",
            media_type=MediaType.SERIES,
            category="Suspense",
            stream_url="http://gratomuito.lat:80/series/usuario01/***/3002.mkv",
            logo_url="http://img.test/dark.jpg",
            series_title="Dark",
            season_number=1,
            episode_number=2,
        ),
    ]
    media_repo.replace_source_items(sid, items)
    sm._source_repo.update_status(sid, status="ok", message="OK", item_count=len(items))

    all_live = bridge.get_live_channels()
    all_movies = bridge.get_movies()
    ep_detail = bridge.get_series_detail(sid, "Dark")
    ids = {
        "live": all_live[0]["id"],
        "movie": all_movies[0]["id"],
        "episode": ep_detail["seasons"][0]["episodes"][0]["id"],
    }
    return sid, ids


def test_bridge_sources_rename_and_export(tmp_path: Path) -> None:
    bridge, db, sm, media_repo, _ic = _make_bridge(tmp_path)
    try:
        sid, _ids = _seed_source_and_catalog(bridge, media_repo, sm)

        # Renomear com apelido personalizado
        renamed = bridge.rename_source(sid, "Lista Principal 4K")
        assert renamed["ok"] is True
        assert renamed["source"]["custom_nickname"] == "Lista Principal 4K"
        assert renamed["source"]["preferred_name"] == "Lista Principal 4K"
        assert "panel.example.com" in renamed["source"]["technical_profile"]

        # Exportar aprovadas para TXT
        export_file = tmp_path / "aprovadas.txt"
        exp = bridge.export_valid_sources(str(export_file))
        assert exp["ok"] is True
        assert exp["count"] == 1
        assert export_file.exists()
        assert "usuario01" in export_file.read_text(encoding="utf-8")

        # Preview de texto colado
        prev = bridge.preview_pasted_text("http://demo.tv:8080/get.php?username=abc&password=xyz&type=m3u_plus")
        assert len(prev["candidates"]) >= 1
    finally:
        bridge.shutdown()
        db.close()


def test_bridge_catalog_favorites_search_and_settings(tmp_path: Path) -> None:
    bridge, db, sm, media_repo, _ic = _make_bridge(tmp_path)
    try:
        sid, ids = _seed_source_and_catalog(bridge, media_repo, sm)

        home = bridge.get_home_data()
        assert home["counts"] == {"live": 1, "movie": 1, "series": 2}
        assert home["featured"] is not None

        cats_live = bridge.get_categories("live")
        assert cats_live[0] == {"name": "Todas", "count": 1}
        assert any(c["name"] == "Notícias" for c in cats_live)

        # Toggle favorito sem alterar catalogo
        t1 = bridge.toggle_favorite(ids["movie"])
        assert t1["ok"] is True and t1["is_favorite"] is True
        favs = bridge.get_favorites()
        assert len(favs) == 1 and favs[0]["id"] == ids["movie"]

        # Busca global
        found = bridge.search_global("Duna")
        assert len(found["movie"]) == 1
        assert found["movie"][0]["title"] == "Duna Parte Dois"

        # Detalhes de serie
        sdet = bridge.get_series_detail(sid, "Dark")
        assert len(sdet["seasons"]) == 1
        assert len(sdet["seasons"][0]["episodes"]) == 2

        # Preferencias do libmpv
        saved = bridge.save_settings(
            {
                "hwdec": "d3d11va",
                "default_aspect_ratio": "16:9",
                "reconnect_max_attempts": 5,
                "cache_secs": 30,
                "timeshift_enabled": True,
                "timeshift_max_disk_mb": 2048,
            }
        )
        assert saved["ok"] is True
        assert saved["settings"]["hwdec"] == "d3d11va"
        assert saved["settings"]["cache_secs"] == 30
        assert saved["settings"]["timeshift_max_disk_mb"] == 2048
    finally:
        bridge.shutdown()
        db.close()


def test_playback_vod_vs_live_and_external_cdn_credentials(tmp_path: Path) -> None:
    bridge, db, sm, media_repo, _ic = _make_bridge(tmp_path)
    try:
        sid, ids = _seed_source_and_catalog(bridge, media_repo, sm)
        assert bridge.engine is not None
        dummy = _DummyMpv()
        bridge.engine._mpv = dummy  # type: ignore[assignment]

        # Reproducao VOD (Filme em CDN externo gratomuito.lat):
        # 1) Senha restaurada mesmo com host diferente do servidor principal
        # 2) cache_on_disk DEVE ser False e demuxer_cache_dir vazio
        res_movie = bridge.play_item(ids["movie"])
        assert res_movie["ok"] is True
        assert res_movie["is_live"] is False
        assert dummy.cache_on_disk is False
        assert dummy.demuxer_cache_dir == ""
        assert "usuario01/secret123/2001.mp4" in dummy.played_urls[-1]

        # Reproducao TV ao vivo:
        # cache_on_disk DEVE ser True (Timeshift ativo)
        res_live = bridge.play_item(ids["live"])
        assert res_live["ok"] is True
        assert res_live["is_live"] is True
        assert dummy.cache_on_disk is True
        assert dummy.demuxer_cache_dir != ""
        assert "usuario01/secret123/1001.ts" in dummy.played_urls[-1]

        # Download rejeita LIVE e aceita VOD (sem disparar rede real validando erro limpo ou enfileiramento)
        dl_live = bridge.enqueue_download(ids["live"])
        assert dl_live["ok"] is False
        assert "VOD" in dl_live["message"]

        # Teste direto de resolve_playable_url com CDN externo
        src = sm.get_source(sid)
        assert src is not None
        cdn_item = MediaItem(
            id=None,
            source_id=sid,
            title="CDN Movie",
            media_type=MediaType.MOVIE,
            category="Filmes",
            stream_url="http://outrocdn.lat:8080/movie/usuario01/***/999.mp4",
        )
        resolved = resolve_playable_url(cdn_item, src, "minhasenha99")
        assert resolved == "http://outrocdn.lat:8080/movie/usuario01/minhasenha99/999.mp4"
    finally:
        bridge.shutdown()
        db.close()


def test_local_server_and_image_cache_priority_lru(tmp_path: Path) -> None:
    buf = io.BytesIO()
    Image.new("RGB", (40, 40), (124, 58, 237)).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "broken" in str(request.url):
            return httpx.Response(500)
        return httpx.Response(200, content=png_bytes, headers={"Content-Type": "image/png"})

    ic = ImageCache(tmp_path / "img_cache", http_transport=httpx.MockTransport(handler))

    server = LocalAssetServer(
        web_dir=PROJECT_ROOT / "web",
        assets_dir=PROJECT_ROOT / "assets",
        image_cache=ic,
    )
    base_url = server.start()
    try:
        with urlopen(base_url, timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert "<title>Mirmidown IPTV</title>" in html

        with urlopen(f"{base_url}/assets/logo_mirmidown.png", timeout=5) as resp:
            assert resp.status == 200
            assert len(resp.read()) > 100

        # URL com erro nao trava o cache e proxima URL valida funciona + bate no LRU
        assert ic.fetch_bytes("http://img.test/broken.png") is None
        good_url = "http://img.test/poster1.png"
        thumb_path = encode_thumb_url(good_url)
        assert thumb_path is not None

        with urlopen(f"{base_url}{thumb_path}", timeout=5) as resp:
            assert resp.status == 200
            data1 = resp.read()
            assert data1 == png_bytes

        count_after_first = len(calls)
        with urlopen(f"{base_url}{thumb_path}", timeout=5) as resp:
            assert resp.status == 200
            assert resp.read() == png_bytes
        # Hit no LRU em memoria: zero novas chamadas HTTP
        assert len(calls) == count_after_first
    finally:
        server.stop()
        ic.shutdown(1000)


def test_web_assets_zero_emojis_dwm_and_portable_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 0. Garante que o entrypoint app.main importa sem erros
    import app.main as app_main

    assert app_main.APP_WINDOW_TITLE == "Mirmidown IPTV"

    # 1. Zero emojis em toda a pasta web/
    web_dir = PROJECT_ROOT / "web"
    web_files = list(web_dir.rglob("*.html")) + list(web_dir.rglob("*.css")) + list(web_dir.rglob("*.js"))
    assert len(web_files) >= 6
    for wf in web_files:
        text = wf.read_text(encoding="utf-8")
        for emoji in FORBIDDEN_EMOJIS:
            assert emoji not in text, f"Emoji proibido {emoji!r} encontrado em {wf}"

    # 2. Splash nativo 480x340 RGB opaco + logo + icone + libmpv + spec
    splash_path = PROJECT_ROOT / "assets" / "splash_mirmidown.png"
    assert splash_path.exists()
    with Image.open(splash_path) as im:
        assert im.size == (480, 340)
        assert im.mode == "RGB"
    assert (PROJECT_ROOT / "assets" / "logo_mirmidown.png").exists()
    assert (PROJECT_ROOT / "assets" / "mirmidown.ico").exists()
    assert (PROJECT_ROOT / "libs" / "mpv" / "libmpv-2.dll").exists()
    assert (PROJECT_ROOT / "mirmidown_iptv.spec").exists()

    # 3. Constantes DWM Roxo & Preto + fallback seguro
    assert DWM_CAPTION_COLOR_BGR == 0x0012070B
    assert DWM_BORDER_COLOR_BGR == 0x00462238
    assert apply_windows_dwm_chrome(None) == {
        "dark_mode": False,
        "corner_preference": False,
        "caption_color": False,
        "border_color": False,
        "text_color": False,
    }

    # 4. Modo portatil Dados ao lado do executavel
    monkeypatch.delenv("MIRMIDOWN_DATA_DIR", raising=False)
    monkeypatch.delenv("MIRMIDONW_DATA_DIR", raising=False)
    fake_exe_dir = tmp_path / "pendrive"
    dados_dir = fake_exe_dir / "Dados"
    dados_dir.mkdir(parents=True)
    assert get_data_dir(executable_dir=fake_exe_dir) == dados_dir
