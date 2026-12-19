"""Testes da Etapa E — Micro-patch de pre-promocao:
E1. Seek pelo slider no Timeshift quando protocolo HTTP reporta seekable=False mas demuxer-cache-state e valido.
E2. Protecao de eventos end-file tardios por session_id (nao interrompem nova sessao).
E3. Protecao concorrente de _recent_mpv_errors sob _state_lock (sem RuntimeError nem deadlock).
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from app.services.playback_service import PlaybackEngine


class _FakeMpv:
    def __init__(self) -> None:
        self.plays: list[str] = []
        self.seeks: list[tuple[float, str]] = []
        self.stops: int = 0
        self.pause = False
        self.props: dict[str, Any] = {}

    def __setitem__(self, key: str, value: Any) -> None:
        self.props[key] = value

    def __getitem__(self, key: str) -> Any:
        return self.props.get(key)

    def play(self, url: str) -> None:
        self.plays.append(url)

    def stop(self) -> None:
        self.stops += 1

    def seek(self, target: float, reference: str = "absolute") -> None:
        self.seeks.append((float(target), reference))

    def terminate(self) -> None:
        pass


def _make_engine(tmp_path: Path) -> tuple[PlaybackEngine, _FakeMpv]:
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
    fake = _FakeMpv()
    engine._mpv = fake
    engine._available = True
    return engine, fake


def test_e1_timeshift_slider_seek_allowed_when_demuxer_seekable_and_blocked_without_timeshift(tmp_path: Path) -> None:
    """E1: seek_timeshift() funciona com _seekable=False + demuxer-cache-state valido e bloqueia se timeshift_enabled=False."""
    engine, fake = _make_engine(tmp_path)
    try:
        # 1. Stream MPEG-TS ao vivo com Timeshift habilitado e demuxer-cache-state valido [100s, 220s]
        engine.configure_timeshift(enabled=True)
        engine.play("http://iptv.local/live/user/pass/1001.ts", is_live=True)
        assert engine.flush_commands(timeout=2.0)

        engine._on_seekable("seekable", False)
        engine._on_demuxer_cache_state("demuxer-cache-state", {"seekable-ranges": [{"start": 100.0, "end": 220.0}]})
        engine._on_time_pos("time-pos", 215.0)

        snap = engine.get_cached_state()
        assert snap["is_live"] is True
        assert snap["mpv_seekable"] is False
        assert snap["seekable"] is True

        # Seek pelo slider no meio do buffer (150s) deve chegar ao libmpv
        engine.seek_timeshift(150.0)
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks[-1] == (150.0, "absolute")
        assert engine.current_position == pytest.approx(150.0)

        # Clamping estrito nos limites da janela [100s, 220s]
        engine.seek_timeshift(20.0)
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks[-1] == (100.0, "absolute")

        engine.seek_timeshift(999.0)
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks[-1] == (220.0, "absolute")

        # 2. Mesmo cenario com timeshift_enabled=False -> bloqueio total preservado
        fake.seeks.clear()
        engine.configure_timeshift(enabled=False)
        engine.play("http://iptv.local/live/user/pass/1002.ts", is_live=True)
        assert engine.flush_commands(timeout=2.0)

        engine._on_seekable("seekable", False)
        engine._on_demuxer_cache_state("demuxer-cache-state", {"seekable-ranges": [{"start": 100.0, "end": 220.0}]})
        engine._on_time_pos("time-pos", 215.0)

        assert engine.get_cached_state()["seekable"] is False
        engine.seek_timeshift(150.0)
        engine.seek(150.0)
        assert engine.seek_relative(-10.0) is None
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks == []

        # 3. VOD nao seekable (_seekable=False) continua bloqueado em seek()
        engine.play("http://iptv.local/vod/nonseek.mp4", is_live=False)
        assert engine.flush_commands(timeout=2.0)
        engine._on_seekable("seekable", False)
        engine.seek(45.0)
        assert engine.flush_commands(timeout=2.0)
        assert fake.seeks == []
    finally:
        engine.shutdown()


def test_e2_stale_end_file_event_does_not_affect_new_session_and_active_session_preserved(tmp_path: Path) -> None:
    """E2: evento end-file tardio da sessao A e ignorado apos inicio da sessao B; sessao ativa segue normal."""
    engine, _fake = _make_engine(tmp_path)
    reconnect_events: list[tuple[int, int]] = []
    error_events: list[str] = []
    ended_events: list[bool] = []
    engine.reconnecting.connect(lambda att, mx: reconnect_events.append((att, mx)))
    engine.error_occurred.connect(lambda msg: error_events.append(msg))
    engine.playback_ended.connect(lambda: ended_events.append(True))

    try:
        # 1. Sessao A em reproducao
        engine.play("http://iptv.local/live/session_a.ts", is_live=True)
        assert engine.flush_commands(timeout=2.0)
        engine._on_playback_restart(None)
        engine._on_time_pos("time-pos", 12.0)
        sid_a = engine.get_cached_state()["session_id"]
        assert engine.state == "playing"

        # 2. Captura evento end-file de A (simulando atraso na thread que entrega para _handle_end_file)
        # 3. Sessao B inicia antes do processamento tardio de A
        engine.play("http://iptv.local/vod/session_b.mp4", is_live=False)
        assert engine.flush_commands(timeout=2.0)
        engine._on_playback_restart(None)
        engine._on_duration("duration", 1800.0)
        engine._on_time_pos("time-pos", 45.0)
        sid_b = engine.get_cached_state()["session_id"]
        assert sid_b > sid_a
        assert engine.state == "playing"

        # 4. Processamento tardio de eventos end-file de A (stop, error e eof)
        engine._handle_end_file("stop", "", session_id=sid_a)
        engine._handle_end_file("error", "codigo -13", session_id=sid_a)
        engine._handle_end_file("eof", "", session_id=sid_a)

        # 5. Sessao B permanece 100% intacta e sem reconexao/erro de A
        snap_b = engine.get_cached_state()
        assert snap_b["session_id"] == sid_b
        assert snap_b["state"] == "playing"
        assert snap_b["core_idle"] is False
        assert snap_b["position"] == pytest.approx(45.0)
        assert snap_b["duration"] == pytest.approx(1800.0)
        assert snap_b["error"] == ""
        assert reconnect_events == []
        assert error_events == []
        assert ended_events == []
        assert engine._reconnect_timer is None

        # 6. Evento legitimo da sessao ativa B (eof em VOD) continua funcionando normalmente
        engine._handle_end_file("eof", "", session_id=sid_b)
        assert engine.state == "stopped"
        assert len(ended_events) == 1

        # 7. Erro legitimo em sessao ativa (com max_reconnect=0) emite erro normalmente
        engine.set_max_reconnect_attempts(0)
        engine.play("http://iptv.local/live/fail_c.ts", is_live=True)
        assert engine.flush_commands(timeout=2.0)
        sid_c = engine.get_cached_state()["session_id"]
        engine._handle_end_file("error", "codigo -13", session_id=sid_c)
        assert engine.state == "error"
        assert len(error_events) == 1
    finally:
        engine.shutdown()


def test_e3_recent_mpv_errors_concurrent_append_read_clear_zero_runtime_error(tmp_path: Path) -> None:
    """E3: estresse concorrente entre _on_mpv_log, _handle_end_file, play() e stop() sem RuntimeError nem deadlock."""
    engine, _fake = _make_engine(tmp_path)
    engine.set_max_reconnect_attempts(0)
    errors_caught: list[Exception] = []
    stop_flag = threading.Event()

    def _log_writer(worker_idx: int) -> None:
        try:
            for i in range(600):
                if stop_flag.is_set():
                    break
                engine._on_mpv_log("error", "curl", f"HTTP error 404 w={worker_idx} i={i}")
                engine._on_mpv_log("warn", "stream", f"timeout failed w={worker_idx} i={i}")
        except Exception as exc:
            errors_caught.append(exc)

    def _reader_and_lifecycle() -> None:
        try:
            for i in range(150):
                if stop_flag.is_set():
                    break
                engine.play(f"http://iptv.local/live/{i}.ts", is_live=True)
                sid = engine.get_cached_state()["session_id"]
                engine._handle_end_file("error", "codigo -13", session_id=sid)
                if i % 5 == 0:
                    engine.stop()
        except Exception as exc:
            errors_caught.append(exc)

    try:
        threads = [
            threading.Thread(target=_log_writer, args=(0,), daemon=True),
            threading.Thread(target=_log_writer, args=(1,), daemon=True),
            threading.Thread(target=_reader_and_lifecycle, daemon=True),
            threading.Thread(target=_reader_and_lifecycle, daemon=True),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
            assert not t.is_alive(), "Deadlock detectado durante estresse de _recent_mpv_errors"

        assert errors_caught == [], f"Excecoes concorrentes capturadas: {errors_caught!r}"
        assert engine.flush_commands(timeout=3.0)
    finally:
        stop_flag.set()
        engine.shutdown()
