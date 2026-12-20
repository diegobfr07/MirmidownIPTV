"""Testes do slider de Duracao do Timeshift (30 min a 2h, padrao 2h -> 8192 MB) e stepper escuro sem setas nativas."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from collections import namedtuple
from pathlib import Path
from typing import Any

from app.core.config import (
    DEFAULT_TIMESHIFT_MAX_DISK_MB,
    DEFAULT_TIMESHIFT_MINUTES,
    TIMESHIFT_MINUTES_TO_DISK_MB,
    AppPaths,
    normalize_timeshift_minutes,
    timeshift_disk_mb_to_minutes,
    timeshift_minutes_to_disk_mb,
)
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.playback_service import (
    DEMUXER_MAX_BACK_BYTES_CAP,
    DEMUXER_MAX_BYTES_CAP,
    PlaybackEngine,
)
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache


def _make_bridge(tmp_path: Path) -> tuple[Database, ApiBridge]:
    db_path = tmp_path / "ts_slider.db"
    db = Database(db_path)
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    sm = SourceManager(srepo, mrepo, MemoryCredentialStore())
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo)
    dl_dir = tmp_path / "downloads"
    ds.set_downloads_dir(dl_dir)
    ic = ImageCache(tmp_path / "img_cache")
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


def test_timeshift_duration_mapping_defaults_and_free_disk_safety(tmp_path: Path, monkeypatch) -> None:
    assert DEFAULT_TIMESHIFT_MINUTES == 120
    assert DEFAULT_TIMESHIFT_MAX_DISK_MB == 8192
    assert TIMESHIFT_MINUTES_TO_DISK_MB == {30: 2048, 60: 4096, 90: 6144, 120: 8192}

    assert timeshift_minutes_to_disk_mb(30) == 2048
    assert timeshift_minutes_to_disk_mb(60) == 4096
    assert timeshift_minutes_to_disk_mb(90) == 6144
    assert timeshift_minutes_to_disk_mb(120) == 8192

    assert timeshift_disk_mb_to_minutes(2048) == 30
    assert timeshift_disk_mb_to_minutes(4096) == 60
    assert timeshift_disk_mb_to_minutes(6144) == 90
    assert timeshift_disk_mb_to_minutes(8192) == 120
    assert timeshift_disk_mb_to_minutes(1024) == 30
    assert timeshift_disk_mb_to_minutes(16384) == 120
    assert normalize_timeshift_minutes(75) == 90

    db, bridge = _make_bridge(tmp_path)
    try:
        # 1) Banco novo: padrao 2h (120 min -> 8192 MB)
        s0 = bridge.get_settings()
        assert s0["timeshift_max_disk_mb"] == 8192
        assert s0["timeshift_max_minutes"] == 120
        assert bridge._engine is not None
        assert bridge._engine._timeshift_max_seconds == 7200

        # 2) Salva 30 min -> 2048 MB e aplica cache-secs=1800 no PlaybackEngine
        saved = bridge.save_settings(
            {
                "hwdec": "auto-safe",
                "default_aspect_ratio": "auto",
                "reconnect_max_attempts": 4,
                "cache_secs": 30,
                "timeshift_enabled": True,
                "timeshift_max_minutes": 30,
                "timeshift_max_disk_mb": 2048,
            }
        )
        assert saved["ok"] is True
        assert saved["settings"]["timeshift_max_disk_mb"] == 2048
        assert saved["settings"]["timeshift_max_minutes"] == 30
        assert bridge._engine._timeshift_max_seconds == 1800

        # 3) Protecao de espaco livre + tetos de RAM 256 MiB preservados
        Usage = namedtuple("usage", ["total", "used", "free"])
        monkeypatch.setattr(shutil, "disk_usage", lambda _p: Usage(10 * 1024**3, 8 * 1024**3, 1536 * 1024**2))
        recorded: dict[str, Any] = {}

        class _FakeMpv(dict):
            def __setitem__(self, k: str, v: Any) -> None:
                super().__setitem__(k, v)
                recorded[k] = v

        bridge._engine.configure_timeshift(enabled=True, max_disk_mb=8192, max_minutes=90)
        bridge._engine._apply_stream_cache_profile(_FakeMpv(), is_live=True)
        assert recorded["cache-secs"] == 5400.0
        assert int(recorded["demuxer-max-bytes"]) <= DEMUXER_MAX_BYTES_CAP
        assert int(recorded["demuxer-max-back-bytes"]) <= DEMUXER_MAX_BACK_BYTES_CAP
    finally:
        bridge.shutdown()
        db.close()


def test_timeshift_slider_and_dark_reconnect_stepper_in_real_edge() -> None:
    root = Path(__file__).resolve().parents[1]
    css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")

    # 1) CSS remove setinhas brancas nativas e aplica color-scheme: dark
    assert "::-webkit-inner-spin-button" in css
    assert "::-webkit-outer-spin-button" in css
    assert "-webkit-appearance: none;" in css
    assert "color-scheme: dark;" in css
    assert "Limite de disco Timeshift (MB)" not in app_js

    # 2) Blindagem absoluta dos 5 arquivos protegidos pela Regra Zero
    expected_shielded = {
        "app/main.py": "3C1FCC25C7CB9242FDDE08907A37612EC74F4711FD8B848FCC8E4BD0542C7403",
        "app/desktop/win32_host.py": "CD7920602C7279D3AB9164644136E43FDE8C474D89CF138F00A3A796DDEF248D",
        "app/core/security.py": "E0F8E226EB8BD7A771BD0F02E8881358BEEC1BFEB62E61B3331902F4F65BA59D",
        "app/utils/ram_watchdog.py": "4B5F5754AECABFF863D5E900070748A4A48CABA0E4114F785AFB5B3AF76F9423",
        "app/services/download_service.py": "DC489FC6A674B35DFFFD53B8BE337EE94DC14E9E9F30D359925B286D689CBEBC",
    }
    for rel, sha in expected_shielded.items():
        actual = hashlib.sha256((root / rel).read_bytes()).hexdigest().upper()
        assert actual == sha, f"Arquivo blindado modificado: {rel}"

    # 3) Validacao DOM/JS real no Microsoft Edge headless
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
      window.__savedSettings = [];
      window.__mockDiskMb = 8192;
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
          sources: [{ id: 1, name: "Lista BR", is_active: true, last_status: "ok", item_count: 10 }],
          active_source: { id: 1, name: "Lista BR", is_active: true, last_status: "ok", item_count: 10 },
          has_active_source: true,
          downloads_active_count: 0,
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
        get_download_status_map: async () => ({ active_count: 0, has_active: false, by_item_id: {}, by_url: {}, by_title: {} }),
        get_download_settings: async () => ({ ok: true, max_concurrent: 0, speed_limit_mbs: 0 }),
        save_download_settings: async (mc, sl) => ({ ok: true, max_concurrent: mc, speed_limit_mbs: sl }),
        get_settings: async () => ({
          hwdec: "auto-safe",
          default_aspect_ratio: "auto",
          reconnect_max_attempts: 3,
          cache_secs: 30,
          timeshift_enabled: true,
          timeshift_max_disk_mb: window.__mockDiskMb,
          timeshift_max_minutes: window.__mockDiskMb === 4096 ? 60 : 120,
          downloads_dir: "C:\\Videos\\MirmidownIPTV",
          mpv_version: "0.42.0",
          db_path: "C:\\temp\\test.db",
        }),
        save_settings: async (payload) => {
          window.__savedSettings.push(payload);
          return { ok: true, settings: payload };
        },
      };
    </script>
    """

    test_driver = r"""
    <script>
      window.addEventListener("load", async () => {
        try {
          // 1) Banco novo / padrao (8192 -> 120 min = 2h)
          await window.MirmidownApp.navigate("settings");
          await new Promise((r) => setTimeout(r, 150));

          const view = document.getElementById("view-settings");
          const hasOldDiskInput = Boolean(view.querySelector("#pref-ts-disk"));
          const hasOldDiskLabel = (view.textContent || "").includes("Limite de disco Timeshift (MB)");
          const tsSlider = view.querySelector("#pref-ts-duration");
          const tsLabel = view.querySelector("#pref-ts-duration-label");
          const tsHint = view.querySelector("#pref-ts-duration-hint");
          const tsWrap = view.querySelector("#pref-ts-duration-wrap");
          const tsSel = view.querySelector("#pref-ts-enabled");
          const saveBtn = view.querySelector("#pref-save-btn");

          const initDefault = {
            val: tsSlider.value,
            hasDuplicatePill: Boolean(tsLabel),
            hint: tsHint.textContent.trim(),
            hasPurpleClass: tsSlider.classList.contains("dl-speed-slider"),
          };

          // Percorre os 4 degraus (30, 60, 90, 120) e salva cada um
          const stepsReport = [];
          for (const step of ["30", "60", "90", "120"]) {
            tsSlider.value = step;
            tsSlider.dispatchEvent(new Event("input", { bubbles: true }));
            saveBtn.click();
            await new Promise((r) => setTimeout(r, 40));
            const lastSaved = window.__savedSettings[window.__savedSettings.length - 1];
            stepsReport.push({
              step,
              hint: tsHint.textContent.trim(),
              savedDiskMb: lastSaved.timeshift_max_disk_mb,
              savedMin: lastSaved.timeshift_max_minutes,
            });
          }

          // Desativar Timeshift reduz opacidade e desabilita slider; reativar restaura
          tsSel.value = "0";
          tsSel.dispatchEvent(new Event("change", { bubbles: true }));
          await new Promise((r) => setTimeout(r, 240));
          const disabledState = {
            hasDisabledClass: tsWrap.classList.contains("is-disabled"),
            sliderDisabled: tsSlider.disabled,
            opacity: getComputedStyle(tsWrap).opacity,
            pointerEvents: getComputedStyle(tsWrap).pointerEvents,
          };
          tsSel.value = "1";
          tsSel.dispatchEvent(new Event("change", { bubbles: true }));
          const reenabledState = {
            hasDisabledClass: tsWrap.classList.contains("is-disabled"),
            sliderDisabled: tsSlider.disabled,
          };

          // Stepper escuro de Tentativas de reconexao (#pref-reconnect) + botoes -/+ e badges de download sem borda
          const recInp = view.querySelector("#pref-reconnect");
          const recInc = view.querySelector("#pref-reconnect-inc");
          const recDec = view.querySelector("#pref-reconnect-dec");
          const concBadge = view.querySelector("#dl-max-concurrent-label");
          const speedBadge = view.querySelector("#dl-speed-limit-label");
          const borderlessSettings = {
            decBorderTop: getComputedStyle(recDec).borderTopWidth,
            decBg: getComputedStyle(recDec).backgroundColor,
            incBorderTop: getComputedStyle(recInc).borderTopWidth,
            incBg: getComputedStyle(recInc).backgroundColor,
            concBorderTop: getComputedStyle(concBadge).borderTopWidth,
            concBg: getComputedStyle(concBadge).backgroundColor,
            concShadow: getComputedStyle(concBadge).boxShadow,
            concTabNums: getComputedStyle(concBadge).fontVariantNumeric,
            speedBorderTop: getComputedStyle(speedBadge).borderTopWidth,
            speedBg: getComputedStyle(speedBadge).backgroundColor,
            speedShadow: getComputedStyle(speedBadge).boxShadow,
            speedTabNums: getComputedStyle(speedBadge).fontVariantNumeric,
          };
          recInc.click();
          recInc.click();
          const afterInc = recInp.value;
          recDec.click();
          const afterDec = recInp.value;
          saveBtn.click();
          await new Promise((r) => setTimeout(r, 40));
          const savedReconnect = window.__savedSettings[window.__savedSettings.length - 1].reconnect_max_attempts;

          // 2) Valor legado do banco (4096 MB) posiciona slider em 60 (1h / 4 GB)
          window.__mockDiskMb = 4096;
          await window.MirmidownApp.navigate("settings");
          await new Promise((r) => setTimeout(r, 150));
          const legacyState = {
            val: view.querySelector("#pref-ts-duration").value,
            hasDuplicatePill: Boolean(view.querySelector("#pref-ts-duration-label")),
            hint: view.querySelector("#pref-ts-duration-hint").textContent.trim(),
          };

          const out = document.createElement("pre");
          out.id = "TEST_TS_REPORT";
          out.textContent = JSON.stringify({
            hasOldDiskInput,
            hasOldDiskLabel,
            initDefault,
            stepsReport,
            disabledState,
            reenabledState,
            afterInc,
            afterDec,
            savedReconnect,
            borderlessSettings,
            legacyState,
          });
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "TEST_TS_REPORT";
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

    with tempfile.TemporaryDirectory(prefix="mirmidown_ts_slider_dom_") as tdir:
        page = Path(tdir) / "test_ts.html"
        page.write_text(inlined, encoding="utf-8")
        proc = subprocess.run(
            [
                str(edge_bin),
                "--headless",
                "--disable-gpu",
                "--no-sandbox",
                f"--user-data-dir={Path(tdir) / 'edge_profile'}",
                "--virtual-time-budget=4000",
                "--dump-dom",
                page.as_uri(),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        m = re.search(r'<pre id="TEST_TS_REPORT">(.*?)</pre>', proc.stdout or "", re.DOTALL)
        assert m is not None, f"Relatorio DOM nao encontrado. stderr={proc.stderr[:400]}"
        rep = json.loads(m.group(1).replace("&quot;", '"'))
        assert "error" not in rep, f"Erro JS: {rep}"

        assert rep["hasOldDiskInput"] is False
        assert rep["hasOldDiskLabel"] is False
        assert rep["initDefault"]["val"] == "120"
        assert rep["initDefault"]["hasDuplicatePill"] is False
        assert "8 GB" in rep["initDefault"]["hint"]
        assert rep["initDefault"]["hasPurpleClass"] is True

        expected_steps = [
            ("30", "2 GB", 2048, 30),
            ("60", "4 GB", 4096, 60),
            ("90", "6 GB", 6144, 90),
            ("120", "8 GB", 8192, 120),
        ]
        for got, (st, gb_txt, mb, mins) in zip(rep["stepsReport"], expected_steps):
            assert got["step"] == st
            assert gb_txt in got["hint"]
            assert got["savedDiskMb"] == mb
            assert got["savedMin"] == mins

        assert rep["disabledState"]["hasDisabledClass"] is True
        assert rep["disabledState"]["sliderDisabled"] is True
        assert float(rep["disabledState"]["opacity"]) <= 0.5
        assert rep["disabledState"]["pointerEvents"] == "none"
        assert rep["reenabledState"]["hasDisabledClass"] is False
        assert rep["reenabledState"]["sliderDisabled"] is False

        assert rep["afterInc"] == "5"
        assert rep["afterDec"] == "4"
        assert rep["savedReconnect"] == 4

        bs = rep["borderlessSettings"]
        assert bs["decBorderTop"] == "0px" and bs["decBg"] == "rgba(0, 0, 0, 0)"
        assert bs["incBorderTop"] == "0px" and bs["incBg"] == "rgba(0, 0, 0, 0)"
        assert bs["concBorderTop"] == "0px" and bs["concBg"] == "rgba(0, 0, 0, 0)" and bs["concShadow"] == "none"
        assert "tabular-nums" in bs["concTabNums"]
        assert bs["speedBorderTop"] == "0px" and bs["speedBg"] == "rgba(0, 0, 0, 0)" and bs["speedShadow"] == "none"
        assert "tabular-nums" in bs["speedTabNums"]

        assert rep["legacyState"]["val"] == "60"
        assert rep["legacyState"]["hasDuplicatePill"] is False
        assert "4 GB" in rep["legacyState"]["hint"]
