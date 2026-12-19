"""Testes automatizados da Etapa C — Seek relativo, duracao confiavel, sincronizacao e tipos de midia."""

from __future__ import annotations

import math
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.playback_service import PlaybackEngine
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _FakeMpvPlayer:
    """Stub leve de MPV para testar C1-C4 de forma determinista."""

    def __init__(self, *, slow_seek_secs: float = 0.0) -> None:
        self.seeks: list[tuple[float, str]] = []
        self.plays: list[str] = []
        self.stops: int = 0
        self.pause = False
        self.mute = False
        self.volume = 80
        self.aid: Any = "auto"
        self.sid: Any = "no"
        self.panscan = 0.0
        self.props: dict[str, Any] = {}
        self.slow_seek_secs = slow_seek_secs
        self.seek_gate: threading.Event | None = None

    def __setitem__(self, key: str, value: Any) -> None:
        self.props[key] = value

    def __getitem__(self, key: str) -> Any:
        return self.props.get(key)

    def play(self, url: str) -> None:
        self.plays.append(url)

    def stop(self) -> None:
        self.stops += 1

    def seek(self, target: float, reference: str = "absolute") -> None:
        if self.seek_gate is not None:
            self.seek_gate.wait(timeout=2.0)
        if self.slow_seek_secs > 0:
            time.sleep(self.slow_seek_secs)
        self.seeks.append((float(target), reference))

    def terminate(self) -> None:
        pass


def _make_stub_engine(tmp_path: Path, *, slow_seek_secs: float = 0.0) -> tuple[PlaybackEngine, _FakeMpvPlayer]:
    engine = PlaybackEngine(
        headless=True,
        timeshift_cache_dir=tmp_path / "ts",
        timeshift_enabled=True,
        use_async_queue=True,
    )
    if engine._mpv is not None:
        try:
            engine._mpv.terminate()
        except Exception:
            pass
    fake = _FakeMpvPlayer(slow_seek_secs=slow_seek_secs)
    engine._mpv = fake
    engine._available = True
    return engine, fake


def test_c1_seek_relative_clamping_and_boundaries(tmp_path: Path) -> None:
    """C1: seek_relative (-10s / +10s) respeita inicio (0.0) e fim da midia (duracao)."""
    engine, fake = _make_stub_engine(tmp_path)
    try:
        engine.play("http://cdn.local/movie.mp4", is_live=False)
        assert engine.flush_commands(timeout=2.0)
        with engine._state_lock:
            engine._current_duration = 120.0
            engine._current_position = 6.0
            engine._seekable = True

        # -10s a partir de 6s -> clamp para 0.0
        target_start = engine.seek_relative(-10.0)
        assert target_start == 0.0
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks[-1] == (0.0, "absolute")

        # +10s a partir de 0s -> 10.0
        target_fwd = engine.seek_relative(10.0)
        assert target_fwd == 10.0
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks[-1] == (10.0, "absolute")

        # +10s perto do fim (115s de 120s) -> clamp para 120.0
        with engine._state_lock:
            engine._current_position = 115.0
        target_end = engine.seek_relative(10.0)
        assert target_end == 120.0
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks[-1] == (120.0, "absolute")

        # NaN / Inf ignorados com seguranca
        assert engine.seek_relative(float("nan")) is None
        assert engine.seek_relative(float("inf")) is None
    finally:
        engine.shutdown()


def test_c1_seek_relative_blocked_when_not_seekable_and_timeshift_bounds(tmp_path: Path) -> None:
    """C1: bloqueia seek em canal ao vivo nao seekable e respeita janela de buffer Timeshift."""
    engine, fake = _make_stub_engine(tmp_path)
    try:
        # 1. Canal ao vivo sem Timeshift (bloqueado)
        engine.configure_timeshift(enabled=False)
        engine.play("http://iptv.local/live/1.ts", is_live=True)
        assert engine.flush_commands(timeout=2.0)
        with engine._state_lock:
            engine._seekable = False
            engine._timeshift_start = 0.0
            engine._timeshift_end = 0.0
            engine._current_position = 30.0
        assert engine.seek_relative(-10.0) is None
        assert engine.seek_relative(10.0) is None
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks == []

        # 2. Canal ao vivo COM Timeshift ativo (janela [100s, 180s])
        engine.configure_timeshift(enabled=True)
        engine.play("http://iptv.local/live/2.ts", is_live=True)
        assert engine.flush_commands(timeout=2.0)
        with engine._state_lock:
            engine._seekable = True
            engine._timeshift_start = 100.0
            engine._timeshift_end = 180.0
            engine._current_position = 105.0

        # -10s a partir de 105s -> clamp no inicio da janela (100.0)
        assert engine.seek_relative(-10.0) == 100.0
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks[-1] == (100.0, "absolute")

        # +10s a partir de 175s -> clamp na ponta ao vivo (180.0)
        with engine._state_lock:
            engine._current_position = 175.0
        assert engine.seek_relative(10.0) == 180.0
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks[-1] == (180.0, "absolute")
    finally:
        engine.shutdown()


def test_c1_seek_relative_coalesced_and_stale_session_dropped(tmp_path: Path) -> None:
    """C1: rajadas de seek_relative sao coalescidas e descartadas ao trocar de midia (session_id)."""
    engine, fake = _make_stub_engine(tmp_path)
    try:
        engine.play("http://cdn.local/movie1.mp4", is_live=False)
        assert engine.flush_commands(timeout=2.0)
        with engine._state_lock:
            engine._current_duration = 500.0
            engine._current_position = 100.0
            engine._seekable = True

        gate = threading.Event()
        fake.seek_gate = gate
        # Primeiro seek entra em execucao e pausa no gate; os seguintes coalescem
        engine.seek_relative(10.0)   # 110
        time.sleep(0.03)
        engine.seek_relative(10.0)   # 120
        engine.seek_relative(10.0)   # 130
        engine.seek_relative(-10.0)  # 120
        engine.seek_relative(10.0)   # 130
        gate.set()
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks[-1] == (130.0, "absolute")
        assert engine.coalesced_commands >= 3

        # Agora troca de midia durante seek pendente -> seek antigo deve ser descartado
        fake.seeks.clear()
        gate2 = threading.Event()
        fake.seek_gate = gate2
        engine.seek_relative(10.0)  # em execucao na sessao antiga
        time.sleep(0.03)
        engine.seek_relative(10.0)  # pendente na sessao antiga -> sera descartado!
        engine.play("http://cdn.local/movie2.mp4", is_live=False)
        gate2.set()
        assert engine.flush_commands(timeout=2.0)
        assert engine.dropped_stale_commands >= 1
        assert fake.plays[-1] == "http://cdn.local/movie2.mp4"
    finally:
        engine.shutdown()


def _make_bridge_env(tmp_path: Path) -> tuple[ApiBridge, Database, MediaService, MediaRepository]:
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
    return bridge, db, ms, mr


def test_c1_api_bridge_seek_relative(tmp_path: Path) -> None:
    """C1: ApiBridge.seek_relative expoe resultado estruturado sem erros."""
    bridge, db, _ms, _mr = _make_bridge_env(tmp_path)
    try:
        fake = _FakeMpvPlayer()
        assert bridge.engine is not None
        if bridge.engine._mpv is not None:
            bridge.engine._mpv.terminate()
        bridge.engine._mpv = fake
        bridge.engine._available = True

        bridge.engine.play("http://cdn.local/vod.mp4", is_live=False)
        assert bridge.engine.flush_commands(timeout=2.0)
        with bridge.engine._state_lock:
            bridge.engine._current_duration = 200.0
            bridge.engine._current_position = 50.0
            bridge.engine._seekable = True

        res = bridge.seek_relative(-10)
        assert res["ok"] is True
        assert res["seekable"] is True
        assert res["position"] == 40.0

        res2 = bridge.seek_relative(10)
        assert res2["ok"] is True
        assert res2["position"] == 50.0
    finally:
        bridge.shutdown()
        db.close()


def test_c2_reliable_duration_time_remaining_fallback_and_sanitization(tmp_path: Path) -> None:
    """C2: trata None/NaN/Inf/negativos, calcula duracao via time-remaining e zera ao trocar midia."""
    engine, _fake = _make_stub_engine(tmp_path)
    try:
        engine.play("http://cdn.local/vod_no_header_dur.mp4", is_live=False)
        assert engine.flush_commands(timeout=2.0)

        # Valores invalidos nao poluem duracao nem posicao
        engine._on_duration("duration", float("nan"))
        engine._on_duration("duration", float("inf"))
        engine._on_duration("duration", -45.0)
        engine._on_time_pos("time-pos", float("nan"))
        engine._on_time_pos("time-pos", -3.0)
        snap = engine.get_cached_state()
        assert snap["duration"] == 0.0
        assert snap["position"] == 0.0
        assert snap["seekable"] is False

        # Fallback confiavel: duration ausente (None), mas seekable=True e time-remaining > 0
        engine._on_seekable("seekable", True)
        engine._on_time_pos("time-pos", 40.0)
        engine._on_time_remaining("time-remaining", 260.0)
        snap2 = engine.get_cached_state()
        assert snap2["seekable"] is True
        assert snap2["duration"] == pytest.approx(300.0)
        assert snap2["time_remaining"] == pytest.approx(260.0)
        assert engine.current_duration == pytest.approx(300.0)

        # Quando duration real chega, prevalece sobre o fallback
        engine._on_duration("duration", 305.5)
        snap3 = engine.get_cached_state()
        assert snap3["duration"] == pytest.approx(305.5)

        # Ao iniciar nova midia (play), zera imediatamente duracao/posicao/time_remaining/seekable
        engine.play("http://iptv.local/live/99.ts", is_live=True)
        snap_reset = engine.get_cached_state()
        assert snap_reset["duration"] == 0.0
        assert snap_reset["position"] == 0.0
        assert snap_reset["time_remaining"] is None
        assert snap_reset["seekable"] is False
        assert snap_reset["is_live"] is True
    finally:
        engine.shutdown()


def test_c3_ui_controls_shortcuts_anti_jump_and_zero_emojis() -> None:
    """C3: valida botoes -10s/+10s, icones SVG, atalhos, preview sem seek redundante e protecao anti-salto."""
    html = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    js = (PROJECT_ROOT / "web" / "js" / "player.js").read_text(encoding="utf-8")
    icons_js = (PROJECT_ROOT / "web" / "js" / "icons.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # Botoes -10s / +10s no HTML com icones SVG dedicados
    assert 'id="player-seek-back-btn"' in html
    assert 'id="player-seek-fwd-btn"' in html
    assert 'data-icon="rewind_10"' in html
    assert 'data-icon="forward_10"' in html
    assert "rewind_10:" in icons_js
    assert "forward_10:" in icons_js

    # Estilos coerentes para botoes compactos e slider desabilitado
    assert ".btn-seek-step" in css
    assert ".seek-slider.live-unseekable" in css

    # Atalhos ArrowLeft / ArrowRight ignorando campos de entrada
    assert 'e.key === "ArrowLeft"' in js
    assert 'e.key === "ArrowRight"' in js
    assert "isContentEditable" in js

    # Preview durante input (sem chamar seek na API), confirmacao no change, guarda pos-seek e limpeza segura
    assert 'els.seekSlider.addEventListener("input"' in js
    assert 'els.seekSlider.addEventListener("pointerup"' in js
    assert 'els.seekSlider.addEventListener("blur"' in js
    assert 'els.seekSlider.addEventListener("change"' in js
    assert "seekGuardUntilMs" in js
    assert "seekTargetPos" in js
    assert "clearSeekingState" in js
    assert "window.MirmidownApi.seek_relative" in js

    # Garante que os botoes -10s/+10s nao introduziram emojis Unicode
    for ch in ("⚡", "▶", "⏭", "⏪", "⏩", "⏳", "★", "📺", "🎬"):
        assert ch not in html
        assert ch not in js


def test_c4_media_types_local_vod_hls_live_unseekable_and_timeshift(tmp_path: Path) -> None:
    """C4: valida comportamento coerente para Local, VOD, HLS, Ao Vivo nao seekable e Timeshift ativo."""
    engine, fake = _make_stub_engine(tmp_path)
    try:
        # 1. Arquivo local MP4/MKV
        engine.play(r"C:\Videos\filme.mkv", is_live=False)
        assert engine.flush_commands(timeout=2.0)
        engine._on_seekable("seekable", True)
        engine._on_duration("duration", 5400.0)
        engine._on_time_pos("time-pos", 100.0)
        snap_local = engine.get_cached_state()
        assert snap_local["media_kind"] == "local"
        assert snap_local["seekable"] is True
        assert snap_local["duration"] == pytest.approx(5400.0)
        assert engine.seek_relative(10.0) == pytest.approx(110.0)

        # 2. VOD IPTV com fallback time-remaining
        engine.play("http://cdn.provider.local/movie/123.mp4", is_live=False)
        assert engine.flush_commands(timeout=2.0)
        engine._on_seekable("seekable", True)
        engine._on_duration("duration", None)
        engine._on_time_pos("time-pos", 50.0)
        engine._on_time_remaining("time-remaining", 1950.0)
        snap_vod = engine.get_cached_state()
        assert snap_vod["media_kind"] == "vod"
        assert snap_vod["seekable"] is True
        assert snap_vod["duration"] == pytest.approx(2000.0)
        assert engine.seek_relative(-10.0) == pytest.approx(40.0)

        # 3a. Stream HLS (.m3u8) VOD seekable com duracao reportada pelo demuxer
        engine.play("http://hls.provider.local/vod/index.m3u8?token=abc", is_live=False)
        assert engine.flush_commands(timeout=2.0)
        engine._on_seekable("seekable", True)
        engine._on_duration("duration", 1800.0)
        engine._on_time_pos("time-pos", 300.0)
        snap_hls_vod = engine.get_cached_state()
        assert snap_hls_vod["media_kind"] == "hls"
        assert snap_hls_vod["seekable"] is True
        assert engine.seek_relative(10.0) == pytest.approx(310.0)

        # 3b. Stream HLS (.m3u8) nao seekable -> bloqueia seek
        fake.seeks.clear()
        engine.play("http://hls.provider.local/live/stream.m3u8", is_live=False)
        assert engine.flush_commands(timeout=2.0)
        engine._on_seekable("seekable", False)
        snap_hls_no = engine.get_cached_state()
        assert snap_hls_no["media_kind"] == "hls"
        assert snap_hls_no["seekable"] is False
        assert engine.seek_relative(-10.0) is None
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks == []

        # 4. Canal ao vivo nao seekable (Timeshift desabilitado) -> bloqueia seek e seek_live_edge
        fake.seeks.clear()
        engine.configure_timeshift(enabled=False)
        engine.play("http://iptv.provider.local/live/user/pass/101.ts", is_live=True)
        assert engine.flush_commands(timeout=2.0)
        engine._on_seekable("seekable", False)
        engine._on_time_pos("time-pos", 45.0)
        snap_live_no = engine.get_cached_state()
        assert snap_live_no["media_kind"] == "live"
        assert snap_live_no["is_live"] is True
        assert snap_live_no["timeshift_enabled"] is False
        assert snap_live_no["seekable"] is False
        assert engine.seek_relative(-10.0) is None
        engine.seek(20.0)
        engine.seek_live_edge()
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks == []

        # 5. Canal ao vivo COM Timeshift ativo (janela [60s, 140s]) -> habilita -10s/+10s e retorno ao vivo
        # Inclusive quando protocolo HTTP .ts reporta seekable=False mas demuxer-cache-state confirma seekable-ranges
        engine.configure_timeshift(enabled=True)
        engine.play("http://iptv.provider.local/live/user/pass/102.ts", is_live=True)
        assert engine.flush_commands(timeout=2.0)
        engine._on_seekable("seekable", False)
        engine._on_demuxer_cache_state("demuxer-cache-state", {"seekable-ranges": [{"start": 60.0, "end": 140.0}]})
        engine._on_time_pos("time-pos", 130.0)
        snap_ts = engine.get_cached_state()
        assert snap_ts["is_live"] is True
        assert snap_ts["timeshift_enabled"] is True
        assert snap_ts["seekable"] is True
        assert engine.seek_relative(-10.0) == pytest.approx(120.0)
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks[-1][0] == pytest.approx(120.0)
        engine.seek_live_edge()
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks[-1][0] == pytest.approx(139.0)
    finally:
        engine.shutdown()


def test_c4_history_persistence_during_seek_and_clean_shutdown_zero_orphans(tmp_path: Path) -> None:
    """C4: garante persistencia de historico apos seek, troca rapida e shutdown limpo sem threads orfas."""
    from app.models.entities import MediaItem, MediaType

    bridge, db, ms, mr = _make_bridge_env(tmp_path)
    try:
        created = bridge.create_source(
            {
                "name": "Fonte C",
                "source_type": "xtream",
                "url_or_path": "http://iptv.local",
                "username": "u",
                "password": "p",
                "activate": True,
            }
        )
        src_id = created["source"]["id"]
        mr.replace_source_items(
            src_id,
            [
                MediaItem(
                    id=None,
                    source_id=src_id,
                    title="Filme Teste C",
                    media_type=MediaType.MOVIE,
                    category="Acao",
                    stream_url="http://cdn.local/filme_c.mp4",
                )
            ],
        )
        movie_id = bridge.get_movies()[0]["id"]

        assert bridge.engine is not None
        fake = _FakeMpvPlayer()
        if bridge.engine._mpv is not None:
            bridge.engine._mpv.terminate()
        bridge.engine._mpv = fake
        bridge.engine._available = True

        res = bridge.play_item(movie_id)
        assert res["ok"] is True
        assert bridge.engine.flush_commands(timeout=2.0)
        bridge.engine._on_seekable("seekable", True)
        bridge.engine._on_duration("duration", 3600.0)
        bridge.engine._on_time_pos("time-pos", 120.0)
        assert bridge.seek_relative(10)["position"] == pytest.approx(130.0)
        assert bridge.seek_relative(10)["position"] == pytest.approx(140.0)
        bridge.engine._on_time_pos("time-pos", 140.0)

        # Shutdown faz flush completo de historico e encerra todas as threads dedicadas
        bridge.shutdown()
        history = ms.list_history()
        assert len(history) >= 1
        assert history[0].title == "Filme Teste C"
        assert history[0].position_seconds == pytest.approx(140.0)
        assert history[0].duration_seconds == pytest.approx(3600.0)

        alive_names = [t.name for t in threading.enumerate() if t.is_alive() and t.name.startswith("mirmidown2-")]
        assert alive_names == []
    finally:
        bridge.shutdown()
        db.close()
