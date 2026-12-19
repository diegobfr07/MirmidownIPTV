"""Testes obrigatorios da Etapa B — Concorrencia interna do PlaybackEngine e persistencia assincrona:
1. Estresse concorrente: eventos simulados do mpv x leituras simultaneas de get_cached_state()
2. Persistencia de historico SQLite estritamente fora da thread de eventos do mpv
3. Encerramento com fila pendente garantindo flush completo no SQLite sem perda de progresso
4. Rajada de alteracoes de volume e seek: debounce SQLite + coalescencia preservando valor final
5. Troca rapida de canais durante limpeza de Timeshift (sem apagar sessao ativa nem bloquear com sleep)
6. Sequencias rapidas de play/pause/seek/stop/troca de canal com descarte de comandos obsoletos
7. Fechamento limpo durante reproducao ativa
8. Ausencia de deadlocks e ausencia de threads orfas apos shutdown()
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.models.entities import MediaItem, MediaType
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.playback_service import PlaybackEngine
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _ControllableMpvStub:
    """Stub de libmpv com atraso opcional para testar fila serializada, coalescencia e stale-drop."""

    def __init__(self, *, step_delay: float = 0.0) -> None:
        self.step_delay = step_delay
        self.props: dict[str, Any] = {}
        self.played_urls: list[str] = []
        self.seeks: list[float] = []
        self.volumes: list[int] = []
        self.pauses: list[bool] = []
        self.stops: int = 0
        self.aids: list[Any] = []
        self.sids: list[Any] = []
        self._lock = threading.Lock()
        self._active_calls = 0
        self.max_concurrent_calls = 0

    def _enter(self) -> None:
        with self._lock:
            self._active_calls += 1
            if self._active_calls > self.max_concurrent_calls:
                self.max_concurrent_calls = self._active_calls
        if self.step_delay > 0:
            time.sleep(self.step_delay)

    def _exit(self) -> None:
        with self._lock:
            self._active_calls -= 1

    def __setitem__(self, key: str, value: Any) -> None:
        self.props[key] = value

    def play(self, url: str) -> None:
        self._enter()
        try:
            self.played_urls.append(url)
        finally:
            self._exit()

    def stop(self) -> None:
        self._enter()
        try:
            self.stops += 1
        finally:
            self._exit()

    def seek(self, target: float, reference: str = "absolute") -> None:
        self._enter()
        try:
            self.seeks.append(float(target))
        finally:
            self._exit()

    @property
    def pause(self) -> bool:
        return bool(self.props.get("pause", False))

    @pause.setter
    def pause(self, val: bool) -> None:
        self._enter()
        try:
            self.props["pause"] = bool(val)
            self.pauses.append(bool(val))
        finally:
            self._exit()

    @property
    def volume(self) -> int:
        return int(self.props.get("volume", 80))

    @volume.setter
    def volume(self, val: int) -> None:
        self._enter()
        try:
            self.props["volume"] = int(val)
            self.volumes.append(int(val))
        finally:
            self._exit()

    @property
    def mute(self) -> bool:
        return bool(self.props.get("mute", False))

    @mute.setter
    def mute(self, val: bool) -> None:
        self.props["mute"] = bool(val)

    @property
    def aid(self) -> Any:
        return self.props.get("aid", "auto")

    @aid.setter
    def aid(self, val: Any) -> None:
        self._enter()
        try:
            self.props["aid"] = val
            self.aids.append(val)
        finally:
            self._exit()

    @property
    def sid(self) -> Any:
        return self.props.get("sid", "no")

    @sid.setter
    def sid(self, val: Any) -> None:
        self._enter()
        try:
            self.props["sid"] = val
            self.sids.append(val)
        finally:
            self._exit()

    def terminate(self) -> None:
        pass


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


def test_b1_concurrent_mpv_events_and_cached_state_reads(tmp_path: Path) -> None:
    engine = PlaybackEngine(
        timeshift_cache_dir=tmp_path / "ts",
        headless=True,
        use_async_queue=True,
    )
    stub = _ControllableMpvStub()
    engine._mpv = stub  # type: ignore[assignment]
    engine._available = True

    errors: list[BaseException] = []
    stop_flag = threading.Event()

    def writer_events() -> None:
        try:
            for i in range(400):
                engine._on_time_pos("time-pos", float(i) * 0.5)
                engine._on_duration("duration", 3600.0)
                engine._on_core_idle("core-idle", (i % 7) == 0)
                engine._on_track_list(
                    "track-list",
                    [
                        {"id": 1, "type": "audio", "lang": "por", "title": f"PT-{i}", "selected": i % 2 == 0},
                        {"id": 2, "type": "audio", "lang": "eng", "title": "EN", "selected": i % 2 == 1},
                        {"id": 1, "type": "sub", "lang": "por", "title": "Sub", "selected": False},
                    ],
                )
        except BaseException as exc:
            errors.append(exc)
        finally:
            stop_flag.set()

    def reader_loop() -> None:
        try:
            while not stop_flag.is_set():
                snap = engine.get_cached_state()
                # Verifica copia segura/mutacao local nao corrompe estado interno
                snap["tracks"].clear()
                assert isinstance(snap["position"], float)
                assert isinstance(snap["volume"], int)
        except BaseException as exc:
            errors.append(exc)

    try:
        engine.play("http://demo.local/movie.mp4", is_live=False)
        readers = [threading.Thread(target=reader_loop) for _ in range(4)]
        writer = threading.Thread(target=writer_events)
        for r in readers:
            r.start()
        writer.start()
        writer.join(timeout=5.0)
        for r in readers:
            r.join(timeout=5.0)
        assert not errors, f"Erros de concorrencia: {errors}"
        assert len(engine.get_cached_state()["tracks"]) == 3
    finally:
        engine.shutdown()


def test_b2_history_sqlite_runs_off_mpv_event_thread_and_flushes_on_shutdown(tmp_path: Path) -> None:
    bridge, db, ms, mr = _make_bridge_env(tmp_path)
    recorded_threads: list[str] = []
    orig_record = ms.record_playback

    def spy_record(item: MediaItem, *, position_seconds: float, duration_seconds: float) -> None:
        recorded_threads.append(threading.current_thread().name)
        orig_record(item, position_seconds=position_seconds, duration_seconds=duration_seconds)

    ms.record_playback = spy_record  # type: ignore[method-assign]

    try:
        created = bridge.create_source(
            {
                "name": "Fonte B2",
                "source_type": "xtream",
                "url_or_path": "http://b2.local:8080",
                "username": "u",
                "password": "p",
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
                    title="Filme B2",
                    media_type=MediaType.MOVIE,
                    category="Filmes",
                    stream_url="http://b2.local/movie/u/***/1.mp4",
                )
            ],
        )
        movie_id = bridge.get_movies()[0]["id"]
        assert bridge.engine is not None
        bridge.engine._mpv = _ControllableMpvStub()  # type: ignore[assignment]

        bridge.play_item(movie_id)
        recorded_threads.clear()

        # Simula evento disparado a partir da thread interna simulada do mpv
        bridge._last_history_save = 0.0
        mpv_evt_done = threading.Event()

        def fake_mpv_event_thread() -> None:
            bridge.engine._on_duration("duration", 7200.0)
            bridge.engine._on_time_pos("time-pos", 345.0)
            mpv_evt_done.set()

        t_mpv = threading.Thread(target=fake_mpv_event_thread, name="fake-mpv-event-thread")
        t_mpv.start()
        t_mpv.join(timeout=2.0)
        assert mpv_evt_done.is_set()

        # Atualiza para posicao final mais recente logo antes de encerrar durante reproducao ativa
        bridge.engine._on_time_pos("time-pos", 912.5)
        bridge.shutdown()

        # Garante que nenhuma gravacao de _on_playback_position ocorreu na thread fake-mpv-event-thread
        assert recorded_threads, "Esperava persistencia de historico"
        assert "fake-mpv-event-thread" not in recorded_threads
        assert all(name == "mirmidown2-history-writer" for name in recorded_threads)

        # Verifica no SQLite que o ultimo progresso (912.5s) foi gravado no flush do shutdown
        hist = ms.list_history(source_id=sid)
        assert len(hist) == 1
        assert abs(hist[0].position_seconds - 912.5) < 0.5
        assert abs(hist[0].duration_seconds - 7200.0) < 0.5
    finally:
        bridge.shutdown()
        db.close()


def test_b3_volume_debounce_sqlite_and_seek_volume_coalescing(tmp_path: Path) -> None:
    bridge, db, ms, _mr = _make_bridge_env(tmp_path)
    bridge._volume_debounce_secs = 0.2
    sql_writes: list[tuple[str, str]] = []
    orig_set_setting = ms.set_setting

    def spy_set_setting(key: str, value: str) -> None:
        sql_writes.append((key, value))
        orig_set_setting(key, value)

    ms.set_setting = spy_set_setting  # type: ignore[method-assign]

    # Ativa fila assincrona real com stub lento para validar coalescencia na fila do libmpv
    assert bridge.engine is not None
    stub = _ControllableMpvStub(step_delay=0.015)
    bridge.engine._mpv = stub  # type: ignore[assignment]
    bridge.engine._use_async_queue = True

    try:
        # 40 alteracoes rapidas de volume (simulando arraste de slider)
        for v in range(10, 90, 2):
            bridge.set_volume(v)
        bridge.set_volume(73)

        # Nenhuma gravacao SQLite imediata durante a rajada; audio recebe valor final 73 coalescido
        assert len([k for k, _ in sql_writes if k == "volume"]) == 0
        assert bridge.engine.flush_commands(timeout=3.0) is True
        assert stub.volumes[-1] == 73
        assert len(stub.volumes) < 25  # Coalescido significativamente (41 chamadas -> poucos comandos)
        assert bridge.engine.coalesced_commands > 0

        # Aguarda janela de debounce (200ms) -> exatamente 1 gravacao SQLite com o valor final 73
        time.sleep(0.35)
        vol_writes = [val for k, val in sql_writes if k == "volume"]
        assert vol_writes == ["73"]
        assert ms.get_all_settings()["volume"] == "73"

        # Rajada de seeks tambem coalesce preservando apenas o destino final
        for sec in (10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 125.0):
            bridge.seek(sec)
        assert bridge.engine.flush_commands(timeout=3.0) is True
        assert stub.seeks[-1] == 125.0
        assert len(stub.seeks) < 8
    finally:
        bridge.shutdown()
        db.close()


def test_b4_b5_rapid_channel_switch_timeshift_safety_stale_drop_and_zero_orphan_threads(tmp_path: Path) -> None:
    ts_dir = tmp_path / "timeshift_cache"
    ts_dir.mkdir(parents=True, exist_ok=True)
    # Cria pasta antiga obsoleta simulando sessao anterior
    stale_dir = ts_dir / "live_old_stale_001"
    stale_dir.mkdir()
    (stale_dir / "chunk.tmp").write_bytes(b"old")

    engine = PlaybackEngine(
        timeshift_cache_dir=ts_dir,
        timeshift_enabled=True,
        headless=True,
        use_async_queue=True,
    )
    stub = _ControllableMpvStub(step_delay=0.025)
    engine._mpv = stub  # type: ignore[assignment]
    engine._available = True

    try:
        # Troca rapida de 5 canais ao vivo + comandos intermediarios obsoletos (pause/seek/aid)
        t0 = time.perf_counter()
        for ch in range(1, 6):
            engine.play(f"http://live.local/ch{ch}.ts", is_live=True)
            if ch < 5:
                engine.toggle_pause()
                engine.seek(float(ch * 10))
                engine.set_audio_track(ch)
        api_ms = (time.perf_counter() - t0) * 1000.0
        # Zero time.sleep bloqueante nas threads da API
        assert api_ms < 250.0, f"Troca rapida bloqueou a API por {api_ms:.1f}ms"

        assert engine.flush_commands(timeout=5.0) is True
        assert engine.flush_timeshift_cleanup(timeout=3.0) is True

        # Zero execucoes simultaneas conflitantes no stub (fila estritamente serializada)
        assert stub.max_concurrent_calls == 1
        # Ultimo canal sempre vence e comandos obsoletos das sessoes 1..4 foram descartados
        assert stub.played_urls[-1] == "http://live.local/ch5.ts"
        assert engine.dropped_stale_commands > 0

        # Pasta obsoleta antiga foi removida, mas a pasta da sessao ativa (ch5) permanece intacta!
        active_dir = engine.active_timeshift_session_dir
        assert active_dir is not None and active_dir.exists()
        assert not stale_dir.exists()

        # Sequencia rapida play -> pause -> stop -> shutdown durante reproducao ativa
        engine.play("http://live.local/ch6.ts", is_live=True)
        engine.toggle_pause()
        engine.stop()
        assert engine.flush_commands(timeout=3.0) is True
        assert engine.state == "stopped"
    finally:
        engine.shutdown()

    # Verifica ausencia de threads orfas do engine apos shutdown()
    alive_names = [t.name for t in threading.enumerate() if t.is_alive()]
    assert not any(n in alive_names for n in ("mirmidown2-mpv-cmd", "mirmidown2-ts-cleaner")), (
        f"Threads orfas encontradas apos shutdown: {alive_names}"
    )
