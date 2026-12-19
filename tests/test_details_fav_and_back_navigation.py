"""Testes automatizados do botao Favoritar na tela de Detalhes e retorno do Player para Detalhes."""

from __future__ import annotations

from pathlib import Path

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
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent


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
    sr = SourceRepository(db)
    mr = MediaRepository(db)
    lr = LibraryRepository(db)
    sm = SourceManager(sr, mr, MemoryCredentialStore())
    ms = MediaService(mr, lr)
    dl = DownloadService(db, lr)
    ic = ImageCache(paths.image_cache_dir)
    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=dl,
        image_cache=ic,
        headless_player=True,
    )
    return bridge, db, sm, mr, ic


def test_details_favorite_toggle_and_reload_persists_state_and_resume_progress(tmp_path: Path) -> None:
    bridge, db, sm, mr, ic = _make_bridge(tmp_path)
    try:
        src = sm.create_source(
            name="Fonte Filmes",
            source_type=SourceType.M3U_URL,
            url_or_path="http://movies.test/list.m3u",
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
                    media_type=MediaType.MOVIE,
                    title="Interestelar",
                    category="Ficcao",
                    stream_url="http://movies.test/interstellar.mp4",
                )
            ],
        )
        movie = mr.list_items(src.id, MediaType.MOVIE, limit=10)[0]
        assert movie.id is not None

        det0 = bridge.get_item_detail(movie.id)
        assert det0 is not None
        assert det0["is_favorite"] is False

        toggled_on = bridge.toggle_favorite(movie.id)
        assert toggled_on["ok"] is True
        assert toggled_on["is_favorite"] is True

        # Ao reabrir detalhes (ex.: apos voltar do player), favorito e progresso atualizados vem do SQLite
        bridge._media_service.record_playback(movie, position_seconds=125.0, duration_seconds=7200.0)
        det1 = bridge.get_item_detail(movie.id)
        assert det1 is not None
        assert det1["is_favorite"] is True
        assert det1["resume_seconds"] == 125.0

        toggled_off = bridge.toggle_favorite(movie.id)
        assert toggled_off["ok"] is True
        assert toggled_off["is_favorite"] is False
        assert bridge.get_item_detail(movie.id)["is_favorite"] is False
    finally:
        bridge.shutdown()
        ic.shutdown()
        db.close()


def test_frontend_details_favorite_and_player_back_to_details_contracts() -> None:
    app_js = (PROJECT_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")
    player_js = (PROJECT_ROOT / "web" / "js" / "player.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    html = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")

    # 1. Botao de favoritos em Detalhes do Filme e Detalhes da Serie sem e.currentTarget apos await
    movie_idx = app_js.index("async function openMovieDetail(")
    series_idx = app_js.index("async function openSeriesDetail(")
    search_idx = app_js.index("async function runGlobalSearch(")
    movie_body = app_js[movie_idx:series_idx]
    series_body = app_js[series_idx:search_idx]

    assert "e.currentTarget" not in movie_body
    assert "e.currentTarget" not in series_body
    assert "toggle_favorite" in movie_body
    assert "toggle_favorite" in series_body
    assert 'id="det-fav-btn"' in movie_body
    assert 'id="det-fav-btn"' in series_body
    assert "Nos favoritos" in movie_body
    assert "Adicionar aos favoritos" in movie_body
    assert "Adicionado aos favoritos." in movie_body
    assert "Removido dos favoritos." in movie_body
    assert "Adicionado aos favoritos." in series_body
    assert "Removido dos favoritos." in series_body
    assert "applyDetailFavoriteButtonState" in app_js
    assert 'id="det-fav-btn"' not in html  # renderizado dinamicamente na view-detail

    # 2. Contexto explicito de retorno do Player -> Detalhes e Detalhes -> Catalogo
    assert "playerReturnContext" in app_js
    assert "returnToDetailContext" in app_js
    assert 'view: "details"' in movie_body
    assert 'view: "details"' in series_body
    assert "returnContext" in player_js
    assert 'returnCtx.view === "details"' in player_js
    assert "returnToDetailContext(returnCtx)" in player_js

    # 3. Estilo ativo do botao de favoritos nos detalhes e blindagem de #player-header (sem botao de download)
    assert ".btn-detail-fav.is-active" in css
    header_idx = html.index('id="player-header"')
    status_idx = html.index('id="player-status-bar"')
    player_header_html = html[header_idx:status_idx]
    assert "downloads" not in player_header_html
    assert "Baixar" not in player_header_html
