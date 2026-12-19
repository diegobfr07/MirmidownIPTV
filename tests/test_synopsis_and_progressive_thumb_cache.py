"""Testes automatizados de Sinopse Automatica (Xtream + Wikipedia PT-BR) e Cache Acumulativo de Capas em SSD."""

from __future__ import annotations

import io
import time
from pathlib import Path

import httpx
from PIL import Image

from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.models.entities import MediaItem, MediaType, SourceType
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.metadata_service import MetadataService, sanitize_media_title
from app.services.source_manager import SourceManager
from app.services.thumb_cache_service import MAX_THUMB_WIDTH, ThumbCacheService
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _make_png_bytes(width: int = 640, height: int = 960, color: tuple[int, int, int] = (124, 58, 237)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_metadata_xtream_wikipedia_fallback_and_sqlite_permanent_cache(tmp_path: Path) -> None:
    assert sanitize_media_title("[4K] Interestelar (2014) DUB H265 #") == ("Interestelar", "2014")
    assert sanitize_media_title("BR | Breaking Bad S01E01 [FHD] LEG") == ("Breaking Bad", None)

    db = Database(tmp_path / "meta.db")
    db.initialize()
    sr = SourceRepository(db)
    mr = MediaRepository(db)
    creds = MemoryCredentialStore()
    sm = SourceManager(sr, mr, creds)

    http_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        http_calls.append(url)

        # Filme 1: Xtream get_vod_info completo
        if "xtream.test:8080/player_api.php" in url and "action=get_vod_info" in url and "vod_id=101" in url:
            return httpx.Response(
                200,
                json={
                    "info": {
                        "plot": "Um grupo de exploradores viaja atraves de um buraco de minhoca no espaco.",
                        "releasedate": "2014-11-06",
                        "duration": "02:49:00",
                        "rating": "8.7",
                        "genre": "Ficcao Cientifica, Drama",
                        "cast": "Matthew McConaughey, Anne Hathaway",
                    }
                },
                request=request,
            )

        # Filme 2: Xtream retorna plot vazio -> deve acionar fallback Wikipedia PT-BR
        if "xtream.test:8080/player_api.php" in url and "action=get_vod_info" in url and "vod_id=102" in url:
            return httpx.Response(200, json={"info": {"plot": ""}}, request=request)

        if "pt.wikipedia.org/w/api.php" in url:
            return httpx.Response(
                200,
                json={
                    "query": {
                        "search": [
                            {
                                "title": "Matrix (filme)",
                                "snippet": "Matrix e um filme de ficcao cientifica dirigido pelas irmas Wachowski.",
                            }
                        ]
                    }
                },
                request=request,
            )

        if "pt.wikipedia.org/api/rest_v1/page/summary/" in url:
            return httpx.Response(
                200,
                json={
                    "type": "standard",
                    "title": "Matrix (filme)",
                    "description": "filme de ficcao cientifica de 1999",
                    "extract": (
                        "Matrix e um filme de ficcao cientifica estadunidense de 1999 dirigido pelas irmas Wachowski, "
                        "no qual um programador descobre que a realidade e uma simulacao controlada por maquinas."
                    ),
                },
                request=request,
            )

        return httpx.Response(404, text="Not Found", request=request)

    try:
        src = sm.create_source(
            name="Xtream Meta",
            source_type=SourceType.XTREAM,
            url_or_path="http://xtream.test:8080",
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
                    external_id="101",
                    title="[4K] Interestelar (2014) DUB",
                    media_type=MediaType.MOVIE,
                    category="Ficcao",
                    stream_url="http://xtream.test:8080/movie/usr/pwd/101.mp4",
                    extra_metadata={"stream_id": "101"},
                ),
                MediaItem(
                    id=None,
                    source_id=src.id,
                    external_id="102",
                    title="[FHD] Matrix (1999) LEG",
                    media_type=MediaType.MOVIE,
                    category="Ficcao",
                    stream_url="http://xtream.test:8080/movie/usr/pwd/102.mp4",
                    extra_metadata={"stream_id": "102"},
                ),
            ],
        )

        movies = mr.list_items(src.id, MediaType.MOVIE, limit=10)
        m_inter = next(m for m in movies if "Interestelar" in m.title)
        m_matrix = next(m for m in movies if "Matrix" in m.title)

        svc = MetadataService(mr, sm, http_transport=httpx.MockTransport(handler))

        # 1. Busca via Xtream (1a chamada)
        res1 = svc.get_or_fetch_media_synopsis(m_inter.id)
        assert res1["found"] is True
        assert res1["from_cache"] is False
        assert res1["source_origin"] == "xtream"
        assert "buraco de minhoca" in res1["synopsis"]
        assert res1["release_year"] == "2014"
        assert res1["duration_text"] == "2h 49min"
        assert res1["rating_text"] == "8.7/10"
        assert "Ficcao Cientifica" in res1["genre_text"]

        calls_after_first = len(http_calls)
        # 2a chamada -> retorno instantaneo do SQLite (ZERO novas chamadas HTTP)
        res1_cached = svc.get_or_fetch_media_synopsis(m_inter.id)
        assert res1_cached["found"] is True
        assert res1_cached["from_cache"] is True
        assert res1_cached["synopsis"] == res1["synopsis"]
        assert len(http_calls) == calls_after_first

        # 2. Fallback Wikipedia PT-BR quando Xtream vem vazio
        res2 = svc.get_or_fetch_media_synopsis(m_matrix.id)
        assert res2["found"] is True
        assert res2["from_cache"] is False
        assert res2["source_origin"] == "wikipedia_pt"
        assert "simulacao controlada por maquinas" in res2["synopsis"]
        assert res2["release_year"] == "1999"

        calls_after_wiki = len(http_calls)
        res2_cached = svc.get_or_fetch_media_synopsis(m_matrix.id)
        assert res2_cached["from_cache"] is True
        assert res2_cached["synopsis"] == res2["synopsis"]
        assert len(http_calls) == calls_after_wiki
    finally:
        db.close()


def test_progressive_thumb_cache_ssd_resumes_uncached_across_restarts(tmp_path: Path) -> None:
    db = Database(tmp_path / "thumbs.db")
    db.initialize()
    sr = SourceRepository(db)
    mr = MediaRepository(db)
    sm = SourceManager(sr, mr, MemoryCredentialStore())

    png_large = _make_png_bytes(640, 960)
    network_requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        network_requests.append(url)
        return httpx.Response(200, content=png_large, headers={"Content-Type": "image/png"}, request=request)

    cache_dir = tmp_path / "thumbs_cache"
    try:
        src = sm.create_source(
            name="Fonte Capas",
            source_type=SourceType.M3U_URL,
            url_or_path="http://capas.test/list.m3u",
            activate=True,
            initial_status="ok",
        )
        assert src.id is not None

        items = [
            MediaItem(
                id=None,
                source_id=src.id,
                title=f"Filme {i}",
                media_type=MediaType.MOVIE,
                category="Filmes",
                stream_url=f"http://capas.test/v{i}.mp4",
                logo_url=f"http://cdn.test/poster_{i}.png",
            )
            for i in range(1, 7)
        ]
        mr.replace_source_items(src.id, items)

        # Sessao 1: baixa apenas os 2 primeiros itens e marca thumb_cached = 1 no SQLite
        svc1 = ThumbCacheService(
            cache_dir=cache_dir,
            media_repo=mr,
            http_transport=httpx.MockTransport(handler),
            max_workers=2,
        )
        try:
            r1 = svc1.fetch_and_cache("http://cdn.test/poster_1.png", source_id=src.id)
            r2 = svc1.fetch_and_cache("http://cdn.test/poster_2.png", source_id=src.id)
            assert r1 is not None and r2 is not None

            # Verifica arquivo gravado com hash SHA-1 e largura comprimida <= 320px
            f1 = svc1.find_cached_file("http://cdn.test/poster_1.png")
            assert f1 is not None and f1.exists()
            assert f1.stem == ThumbCacheService.url_hash("http://cdn.test/poster_1.png")
            with Image.open(f1) as im:
                assert im.size[0] <= MAX_THUMB_WIDTH

            prog1 = mr.count_thumb_cache_progress(src.id)
            assert prog1 == {"total": 6, "cached": 2, "pending": 4}
        finally:
            svc1.shutdown()

        # Sessao 2 (reinicializacao): retoma acumulativamente SOMENTE os 4 itens ainda com thumb_cached = 0
        network_requests.clear()
        svc2 = ThumbCacheService(
            cache_dir=cache_dir,
            media_repo=mr,
            http_transport=httpx.MockTransport(handler),
            max_workers=3,
            batch_size=10,
        )
        img_cache = ImageCache(tmp_path / "legacy_img_cache", http_transport=httpx.MockTransport(handler))
        img_cache.attach_ssd_cache(svc2)
        try:
            # Hit instantaneo no ImageCache via SSD para poster_1 sem rede
            hit = img_cache.fetch_bytes("http://cdn.test/poster_1.png")
            assert hit is not None
            assert network_requests == []

            svc2.start_progressive_preload(src.id)
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if mr.count_thumb_cache_progress(src.id)["pending"] == 0:
                    break
                time.sleep(0.05)

            prog2 = mr.count_thumb_cache_progress(src.id)
            assert prog2 == {"total": 6, "cached": 6, "pending": 0}
            # Confirma que poster_1 e poster_2 NAO foram baixados novamente na Sessao 2
            assert "http://cdn.test/poster_1.png" not in network_requests
            assert "http://cdn.test/poster_2.png" not in network_requests
            assert len(network_requests) == 4
        finally:
            svc2.shutdown()
            img_cache.shutdown()
    finally:
        db.close()


def test_progressive_thumb_cache_pauses_during_active_playback_and_resumes(tmp_path: Path) -> None:
    db = Database(tmp_path / "pause_test.db")
    db.initialize()
    sr = SourceRepository(db)
    mr = MediaRepository(db)
    sm = SourceManager(sr, mr, MemoryCredentialStore())

    png_small = _make_png_bytes(200, 300)
    downloads: list[str] = []
    playing_flag = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        downloads.append(str(request.url))
        return httpx.Response(200, content=png_small, headers={"Content-Type": "image/png"}, request=request)

    try:
        src = sm.create_source(
            name="Fonte Pause",
            source_type=SourceType.M3U_URL,
            url_or_path="http://pause.test/list.m3u",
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
                    title=f"Canal {i}",
                    media_type=MediaType.LIVE,
                    category="TV",
                    stream_url=f"http://pause.test/c{i}.ts",
                    logo_url=f"http://pause.test/logo_{i}.png",
                )
                for i in range(1, 5)
            ],
        )

        svc = ThumbCacheService(
            cache_dir=tmp_path / "thumbs_pause",
            media_repo=mr,
            is_playback_active=lambda: playing_flag[0],
            http_transport=httpx.MockTransport(handler),
            max_workers=2,
        )
        try:
            svc.start_progressive_preload(src.id)
            time.sleep(0.55)
            # Enquanto o player estiver tocando, o pre-carregador fica pausado com ZERO downloads
            assert downloads == []
            assert svc.paused_for_playback is True

            # Ao parar/pausar o player, retoma automaticamente e baixa todos os itens pendentes
            playing_flag[0] = False
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if mr.count_thumb_cache_progress(src.id)["pending"] == 0:
                    break
                time.sleep(0.05)

            assert mr.count_thumb_cache_progress(src.id) == {"total": 4, "cached": 4, "pending": 0}
            assert len(downloads) == 4
        finally:
            svc.shutdown()
    finally:
        db.close()


def test_frontend_synopsis_and_scroll_prefetch_contracts() -> None:
    app_js = (PROJECT_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    assert 'id="detail-synopsis-box"' in app_js or 'buildDetailSynopsisSkeletonHtml()' in app_js
    assert '"series-detail-synopsis-box"' in app_js
    assert "get_or_fetch_media_synopsis" in app_js
    assert "get_or_fetch_series_synopsis" in app_js
    assert "prefetch_thumbs" in app_js
    assert "loadMoreCatalogItems" in app_js
    assert ".detail-synopsis-box" in css
    assert ".detail-meta-pill" in css
    assert ".detail-synopsis-skeleton" in css

    series_idx = app_js.index("async function openSeriesDetail(")
    search_idx = app_js.index("async function runGlobalSearch(")
    series_body = app_js[series_idx:search_idx]
    assert "series-detail-synopsis-box" in series_body
    assert "get_or_fetch_media_synopsis" in series_body


def test_series_synopsis_xtream_get_series_info_and_wikipedia_fallback_with_ellipsis_and_shared_cache(
    tmp_path: Path,
) -> None:
    assert sanitize_media_title("8 Regrinhas Basicas... S01E01") == ("8 Regrinhas Basicas", None)
    assert sanitize_media_title("8 Regrinhas Básicas… Temporada 1 [FHD] DUB") == ("8 Regrinhas Básicas", None)

    db = Database(tmp_path / "series_meta.db")
    db.initialize()
    sr = SourceRepository(db)
    mr = MediaRepository(db)
    sm = SourceManager(sr, mr, MemoryCredentialStore())

    http_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        http_calls.append(url)

        # Serie 1: Xtream get_series_info com plot, episode_run_time numerico ("22"), releaseDate, cast
        if "xtream.series.test:8080/player_api.php" in url and "action=get_series_info" in url and "series_id=777" in url:
            return httpx.Response(
                200,
                json={
                    "info": {
                        "plot": "Um professor de quimica diagnostica cancer e entra no mundo do crime.",
                        "releaseDate": "2008-01-20",
                        "episode_run_time": "47",
                        "rating": "9.5",
                        "genre": "Drama, Crime",
                        "cast": "Bryan Cranston, Aaron Paul",
                    }
                },
                request=request,
            )

        # Serie 2: lista M3U com titulo truncado com reticencias e sem acento ("8 Regrinhas Basicas... S01E01")
        if "pt.wikipedia.org/w/api.php" in url and "list=search" in url:
            return httpx.Response(
                200,
                json={
                    "query": {
                        "search": [
                            {
                                "title": "8 Simple Rules",
                                "snippet": "8 Regrinhas Básicas para Namorar Minhas Filhas Adolescentes é uma sitcom de televisão americana.",
                            }
                        ]
                    }
                },
                request=request,
            )

        if "pt.wikipedia.org/api/rest_v1/page/summary/" in url:
            return httpx.Response(
                200,
                json={
                    "type": "standard",
                    "title": "8 Simple Rules",
                    "description": "série de televisão de comédia norte-americana (2002–2005)",
                    "extract": (
                        "8 Simple Rules (no Brasil, 8 Regrinhas Básicas para Namorar Minhas Filhas Adolescentes) "
                        "é uma série de televisão de comédia exibida pela emissora ABC entre 2002 e 2005."
                    ),
                },
                request=request,
            )

        return httpx.Response(404, text="Not Found", request=request)

    try:
        src_xt = sm.create_source(
            name="Xtream Series",
            source_type=SourceType.XTREAM,
            url_or_path="http://xtream.series.test:8080",
            username="usr",
            password="pwd",
            activate=True,
            initial_status="ok",
        )
        assert src_xt.id is not None

        mr.replace_source_items(
            src_xt.id,
            [
                MediaItem(
                    id=None,
                    source_id=src_xt.id,
                    external_id="777",
                    title="Breaking Bad S01E01",
                    media_type=MediaType.SERIES,
                    category="Drama",
                    stream_url="http://xtream.series.test:8080/series/usr/pwd/77701.mp4",
                    series_title="Breaking Bad",
                    season_number=1,
                    episode_number=1,
                    extra_metadata={"series_id": "777", "xtream_kind": "series"},
                ),
                MediaItem(
                    id=None,
                    source_id=src_xt.id,
                    external_id="777",
                    title="Breaking Bad S01E02",
                    media_type=MediaType.SERIES,
                    category="Drama",
                    stream_url="http://xtream.series.test:8080/series/usr/pwd/77702.mp4",
                    series_title="Breaking Bad",
                    season_number=1,
                    episode_number=2,
                    extra_metadata={"series_id": "777", "xtream_kind": "series"},
                ),
            ],
        )

        src_m3u = sm.create_source(
            name="M3U Series",
            source_type=SourceType.M3U_URL,
            url_or_path="http://m3u.series.test/list.m3u",
            activate=False,
            initial_status="ok",
        )
        assert src_m3u.id is not None

        mr.replace_source_items(
            src_m3u.id,
            [
                MediaItem(
                    id=None,
                    source_id=src_m3u.id,
                    title="8 Regrinhas Basicas... S01E01",
                    media_type=MediaType.SERIES,
                    category="Comedia",
                    stream_url="http://m3u.series.test/8r_1.mp4",
                    series_title="8 Regrinhas Basicas...",
                    season_number=1,
                    episode_number=1,
                ),
                MediaItem(
                    id=None,
                    source_id=src_m3u.id,
                    title="8 Regrinhas Basicas... S01E02",
                    media_type=MediaType.SERIES,
                    category="Comedia",
                    stream_url="http://m3u.series.test/8r_2.mp4",
                    series_title="8 Regrinhas Basicas...",
                    season_number=1,
                    episode_number=2,
                ),
            ],
        )

        bb_eps = mr.list_series_episodes(src_xt.id, "Breaking Bad")
        r8_eps = mr.list_series_episodes(src_m3u.id, "8 Regrinhas Basicas...")

        # Simula registro antigo ja checado mas com sinopse vazia -> deve tentar novamente apos correcao!
        mr.save_item_metadata(r8_eps[0].id, synopsis=None, source_id=src_m3u.id, series_title="8 Regrinhas Basicas...")

        svc = MetadataService(mr, sm, http_transport=httpx.MockTransport(handler))

        # 1. Xtream get_series_info (plot, episode_run_time="47" -> "47 min", cast)
        res_bb = svc.get_or_fetch_media_synopsis(bb_eps[0].id, series_title="Breaking Bad")
        assert res_bb["found"] is True
        assert res_bb["source_origin"] == "xtream"
        assert "professor de quimica" in res_bb["synopsis"]
        assert res_bb["release_year"] == "2008"
        assert res_bb["duration_text"] == "47 min"
        assert res_bb["rating_text"] == "9.5/10"
        assert "Bryan Cranston" in res_bb["cast_text"]

        calls_after_bb = len(http_calls)
        # 2o episodio da mesma serie compartilha o cache sem nova requisicao HTTP
        res_bb_ep2 = svc.get_or_fetch_media_synopsis(bb_eps[1].id, series_title="Breaking Bad")
        assert res_bb_ep2["from_cache"] is True
        assert res_bb_ep2["synopsis"] == res_bb["synopsis"]
        assert len(http_calls) == calls_after_bb

        # 2. Fallback Wikipedia PT-BR para "8 Regrinhas Basicas... S01E01" (mesmo com metadata_checked_at antigo vazio)
        res_8r = svc.get_or_fetch_media_synopsis(r8_eps[0].id, series_title="8 Regrinhas Basicas...")
        assert res_8r["found"] is True
        assert res_8r["from_cache"] is False
        assert res_8r["source_origin"] == "wikipedia_pt"
        assert "8 Simple Rules" in res_8r["synopsis"]
        assert res_8r["release_year"] == "2002"

        calls_after_8r = len(http_calls)
        # 2o episodio da serie M3U ja vem instantaneamente do cache compartilhado
        res_8r_ep2 = svc.get_or_fetch_media_synopsis(r8_eps[1].id, series_title="8 Regrinhas Basicas...")
        assert res_8r_ep2["from_cache"] is True
        assert res_8r_ep2["synopsis"] == res_8r["synopsis"]
        assert len(http_calls) == calls_after_8r
    finally:
        db.close()
