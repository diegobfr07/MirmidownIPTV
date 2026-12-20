"""Testes completos da aba Booster e do servico app/services/booster_service.py:
- Allowlist rigida de processos criticos do Windows e do Mirmidown IPTV.
- Separacao estrita entre bloatwares e VPNs (desligada por padrao).
- Diagnostico de RAM, encerramento simulado, trim de working set, limpeza de miniaturas e prioridade ABOVE_NORMAL.
- Latencia DNS e aplicacao/restauracao DNS (Cloudflare, Google, DHCP) com UAC sob demanda e cancelamento (100% mocked).
- Integracao na ApiBridge e validacao real em Microsoft Edge headless (10 abas, icone rocket, busca global, 1024x640).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.booster_service import (
    BLOATWARE_TARGETS,
    DNS_PRESETS,
    PROTECTED_PROCESSES,
    VPN_TARGETS,
    BoosterService,
    ProcessSnapshot,
    is_protected_process,
)
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache


def test_allowlist_and_list_disjointness() -> None:
    bloat_keys = set(BLOATWARE_TARGETS.keys())
    vpn_keys = set(VPN_TARGETS.keys())
    assert bloat_keys.isdisjoint(PROTECTED_PROCESSES), "Bloatware nao pode colidir com allowlist protegida"
    assert vpn_keys.isdisjoint(PROTECTED_PROCESSES), "VPN nao pode colidir com allowlist protegida"
    assert bloat_keys.isdisjoint(vpn_keys), "VPNs devem ficar separadas da lista padrao de bloatwares"

    # Processos criticos e do proprio app jamais podem ser tocados
    for name in [
        "System",
        "system idle process",
        "csrss.exe",
        "csrss",
        "wininit.exe",
        "lsass.exe",
        "services.exe",
        "svchost.exe",
        "explorer.exe",
        "dwm.exe",
        "MsMpEng.exe",
        "MirmidownIPTV.exe",
        "MirmidownIPTV",
        "libmpv.exe",
        "msedgewebview2.exe",
        "python.exe",
    ]:
        assert is_protected_process(name, pid=9999) is True, f"Processo critico desprotegido: {name}"

    assert is_protected_process("ByteFence.exe", pid=0) is True
    assert is_protected_process("ByteFence.exe", pid=4) is True
    assert is_protected_process("ByteFence.exe", pid=os.getpid()) is True
    assert is_protected_process("ByteFence.exe", pid=os.getppid()) is True
    assert is_protected_process("ByteFence.exe", pid=4242) is False
    assert is_protected_process("iTopVPN.exe", pid=5252) is False


def test_scan_and_boost_mocked_with_vpn_separation() -> None:
    svc = BoosterService()

    fake_procs = [
        ProcessSnapshot(pid=4, name="System", rss_bytes=1 * 1024 * 1024),
        ProcessSnapshot(pid=100, name="svchost.exe", rss_bytes=300 * 1024 * 1024),
        ProcessSnapshot(pid=200, name="explorer.exe", rss_bytes=200 * 1024 * 1024),
        ProcessSnapshot(pid=300, name="MirmidownIPTV.exe", rss_bytes=150 * 1024 * 1024),
        ProcessSnapshot(pid=400, name="msedgewebview2.exe", rss_bytes=220 * 1024 * 1024),
        ProcessSnapshot(pid=500, name="WebCompanion.exe", rss_bytes=120 * 1024 * 1024),
        ProcessSnapshot(pid=600, name="DriverBooster.exe", rss_bytes=180 * 1024 * 1024),
        ProcessSnapshot(pid=700, name="iTopVPN.exe", rss_bytes=95 * 1024 * 1024),
        ProcessSnapshot(pid=800, name="notepad.exe", rss_bytes=30 * 1024 * 1024),
    ]
    ram_seq = iter([
        {"total_mb": 8192.0, "used_mb": 6000.0, "available_mb": 2192.0, "percent": 73.2},
        {"total_mb": 8192.0, "used_mb": 6000.0, "available_mb": 2192.0, "percent": 73.2},
        {"total_mb": 8192.0, "used_mb": 5600.0, "available_mb": 2592.0, "percent": 68.4},
    ])
    terminated: list[tuple[int, str]] = []
    trimmed_arg: list[str] = []

    svc.get_ram_info = lambda: next(ram_seq)  # type: ignore[method-assign]
    svc.enumerate_processes = lambda: fake_procs  # type: ignore[method-assign]
    svc._terminate_pid = lambda pid, name: (terminated.append((pid, name)) or True)  # type: ignore[method-assign]
    svc._trim_working_sets = lambda procs: (trimmed_arg.extend([p.name for p in procs]) or 2)  # type: ignore[method-assign]
    svc._set_current_process_priority_above_normal = lambda: True  # type: ignore[method-assign]

    # 1. Scan padrao (include_vpns=False): detecta apenas bloatwares, VPN fica informada separadamente
    scan_default = svc.scan(include_vpns=False)
    assert scan_default["detected_count"] == 2
    assert {p["name"] for p in scan_default["processes"]} == {"WebCompanion.exe", "DriverBooster.exe"}
    assert scan_default["estimated_free_mb"] == 300.0
    assert scan_default["vpn_detected_count"] == 1
    assert scan_default["vpn_processes"][0]["name"] == "iTopVPN.exe"

    # 2. run_boost(include_vpns=False): nao encerra VPN nem criticos e NAO limpa miniaturas
    res = svc.run_boost(include_vpns=False)
    assert res["ok"] is True
    assert {n for _pid, n in terminated} == {"WebCompanion.exe", "DriverBooster.exe"}
    assert res["closed_count"] == 2
    assert res["freed_mb"] == 400.0
    assert res["trimmed_count"] == 2
    assert "thumbs_removed" not in res
    assert res["priority_boosted"] is True
    assert "iTopVPN.exe" in trimmed_arg  # nao foi encerrado

    # 3. Scan e boost com include_vpns=True incluem iTopVPN.exe
    terminated.clear()
    svc.get_ram_info = lambda: {"total_mb": 8192.0, "used_mb": 5000.0, "available_mb": 3192.0, "percent": 61.0}  # type: ignore[method-assign]
    scan_vpn = svc.scan(include_vpns=True)
    assert scan_vpn["detected_count"] == 3
    assert {p["name"] for p in scan_vpn["processes"]} == {"WebCompanion.exe", "DriverBooster.exe", "iTopVPN.exe"}

    res_vpn = svc.run_boost(include_vpns=True)
    assert {n for _pid, n in terminated} == {"WebCompanion.exe", "DriverBooster.exe", "iTopVPN.exe"}
    assert res_vpn["closed_count"] == 3


def test_dns_benchmark_and_apply_restore_uac_mocked() -> None:
    svc = BoosterService()
    assert set(DNS_PRESETS.keys()) == {"cloudflare", "google", "auto"}

    # Benchmark paralelo escolhe Cloudflare (12.4 ms vs 24.8 ms)
    svc._probe_dns_udp_ms = lambda ip, timeout=1.5: 12.4 if ip == "1.1.1.1" else 24.8  # type: ignore[method-assign]
    bench = svc.benchmark_dns()
    assert bench["ok"] is True
    assert bench["latencies"] == {"cloudflare": 12.4, "google": 24.8}
    assert bench["fastest_preset"] == "cloudflare"

    # Benchmark resiliente quando todos dao timeout
    svc._probe_dns_udp_ms = lambda ip, timeout=1.5: None  # type: ignore[method-assign]
    bench_none = svc.benchmark_dns()
    assert bench_none["fastest_preset"] is None

    # Preset invalido
    inv = svc.apply_dns("quad9")
    assert inv["ok"] is False

    # Nao-admin + UAC cancelado pelo usuario
    captured_scripts: list[str] = []
    svc._is_admin = lambda: False  # type: ignore[method-assign]
    svc._run_powershell_elevated = lambda script, timeout=15.0: (  # type: ignore[method-assign]
        captured_scripts.append(script)
        or {"ok": False, "uac_cancelled": True, "returncode": 1223, "message": "Permissão de administrador cancelada. O DNS não foi alterado."}
    )
    cancelled = svc.apply_dns("cloudflare")
    assert cancelled["ok"] is False
    assert cancelled["uac_cancelled"] is True
    assert "1.1.1.1" in captured_scripts[0] and "1.0.0.1" in captured_scripts[0]

    # Nao-admin + UAC aceito -> aplica Google e depois restaura DHCP
    svc._run_powershell_elevated = lambda script, timeout=15.0: (  # type: ignore[method-assign]
        captured_scripts.append(script)
        or {"ok": True, "uac_cancelled": False, "returncode": 0, "message": "DNS aplicado com sucesso."}
    )
    svc.get_dns_status = lambda: {  # type: ignore[method-assign]
        "ok": True,
        "adapter": "Ethernet",
        "servers": ["8.8.8.8", "8.8.4.4"],
        "active_preset": "google",
        "presets": list(DNS_PRESETS.values()),
    }
    ok_google = svc.apply_dns("google")
    assert ok_google["ok"] is True
    assert ok_google["dns_status"]["active_preset"] == "google"
    assert "8.8.8.8" in captured_scripts[1] and "8.8.4.4" in captured_scripts[1]

    svc.get_dns_status = lambda: {  # type: ignore[method-assign]
        "ok": True,
        "adapter": "Ethernet",
        "servers": [],
        "active_preset": "auto",
        "presets": list(DNS_PRESETS.values()),
    }
    ok_auto = svc.apply_dns("auto")
    assert ok_auto["ok"] is True
    assert "-ResetServerAddresses" in captured_scripts[2]

    # Admin direto nao precisa de UAC
    hidden_calls: list[str] = []
    svc._is_admin = lambda: True  # type: ignore[method-assign]
    svc._run_powershell_hidden = lambda script, timeout=12.0: (hidden_calls.append(script) or (0, ""))  # type: ignore[method-assign]
    ok_admin = svc.apply_dns("cloudflare")
    assert ok_admin["ok"] is True
    assert len(hidden_calls) == 1


def test_api_bridge_exposes_booster_methods(tmp_path: Path) -> None:
    db_path = tmp_path / "booster_bridge.db"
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
        bridge._booster_service.scan = MagicMock(return_value={"ok": True, "detected_count": 1})  # type: ignore[method-assign]
        bridge._booster_service.run_boost = MagicMock(return_value={"ok": True, "freed_mb": 120.0})  # type: ignore[method-assign]
        bridge.clear_image_cache = MagicMock(return_value={"ok": True, "removed": 99})  # type: ignore[method-assign]
        bridge._booster_service.get_dns_status = MagicMock(return_value={"ok": True, "active_preset": "auto"})  # type: ignore[method-assign]
        bridge._booster_service.benchmark_dns = MagicMock(return_value={"ok": True, "fastest_preset": "cloudflare"})  # type: ignore[method-assign]
        bridge._booster_service.apply_dns = MagicMock(return_value={"ok": True, "preset": "cloudflare"})  # type: ignore[method-assign]

        assert bridge.booster_scan(True) == {"ok": True, "detected_count": 1}
        assert bridge.booster_activate(False) == {"ok": True, "freed_mb": 120.0}
        assert bridge.clear_image_cache.call_count == 0
        assert bridge.booster_get_dns_status() == {"ok": True, "active_preset": "auto"}
        assert bridge.booster_benchmark_dns() == {"ok": True, "fastest_preset": "cloudflare"}
        assert bridge.booster_apply_dns("cloudflare") == {"ok": True, "preset": "cloudflare"}
    finally:
        bridge.shutdown()
        db.close()


def test_booster_tab_and_interactions_in_edge() -> None:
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

    # Zero emojis Unicode
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(html) is None
    assert emoji_re.search(components_css) is None
    assert emoji_re.search(app_js) is None
    assert emoji_re.search(icons_js) is None

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html)
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{components_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)

    mock_script = r"""
    <script>
      window.__boosterCalls = { scans: [], activates: [], dnsApplies: [], globalSearches: [] };
      window.MirmidownPlayer = { init: () => {}, isActive: () => false, closePlayer: async () => {}, openItem: async () => {} };
      window.MirmidownApi = {
        consume_boot_bundle: async () => null,
        get_preloaded_catalog_bundle: async () => null,
        demote_thumbnails: async () => ({ ok: true }),
        get_bootstrap: async () => ({ revision: 1, sources: [], active_source: null, sync_state: { running: false }, batch_state: { running: false } }),
        get_download_status_map: async () => ({ active_count: 0, has_active: false, by_item_id: {}, by_url: {}, by_title: {} }),
        get_home_data: async () => ({ active_source: null, counts: { live: 0, movie: 0, series: 0 }, continue_watching: [], favorites: [], featured: null }),
        search_global: async (q) => {
          window.__boosterCalls.globalSearches.push(q);
          return { live: [], movie: [], series: [] };
        },
        booster_scan: async (includeVpns) => {
          window.__boosterCalls.scans.push(Boolean(includeVpns));
          const procs = [
            { pid: 500, name: "WebCompanion.exe", display_name: "Web Companion", category: "PUP / Adware", is_vpn: false, ram_mb: 120 },
          ];
          if (includeVpns) {
            procs.push({ pid: 700, name: "iTopVPN.exe", display_name: "iTop VPN", category: "VPN (bundled)", is_vpn: true, ram_mb: 95 });
          }
          return {
            ok: true,
            ram: { total_mb: 8192, used_mb: 5120, available_mb: 3072, percent: 62.5 },
            include_vpns: Boolean(includeVpns),
            detected_count: procs.length,
            estimated_free_mb: includeVpns ? 215 : 120,
            processes: procs,
            vpn_detected_count: 1,
            vpn_processes: [{ pid: 700, name: "iTopVPN.exe", display_name: "iTop VPN", category: "VPN (bundled)", is_vpn: true, ram_mb: 95 }],
            priority_boosted: false,
          };
        },
        booster_activate: async (includeVpns) => {
          window.__boosterCalls.activates.push(Boolean(includeVpns));
          return {
            ok: true,
            freed_mb: includeVpns ? 420 : 280,
            closed_count: includeVpns ? 2 : 1,
            priority_boosted: true,
          };
        },
        booster_get_dns_status: async () => ({
          ok: true,
          adapter: "Wi-Fi",
          servers: [],
          active_preset: "auto",
          presets: [],
        }),
        booster_benchmark_dns: async () => ({
          ok: true,
          latencies: { cloudflare: 11.2, google: 23.8 },
          fastest_preset: "cloudflare",
        }),
        booster_apply_dns: async (presetId) => {
          window.__boosterCalls.dnsApplies.push(presetId);
          if (presetId === "cloudflare") {
            return {
              ok: false,
              uac_cancelled: true,
              preset: presetId,
              message: "Permissão de administrador cancelada. O DNS não foi alterado.",
            };
          }
          return {
            ok: true,
            uac_cancelled: false,
            preset: presetId,
            message: "DNS Google aplicado com sucesso.",
            dns_status: { ok: true, adapter: "Wi-Fi", servers: ["8.8.8.8", "8.8.4.4"], active_preset: "google" },
          };
        },
      };
    </script>
    """

    driver = r"""
    <script>
      window.addEventListener("load", async () => {
        try {
          await new Promise((r) => setTimeout(r, 150));
          const navBtns = Array.from(document.querySelectorAll(".sidebar-nav .nav-btn"));
          const sidebarLabels = navBtns.map((b) => (b.querySelector("span:not(.nav-ico):not(.nav-badge)")?.textContent || "").trim());
          const boosterNavBtn = document.querySelector('.nav-btn[data-section="booster"]');
          const boosterHasRocketSvg = Boolean(boosterNavBtn && boosterNavBtn.querySelector("svg"));

          await window.MirmidownApp.navigate("booster");
          await new Promise((r) => setTimeout(r, 180));

          const topbarHidden = document.getElementById("topbar").classList.contains("topbar-hidden");
          const ramText = document.getElementById("booster-ram-text").textContent.trim();
          const vpnToggle = document.getElementById("booster-vpn-toggle");
          const vpnDefaultChecked = vpnToggle.checked;
          const initialRowsCount = document.querySelectorAll("#booster-proc-list .booster-proc-row").length;
          const cfFastVisible = !document.getElementById("dns-fast-cloudflare").classList.contains("hidden");
          const cfLatText = document.getElementById("dns-lat-cloudflare").textContent.trim();
          const gLatText = document.getElementById("dns-lat-google").textContent.trim();

          // Busca global com Enter na aba Booster
          const sInput = document.getElementById("global-search-input");
          sInput.value = "globo";
          document.getElementById("global-search-form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
          await new Promise((r) => setTimeout(r, 60));

          // Volta para Booster, liga toggle VPN -> reescaneia incluindo iTopVPN
          await window.MirmidownApp.navigate("booster");
          await new Promise((r) => setTimeout(r, 100));
          const toggle2 = document.getElementById("booster-vpn-toggle");
          toggle2.checked = true;
          toggle2.dispatchEvent(new Event("change", { bubbles: true }));
          await new Promise((r) => setTimeout(r, 100));
          const vpnRowsCount = document.querySelectorAll("#booster-proc-list .booster-proc-row").length;

          // Botao principal renomeado para apenas "Booster"
          const activateBtn = document.getElementById("btn-booster-activate");
          const activateBtnText = activateBtn.textContent.trim();
          activateBtn.click();
          await new Promise((r) => setTimeout(r, 120));
          const activateBtnTextAfter = activateBtn.textContent.trim();
          const resultText = document.getElementById("booster-result-banner").textContent.trim();

          // Aplicar Cloudflare (UAC cancelado)
          document.querySelector('[data-apply-dns="cloudflare"]').click();
          await new Promise((r) => setTimeout(r, 80));
          const dnsCancelMsg = document.getElementById("booster-dns-feedback").textContent.trim();

          // Aplicar Google (sucesso)
          document.querySelector('[data-apply-dns="google"]').click();
          await new Promise((r) => setTimeout(r, 80));
          const dnsGoogleMsg = document.getElementById("booster-dns-feedback").textContent.trim();
          const googleCardActive = document.querySelector('[data-dns-card="google"]').classList.contains("is-active");

          const out = document.createElement("pre");
          out.id = "BOOSTER_TEST_RESULT";
          out.textContent = JSON.stringify({
            sidebarLabels,
            boosterHasRocketSvg,
            topbarHidden,
            ramText,
            vpnDefaultChecked,
            initialRowsCount,
            vpnRowsCount,
            cfFastVisible,
            cfLatText,
            gLatText,
            activateBtnText,
            activateBtnTextAfter,
            resultText,
            dnsCancelMsg,
            dnsGoogleMsg,
            googleCardActive,
            calls: window.__boosterCalls,
          });
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "BOOSTER_TEST_ERROR";
          out.textContent = String(err && err.stack ? err.stack : err);
          document.body.appendChild(out);
        }
      });
    </script>
    """

    inlined = inlined.replace("</body>", f"{mock_script}<script>{icons_js}</script><script>{app_js}</script>{driver}</body>")
    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_booster_"))
    try:
        probe = tmp_dir / "booster.html"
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
        err_m = re.search(r'<pre id="BOOSTER_TEST_ERROR">(.*?)</pre>', dom, re.S)
        assert not err_m, f"JS error: {err_m.group(1)}"
        m = re.search(r'<pre id="BOOSTER_TEST_RESULT">(.*?)</pre>', dom, re.S)
        assert m, "BOOSTER_TEST_RESULT not found"
        data = json.loads(m.group(1))

        assert data["sidebarLabels"] == [
            "Início", "TV ao vivo", "Filmes", "Séries",
            "Favoritos", "Downloads", "Listas", "Booster", "Configurações", "Ajuda",
        ]
        assert data["boosterHasRocketSvg"] is True
        assert data["topbarHidden"] is False
        assert data["ramText"] == "5,0 GB / 8,0 GB"
        assert data["vpnDefaultChecked"] is False
        assert data["initialRowsCount"] == 1
        assert data["vpnRowsCount"] == 2
        assert data["cfFastVisible"] is True
        assert data["cfLatText"] == "11 ms"
        assert data["gLatText"] == "24 ms"
        assert data["activateBtnText"] == "Booster"
        assert data["activateBtnTextAfter"] == "Booster"
        assert "420 MB liberado(s)" in data["resultText"]
        assert "2 processo(s) encerrado(s)" in data["resultText"]
        assert "miniatura" not in data["resultText"].lower()
        assert "cancelada" in data["dnsCancelMsg"]
        assert "Google aplicado" in data["dnsGoogleMsg"]
        assert data["googleCardActive"] is True
        assert data["calls"]["globalSearches"] == ["globo"]
        assert True in data["calls"]["activates"]
        assert data["calls"]["dnsApplies"] == ["cloudflare", "google"]
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_auto_boost_on_startup_persistence_and_factory_reset(tmp_path: Path) -> None:
    db_path = tmp_path / "autoboost.db"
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
        assert bridge.get_settings()["auto_boost_on_startup"] is False
        assert bridge.get_bootstrap()["auto_boost_on_startup"] is False

        bridge.save_settings({"auto_boost_on_startup": True})
        assert bridge.get_settings()["auto_boost_on_startup"] is True
        assert bridge.get_bootstrap()["auto_boost_on_startup"] is True

        # Salvar outra preferencia sem enviar auto_boost_on_startup preserva o valor
        bridge.save_settings({"hwdec": "d3d11va"})
        assert bridge.get_settings()["auto_boost_on_startup"] is True

        # Restauracao de fabrica volta auto_boost_on_startup para False
        res = bridge.factory_reset()
        assert res["ok"] is True
        assert bridge.get_settings()["auto_boost_on_startup"] is False
        assert bridge.get_bootstrap()["auto_boost_on_startup"] is False
    finally:
        bridge.shutdown()
        db.close()


def test_auto_boost_on_startup_trigger_and_settings_toggle_in_edge() -> None:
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

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html)
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{components_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)

    mock_script = r"""
    <script>
      window.__autoBoostCalls = [];
      window.__savedAutoBoost = [];
      window.__autoBoostEnabled = true;
      window.MirmidownPlayer = { init: () => {}, isActive: () => false, closePlayer: async () => {}, openItem: async () => {} };
      window.MirmidownApi = {
        consume_boot_bundle: async () => null,
        get_preloaded_catalog_bundle: async () => null,
        start_boot_preload: async () => ({ ok: true }),
        get_boot_preload_status: async () => ({ done: true, skipped: true, progress: 100 }),
        demote_thumbnails: async () => ({ ok: true }),
        get_bootstrap: async () => ({
          revision: 1,
          sources: [],
          active_source: null,
          has_active_source: false,
          downloads_active_count: 0,
          sync_state: { running: false },
          batch_state: { running: false },
          auto_boost_on_startup: window.__autoBoostEnabled,
        }),
        get_download_status_map: async () => ({ active_count: 0, has_active: false, by_item_id: {}, by_url: {}, by_title: {} }),
        get_download_settings: async () => ({ ok: true, max_concurrent: 0, speed_limit_mbs: 0 }),
        list_sources: async () => [],
        get_sync_status: async () => ({ running: false }),
        get_batch_import_status: async () => ({ running: false }),
        get_playlist_analysis_status: async () => ({ running: false }),
        get_home_data: async () => ({ active_source: null, counts: { live: 0, movie: 0, series: 0 }, continue_watching: [], favorites: [], featured: null }),
        get_settings: async () => ({
          hwdec: "auto-safe",
          default_aspect_ratio: "auto",
          reconnect_max_attempts: 3,
          cache_secs: 30,
          timeshift_enabled: true,
          timeshift_max_disk_mb: 8192,
          timeshift_max_minutes: 120,
          downloads_dir: "C:\\Videos",
          auto_boost_on_startup: window.__autoBoostEnabled,
          mpv_version: "0.42.0",
          db_path: "C:\\temp\\test.db",
        }),
        save_settings: async (payload) => {
          window.__autoBoostEnabled = Boolean(payload.auto_boost_on_startup);
          window.__savedAutoBoost.push(Boolean(payload.auto_boost_on_startup));
          return { ok: true, settings: { ...payload, auto_boost_on_startup: window.__autoBoostEnabled } };
        },
        booster_activate: async (includeVpns) => {
          window.__autoBoostCalls.push(Boolean(includeVpns));
          return { ok: true, freed_mb: 180, closed_count: 1, priority_boosted: true };
        },
      };
    </script>
    """

    driver = r"""
    <script>
      window.addEventListener("load", async () => {
        try {
          // Aguarda boot + agendamento em background do auto-boost (120ms)
          await new Promise((r) => setTimeout(r, 420));
          const startupCalls = [...window.__autoBoostCalls];

          await window.MirmidownApp.navigate("settings");
          await new Promise((r) => setTimeout(r, 120));
          const toggle = document.getElementById("pref-auto-boost");
          const initialChecked = toggle.checked;
          const rowText = document.getElementById("pref-auto-boost-row").textContent || "";

          toggle.checked = false;
          toggle.dispatchEvent(new Event("change", { bubbles: true }));
          await new Promise((r) => setTimeout(r, 100));

          const out = document.createElement("pre");
          out.id = "AUTOBOOST_UI_RESULT";
          out.textContent = JSON.stringify({
            startupCalls,
            initialChecked,
            rowText,
            savedAutoBoost: window.__savedAutoBoost,
          });
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "AUTOBOOST_UI_ERROR";
          out.textContent = String(err && err.stack ? err.stack : err);
          document.body.appendChild(out);
        }
      });
    </script>
    """

    inlined = inlined.replace("</body>", f"{mock_script}<script>{icons_js}</script><script>{app_js}</script>{driver}</body>")
    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_autoboost_"))
    try:
        probe = tmp_dir / "autoboost.html"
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
        err_m = re.search(r'<pre id="AUTOBOOST_UI_ERROR">(.*?)</pre>', dom, re.S)
        assert not err_m, f"JS error: {err_m.group(1)}"
        m = re.search(r'<pre id="AUTOBOOST_UI_RESULT">(.*?)</pre>', dom, re.S)
        assert m, "AUTOBOOST_UI_RESULT not found"
        data = json.loads(m.group(1))

        assert data["startupCalls"] == [False]
        assert data["initialChecked"] is True
        assert "Boost automático ao iniciar" in data["rowText"]
        assert "RAM" in data["rowText"]
        assert data["savedAutoBoost"] == [False]
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_booster_priority_handles_64bit_void_p_current_process() -> None:
    import sys

    from app.utils.ram_watchdog import get_process_working_set_bytes

    if sys.platform != "win32":
        return

    # Reproduz a configuracao de ctypes feita pelo RamWatchdog (GetCurrentProcess.restype = c_void_p)
    rss = get_process_working_set_bytes()
    assert rss > 0

    svc = BoosterService()
    assert svc._set_current_process_priority_above_normal() is True
