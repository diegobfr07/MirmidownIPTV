"""Testes do mini painel de controle de downloads (simultaneos + limite de velocidade) e auditoria de vazao."""

from __future__ import annotations

import hashlib
import http.server
import json
import re
import socketserver
import subprocess
import tempfile
import threading
import time
import tracemalloc
from pathlib import Path

import httpx

from app.core.config import (
    ALLOWED_DOWNLOAD_CONCURRENT,
    ALLOWED_DOWNLOAD_SPEED_LIMITS_MBS,
    DEFAULT_DOWNLOAD_MAX_CONCURRENT,
    DEFAULT_DOWNLOAD_SPEED_LIMIT_MBS,
    AppPaths,
)
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.models.entities import MediaItem, MediaType
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import CHUNK_SIZE_BYTES, DB_PROGRESS_FLUSH_INTERVAL_SECS, DownloadService
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache


def _make_bridge(tmp_path: Path, transport: httpx.BaseTransport | None = None) -> tuple[Database, ApiBridge]:
    db_path = tmp_path / "dl_ctrl.db"
    db = Database(db_path)
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    sm = SourceManager(srepo, mrepo, MemoryCredentialStore(), http_transport=transport)
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo, http_transport=transport)
    dl_dir = tmp_path / "downloads"
    ds.set_downloads_dir(dl_dir)
    ic = ImageCache(tmp_path / "img_cache", http_transport=transport)
    project_root = Path(__file__).resolve().parents[1]
    paths = AppPaths(
        project_root=project_root,
        data_dir=tmp_path / "data",
        db_path=db_path,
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
    return db, bridge


def _make_media_item(idx: int, url: str) -> MediaItem:
    return MediaItem(
        id=None,
        source_id=1,
        title=f"Filme Teste {idx} (2025)",
        media_type=MediaType.MOVIE,
        category="Filmes",
        stream_url=url,
    )


def test_download_settings_defaults_validation_and_persistence_across_restart(tmp_path: Path) -> None:
    assert DEFAULT_DOWNLOAD_MAX_CONCURRENT == 0
    assert DEFAULT_DOWNLOAD_SPEED_LIMIT_MBS == 0
    assert CHUNK_SIZE_BYTES >= 512 * 1024
    assert DB_PROGRESS_FLUSH_INTERVAL_SECS >= 0.35

    db1, bridge1 = _make_bridge(tmp_path)
    try:
        # 1. Padroes iniciais: 0 (Ilimitado) para simultaneos e 0 (Ilimitado) para velocidade
        cfg = bridge1.get_download_settings()
        assert cfg == {"ok": True, "max_concurrent": 0, "speed_limit_mbs": 0}

        # 2. Validacao estrita rejeita valores invalidos (1..100 continuo e permitido)
        assert bridge1.save_download_settings(6, 0)["ok"] is False
        assert bridge1.save_download_settings(-1, 0)["ok"] is False
        assert bridge1.save_download_settings(3, -1)["ok"] is False
        assert bridge1.save_download_settings(3, 101)["ok"] is False
        assert bridge1.save_download_settings(3, 110)["ok"] is False
        assert bridge1.save_download_settings(True, 0)["ok"] is False
        assert bridge1.save_download_settings(3, False)["ok"] is False

        # 3. Aceita todos os valores oficiais permitidos (incluindo continuos 1..100 MB/s)
        for mc in ALLOWED_DOWNLOAD_CONCURRENT:
            res = bridge1.save_download_settings(mc, 0)
            assert res == {"ok": True, "max_concurrent": mc, "speed_limit_mbs": 0}
        for sl in (0, 1, 15, 37, 50, 99, 100):
            res = bridge1.save_download_settings(3, sl)
            assert res == {"ok": True, "max_concurrent": 3, "speed_limit_mbs": sl}
        assert list(ALLOWED_DOWNLOAD_SPEED_LIMITS_MBS) == list(range(0, 101))

        # 4. Salva combinacao continua especifica (3 simultaneos + 37 MB/s) para validar persistencia apos reinicio
        saved = bridge1.save_download_settings(3, 37)
        assert saved == {"ok": True, "max_concurrent": 3, "speed_limit_mbs": 37}
    finally:
        bridge1.shutdown()
        db1.close()

    # 5. Reabre novo banco/DownloadService simulando reinicio do aplicativo
    db2, bridge2 = _make_bridge(tmp_path)
    try:
        reloaded = bridge2.get_download_settings()
        assert reloaded == {"ok": True, "max_concurrent": 3, "speed_limit_mbs": 37}
        dl_payload = bridge2.get_downloads()
        assert dl_payload["download_settings"] == {"max_concurrent": 3, "speed_limit_mbs": 37}
    finally:
        bridge2.shutdown()
        db2.close()


def test_dynamic_concurrency_default_3_unlimited_5plus_and_realtime_increase(tmp_path: Path) -> None:
    gate = threading.Event()
    started_lock = threading.Lock()
    started_urls: set[str] = set()
    active_peak = 0
    active_now = 0

    class HeldStream(httpx.SyncByteStream):
        def __init__(self, url: str) -> None:
            self._url = url

        def __iter__(self):
            nonlocal active_now, active_peak
            with started_lock:
                started_urls.add(self._url)
                active_now += 1
                active_peak = max(active_peak, active_now)
            try:
                yield b"A" * 4096
                gate.wait(timeout=8.0)
                yield b"B" * 4096
            finally:
                with started_lock:
                    active_now -= 1

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=HeldStream(str(request.url)),
            headers={"content-length": "8192", "accept-ranges": "bytes"},
        )

    transport = httpx.MockTransport(handler)
    db, bridge = _make_bridge(tmp_path, transport=transport)
    ds = bridge._download_service
    try:
        # 1) Padrao inicial (0 = Ilimitado): enfileira 6 itens -> TODOS os 6 iniciam imediatamente!
        assert bridge.get_download_settings()["max_concurrent"] == 0
        for i in range(1, 7):
            url = f"http://cdn.test/v{i}.mp4"
            ds.enqueue_download(_make_media_item(i, url), url)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with started_lock:
                if len(started_urls) >= 6:
                    break
            time.sleep(0.03)
        with started_lock:
            assert len(started_urls) == 6, f"Esperado 6 simultaneos no padrao Ilimitado, obtido {len(started_urls)}"
            assert active_peak >= 6

        gate.set()
        assert ds.wait_all(timeout_secs=8.0) is True
        assert all(t.status == "completed" for t in ds.list_tasks())

        # 2) Configura limite 3 -> enfileira 5 novos itens -> 3 iniciam e 2 ficam em 'queued'; aumenta para Ilimitado -> todos iniciam
        gate.clear()
        with started_lock:
            started_urls.clear()
        assert bridge.save_download_settings(3, 0)["ok"] is True
        for i in range(10, 15):
            url = f"http://cdn.test/v{i}.mp4"
            ds.enqueue_download(_make_media_item(i, url), url)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with started_lock:
                if len(started_urls) >= 3:
                    break
            time.sleep(0.03)
        time.sleep(0.15)
        with started_lock:
            assert len(started_urls) == 3
        tasks_mid = ds.list_tasks()
        assert sum(1 for t in tasks_mid if t.status == "downloading") == 3
        assert sum(1 for t in tasks_mid if t.status == "queued") == 2

        assert bridge.save_download_settings(0, 0)["ok"] is True
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with started_lock:
                if len(started_urls) >= 5:
                    break
            time.sleep(0.03)
        with started_lock:
            assert len(started_urls) == 5

        gate.set()
        assert ds.wait_all(timeout_secs=8.0) is True
        assert all(t.status == "completed" for t in ds.list_tasks())
    finally:
        gate.set()
        bridge.shutdown()
        db.close()


def test_realtime_increase_from_1_to_3_and_decrease_does_not_abort_running(tmp_path: Path) -> None:
    gate = threading.Event()
    started_lock = threading.Lock()
    started_count = 0

    class HeldStream(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal started_count
            with started_lock:
                started_count += 1
            yield b"X" * 2048
            gate.wait(timeout=8.0)
            yield b"Y" * 2048

    transport = httpx.MockTransport(
        lambda _req: httpx.Response(200, stream=HeldStream(), headers={"content-length": "4096"})
    )
    db, bridge = _make_bridge(tmp_path, transport=transport)
    ds = bridge._download_service
    try:
        assert bridge.save_download_settings(1, 0)["ok"] is True
        for i in range(1, 5):
            url = f"http://cdn.test/seq_{i}.mp4"
            ds.enqueue_download(_make_media_item(i, url), url)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with started_lock:
                if started_count >= 1:
                    break
            time.sleep(0.02)
        time.sleep(0.15)
        with started_lock:
            assert started_count == 1

        # Aumenta de 1 -> 3: libera imediatamente 2 itens que estavam em 'Na fila'
        assert bridge.save_download_settings(3, 0)["ok"] is True
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with started_lock:
                if started_count >= 3:
                    break
            time.sleep(0.02)
        with started_lock:
            assert started_count == 3

        # Reduz de 3 -> 1: NAO aborta os 3 que ja estao em andamento!
        assert bridge.save_download_settings(1, 0)["ok"] is True
        time.sleep(0.15)
        tasks_running = ds.list_tasks()
        assert sum(1 for t in tasks_running if t.status == "downloading") == 3

        gate.set()
        assert ds.wait_all(timeout_secs=8.0) is True
        assert all(t.status == "completed" for t in ds.list_tasks())
    finally:
        gate.set()
        bridge.shutdown()
        db.close()


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_local_stream_server(total_bytes: int):
    block = b"M" * (256 * 1024)

    class StreamHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            size = total_bytes
            if self.path.startswith("/large"):
                size = 20 * 1024 * 1024  # 20 MiB
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            rem = size
            while rem > 0:
                chunk = block if rem >= len(block) else block[:rem]
                try:
                    self.wfile.write(chunk)
                except OSError:
                    break
                rem -= len(chunk)

    srv = _ThreadedHTTPServer(("127.0.0.1", 0), StreamHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def test_unlimited_bypass_vs_10mbs_limit_instant_cancel_and_low_ram_streaming(tmp_path: Path) -> None:
    payload_bytes = 14 * 1024 * 1024  # 14 MiB
    srv, port = _start_local_stream_server(payload_bytes)
    db, bridge = _make_bridge(tmp_path, transport=None)
    ds = bridge._download_service
    try:
        # 1) Modo Ilimitado (0): bypass completo, transferencia local muito rapida
        assert bridge.save_download_settings(3, 0)["ok"] is True
        t0 = time.monotonic()
        url_unlim = f"http://127.0.0.1:{port}/unlimited.mp4"
        ds.enqueue_download(_make_media_item(1, url_unlim), url_unlim)
        assert ds.wait_all(timeout_secs=10.0) is True
        dt_unlim = time.monotonic() - t0
        t1 = ds.list_tasks()[0]
        assert t1.status == "completed"
        assert Path(t1.destination_path).stat().st_size == payload_bytes

        # 2) Modo Limitado (10 MB/s): 14 MiB deve levar ~1.3s (com tolerancia segura >= 0.95s)
        assert bridge.save_download_settings(3, 10)["ok"] is True
        t0_lim = time.monotonic()
        url_lim = f"http://127.0.0.1:{port}/limited10.mp4"
        ds.enqueue_download(_make_media_item(2, url_lim), url_lim)
        assert ds.wait_all(timeout_secs=15.0) is True
        dt_lim = time.monotonic() - t0_lim
        assert dt_lim >= 0.95, f"Esperado throttling em 10 MB/s (>=0.95s para 14 MiB), mas levou {dt_lim:.3f}s"
        assert dt_lim > dt_unlim, f"Modo limitado ({dt_lim:.3f}s) deveria ser mais lento que ilimitado ({dt_unlim:.3f}s)"

        # 3) Cancelamento instantaneo durante throttling (nao trava no token bucket)
        url_cancel = f"http://127.0.0.1:{port}/large_cancel.mp4"
        task_cancel = ds.enqueue_download(_make_media_item(3, url_cancel), url_cancel)
        assert task_cancel.id is not None
        time.sleep(0.15)
        tc0 = time.monotonic()
        ds.cancel_download(task_cancel.id)
        tc_elapsed = time.monotonic() - tc0
        assert tc_elapsed < 1.0, f"Cancelamento demorou demais sob throttling: {tc_elapsed:.3f}s"
        cancelled_task = ds.get_task(task_cancel.id)
        assert cancelled_task is not None and cancelled_task.status == "cancelled"

        # 4) Streaming de arquivo grande (20 MiB) com uso estavel e baixo de RAM (nao acumula arquivo em memoria)
        assert bridge.save_download_settings(3, 0)["ok"] is True
        tracemalloc.start()
        try:
            url_large = f"http://127.0.0.1:{port}/large_ram_check.mp4"
            task_large = ds.enqueue_download(_make_media_item(4, url_large), url_large)
            assert ds.wait_all(timeout_secs=15.0) is True
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        done_large = ds.get_task(task_large.id)  # type: ignore[arg-type]
        assert done_large is not None and done_large.status == "completed"
        assert Path(done_large.destination_path).stat().st_size == 20 * 1024 * 1024
        assert peak < 10 * 1024 * 1024, f"Pico de RAM Python excedeu limite seguro para streaming 20 MiB: {peak} B"
    finally:
        bridge.shutdown()
        db.close()
        srv.shutdown()
        srv.server_close()


def test_frontend_downloads_control_panel_in_real_edge_and_shielding() -> None:
    root = Path(__file__).resolve().parents[1]
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")
    css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # 1) Zero emojis Unicode
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(app_js) is None
    assert emoji_re.search(css) is None

    # 2) Blindagem absoluta dos 7 arquivos Python protegidos
    expected_shielded = {
        "app/main.py": "3C1FCC25C7CB9242FDDE08907A37612EC74F4711FD8B848FCC8E4BD0542C7403",
        "app/desktop/win32_host.py": "7E273B7F719671BAAA465DD06D084359B9D7C302766B209DAF6900E9330C1274",
        "app/services/playback_service.py": "A2D3E275884403A674374AF999FE9F9E6F8BAAC13821D3805203799997EC98DB",
        "app/core/security.py": "E0F8E226EB8BD7A771BD0F02E8881358BEEC1BFEB62E61B3331902F4F65BA59D",
        "app/utils/ram_watchdog.py": "4B5F5754AECABFF863D5E900070748A4A48CABA0E4114F785AFB5B3AF76F9423",
        "app/desktop/api_bridge.py": "16C47CAED8C7C1A687165A5AC5D84D2A58E65C20B7E76C293D9952692182CC30",
        "app/services/download_service.py": "DC489FC6A674B35DFFFD53B8BE337EE94DC14E9E9F30D359925B286D689CBEBC",
    }
    for rel, sha in expected_shielded.items():
        actual = hashlib.sha256((root / rel).read_bytes()).hexdigest().upper()
        assert actual == sha, f"Arquivo blindado modificado: {rel}"

    # 3) Teste DOM/JS real no Microsoft Edge headless
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    if edge_bin is None:
        return

    html_raw = (root / "web" / "index.html").read_text(encoding="utf-8")
    theme_css = (root / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    icons_js = (root / "web" / "js" / "icons.js").read_text(encoding="utf-8")

    mock_script = r"""
    <script>
      window.__savedCalls = [];
      window.__dlState = { max_concurrent: 0, speed_limit_mbs: 0 };
      window.MirmidownPlayer = {
        init() {},
        isActive() { return false; },
        closePlayer: async () => {},
        openItem() {},
        openLocalFile() {},
      };
      window.MirmidownApi = {
        ready: Promise.resolve(),
        list_sources: async () => [],
        get_settings: async () => ({
          hwdec: "auto-safe",
          default_aspect_ratio: "auto",
          reconnect_max_attempts: 3,
          cache_secs: 30,
          timeshift_enabled: true,
          timeshift_max_disk_mb: 4096,
          downloads_dir: "C:\\Videos\\MirmidownIPTV",
          mpv_version: "0.42.0",
          db_path: "C:\\temp\\test.db",
        }),
        get_sync_status: async () => ({ running: false }),
        get_batch_import_status: async () => ({ running: false }),
        get_playlist_analysis_status: async () => ({ running: false }),
        get_boot_preload_status: async () => ({ ready: true, done: true, progress: 100, has_sources: false }),
        start_boot_preload: async () => ({ ok: true }),
        consume_boot_bundle: async () => null,
        demote_thumbnails: async () => ({ ok: true }),
        get_home_data: async () => ({ active_source: null, counts: { live: 0, movie: 0, series: 0 }, continue_watching: [], favorites: [], live_preview: [], movies_preview: [], series_preview: [] }),
        get_download_status_map: async () => ({ active_count: 2, has_active: true, by_item_id: {}, by_url: {}, by_title: {} }),
        get_download_settings: async () => ({ ok: true, ...window.__dlState }),
        save_download_settings: async (mc, sl) => {
          window.__savedCalls.push({ max_concurrent: mc, speed_limit_mbs: sl });
          window.__dlState = { max_concurrent: mc, speed_limit_mbs: sl };
          return { ok: true, max_concurrent: mc, speed_limit_mbs: sl };
        },
        get_downloads: async () => ({
          downloads_dir: "C:\\Videos\\MirmidownIPTV",
          active_count: 2,
          downloading_count: 2,
          total_speed_bps: 6207569,
          total_speed_mbps: 5.92,
          total_count: 2,
          download_settings: { ...window.__dlState },
          tasks: [
            { id: 1, title: "Filme A", status: "downloading", progress_pct: 40, bytes_downloaded: 40000000, total_bytes: 100000000, speed_bps: 3103784, speed_mbps: 2.96, destination_path: "C:\\Videos\\a.mp4", error_message: "" },
            { id: 2, title: "Filme B", status: "downloading", progress_pct: 20, bytes_downloaded: 20000000, total_bytes: 100000000, speed_bps: 3103785, speed_mbps: 2.96, destination_path: "C:\\Videos\\b.mp4", error_message: "" }
          ],
          local_files: [],
        }),
      };
    </script>
    """

    test_driver = r"""
    <script>
      window.addEventListener("load", async () => {
        try {
          // 1) Aba Downloads: limpa (SEM #downloads-status-strip, SEM #dl-go-settings, SEM controles)
          await window.MirmidownApp.navigate("downloads");
          await new Promise((r) => setTimeout(r, 150));

          const dlView = document.getElementById("view-downloads");
          const dlHasOldControls = Boolean(
            dlView.querySelector("#downloads-control-panel") ||
            dlView.querySelector("#downloads-status-strip") ||
            dlView.querySelector("#dl-go-settings") ||
            dlView.querySelector("#dl-max-concurrent") ||
            dlView.querySelector("#dl-speed-limit")
          );
          const dlTaskRows = dlView.querySelectorAll("#downloads-content-root tbody tr").length;
          const dlHasLocalSection = (dlView.textContent || "").includes("Arquivos locais na pasta de downloads");

          // 2) Navega para Configuracoes -> valida #settings-downloads-card com ambos os padroes Ilimitado (0 / 0)
          await window.MirmidownApp.navigate("settings");
          await new Promise((r) => setTimeout(r, 200));

          const settingsView = document.getElementById("view-settings");
          const settingsActive = settingsView.classList.contains("active");
          const prefCard = settingsView.querySelector("#settings-preferences-card");
          const dlCard = settingsView.querySelector("#settings-downloads-card");
          const dlCardBelowPrefs = Boolean(
            prefCard && dlCard && (prefCard.compareDocumentPosition(dlCard) & Node.DOCUMENT_POSITION_FOLLOWING)
          );
          const settingsHasSources = Boolean(settingsView.querySelector("#settings-sources-card"));
          const dlGrid = dlCard ? dlCard.querySelector(".settings-downloads-grid") : null;
          const dlCols = dlGrid ? Array.from(dlGrid.querySelectorAll(".dl-ctrl-group")) : [];
          const colRects = dlCols.map((c) => {
            const r = c.getBoundingClientRect();
            return { left: r.left, top: r.top, width: r.width, height: r.height };
          });

          const concSlider = settingsView.querySelector("#dl-max-concurrent");
          const concLbl = settingsView.querySelector("#dl-max-concurrent-label");
          const concScale = settingsView.querySelector("#dl-max-concurrent-scale");
          const concScaleSpans = concScale ? Array.from(concScale.querySelectorAll("span")) : [];
          const concScaleTexts = concScaleSpans.map((s) => s.textContent.trim());
          const concTrackRect = concSlider ? concSlider.getBoundingClientRect() : null;
          const concStopCenters = concScaleSpans.map((s) => {
            const r = s.getBoundingClientRect();
            return { text: s.textContent.trim(), center: r.left + r.width / 2, right: r.right };
          });

          const slider = settingsView.querySelector("#dl-speed-limit");
          const lbl = settingsView.querySelector("#dl-speed-limit-label");
          const speedScale = settingsView.querySelector("#dl-speed-limit-scale");
          const speedScaleTexts = speedScale ? Array.from(speedScale.querySelectorAll("span")).map((s) => s.textContent.trim()) : [];

          const tsSlider = settingsView.querySelector("#pref-ts-duration");
          const tsScaleTexts = Array.from(settingsView.querySelectorAll("#pref-ts-duration-wrap .dl-slider-scale span")).map((s) => s.textContent.trim());

          const initConcTag = concSlider ? concSlider.tagName : null;
          const initConcAttrs = concSlider ? { min: concSlider.min, max: concSlider.max, step: concSlider.step, value: concSlider.value } : null;
          const initConcLbl = concLbl ? concLbl.textContent.trim() : null;
          const initConcUnlim = concLbl ? concLbl.classList.contains("is-unlimited") : false;

          const initSliderAttrs = slider ? { min: slider.min, max: slider.max, step: slider.step, value: slider.value } : null;
          const initLbl = lbl ? lbl.textContent.trim() : null;

          // Arrasta slider de velocidade para 37 MB/s (fluido, step=1)
          slider.value = "37";
          slider.dispatchEvent(new Event("input", { bubbles: true }));
          const afterInput37Lbl = lbl.textContent.trim();
          const afterInput37Unlim = lbl.classList.contains("is-unlimited");
          slider.dispatchEvent(new Event("change", { bubbles: true }));
          await new Promise((r) => setTimeout(r, 150));

          // Testa extremo minimo 1 MB/s
          slider.value = "1";
          slider.dispatchEvent(new Event("input", { bubbles: true }));
          const afterInput1Lbl = lbl.textContent.trim();

          // Muda slider de downloads simultaneos para idx 1 (3)
          concSlider.value = "1";
          concSlider.dispatchEvent(new Event("input", { bubbles: true }));
          const concAfterInput1 = concLbl.textContent.trim();
          const concAfterInput1Unlim = concLbl.classList.contains("is-unlimited");
          slider.value = "37";
          concSlider.dispatchEvent(new Event("change", { bubbles: true }));
          await new Promise((r) => setTimeout(r, 150));

          // Muda slider de downloads simultaneos para idx 0 (1) e idx 2 (5)
          concSlider.value = "0";
          concSlider.dispatchEvent(new Event("input", { bubbles: true }));
          const concAfterInput0 = concLbl.textContent.trim();
          concSlider.value = "2";
          concSlider.dispatchEvent(new Event("input", { bubbles: true }));
          const concAfterInput2 = concLbl.textContent.trim();

          // Volta velocidade para 101 (Ilimitado = 0) e simultaneos para 3 (Ilimitado = 0)
          concSlider.value = "3";
          concSlider.dispatchEvent(new Event("input", { bubbles: true }));
          const concAfterInput3 = concLbl.textContent.trim();
          slider.value = "101";
          slider.dispatchEvent(new Event("input", { bubbles: true }));
          const afterInput101Lbl = lbl.textContent.trim();
          slider.dispatchEvent(new Event("change", { bubbles: true }));
          await new Promise((r) => setTimeout(r, 150));

          // Resiliencia para valor legado salvo no banco (2 -> idx 1 / 3; 4 -> idx 2 / 5)
          window.__dlState = { max_concurrent: 2, speed_limit_mbs: 15 };
          await window.MirmidownApp.navigate("home");
          await window.MirmidownApp.navigate("settings");
          await new Promise((r) => setTimeout(r, 150));
          const legacy2Idx = document.querySelector("#dl-max-concurrent")?.value || null;
          const legacy2Lbl = document.querySelector("#dl-max-concurrent-label")?.textContent?.trim() || null;
          const legacy15Val = document.querySelector("#dl-speed-limit")?.value || null;
          const legacy15Lbl = document.querySelector("#dl-speed-limit-label")?.textContent?.trim() || null;

          window.__dlState = { max_concurrent: 4, speed_limit_mbs: 0 };
          await window.MirmidownApp.navigate("home");
          await window.MirmidownApp.navigate("settings");
          await new Promise((r) => setTimeout(r, 150));
          const legacy4Idx = document.querySelector("#dl-max-concurrent")?.value || null;
          const legacy4Lbl = document.querySelector("#dl-max-concurrent-label")?.textContent?.trim() || null;

          const report = {
            dlHasOldControls,
            dlTaskRows,
            dlHasLocalSection,
            settingsActive,
            dlCardBelowPrefs,
            settingsHasSources,
            colRects,
            initConcTag,
            initConcAttrs,
            initConcLbl,
            initConcUnlim,
            concScaleTexts,
            concTrackLeft: concTrackRect ? concTrackRect.left : 0,
            concTrackWidth: concTrackRect ? concTrackRect.width : 0,
            concTrackRight: concTrackRect ? concTrackRect.right : 0,
            concStopCenters,
            initSliderAttrs,
            initLbl,
            speedScaleTexts,
            tsAttrs: tsSlider ? { min: tsSlider.min, max: tsSlider.max, step: tsSlider.step } : null,
            tsScaleTexts,
            afterInput37Lbl,
            afterInput37Unlim,
            afterInput1Lbl,
            afterInput101Lbl,
            concAfterInput0,
            concAfterInput1,
            concAfterInput1Unlim,
            concAfterInput2,
            concAfterInput3,
            legacy2Idx,
            legacy2Lbl,
            legacy15Val,
            legacy15Lbl,
            legacy4Idx,
            legacy4Lbl,
            savedCalls: window.__savedCalls,
          };
          const out = document.createElement("pre");
          out.id = "TEST_DL_REPORT";
          out.textContent = JSON.stringify(report);
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "TEST_DL_REPORT";
          out.textContent = JSON.stringify({ error: String(err) });
          document.body.appendChild(out);
        }
      });
    </script>
    """

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html_raw)
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)
    inlined = inlined.replace(
        "</body>",
        f"{mock_script}<script>{icons_js}</script><script>{app_js}</script>{test_driver}</body>",
    )

    with tempfile.TemporaryDirectory(prefix="mirmidown_dl_panel_dom_") as tdir:
        page = Path(tdir) / "test_dl.html"
        page.write_text(inlined, encoding="utf-8")
        proc = subprocess.run(
            [
                str(edge_bin),
                "--headless",
                "--disable-gpu",
                "--no-sandbox",
                f"--user-data-dir={Path(tdir) / 'edge_profile'}",
                "--window-size=1360,820",
                "--virtual-time-budget=6000",
                "--dump-dom",
                page.as_uri(),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        m = re.search(r'<pre id="TEST_DL_REPORT">(.*?)</pre>', proc.stdout or "", re.DOTALL)
        assert m is not None, f"Relatorio DOM nao encontrado. stderr={proc.stderr[:400]}"
        rep = json.loads(m.group(1).replace("&quot;", '"'))
        assert "error" not in rep, f"Erro JS no probe Edge: {rep.get('error')}"
        assert rep["dlHasOldControls"] is False
        assert rep["dlTaskRows"] == 2
        assert rep["dlHasLocalSection"] is True
        assert rep["settingsActive"] is True
        assert rep["dlCardBelowPrefs"] is True
        assert rep["settingsHasSources"] is False

        # 1) Layout 50% / 50% com alinhamento vertical
        assert len(rep["colRects"]) == 2
        c0, c1 = rep["colRects"]
        assert abs(c0["width"] - c1["width"]) <= 2.0, f"Colunas nao estao 50/50: {rep['colRects']}"
        assert abs(c0["top"] - c1["top"]) <= 2.0, f"Colunas desalinhadas verticalmente: {rep['colRects']}"

        # 2) Slider de Downloads simultaneos: 4 paradas discretas (1, 3, 5, Ilimitado) alinhadas ao thumb
        assert rep["initConcTag"] == "INPUT"
        assert rep["initConcAttrs"] == {"min": "0", "max": "3", "step": "1", "value": "3"}
        assert rep["initConcLbl"] == "Ilimitado"
        assert rep["initConcUnlim"] is True
        assert rep["concScaleTexts"] == ["1", "3", "5", "Ilimitado"]

        tl = rep["concTrackLeft"]
        tw = rep["concTrackWidth"]
        stops = rep["concStopCenters"]
        assert abs(stops[0]["center"] - (tl + 7.5)) <= 3.0
        assert abs(stops[1]["center"] - (tl + 7.5 + (tw - 15.0) * (1.0 / 3.0))) <= 3.0
        assert abs(stops[2]["center"] - (tl + 7.5 + (tw - 15.0) * (2.0 / 3.0))) <= 3.0
        assert abs(stops[3]["right"] - rep["concTrackRight"]) <= 3.0

        # 3) Slider fluido de Limite de velocidade: step=1, 1..101, apenas 2 rotulos extremos
        assert rep["initSliderAttrs"] == {"min": "1", "max": "101", "step": "1", "value": "101"}
        assert rep["initLbl"] == "Ilimitado"
        assert rep["speedScaleTexts"] == ["1 MB/s", "Ilimitado"]

        # 4) Slider de Timeshift intacto
        assert rep["tsAttrs"] == {"min": "30", "max": "120", "step": "30"}
        assert rep["tsScaleTexts"] == ["30 min", "1h", "1h30", "2h"]

        # 5) Interacao em tempo real e persistencia
        assert rep["afterInput37Lbl"] == "37 MB/s"
        assert rep["afterInput37Unlim"] is False
        assert rep["afterInput1Lbl"] == "1 MB/s"
        assert rep["afterInput101Lbl"] == "Ilimitado"
        assert rep["concAfterInput0"] == "1"
        assert rep["concAfterInput1"] == "3"
        assert rep["concAfterInput1Unlim"] is False
        assert rep["concAfterInput2"] == "5"
        assert rep["concAfterInput3"] == "Ilimitado"
        assert {"max_concurrent": 0, "speed_limit_mbs": 37} in rep["savedCalls"]
        assert {"max_concurrent": 3, "speed_limit_mbs": 37} in rep["savedCalls"]
        assert {"max_concurrent": 0, "speed_limit_mbs": 0} in rep["savedCalls"]

        # 6) Mapeamento seguro de valores legados salvos no banco (2->3, 4->5, 15->15 MB/s)
        assert rep["legacy2Idx"] == "1" and rep["legacy2Lbl"] == "3"
        assert rep["legacy15Val"] == "15" and rep["legacy15Lbl"] == "15 MB/s"
        assert rep["legacy4Idx"] == "2" and rep["legacy4Lbl"] == "5"


def test_hide_completed_downloads_from_queue_badge_and_auto_refresh_local_files_in_edge() -> None:
    root = Path(__file__).resolve().parents[1]

    # Confirma blindagem dos 8 arquivos Python (zero alteracao no backend)
    expected_shielded = {
        "app/main.py": "3C1FCC25C7CB9242FDDE08907A37612EC74F4711FD8B848FCC8E4BD0542C7403",
        "app/desktop/win32_host.py": "7E273B7F719671BAAA465DD06D084359B9D7C302766B209DAF6900E9330C1274",
        "app/services/playback_service.py": "A2D3E275884403A674374AF999FE9F9E6F8BAAC13821D3805203799997EC98DB",
        "app/core/security.py": "E0F8E226EB8BD7A771BD0F02E8881358BEEC1BFEB62E61B3331902F4F65BA59D",
        "app/utils/ram_watchdog.py": "4B5F5754AECABFF863D5E900070748A4A48CABA0E4114F785AFB5B3AF76F9423",
        "app/core/config.py": "449E67AC0F7C87BC6792DFB134A87E49F5C3FB17DEB6075FF06DC5A3D78A3871",
        "app/services/download_service.py": "DC489FC6A674B35DFFFD53B8BE337EE94DC14E9E9F30D359925B286D689CBEBC",
        "app/desktop/api_bridge.py": "16C47CAED8C7C1A687165A5AC5D84D2A58E65C20B7E76C293D9952692182CC30",
    }
    for rel, sha in expected_shielded.items():
        actual = hashlib.sha256((root / rel).read_bytes()).hexdigest().upper()
        assert actual == sha, f"Arquivo blindado modificado: {rel}"

    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    if edge_bin is None:
        return

    html_raw = (root / "web" / "index.html").read_text(encoding="utf-8")
    theme_css = (root / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    icons_js = (root / "web" / "js" / "icons.js").read_text(encoding="utf-8")
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")

    mock_script = r"""
    <script>
      window.__phase = "reopen_completed";
      window.__getDownloadsCalls = 0;
      window.__statusMapCalls = 0;
      window.MirmidownPlayer = {
        init() {},
        isActive() { return false; },
        closePlayer: async () => {},
        openItem() {},
        openLocalFile() {},
      };
      window.MirmidownApi = {
        ready: Promise.resolve(),
        get_bootstrap: async () => ({
          revision: 1,
          sources: [{ id: 1, name: "Lista BR", is_active: true, last_status: "ok", item_count: 100 }],
          active_source: { id: 1, name: "Lista BR", is_active: true, last_status: "ok", item_count: 100 },
          has_active_source: true,
          downloads_active_count: 0,
          downloads_total_count: 1,
        }),
        list_sources: async () => [],
        get_sync_status: async () => ({ running: false }),
        get_batch_import_status: async () => ({ running: false }),
        get_playlist_analysis_status: async () => ({ running: false }),
        get_boot_preload_status: async () => ({ ready: true, done: true, progress: 100, has_sources: true }),
        start_boot_preload: async () => ({ ok: true }),
        get_preloaded_catalog_bundle: async () => null,
        demote_thumbnails: async () => ({ ok: true }),
        get_home_data: async () => ({ active_source: null, counts: { live: 0, movie: 0, series: 0 }, continue_watching: [], favorites: [], live_preview: [], movies_preview: [], series_preview: [] }),
        get_download_settings: async () => ({ ok: true, max_concurrent: 0, speed_limit_mbs: 0 }),
        get_download_status_map: async () => {
          window.__statusMapCalls += 1;
          return { active_count: window.__phase === "mixed" ? 1 : 0, has_active: window.__phase === "mixed", by_item_id: {}, by_url: {}, by_title: {} };
        },
        get_downloads: async () => {
          window.__getDownloadsCalls += 1;
          const completed007 = {
            id: 10,
            title: "007 Sólo para sus Ojos (1981) SD DUAL ESP",
            status: "completed",
            progress_pct: 100,
            bytes_downloaded: 1200000000,
            total_bytes: 1200000000,
            speed_bps: 0,
            speed_mbps: 0,
            destination_path: "C:\\Videos\\MirmidownIPTV\\007 Sólo para sus Ojos (1981) SD DUAL ESP.mp4",
            error_message: "",
          };
          const local007 = {
            name: "007 Sólo para sus Ojos (1981) SD DUAL ESP.mp4",
            path: "C:\\Videos\\MirmidownIPTV\\007 Sólo para sus Ojos (1981) SD DUAL ESP.mp4",
            size_bytes: 1200000000,
          };
          const localNovo = {
            name: "Filme Novo (2025).mp4",
            path: "C:\\Videos\\MirmidownIPTV\\Filme Novo (2025).mp4",
            size_bytes: 800000000,
          };
          if (window.__phase === "reopen_completed") {
            return {
              downloads_dir: "C:\\Videos\\MirmidownIPTV",
              active_count: 0,
              total_count: 1,
              download_settings: { max_concurrent: 0, speed_limit_mbs: 0 },
              tasks: [completed007],
              local_files: [local007],
            };
          }
          if (window.__phase === "mixed") {
            return {
              downloads_dir: "C:\\Videos\\MirmidownIPTV",
              active_count: 1,
              total_count: 2,
              download_settings: { max_concurrent: 0, speed_limit_mbs: 0 },
              tasks: [
                completed007,
                {
                  id: 11,
                  title: "Filme Novo (2025)",
                  status: "downloading",
                  progress_pct: 45,
                  bytes_downloaded: 360000000,
                  total_bytes: 800000000,
                  speed_bps: 5242880,
                  speed_mbps: 5.0,
                  destination_path: "C:\\Videos\\MirmidownIPTV\\Filme Novo (2025).mp4",
                  error_message: "",
                },
              ],
              local_files: [local007],
            };
          }
          // phase === "transitioned": #11 mudou de downloading -> completed!
          // Na 1a leitura da transicao devolve apenas local007; no reload disparado automaticamente devolve [local007, localNovo]!
          const isPostTransitionRefresh = window.__getDownloadsCalls >= window.__transitionFirstCall + 1;
          return {
            downloads_dir: "C:\\Videos\\MirmidownIPTV",
            active_count: 0,
            total_count: 2,
            download_settings: { max_concurrent: 0, speed_limit_mbs: 0 },
            tasks: [
              completed007,
              {
                id: 11,
                title: "Filme Novo (2025)",
                status: "completed",
                progress_pct: 100,
                bytes_downloaded: 800000000,
                total_bytes: 800000000,
                speed_bps: 0,
                speed_mbps: 0,
                destination_path: "C:\\Videos\\MirmidownIPTV\\Filme Novo (2025).mp4",
                error_message: "",
              },
            ],
            local_files: isPostTransitionRefresh ? [local007, localNovo] : [local007],
          };
        },
      };
    </script>
    """

    test_driver = r"""
    <script>
      window.addEventListener("load", async () => {
        try {
          // Aguarda boot terminar com downloads_active_count=0, downloads_total_count=1 -> badge DEVE estar oculto!
          await new Promise((r) => setTimeout(r, 250));
          const badge = document.getElementById("nav-downloads-badge");
          const bootBadgeHidden = badge.classList.contains("hidden");
          const bootBadgeText = badge.textContent.trim();

          // Cenario 1: Reabrir app e abrir Downloads VOD com apenas 1 item 'completed' (007)
          await window.MirmidownApp.navigate("downloads");
          await new Promise((r) => setTimeout(r, 120));
          const dlView = document.getElementById("view-downloads");
          const c1Titles = Array.from(dlView.querySelectorAll(".section-title")).map((e) => e.textContent.trim());
          const c1QueueRows = dlView.querySelectorAll("#downloads-content-root table tbody tr").length;
          const c1LocalRows = Array.from(dlView.querySelectorAll("#downloads-content-root .history-row strong")).map((e) => e.textContent.trim());
          const c1BadgeHidden = badge.classList.contains("hidden");
          const c1Calls = window.__getDownloadsCalls;

          // Cenario 2: 1 downloading (#11) + 1 completed (#10)
          window.__phase = "mixed";
          await window.MirmidownApp.navigate("downloads");
          await new Promise((r) => setTimeout(r, 120));
          const c2Titles = Array.from(dlView.querySelectorAll(".section-title")).map((e) => e.textContent.trim());
          const c2QueueRows = Array.from(dlView.querySelectorAll("#downloads-content-root table tbody tr td:first-child strong")).map((e) => e.textContent.trim());
          const c2BadgeHidden = badge.classList.contains("hidden");
          const c2BadgeText = badge.textContent.trim();

          // Cenario 3: Transicao downloading -> completed durante o polling
          window.__phase = "transitioned";
          window.__transitionFirstCall = window.__getDownloadsCalls + 1;
          const statusCallsBeforeTrans = window.__statusMapCalls;
          // Aguarda 1 tick do polling de 1s (sem precisar navegar de novo)
          await new Promise((r) => setTimeout(r, 1200));
          const c3Titles = Array.from(dlView.querySelectorAll(".section-title")).map((e) => e.textContent.trim());
          const c3QueueRows = dlView.querySelectorAll("#downloads-content-root table tbody tr").length;
          const c3LocalRows = Array.from(dlView.querySelectorAll("#downloads-content-root .history-row strong")).map((e) => e.textContent.trim());
          const c3BadgeHidden = badge.classList.contains("hidden");
          const statusCallsAfterTrans1 = window.__statusMapCalls - statusCallsBeforeTrans;

          // Aguarda mais 1 tick do polling (ja esta completed -> NAO deve disparar reload extra / sem loop!)
          const statusCallsBeforeTick2 = window.__statusMapCalls;
          await new Promise((r) => setTimeout(r, 1150));
          const statusCallsDuringTick2 = window.__statusMapCalls - statusCallsBeforeTick2;

          const report = {
            bootBadgeHidden,
            bootBadgeText,
            c1Titles,
            c1QueueRows,
            c1LocalRows,
            c1BadgeHidden,
            c1Calls,
            c2Titles,
            c2QueueRows,
            c2BadgeHidden,
            c2BadgeText,
            c3Titles,
            c3QueueRows,
            c3LocalRows,
            c3BadgeHidden,
            statusCallsAfterTrans1,
            statusCallsDuringTick2,
          };
          const out = document.createElement("pre");
          out.id = "TEST_COMPLETED_REPORT";
          out.textContent = JSON.stringify(report);
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "TEST_COMPLETED_REPORT";
          out.textContent = JSON.stringify({ error: String(err && err.stack ? err.stack : err) });
          document.body.appendChild(out);
        }
      });
    </script>
    """

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html_raw)
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)
    inlined = inlined.replace(
        "</body>",
        f"{mock_script}<script>{icons_js}</script><script>{app_js}</script>{test_driver}</body>",
    )

    with tempfile.TemporaryDirectory(prefix="mirmidown_dl_completed_dom_") as tdir:
        page = Path(tdir) / "test_completed.html"
        page.write_text(inlined, encoding="utf-8")
        proc = subprocess.run(
            [
                str(edge_bin),
                "--headless",
                "--disable-gpu",
                "--no-sandbox",
                f"--user-data-dir={Path(tdir) / 'edge_profile'}",
                "--virtual-time-budget=5500",
                "--dump-dom",
                page.as_uri(),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        m = re.search(r'<pre id="TEST_COMPLETED_REPORT">(.*?)</pre>', proc.stdout or "", re.DOTALL)
        assert m is not None, f"Relatorio DOM nao encontrado. stderr={proc.stderr[:400]}"
        rep = json.loads(m.group(1).replace("&quot;", '"'))
        assert "error" not in rep, f"Erro JS no teste: {rep}"

        # Boot sem downloads ativos nao mostra badge mesmo com total_count=1 concluido
        assert rep["bootBadgeHidden"] is True
        assert rep["bootBadgeText"] == "0"

        # Cenario 1: item 007 concluido NAO aparece em Fila de Downloads (0), badge oculto, aparece em Arquivos locais (1)
        assert rep["c1Titles"][0] == "Fila de Downloads (0)"
        assert rep["c1QueueRows"] == 0
        assert rep["c1BadgeHidden"] is True
        assert rep["c1Titles"][1] == "Arquivos locais na pasta de downloads (1)"
        assert rep["c1LocalRows"] == ["007 Sólo para sus Ojos (1981) SD DUAL ESP.mp4"]
        assert rep["c1Calls"] == 1

        # Cenario 2: 1 downloading + 1 completed -> apenas o downloading na fila (1) e badge = 1
        assert rep["c2Titles"][0] == "Fila de Downloads (1)"
        assert rep["c2QueueRows"] == ["Filme Novo (2025)"]
        assert rep["c2BadgeHidden"] is False
        assert rep["c2BadgeText"] == "1"

        # Cenario 3: transicao downloading -> completed sai da fila, oculta badge, recarrega Arquivos locais (2) 1 unica vez (sem loop!)
        assert rep["c3Titles"][0] == "Fila de Downloads (0)"
        assert rep["c3QueueRows"] == 0
        assert rep["c3BadgeHidden"] is True
        assert rep["c3Titles"][1] == "Arquivos locais na pasta de downloads (2)"
        assert "Filme Novo (2025).mp4" in rep["c3LocalRows"]
        assert rep["statusCallsAfterTrans1"] == 1
        assert rep["statusCallsDuringTick2"] == 0
