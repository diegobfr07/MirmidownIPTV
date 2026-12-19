"""Testes automatizados do Autoplay de Proximo Episodio em Series (Mirmidown IPTV 2.0)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.models.entities import MediaItem, MediaType, SourceType
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import (
    MediaRepository,
    format_episode_code,
    parse_season_episode_from_title,
)
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.playback_service import PlaybackEngine
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _StubMpv:
    def __init__(self) -> None:
        self.mpv_version = "mpv-stub"
        self.props: dict[str, Any] = {}
        self.pause = False
        self.volume = 80
        self.mute = False
        self.user_agent = ""
        self.referrer = ""
        self.played: list[str] = []
        self.seeks: list[float] = []

    def __setitem__(self, key: str, value: Any) -> None:
        self.props[key] = value

    def __getitem__(self, key: str) -> Any:
        return self.props.get(key)

    def play(self, url: str) -> None:
        self.played.append(url)

    def seek(self, target: float, reference: str = "absolute") -> None:
        self.seeks.append(float(target))

    def stop(self) -> None:
        pass

    def command(self, *args: Any) -> None:
        pass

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


def test_next_episode_same_season_season_rollover_title_fallback_and_non_series(tmp_path: Path) -> None:
    # Testa parser de titulo em multiplos formatos
    assert parse_season_episode_from_title("Serie X S01E02 - O Retorno") == (1, 2)
    assert parse_season_episode_from_title("Serie X 2x09 Final") == (2, 9)
    assert parse_season_episode_from_title("Serie X T03E04") == (3, 4)
    assert parse_season_episode_from_title("Serie X Ep. 07") == (None, 7)
    assert parse_season_episode_from_title("Serie X Episódio 12") == (None, 12)
    assert format_episode_code(1, 2, "Ep") == "S01E02"
    assert format_episode_code(None, None, "Outra Serie T02E05") == "S02E05"

    bridge, db, sm, mr, ic = _make_bridge(tmp_path)
    try:
        src = sm.create_source(
            name="Fonte Series",
            source_type=SourceType.M3U_URL,
            url_or_path="http://series.test/list.m3u",
            activate=True,
            initial_status="ok",
        )
        assert src.id is not None

        # Insere propositalmente fora de ordem para validar ordenacao
        items = [
            MediaItem(
                id=None, source_id=src.id, media_type=MediaType.SERIES,
                title="Arcane S02E01", category="Animacao", stream_url="http://s.test/a_s2e1.mp4",
                series_title="Arcane", season_number=2, episode_number=1,
            ),
            MediaItem(
                id=None, source_id=src.id, media_type=MediaType.SERIES,
                title="Arcane S01E08", category="Animacao", stream_url="http://s.test/a_s1e8.mp4",
                series_title="Arcane", season_number=1, episode_number=8,
            ),
            MediaItem(
                id=None, source_id=src.id, media_type=MediaType.SERIES,
                title="Arcane S01E01", category="Animacao", stream_url="http://s.test/a_s1e1.mp4",
                series_title="Arcane", season_number=1, episode_number=1,
            ),
            MediaItem(
                id=None, source_id=src.id, media_type=MediaType.SERIES,
                title="Arcane S01E02", category="Animacao", stream_url="http://s.test/a_s1e2.mp4",
                series_title="Arcane", season_number=1, episode_number=2,
            ),
            # Serie sem season_number / episode_number estruturados (fallback por titulo)
            MediaItem(
                id=None, source_id=src.id, media_type=MediaType.SERIES,
                title="Dark 1x02 Segredos", category="Sci-Fi", stream_url="http://s.test/d_1x02.mp4",
                series_title=None, season_number=None, episode_number=None,
            ),
            MediaItem(
                id=None, source_id=src.id, media_type=MediaType.SERIES,
                title="Dark 1x01 Inicio", category="Sci-Fi", stream_url="http://s.test/d_1x01.mp4",
                series_title=None, season_number=None, episode_number=None,
            ),
            # Filme e canal ao vivo -> nunca devem retornar proximo episodio
            MediaItem(
                id=None, source_id=src.id, media_type=MediaType.MOVIE,
                title="Matrix (1999)", category="Filmes", stream_url="http://s.test/matrix.mp4",
            ),
            MediaItem(
                id=None, source_id=src.id, media_type=MediaType.LIVE,
                title="Globo HD", category="TV", stream_url="http://s.test/globo.ts",
            ),
        ]
        mr.replace_source_items(src.id, items)

        all_series = mr.list_items(src.id, MediaType.SERIES, limit=50)
        by_title = {it.title: it for it in all_series}
        movie = mr.list_items(src.id, MediaType.MOVIE, limit=10)[0]
        live = mr.list_items(src.id, MediaType.LIVE, limit=10)[0]

        # 1. Mesma temporada: S01E01 -> S01E02
        nxt1 = bridge.get_next_series_episode(by_title["Arcane S01E01"].id)
        assert nxt1 is not None
        assert nxt1["title"] == "Arcane S01E02"
        assert nxt1["episode_code"] == "S01E02"

        # 2. S01E02 -> S01E08
        nxt2 = bridge.get_next_series_episode(by_title["Arcane S01E02"].id)
        assert nxt2 is not None
        assert nxt2["title"] == "Arcane S01E08"
        assert nxt2["episode_code"] == "S01E08"

        # 3. Virada de temporada: S01E08 -> S02E01
        nxt3 = bridge.get_next_series_episode(by_title["Arcane S01E08"].id)
        assert nxt3 is not None
        assert nxt3["title"] == "Arcane S02E01"
        assert nxt3["episode_code"] == "S02E01"

        # 4. Ultimo episodio da serie -> None
        assert bridge.get_next_series_episode(by_title["Arcane S02E01"].id) is None

        # 5. Fallback por titulo (1x01 -> 1x02 sem colunas numericas)
        nxt_dark = bridge.get_next_series_episode(by_title["Dark 1x01 Inicio"].id)
        assert nxt_dark is not None
        assert nxt_dark["title"] == "Dark 1x02 Segredos"
        assert nxt_dark["episode_code"] == "S01E02"

        # 6. Filme e Live -> None
        assert bridge.get_next_series_episode(movie.id) is None
        assert bridge.get_next_series_episode(live.id) is None
    finally:
        bridge.shutdown()
        ic.shutdown()
        db.close()


def test_playback_engine_eof_reached_distinguishes_natural_eof_from_manual_stop_error_and_live() -> None:
    engine = PlaybackEngine(headless=True, use_async_queue=False, max_reconnect_attempts=0)
    try:
        stub = _StubMpv()
        engine._mpv = stub
        engine._available = True

        # 1. Fim natural de episodio VOD -> eof_reached=True, stop_reason='eof'
        engine.play("http://s.test/ep1.mp4", is_live=False)
        st0 = engine.get_playback_state()
        assert st0["eof_reached"] is False
        assert st0["stop_reason"] == ""
        sid1 = st0["session_id"]

        engine._handle_end_file("eof", "", session_id=sid1)
        st_eof = engine.get_playback_state()
        assert st_eof["eof_reached"] is True
        assert st_eof["stop_reason"] == "eof"

        # 2. Seek reseta eof_reached para False
        with engine._state_lock:
            engine._seekable = True
            engine._current_duration = 120.0
        engine.seek(30.0)
        st_seek = engine.get_playback_state()
        assert st_seek["eof_reached"] is False
        assert st_seek["stop_reason"] == ""

        # 3. Novo play() reseta eof_reached e stop() marca stop_reason='stop' com eof_reached=False
        engine.play("http://s.test/ep2.mp4", is_live=False)
        engine.stop()
        st_stop = engine.get_playback_state()
        assert st_stop["eof_reached"] is False
        assert st_stop["stop_reason"] == "stop"

        # 4. Erro de rede -> eof_reached=False, stop_reason='error'
        engine.play("http://s.test/ep3.mp4", is_live=False)
        sid3 = engine.get_playback_state()["session_id"]
        engine._handle_end_file("error", "http 500", session_id=sid3)
        st_err = engine.get_playback_state()
        assert st_err["eof_reached"] is False
        assert st_err["stop_reason"] == "error"

        # 5. Canal ao vivo com EOF -> NAO marca eof_reached (tenta reconectar/erro)
        engine.play("http://s.test/live.ts", is_live=True)
        sid4 = engine.get_playback_state()["session_id"]
        engine._handle_end_file("eof", "", session_id=sid4)
        st_live = engine.get_playback_state()
        assert st_live["eof_reached"] is False
    finally:
        engine.shutdown()


def test_frontend_next_episode_card_countdown_cancel_and_series_only_contracts() -> None:
    html = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    player_js = (PROJECT_ROOT / "web" / "js" / "player.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # HTML do cartao no player
    assert 'id="next-episode-card"' in html
    assert 'id="next-ep-badge"' in html
    assert 'id="next-ep-play-btn"' in html
    assert 'id="next-ep-cancel-btn"' in html
    assert "Reproduzir agora" in html
    assert "Cancelar" in html

    # Logica de contagem regressiva, cancelamento e filtro exclusivo de series
    assert "NEXT_EPISODE_COUNTDOWN_SECS = 5" in player_js
    assert 'media_type === "series"' in player_js
    assert "get_next_series_episode" in player_js
    assert "startNextEpisodeCountdown" in player_js
    assert "cancelNextEpisodeCountdown" in player_js
    assert "playNextEpisodeNow" in player_js
    assert "Você chegou ao último episódio desta série." in player_js
    assert "st.eof_reached === true" in player_js

    # CSS do cartao
    assert ".next-episode-card" in css
    assert ".next-ep-badge" in css
    assert ".next-ep-code" in css
