"""Testes do servico app/services/network_telemetry_service.py e do painel Detalhes da Conexao no Booster."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.models.entities import SourceProfile, SourceType
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.network_telemetry_service import (
    NetworkTelemetryService,
    PingSample,
    compute_ping_stats,
    parse_target_from_url,
    parse_tracert_output,
)
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache


def test_parse_target_from_url_and_fallback() -> None:
    http_t = parse_target_from_url("http://iptv.example.com:8080/get.php?username=a")
    assert http_t == {
        "host": "iptv.example.com",
        "port": 8080,
        "protocol": "HTTP",
        "protocol_label": "HTTP / 8080",
        "is_fallback": False,
    }
    https_t = parse_target_from_url("https://cdn.iptv.test/live.m3u8")
    assert https_t["host"] == "cdn.iptv.test"
    assert https_t["port"] == 443
    assert https_t["protocol_label"] == "HTTPS / 443"
    assert https_t["is_fallback"] is False

    fb_empty = parse_target_from_url("")
    assert fb_empty["host"] == "1.1.1.1"
    assert fb_empty["is_fallback"] is True

    fb_local = parse_target_from_url(r"C:\Users\diego\lista.m3u")
    assert fb_local["host"] == "1.1.1.1"
    assert fb_local["is_fallback"] is True


def test_compute_ping_stats_jitter_loss_and_windows() -> None:
    now = 1_700_000_500.0
    samples = [
        # Antiga (> 5 min): ignorada em ambas as janelas
        PingSample(ts=now - 400.0, latency_ms=200.0, lost=False),
        # Dentro de 5 min mas fora de 1 min
        PingSample(ts=now - 120.0, latency_ms=80.0, lost=False),
        # Dentro de 1 min
        PingSample(ts=now - 30.0, latency_ms=20.0, lost=False),
        PingSample(ts=now - 20.0, latency_ms=30.0, lost=False),
        PingSample(ts=now - 10.0, latency_ms=None, lost=True),
        PingSample(ts=now - 2.0, latency_ms=40.0, lost=False),
    ]

    s1 = compute_ping_stats(samples, now=now, window_secs=60)
    assert s1["sample_count"] == 4
    assert s1["lost_count"] == 1
    assert s1["last_ms"] == 40.0
    assert s1["min_ms"] == 20.0
    assert s1["max_ms"] == 40.0
    assert s1["avg_ms"] == 30.0
    assert s1["jitter_ms"] == 10.0  # (|30-20| + |40-30|) / 2
    assert s1["loss_pct"] == 25.0
    assert len(s1["points"]) == 4
    assert s1["points"][2]["lost"] is True

    s5 = compute_ping_stats(samples, now=now, window_secs=300)
    assert s5["sample_count"] == 5
    assert s5["max_ms"] == 80.0
    assert s5["loss_pct"] == 20.0


def test_parse_tracert_output_ptbr_and_en() -> None:
    raw = """
Rastreando a rota para 1.1.1.1 com no máximo 15 saltos

  1    <1 ms     1 ms     1 ms  192.168.1.1
  2    12 ms     *       16 ms  10.20.30.40
  3     *        *        *     Esgotado o tempo limite do pedido.
  4    18 ms    20 ms    22 ms  1.1.1.1
"""
    hops = parse_tracert_output(raw)
    assert len(hops) == 4
    assert hops[0]["hop"] == 1 and hops[0]["host"] == "192.168.1.1" and hops[0]["loss_pct"] == 0.0
    assert hops[0]["avg_ms"] == 1.0
    assert hops[1]["hop"] == 2 and hops[1]["host"] == "10.20.30.40"
    assert hops[1]["min_ms"] == 12.0 and hops[1]["max_ms"] == 16.0 and hops[1]["avg_ms"] == 14.0
    assert hops[1]["loss_pct"] == 33.3
    assert hops[2]["hop"] == 3 and hops[2]["host"] == "*" and hops[2]["loss_pct"] == 100.0
    assert hops[2]["last_ms"] is None
    assert hops[3]["hop"] == 4 and hops[3]["host"] == "1.1.1.1" and hops[3]["avg_ms"] == 20.0


def test_telemetry_service_lifecycle_and_api_bridge_mocked(tmp_path: Path) -> None:
    svc = NetworkTelemetryService(poll_interval_secs=0.5)
    svc._resolve_ip = lambda host: "203.0.113.10"  # type: ignore[method-assign]
    svc._probe_tcp_ms = lambda ip, port, timeout=1.2: 28.5  # type: ignore[method-assign]
    io_seq = iter([(1000, 500), (15000, 2500), (30000, 5000)])
    svc._read_nic_io_bytes = lambda: next(io_seq, (30000, 5000))  # type: ignore[method-assign]
    svc._run_tracert_cmd = lambda target_ip: "  1   10 ms   12 ms   14 ms  203.0.113.10\n"  # type: ignore[method-assign]

    try:
        snap0 = svc.start("http://iptv.example.com:8080/get.php", "Lista BR")
        assert snap0["running"] is True
        assert snap0["general"]["server_host"] == "iptv.example.com"
        assert snap0["general"]["server_ip"] == "203.0.113.10"
        assert snap0["general"]["protocol_label"] == "HTTP / 8080"

        time.sleep(0.15)
        snap1 = svc.get_snapshot(window_secs=60)
        assert snap1["ping"]["last_ms"] == 28.5
        assert snap1["traffic"]["recv_bytes"] >= 14000
        assert snap1["traffic"]["sent_bytes"] >= 2000

        tr = svc.trace_route(force=True)
        assert tr["ok"] is True
        for _ in range(20):
            if not svc.get_snapshot()["trace"]["running"]:
                break
            time.sleep(0.05)
        trace_done = svc.get_snapshot()["trace"]
        assert trace_done["running"] is False
        assert len(trace_done["hops"]) == 1
        assert trace_done["hops"][0]["host"] == "203.0.113.10"
    finally:
        stop_res = svc.stop()
        assert stop_res == {"ok": True, "running": False}

    # Verifica delegacao na ApiBridge
    db_path = tmp_path / "tel_bridge.db"
    db = Database(db_path)
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    sm = SourceManager(srepo, mrepo, MemoryCredentialStore())
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo)
    ic = ImageCache(tmp_path / "img_cache")
    root = Path(__file__).resolve().parents[1]
    paths = AppPaths(
        project_root=root,
        data_dir=tmp_path,
        db_path=db_path,
        log_dir=tmp_path / "logs",
        image_cache_dir=tmp_path / "img_cache",
        timeshift_cache_dir=tmp_path / "ts_cache",
        default_downloads_dir=tmp_path / "downloads",
        assets_dir=root / "assets",
        mpv_dll_dir=root / "libs" / "mpv",
    )
    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=ds,
        image_cache=ic,
        headless_player=True,
    )
    try:
        srepo.create(
            SourceProfile(
                id=None,
                name="Lista IPTV",
                source_type=SourceType.M3U_URL,
                url_or_path="http://srv.iptv.test:8080/list.m3u",
                is_active=True,
                last_status="ok",
            )
        )
        bridge._telemetry_service.start = MagicMock(return_value={"ok": True, "running": True})  # type: ignore[method-assign]
        bridge._telemetry_service.stop = MagicMock(return_value={"ok": True, "running": False})  # type: ignore[method-assign]
        bridge._telemetry_service.set_panel_visible = MagicMock(return_value={"ok": True, "panel_visible": False})  # type: ignore[method-assign]
        bridge._telemetry_service.reset_stats = MagicMock(return_value={"ok": True, "running": True})  # type: ignore[method-assign]
        bridge._telemetry_service.get_snapshot = MagicMock(return_value={"ok": True, "window_secs": 300})  # type: ignore[method-assign]
        bridge._telemetry_service.trace_route = MagicMock(return_value={"ok": True, "running": True})  # type: ignore[method-assign]

        assert bridge.telemetry_start() == {"ok": True, "running": True}
        assert bridge.telemetry_set_panel_visible(False) == {"ok": True, "panel_visible": False}
        assert bridge.telemetry_snapshot(300) == {"ok": True, "window_secs": 300}
        assert bridge.telemetry_trace_route(True) == {"ok": True, "running": True}
        assert bridge.telemetry_reset() == {"ok": True, "running": True}
        assert bridge.telemetry_stop() == {"ok": True, "running": False}
    finally:
        bridge.shutdown()
        db.close()


def test_telemetry_adaptive_interval_and_sqlite_persistence_per_source(tmp_path: Path) -> None:
    db_path = tmp_path / "tel_persist.db"
    root = Path(__file__).resolve().parents[1]

    def _build_session(auto_start: bool) -> tuple[Database, SourceRepository, ApiBridge]:
        db = Database(db_path)
        db.initialize()
        srepo = SourceRepository(db)
        mrepo = MediaRepository(db)
        lrepo = LibraryRepository(db)
        sm = SourceManager(srepo, mrepo, MemoryCredentialStore())
        ms = MediaService(mrepo, lrepo)
        ds = DownloadService(db, lrepo)
        ic = ImageCache(tmp_path / "img_cache")
        paths = AppPaths(
            project_root=root,
            data_dir=tmp_path,
            db_path=db_path,
            log_dir=tmp_path / "logs",
            image_cache_dir=tmp_path / "img_cache",
            timeshift_cache_dir=tmp_path / "ts_cache",
            default_downloads_dir=tmp_path / "downloads",
            assets_dir=root / "assets",
            mpv_dll_dir=root / "libs" / "mpv",
        )
        bridge = ApiBridge(
            paths=paths,
            source_manager=sm,
            media_service=ms,
            download_service=ds,
            image_cache=ic,
            headless_player=True,
            auto_start_telemetry=auto_start,
        )
        return db, srepo, bridge

    # Pre-cria duas fontes IPTV (A ativa, B inativa)
    seed_db = Database(db_path)
    seed_db.initialize()
    seed_srepo = SourceRepository(seed_db)
    src_a = seed_srepo.create(
        SourceProfile(
            id=None,
            name="Lista A",
            source_type=SourceType.M3U_URL,
            url_or_path="http://srv-a.iptv.test:8080/list.m3u",
            is_active=True,
            last_status="ok",
        )
    )
    src_b = seed_srepo.create(
        SourceProfile(
            id=None,
            name="Lista B",
            source_type=SourceType.M3U_URL,
            url_or_path="http://srv-b.iptv.test:9090/list.m3u",
            is_active=False,
            last_status="ok",
        )
    )
    id_a = int(src_a.id)
    id_b = int(src_b.id)
    seed_db.close()

    # Sessao 1: inicia em background (5s), alterna visivel (1.5s) e acumula sem resetar
    db1, _sr1, br1 = _build_session(auto_start=False)
    try:
        tel1 = br1._telemetry_service
        tel1._active_interval = 1.5
        tel1._background_interval = 5.0
        tel1._resolve_ip = lambda h: "203.0.113.1" if "srv-a" in h else "203.0.113.2"  # type: ignore[method-assign]
        pings1 = iter([20.0, 40.0, 30.0])
        tel1._probe_tcp_ms = lambda ip, port, timeout=1.2: next(pings1, 30.0)  # type: ignore[method-assign]
        io1 = iter([(1000, 200), (11000, 2200), (21000, 4200)])
        tel1._read_nic_io_bytes = lambda: next(io1, (21000, 4200))  # type: ignore[method-assign]

        snap_bg = br1._sync_telemetry_for_active_source(panel_visible=False, force_start=True)
        assert snap_bg is not None
        assert snap_bg["running"] is True
        assert snap_bg["panel_visible"] is False
        assert snap_bg["interval_secs"] == 5.0
        time.sleep(0.12)
        tel1._take_sample()

        # Abrir painel reduz intervalo para 1.5s SEM zerar duracao/ping/bytes
        snap_vis = br1.telemetry_start()
        assert snap_vis["panel_visible"] is True
        assert snap_vis["interval_secs"] == 1.5
        assert snap_vis["general"]["source_id"] == id_a
        assert snap_vis["traffic"]["recv_bytes"] >= 10000
        assert snap_vis["ping"]["sample_count"] >= 2

        # Sair do painel volta para 5.0s SEM parar nem zerar
        vis_off = br1.telemetry_set_panel_visible(False)
        assert vis_off["panel_visible"] is False
        assert vis_off["interval_secs"] == 5.0
        assert vis_off["running"] is True
        snap_after_bg = br1.telemetry_snapshot(60)
        assert snap_after_bg["traffic"]["recv_bytes"] >= 10000
        assert snap_after_bg["ping"]["sample_count"] >= 2
        dur_s1 = snap_after_bg["general"]["duration_secs"]
        recv_s1 = snap_after_bg["traffic"]["recv_bytes"]
        count_s1 = snap_after_bg["ping"]["sample_count"]
    finally:
        # shutdown() faz flush automatico no SQLite
        br1.shutdown()
        db1.close()

    # Sessao 2: reabre banco -> carrega historico acumulado da Lista A e continua somando
    db2, _sr2, br2 = _build_session(auto_start=False)
    try:
        tel2 = br2._telemetry_service
        tel2._resolve_ip = lambda h: "203.0.113.1" if "srv-a" in h else "203.0.113.2"  # type: ignore[method-assign]
        tel2._probe_tcp_ms = lambda ip, port, timeout=1.2: 50.0  # type: ignore[method-assign]
        io2 = iter([(500, 100), (5500, 1100)])
        tel2._read_nic_io_bytes = lambda: next(io2, (5500, 1100))  # type: ignore[method-assign]

        snap_reloaded = br2.telemetry_start()
        assert snap_reloaded["general"]["source_id"] == id_a
        time.sleep(0.12)
        snap_reloaded = br2.telemetry_snapshot(60)
        assert snap_reloaded["general"]["duration_secs"] >= dur_s1
        assert snap_reloaded["traffic"]["recv_bytes"] >= recv_s1
        assert snap_reloaded["ping"]["sample_count"] >= count_s1 + 1

        # Troca para Lista B -> salva A e inicia estatisticas independentes para B
        br2.set_active_source(id_b)
        time.sleep(0.12)
        snap_b = br2.telemetry_snapshot(60)
        assert snap_b["general"]["source_id"] == id_b
        assert snap_b["ping"]["sample_count"] < count_s1 + 1

        # Volta para Lista A -> restaura historico acumulado da Lista A
        br2.set_active_source(id_a)
        time.sleep(0.1)
        snap_a_back = br2.telemetry_snapshot(60)
        assert snap_a_back["general"]["source_id"] == id_a
        assert snap_a_back["traffic"]["recv_bytes"] >= recv_s1
        assert snap_a_back["ping"]["sample_count"] >= count_s1 + 1

        # Zerar estatisticas limpa apenas a fonte ativa mantendo monitoramento ativo
        snap_zero = br2.telemetry_reset()
        assert snap_zero["running"] is True
        assert snap_zero["traffic"]["recv_bytes"] == 0
        assert snap_zero["ping"]["sample_count"] == 0
        assert db2.query_one("SELECT 1 FROM source_telemetry_stats WHERE source_id = ?", (id_a,)) is None

        # Excluir Lista B remove sua linha de telemetria
        tel2.flush_to_db()
        br2.set_active_source(id_b)
        time.sleep(0.1)
        tel2.flush_to_db()
        assert db2.query_one("SELECT 1 FROM source_telemetry_stats WHERE source_id = ?", (id_b,)) is not None
        br2.delete_sources([id_b])
        assert db2.query_one("SELECT 1 FROM source_telemetry_stats WHERE source_id = ?", (id_b,)) is None

        # factory_reset() para telemetria e limpa source_telemetry_stats
        br2.factory_reset()
        assert tel2.is_running is False
        assert db2.query_one("SELECT COUNT(*) AS c FROM source_telemetry_stats")["c"] == 0
    finally:
        br2.shutdown()
        db2.close()


def test_network_telemetry_panel_ui_in_edge() -> None:
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    assert edge_bin is not None, "Microsoft Edge nao encontrado para validacao headless."

    root = Path(__file__).resolve().parents[1]
    html = (root / "web" / "index.html").read_text(encoding="utf-8")
    theme_css = (root / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    components_css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    icons_js = (root / "web" / "js" / "icons.js").read_text(encoding="utf-8")
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")

    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(html) is None
    assert emoji_re.search(components_css) is None
    assert emoji_re.search(app_js) is None

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html)
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{components_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)

    mock_script = r"""
    <script>
      window.__telCalls = { start: 0, stop: 0, visible: [], reset: 0, snapshots: [], traces: [] };
      const buildSnap = (win) => ({
        ok: true,
        running: true,
        window_secs: win,
        general: {
          server_host: "iptv.example.com",
          server_ip: "203.0.113.10",
          source_name: "Lista BR",
          is_fallback: false,
          duration_secs: 75,
          duration_str: "00:01:15",
          protocol_label: "HTTP / 8080",
          port: 8080,
        },
        ping: {
          last_ms: 24.5,
          avg_ms: 26.2,
          max_ms: 35.0,
          min_ms: 19.0,
          loss_pct: 12.5,
          jitter_ms: 4.1,
          sample_count: 8,
          lost_count: 1,
        },
        traffic: {
          sent_bytes: 204800,
          recv_bytes: 15728640,
          sent_bps: 4096,
          recv_bps: 262144,
        },
        points: [
          { ts: 1, time_str: "20:00:01", ms: 20, lost: false },
          { ts: 2, time_str: "20:00:03", ms: 28, lost: false },
          { ts: 3, time_str: "20:00:05", ms: null, lost: true },
          { ts: 4, time_str: "20:00:07", ms: 24.5, lost: false },
        ],
        trace: {
          running: false,
          target_ip: "203.0.113.10",
          hops: [
            { hop: 1, host: "192.168.1.1", last_ms: 1.0, avg_ms: 1.0, min_ms: 1.0, max_ms: 1.0, loss_pct: 0 },
            { hop: 2, host: "203.0.113.10", last_ms: 24.5, avg_ms: 25.0, min_ms: 22.0, max_ms: 28.0, loss_pct: 0 },
          ],
          error: "",
          updated_at: "20:00:08",
        },
      });
      window.MirmidownPlayer = { init: () => {}, isActive: () => false, closePlayer: async () => {}, openItem: async () => {} };
      window.MirmidownApi = {
        consume_boot_bundle: async () => null,
        get_preloaded_catalog_bundle: async () => null,
        demote_thumbnails: async () => ({ ok: true }),
        get_bootstrap: async () => ({ revision: 1, sources: [], active_source: null, sync_state: { running: false }, batch_state: { running: false } }),
        get_download_status_map: async () => ({ active_count: 0, has_active: false, by_item_id: {}, by_url: {}, by_title: {} }),
        get_home_data: async () => ({ active_source: null, counts: { live: 0, movie: 0, series: 0 }, continue_watching: [], favorites: [], featured: null }),
        booster_scan: async () => ({ ok: true, ram: { total_mb: 8192, used_mb: 4096, available_mb: 4096, percent: 50 }, detected_count: 0, estimated_free_mb: 0, processes: [], vpn_detected_count: 0, vpn_processes: [], priority_boosted: false }),
        booster_get_dns_status: async () => ({ ok: true, adapter: "Ethernet", servers: [], active_preset: "auto", presets: [] }),
        booster_benchmark_dns: async () => ({ ok: true, latencies: { cloudflare: 12, google: 24 }, fastest_preset: "cloudflare" }),
        telemetry_start: async () => { window.__telCalls.start += 1; return buildSnap(60); },
        telemetry_stop: async () => { window.__telCalls.stop += 1; return { ok: true, running: false }; },
        telemetry_set_panel_visible: async (vis) => { window.__telCalls.visible.push(Boolean(vis)); return { ok: true, panel_visible: Boolean(vis) }; },
        telemetry_reset: async () => {
          window.__telCalls.reset += 1;
          const z = buildSnap(60);
          z.general.duration_secs = 0;
          z.general.duration_str = "00:00:00";
          z.traffic.sent_bytes = 0;
          z.traffic.recv_bytes = 0;
          z.ping.last_ms = null;
          z.ping.avg_ms = null;
          z.ping.max_ms = null;
          z.ping.min_ms = null;
          z.ping.loss_pct = 0;
          z.ping.jitter_ms = null;
          z.points = [];
          return z;
        },
        telemetry_snapshot: async (win) => { window.__telCalls.snapshots.push(win); return buildSnap(win); },
        telemetry_trace_route: async (force) => {
          window.__telCalls.traces.push(Boolean(force));
          return buildSnap(60).trace;
        },
      };
    </script>
    """

    driver = r"""
    <script>
      window.addEventListener("load", async () => {
        try {
          await new Promise((r) => setTimeout(r, 150));
          await window.MirmidownApp.navigate("booster");
          await new Promise((r) => setTimeout(r, 120));

          // Abre sub-aba Detalhes da Conexao
          document.querySelector('[data-booster-tab="telemetry"]').click();
          await new Promise((r) => setTimeout(r, 160));

          const serverHost = document.getElementById("tel-server-host").textContent.trim();
          const serverIp = document.getElementById("tel-server-ip").textContent.trim();
          const duration = document.getElementById("tel-duration").textContent.trim();
          const protocol = document.getElementById("tel-protocol").textContent.trim();
          const pingLast = document.getElementById("tel-ping-last").textContent.trim();
          const lossTxt = document.getElementById("tel-loss").textContent.trim();
          const jitterTxt = document.getElementById("tel-jitter").textContent.trim();
          const svgEl = document.getElementById("tel-ping-svg");
          const hasPolyline = Boolean(svgEl.querySelector("polyline"));
          const hasLossCircle = Boolean(svgEl.querySelector("circle"));

          // Alterna janela para 5 min
          document.querySelector('[data-tel-win="300"]').click();
          await new Promise((r) => setTimeout(r, 100));

          // Abre sub-aba Detalhes de Rota
          document.getElementById("tel-tab-route").click();
          await new Promise((r) => setTimeout(r, 120));
          const routeRows = document.querySelectorAll("#tel-route-tbody tr").length;

          // Clica em Zerar estatisticas
          document.getElementById("btn-tel-reset-stats").click();
          await new Promise((r) => setTimeout(r, 100));
          const durationAfterReset = document.getElementById("tel-duration").textContent.trim();

          // Alterna para Desempenho & DNS e depois sai para Home -> NUNCA deve chamar telemetry_stop
          document.querySelector('[data-booster-tab="perf"]').click();
          await new Promise((r) => setTimeout(r, 100));
          await window.MirmidownApp.navigate("home");
          await new Promise((r) => setTimeout(r, 100));

          const out = document.createElement("pre");
          out.id = "TEL_UI_RESULT";
          out.textContent = JSON.stringify({
            serverHost,
            serverIp,
            duration,
            durationAfterReset,
            protocol,
            pingLast,
            lossTxt,
            jitterTxt,
            hasPolyline,
            hasLossCircle,
            routeRows,
            calls: window.__telCalls,
          });
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "TEL_UI_ERROR";
          out.textContent = String(err && err.stack ? err.stack : err);
          document.body.appendChild(out);
        }
      });
    </script>
    """

    inlined = inlined.replace("</body>", f"{mock_script}<script>{icons_js}</script><script>{app_js}</script>{driver}</body>")
    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_tel_ui_"))
    try:
        probe = tmp_dir / "tel_ui.html"
        probe.write_text(inlined, encoding="utf-8")
        proc = subprocess.run(
            [
                str(edge_bin),
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                f"--user-data-dir={tmp_dir / 'edge_p'}",
                "--window-size=1360,820",
                "--virtual-time-budget=5000",
                "--dump-dom",
                probe.as_uri(),
            ],
            capture_output=True,
            timeout=30,
        )
        dom = proc.stdout.decode("utf-8", errors="replace")
        err_m = re.search(r'<pre id="TEL_UI_ERROR">(.*?)</pre>', dom, re.S)
        assert not err_m, f"JS error: {err_m.group(1)}"
        m = re.search(r'<pre id="TEL_UI_RESULT">(.*?)</pre>', dom, re.S)
        assert m, "TEL_UI_RESULT not found"
        data = json.loads(m.group(1))

        assert data["serverHost"] == "iptv.example.com"
        assert data["serverIp"] == "203.0.113.10"
        assert data["duration"] == "00:01:15"
        assert data["durationAfterReset"] == "00:00:00"
        assert data["protocol"] == "HTTP / 8080"
        assert data["pingLast"] == "24,5 ms"
        assert data["lossTxt"] == "12,5%"
        assert data["jitterTxt"] == "4,1 ms"
        assert data["hasPolyline"] is True
        assert data["hasLossCircle"] is True
        assert data["routeRows"] == 2
        assert data["calls"]["start"] == 1
        assert data["calls"]["reset"] == 1
        assert 300 in data["calls"]["snapshots"]
        assert len(data["calls"]["traces"]) >= 1
        assert data["calls"]["stop"] == 0
        assert False in data["calls"]["visible"]
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
