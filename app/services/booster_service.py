"""Servico Booster de desempenho e estabilidade para IPTV (100% stdlib + Win32 ctypes, sem psutil).

Curadoria segura de processos/bloatwares e filtro de adaptadores fisicos inspirados no
Aika Optimizer (C:\\Users\\diego\\Desktop\\AikaOptimizer), com allowlist rigida protegendo
Windows, antivirus, runtime WebView2/libmpv e o proprio Mirmidown IPTV.
"""

from __future__ import annotations

import base64
import concurrent.futures
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import logging
import os
import socket
import statistics
import struct
import subprocess
import sys
import time
from typing import Any, Callable

logger = logging.getLogger("mirmidown.booster")

IS_WINDOWS = sys.platform == "win32"

# Constantes Win32
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
TH32CS_SNAPPROCESS = 0x00000002
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_SET_QUOTA = 0x0100
PROCESS_VM_READ = 0x0010
SEE_MASK_NOCLOSEPROCESS = 0x00000040
SW_HIDE = 0
INFINITE = 0xFFFFFFFF
ERROR_CANCELLED = 1223
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x00000102
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0


@dataclass(slots=True)
class ProcessSnapshot:
    pid: int
    name: str
    rss_bytes: int = 0


# =====================================================================
# ALLOWLIST RIGIDA (NUNCA ENCERRAR, NUNCA TRIMAR, NUNCA INTERFERIR)
# =====================================================================
PROTECTED_PROCESSES: frozenset[str] = frozenset({
    # Kernel e Sistema Windows
    "system",
    "system idle process",
    "registry",
    "smss.exe",
    "csrss.exe",
    "wininit.exe",
    "winlogon.exe",
    "services.exe",
    "lsass.exe",
    "lsaiso.exe",
    "svchost.exe",
    "dwm.exe",
    "explorer.exe",
    "logonui.exe",
    "userinit.exe",
    "fontdrvhost.exe",
    "taskhostw.exe",
    "taskhost.exe",
    "wlms.exe",
    "spoolsv.exe",
    "sihost.exe",
    "wmiprvse.exe",
    "winmgmt.exe",
    "runtimebroker.exe",
    "shellexperiencehost.exe",
    "searchindexer.exe",
    "searchhost.exe",
    "searchapp.exe",
    "startmenuexperiencehost.exe",
    "textinputhost.exe",
    "systemsettingsbroker.exe",
    "applicationframehost.exe",
    "audiodg.exe",
    "conhost.exe",
    "ctfmon.exe",
    "dllhost.exe",
    "dashost.exe",
    "memory compression",
    "ntoskrnl.exe",
    "werfault.exe",
    # Mirmidown IPTV e runtime
    "mirmidowniptv.exe",
    "mirmidown.exe",
    "msedgewebview2.exe",
    "webview2.exe",
    "libmpv.exe",
    "mpv.exe",
    "python.exe",
    "pythonw.exe",
    "py.exe",
    # Antivirus e seguranca bancaria
    "msmpeng.exe",
    "msseces.exe",
    "nissrv.exe",
    "securityhealthservice.exe",
    "securityhealthsystray.exe",
    "windefend.exe",
    "smartscreen.exe",
    "avp.exe",
    "avgui.exe",
    "avguard.exe",
    "nortonsecurity.exe",
    "ekrn.exe",
    "bdagent.exe",
    "mcshield.exe",
    "mcafeefire.exe",
    "360safe.exe",
    "360tray.exe",
    "360sd.exe",
    "360svc.exe",
    "warsaw.exe",
    "gbpsv.exe",
    "core.exe",
    "g-buster browser defense.exe",
    "gas tecnologia.exe",
    "gastecnologia.exe",
    "diebold.exe",
    # Comunicacao, perifericos e drivers
    "discord.exe",
    "discordptb.exe",
    "discordcanary.exe",
    "teams.exe",
    "ms-teams.exe",
    "skype.exe",
    "zoom.exe",
    "whatsapp.exe",
    "razer synapse 3.exe",
    "rzsynapse.exe",
    "lghub.exe",
    "ghub.exe",
    "logioptions.exe",
    "logioptionsplus.exe",
    "icue.exe",
    "steelseriesengine.exe",
    "obs64.exe",
    "obs.exe",
    "nvidia share.exe",
    "nvcontainer.exe",
})

# Nomes base (sem .exe) tambem protegidos para defesa em profundidade
_PROTECTED_STEMS: frozenset[str] = frozenset({
    "system",
    "system idle process",
    "registry",
    "csrss",
    "wininit",
    "winlogon",
    "lsass",
    "services",
    "svchost",
    "explorer",
    "dwm",
    "msmpeng",
    "mirmidowniptv",
    "mirmidown",
    "libmpv",
    "mpv",
    "msedgewebview2",
})


# =====================================================================
# CURADORIA SEGURA DE BLOATWARES / PUPs / APPS PESADOS EM SEGUNDO PLANO
# (Referencia: Aika Optimizer game_booster.py + PUPs comuns no Windows)
# =====================================================================
BLOATWARE_TARGETS: dict[str, tuple[str, str]] = {
    # PUPs / Adware / Bundled
    "bytefence.exe": ("ByteFence Anti-Malware", "PUP / Adware"),
    "bytefenceservice.exe": ("ByteFence Service", "PUP / Adware"),
    "webcompanion.exe": ("Web Companion", "PUP / Adware"),
    "webcompanionhelper.exe": ("Web Companion Helper", "PUP / Adware"),
    "webcompanionupdater.exe": ("Web Companion Updater", "PUP / Adware"),
    "lavasoft.wca.exe": ("Lavasoft Web Companion", "PUP / Adware"),
    "lavasoft.webcompanion.exe": ("Lavasoft Web Companion", "PUP / Adware"),
    "baidu.exe": ("Baidu", "PUP / Adware"),
    "baiduan.exe": ("Baidu Antivirus", "PUP / Adware"),
    "hao123.exe": ("Hao123", "PUP / Adware"),
    "segurazo.exe": ("Segurazo", "PUP / Adware"),
    "segurazoclient.exe": ("Segurazo Client", "PUP / Adware"),
    "sauri.exe": ("SAntivirus", "PUP / Adware"),
    "santivirusclient.exe": ("SAntivirus Client", "PUP / Adware"),
    "wavebrowser.exe": ("Wave Browser", "PUP / Adware"),
    "shiftbrowser.exe": ("Shift Browser", "PUP / Adware"),
    "onebrowser.exe": ("OneBrowser", "PUP / Adware"),
    "ravendpoint.exe": ("RAV Endpoint", "PUP / Bundled"),
    "ravbg64.exe": ("RAV Background", "PUP / Bundled"),
    "rsengine.exe": ("ReasonLabs Engine", "PUP / Bundled"),
    # Atualizadores de driver / limpadores / tray bloat
    "driverbooster.exe": ("Driver Booster", "Bloatware"),
    "dbupdate.exe": ("Driver Booster Updater", "Bloatware"),
    "advancedsystemcare.exe": ("Advanced SystemCare", "Bloatware"),
    "asctray.exe": ("Advanced SystemCare Tray", "Bloatware"),
    "ascservice.exe": ("Advanced SystemCare Service", "Bloatware"),
    "ccleaner.exe": ("CCleaner", "Bloatware"),
    "ccleaner64.exe": ("CCleaner", "Bloatware"),
    "ccupdate.exe": ("CCleaner Updater", "Bloatware"),
    "wisecare365.exe": ("Wise Care 365", "Bloatware"),
    "wisetray.exe": ("Wise Care Tray", "Bloatware"),
    "glaryutilities.exe": ("Glary Utilities", "Bloatware"),
    "drivereasy.exe": ("Driver Easy", "Bloatware"),
    "driverpack.exe": ("DriverPack", "Bloatware"),
    "driverhub.exe": ("DriverHub", "Bloatware"),
    "mcafeewebadvisor.exe": ("McAfee WebAdvisor", "Bloatware"),
    # Atualizadores, nuvem, launchers e processos ociosos pesados
    "googleupdate.exe": ("Google Update", "Atualizador"),
    "googlecrashhandler.exe": ("Google Crash Handler", "Atualizador"),
    "googlecrashhandler64.exe": ("Google Crash Handler", "Atualizador"),
    "software_reporter_tool.exe": ("Chrome Reporter Tool", "Segundo plano"),
    "msedgeupdate.exe": ("Edge Update", "Atualizador"),
    "adobearm.exe": ("Adobe Update Manager", "Atualizador"),
    "adobeupdateservice.exe": ("Adobe Update Service", "Atualizador"),
    "acrotray.exe": ("Adobe Acrobat Tray", "Segundo plano"),
    "ccxprocess.exe": ("Adobe Creative Cloud", "Segundo plano"),
    "adobeipcbroker.exe": ("Adobe IPC Broker", "Segundo plano"),
    "armsvc.exe": ("Adobe ARM Service", "Atualizador"),
    "onedrive.exe": ("Microsoft OneDrive", "Sincronização"),
    "googledrivesync.exe": ("Google Drive Sync", "Sincronização"),
    "googledrivefs.exe": ("Google Drive", "Sincronização"),
    "dropbox.exe": ("Dropbox", "Sincronização"),
    "dropboxupdate.exe": ("Dropbox Update", "Atualizador"),
    "megasync.exe": ("MEGAsync", "Sincronização"),
    "boxsync.exe": ("Box Sync", "Sincronização"),
    "icloud.exe": ("iCloud", "Sincronização"),
    "epicgameslauncher.exe": ("Epic Games Launcher", "Launcher"),
    "epicwebhelper.exe": ("Epic Web Helper", "Launcher"),
    "eadesktop.exe": ("EA Desktop", "Launcher"),
    "eabackgroundservice.exe": ("EA Background Service", "Launcher"),
    "origin.exe": ("Origin", "Launcher"),
    "originwebhelperservice.exe": ("Origin Helper", "Launcher"),
    "ubisoftconnect.exe": ("Ubisoft Connect", "Launcher"),
    "upc.exe": ("Ubisoft Connect", "Launcher"),
    "uplay.exe": ("Uplay", "Launcher"),
    "battle.net.exe": ("Battle.net", "Launcher"),
    "riotclientservices.exe": ("Riot Client", "Launcher"),
    "riotclientux.exe": ("Riot Client UX", "Launcher"),
    "goggalaxy.exe": ("GOG Galaxy", "Launcher"),
    "utorrent.exe": ("uTorrent", "Torrent"),
    "bittorrent.exe": ("BitTorrent", "Torrent"),
    "qbittorrent.exe": ("qBittorrent", "Torrent"),
    "spotifywebhelper.exe": ("Spotify Web Helper", "Segundo plano"),
    "cortana.exe": ("Cortana", "Segundo plano"),
    "yourphone.exe": ("Vincular ao Celular", "Segundo plano"),
    "phoneexperiencehost.exe": ("Vincular ao Celular", "Segundo plano"),
    "gamebarpresencewriter.exe": ("Xbox Game Bar", "Segundo plano"),
}


# =====================================================================
# LISTA SEPARADA DE VPNs (DESLIGADA POR PADRAO)
# =====================================================================
VPN_TARGETS: dict[str, tuple[str, str]] = {
    # VPNs gratuitas / bundled / frequentemente instaladas sem querer
    "itopvpn.exe": ("iTop VPN", "VPN (bundled)"),
    "itopvpnservice.exe": ("iTop VPN Service", "VPN (bundled)"),
    "itopvpnsrv.exe": ("iTop VPN Service", "VPN (bundled)"),
    "ravvpn.exe": ("RAV VPN", "VPN (bundled)"),
    "ravvpnclient.exe": ("RAV VPN Client", "VPN (bundled)"),
    "reasonlabs.vpn.exe": ("ReasonLabs VPN", "VPN (bundled)"),
    "hola_svc.exe": ("Hola VPN Service", "VPN gratuita"),
    "hola_updater.exe": ("Hola VPN Updater", "VPN gratuita"),
    "holavpn.exe": ("Hola VPN", "VPN gratuita"),
    "betternet.exe": ("Betternet VPN", "VPN gratuita"),
    "betternetsvc.exe": ("Betternet Service", "VPN gratuita"),
    "hotspotshield.exe": ("Hotspot Shield", "VPN"),
    "hsswd.exe": ("Hotspot Shield Watchdog", "VPN"),
    "hsscp.exe": ("Hotspot Shield Panel", "VPN"),
    "cmw_srv.exe": ("Hotspot Shield Service", "VPN"),
    "urbanvpn.exe": ("Urban VPN", "VPN gratuita"),
    "urbanvpnclient.exe": ("Urban VPN Client", "VPN gratuita"),
    "urbanvpnservice.exe": ("Urban VPN Service", "VPN gratuita"),
    "psiphon3.exe": ("Psiphon VPN", "VPN gratuita"),
    "psiphon.exe": ("Psiphon VPN", "VPN gratuita"),
    "touchvpn.exe": ("Touch VPN", "VPN gratuita"),
    "brightvpn.exe": ("Bright VPN", "VPN gratuita"),
    "brightvpnservice.exe": ("Bright VPN Service", "VPN gratuita"),
    "freevpn.exe": ("Free VPN", "VPN gratuita"),
    "ultrareach.exe": ("UltraSurf VPN", "VPN gratuita"),
    "ultrasurf.exe": ("UltraSurf VPN", "VPN gratuita"),
    # Clientes desktop de VPN
    "protonvpn.exe": ("Proton VPN", "VPN"),
    "protonvpnservice.exe": ("Proton VPN Service", "VPN"),
    "nordvpn.exe": ("NordVPN", "VPN"),
    "nordvpn-service.exe": ("NordVPN Service", "VPN"),
    "surfshark.exe": ("Surfshark VPN", "VPN"),
    "surfsharkservice.exe": ("Surfshark Service", "VPN"),
    "expressvpn.exe": ("ExpressVPN", "VPN"),
    "expressvpnd.exe": ("ExpressVPN Daemon", "VPN"),
    "expressvpn.appservice.exe": ("ExpressVPN Service", "VPN"),
    "windscribe.exe": ("Windscribe VPN", "VPN"),
    "windscribeservice.exe": ("Windscribe Service", "VPN"),
    "cyberghost.exe": ("CyberGhost VPN", "VPN"),
    "cyberghost.service.exe": ("CyberGhost Service", "VPN"),
    "mullvad-vpn.exe": ("Mullvad VPN", "VPN"),
    "mullvad-daemon.exe": ("Mullvad Daemon", "VPN"),
    "cloudflare-warp.exe": ("Cloudflare WARP", "VPN"),
    "warp-svc.exe": ("Cloudflare WARP Service", "VPN"),
    "openvpn-gui.exe": ("OpenVPN GUI", "VPN"),
    "openvpn.exe": ("OpenVPN", "VPN"),
    "wireguard.exe": ("WireGuard", "VPN"),
    "radminvpn.exe": ("Radmin VPN", "VPN"),
    "rvcontrolsvc.exe": ("Radmin VPN Service", "VPN"),
    "hamachi-2-ui.exe": ("LogMeIn Hamachi", "VPN"),
    "hamachi-2.exe": ("LogMeIn Hamachi Service", "VPN"),
    "kasperskyvpn.exe": ("Kaspersky VPN", "VPN"),
    "ksde.exe": ("Kaspersky Secure Connection", "VPN"),
    "avastsecureline.exe": ("Avast SecureLine VPN", "VPN"),
    "avgsecurevpn.exe": ("AVG Secure VPN", "VPN"),
    "nortonvpn.exe": ("Norton VPN", "VPN"),
}


# =====================================================================
# DNS OTIMIZADO PARA IPTV (SEM FILTRO DE BLOQUEIO)
# =====================================================================
DNS_PRESETS: dict[str, dict[str, Any]] = {
    "cloudflare": {
        "id": "cloudflare",
        "name": "Cloudflare",
        "servers": ["1.1.1.1", "1.0.0.1"],
        "description": "Rápido e sem filtros de bloqueio",
    },
    "google": {
        "id": "google",
        "name": "Google",
        "servers": ["8.8.8.8", "8.8.4.4"],
        "description": "Alta estabilidade global, sem bloqueios",
    },
    "auto": {
        "id": "auto",
        "name": "Automático (DHCP)",
        "servers": [],
        "description": "Restaura o DNS padrão da operadora",
    },
}

# Filtro de adaptadores FISICOS ativos (referencia Aika Optimizer seguranca.py / sistema.py)
_VIRTUAL_ADAPTER_REGEX = (
    "Virtual|VMware|Hyper-V|TAP|Wintun|WireGuard|OpenVPN|Tailscale|ZeroTier|"
    "Hamachi|Radmin|Loopback|Bluetooth|Npcap|WAN Miniport|Teredo|ISATAP"
)


def _ps_physical_adapters_filter() -> str:
    return (
        "Get-NetAdapter -Physical | "
        "Where-Object { $_.Status -eq 'Up' -and $_.InterfaceDescription -notmatch "
        f"'{_VIRTUAL_ADAPTER_REGEX}' -and $_.Name -notmatch '{_VIRTUAL_ADAPTER_REGEX}' }}"
    )


def is_protected_process(name: str, pid: int | None = None) -> bool:
    """Retorna True se o processo jamais puder ser encerrado ou trimado."""
    if pid is not None:
        try:
            pid_int = int(pid)
            if pid_int in {0, 4, os.getpid(), os.getppid()}:
                return True
        except (TypeError, ValueError):
            pass
    norm = str(name or "").strip().lower()
    if not norm:
        return True
    if norm in PROTECTED_PROCESSES:
        return True
    stem = norm[:-4] if norm.endswith(".exe") else norm
    if stem in _PROTECTED_STEMS:
        return True
    return False


def _build_dns_query_packet(domain: str = "example.com") -> bytes:
    """Constroi pacote UDP DNS A-query minimo (RFC 1035)."""
    tx_id = os.urandom(2)
    header = tx_id + struct.pack("!HHHHH", 0x0100, 1, 0, 0, 0)
    qname = b"".join(bytes([len(p)]) + p.encode("ascii") for p in domain.split(".")) + b"\x00"
    question = qname + struct.pack("!HH", 1, 1)
    return header + question


# Estruturas Win32 para memoria e processos
if IS_WINDOWS:
    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    class _SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", wintypes.ULONG),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIconOrMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]


def _classify_dns_preset(servers: list[str]) -> str:
    clean = [s.strip() for s in servers if str(s).strip()]
    if not clean:
        return "auto"
    primary = clean[0]
    if primary in {"1.1.1.1", "1.0.0.1"}:
        return "cloudflare"
    if primary in {"8.8.8.8", "8.8.4.4"}:
        return "google"
    return "custom"


def _encode_ps_command(script: str) -> str:
    return base64.b64encode(script.encode("utf-16le")).decode("ascii")


class BoosterService:
    """Servico seguro de otimizacao de RAM, bloatwares, VPNs opcionais e DNS IPTV."""

    def __init__(
        self,
        *,
        clear_thumb_cache_cb: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._clear_thumb_cache_cb = clear_thumb_cache_cb
        self._priority_boosted = False

    # -----------------------------------------------------------------
    # Primitivas de SO (facilmente mockaveis em testes unitarios)
    # -----------------------------------------------------------------
    def get_ram_info(self) -> dict[str, Any]:
        if not IS_WINDOWS:
            return {"total_mb": 0.0, "used_mb": 0.0, "available_mb": 0.0, "percent": 0.0}
        try:
            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
            if not ok:
                return {"total_mb": 0.0, "used_mb": 0.0, "available_mb": 0.0, "percent": 0.0}
            total_mb = round(stat.ullTotalPhys / (1024 * 1024), 1)
            avail_mb = round(stat.ullAvailPhys / (1024 * 1024), 1)
            used_mb = round(max(0.0, total_mb - avail_mb), 1)
            pct = round((used_mb / total_mb) * 100.0, 1) if total_mb > 0 else float(stat.dwMemoryLoad)
            return {
                "total_mb": total_mb,
                "used_mb": used_mb,
                "available_mb": avail_mb,
                "percent": pct,
            }
        except Exception as exc:
            logger.warning("Falha ao consultar RAM via GlobalMemoryStatusEx: %s", exc)
            return {"total_mb": 0.0, "used_mb": 0.0, "available_mb": 0.0, "percent": 0.0}

    def enumerate_processes(self) -> list[ProcessSnapshot]:
        if not IS_WINDOWS:
            return []
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == INVALID_HANDLE_VALUE or not snap:
            return []
        results: list[ProcessSnapshot] = []
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                pid = int(entry.th32ProcessID)
                name = str(entry.szExeFile or "").strip()
                rss = 0
                if pid > 4 and name:
                    h_proc = kernel32.OpenProcess(
                        PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ,
                        False,
                        pid,
                    )
                    if h_proc:
                        try:
                            pmc = _PROCESS_MEMORY_COUNTERS()
                            pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
                            if psapi.GetProcessMemoryInfo(h_proc, ctypes.byref(pmc), pmc.cb):
                                rss = int(pmc.WorkingSetSize)
                        except Exception:
                            rss = 0
                        finally:
                            kernel32.CloseHandle(h_proc)
                results.append(ProcessSnapshot(pid=pid, name=name, rss_bytes=rss))
                ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        except Exception as exc:
            logger.warning("Falha ao enumerar processos: %s", exc)
        finally:
            kernel32.CloseHandle(snap)
        return results

    def _terminate_pid(self, pid: int, name: str) -> bool:
        if is_protected_process(name, pid):
            return False
        if not IS_WINDOWS:
            return False
        kernel32 = ctypes.windll.kernel32
        h_proc = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        if not h_proc:
            return False
        try:
            return bool(kernel32.TerminateProcess(h_proc, 1))
        except Exception:
            return False
        finally:
            kernel32.CloseHandle(h_proc)

    def _trim_working_sets(self, processes: list[ProcessSnapshot]) -> int:
        if not IS_WINDOWS:
            return 0
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        trimmed = 0
        # Trim seguro do proprio processo para liberar paginas ociosas imediatamente
        try:
            cur_handle = kernel32.GetCurrentProcess()
            if psapi.EmptyWorkingSet(cur_handle):
                trimmed += 1
        except Exception:
            pass

        for proc in processes:
            if is_protected_process(proc.name, proc.pid):
                continue
            h_proc = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SET_QUOTA,
                False,
                int(proc.pid),
            )
            if not h_proc:
                continue
            try:
                if psapi.EmptyWorkingSet(h_proc):
                    trimmed += 1
            except Exception:
                pass
            finally:
                kernel32.CloseHandle(h_proc)
        return trimmed

    def _set_current_process_priority_above_normal(self) -> bool:
        if not IS_WINDOWS:
            return False
        try:
            kernel32 = ctypes.windll.kernel32
            cur_handle = kernel32.GetCurrentProcess()
            ok = bool(kernel32.SetPriorityClass(cur_handle, ABOVE_NORMAL_PRIORITY_CLASS))
            return ok
        except Exception as exc:
            logger.warning("Falha ao elevar prioridade do processo: %s", exc)
            return False

    def _is_admin(self) -> bool:
        if not IS_WINDOWS:
            return False
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    def _run_powershell_hidden(self, script: str, timeout: float = 8.0) -> tuple[int, str]:
        if not IS_WINDOWS:
            return (1, "")
        try:
            encoded = _encode_ps_command(script)
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-EncodedCommand",
                    encoded,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=CREATE_NO_WINDOW,
            )
            return (int(proc.returncode), str(proc.stdout or "").strip())
        except Exception as exc:
            logger.warning("Falha ao executar PowerShell oculto: %s", exc)
            return (1, "")

    def _run_powershell_elevated(self, script: str, timeout: float = 15.0) -> dict[str, Any]:
        if not IS_WINDOWS:
            return {"ok": False, "uac_cancelled": False, "returncode": 1, "message": "Disponível apenas no Windows."}
        try:
            encoded = _encode_ps_command(script)
            params = f"-NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand {encoded}"
            sei = _SHELLEXECUTEINFOW()
            sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
            sei.fMask = SEE_MASK_NOCLOSEPROCESS
            sei.lpVerb = "runas"
            sei.lpFile = "powershell.exe"
            sei.lpParameters = params
            sei.nShow = SW_HIDE

            ok = ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei))
            if not ok:
                err = int(ctypes.windll.kernel32.GetLastError())
                if err == ERROR_CANCELLED:
                    return {
                        "ok": False,
                        "uac_cancelled": True,
                        "returncode": err,
                        "message": "Permissão de administrador cancelada. O DNS não foi alterado.",
                    }
                return {
                    "ok": False,
                    "uac_cancelled": False,
                    "returncode": err,
                    "message": f"Não foi possível solicitar elevação UAC (erro {err}).",
                }

            h_proc = sei.hProcess
            if not h_proc:
                return {"ok": True, "uac_cancelled": False, "returncode": 0, "message": "Comando enviado."}
            try:
                wait_ms = max(1000, int(timeout * 1000))
                wait_res = ctypes.windll.kernel32.WaitForSingleObject(h_proc, wait_ms)
                if wait_res == WAIT_TIMEOUT:
                    return {
                        "ok": False,
                        "uac_cancelled": False,
                        "returncode": WAIT_TIMEOUT,
                        "message": "Tempo esgotado aguardando a atualização do DNS.",
                    }
                exit_code = wintypes.DWORD(0)
                ctypes.windll.kernel32.GetExitCodeProcess(h_proc, ctypes.byref(exit_code))
                rc = int(exit_code.value)
                return {
                    "ok": rc == 0,
                    "uac_cancelled": False,
                    "returncode": rc,
                    "message": "DNS aplicado com sucesso." if rc == 0 else f"Falha ao alterar DNS (código {rc}).",
                }
            finally:
                ctypes.windll.kernel32.CloseHandle(h_proc)
        except Exception as exc:
            logger.warning("Erro na elevacao UAC: %s", exc)
            return {
                "ok": False,
                "uac_cancelled": False,
                "returncode": 1,
                "message": f"Erro ao solicitar permissão: {exc}",
            }

    def _probe_dns_udp_ms(self, server_ip: str, timeout: float = 1.5) -> float | None:
        packet = _build_dns_query_packet("example.com")
        samples: list[float] = []
        for _ in range(2):
            sock: socket.socket | None = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.settimeout(timeout)
                t0 = time.perf_counter()
                sock.sendto(packet, (server_ip, 53))
                data, _addr = sock.recvfrom(512)
                elapsed = (time.perf_counter() - t0) * 1000.0
                if data:
                    samples.append(elapsed)
            except Exception:
                continue
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
        if not samples:
            return None
        return round(float(statistics.median(samples)), 1)

    # -----------------------------------------------------------------
    # API publica do Booster
    # -----------------------------------------------------------------
    def _match_targets(
        self,
        processes: list[ProcessSnapshot],
        *,
        include_vpns: bool,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        matched_targets: list[dict[str, Any]] = []
        detected_vpns: list[dict[str, Any]] = []
        for proc in processes:
            if is_protected_process(proc.name, proc.pid):
                continue
            key = proc.name.strip().lower()
            if key in BLOATWARE_TARGETS:
                disp, cat = BLOATWARE_TARGETS[key]
                matched_targets.append({
                    "pid": int(proc.pid),
                    "name": proc.name,
                    "display_name": disp,
                    "category": cat,
                    "is_vpn": False,
                    "ram_mb": round(proc.rss_bytes / (1024 * 1024), 1),
                })
            elif key in VPN_TARGETS:
                disp, cat = VPN_TARGETS[key]
                entry = {
                    "pid": int(proc.pid),
                    "name": proc.name,
                    "display_name": disp,
                    "category": cat,
                    "is_vpn": True,
                    "ram_mb": round(proc.rss_bytes / (1024 * 1024), 1),
                }
                detected_vpns.append(entry)
                if include_vpns:
                    matched_targets.append(entry)
        matched_targets.sort(key=lambda x: (-float(x["ram_mb"]), x["display_name"].lower()))
        detected_vpns.sort(key=lambda x: (-float(x["ram_mb"]), x["display_name"].lower()))
        return matched_targets, detected_vpns

    def scan(self, include_vpns: bool = False) -> dict[str, Any]:
        ram = self.get_ram_info()
        processes = self.enumerate_processes()
        targets, vpns = self._match_targets(processes, include_vpns=bool(include_vpns))
        est_mb = round(sum(float(p["ram_mb"]) for p in targets), 1)
        return {
            "ok": True,
            "ram": ram,
            "include_vpns": bool(include_vpns),
            "detected_count": len(targets),
            "estimated_free_mb": est_mb,
            "processes": targets,
            "vpn_detected_count": len(vpns),
            "vpn_processes": vpns,
            "priority_boosted": bool(self._priority_boosted),
        }

    def run_boost(self, include_vpns: bool = False) -> dict[str, Any]:
        ram_before = self.get_ram_info()
        processes = self.enumerate_processes()
        targets, vpns = self._match_targets(processes, include_vpns=bool(include_vpns))

        closed_items: list[dict[str, Any]] = []
        failed_count = 0
        estimated_closed_mb = 0.0
        for item in targets:
            if is_protected_process(str(item["name"]), int(item["pid"])):
                continue
            if self._terminate_pid(int(item["pid"]), str(item["name"])):
                closed_items.append(item)
                estimated_closed_mb += float(item["ram_mb"])
            else:
                failed_count += 1

        closed_pids = {int(i["pid"]) for i in closed_items}
        remaining = [p for p in processes if int(p.pid) not in closed_pids]
        trimmed_count = self._trim_working_sets(remaining)

        thumbs_removed = 0
        if self._clear_thumb_cache_cb is not None:
            try:
                res = self._clear_thumb_cache_cb() or {}
                thumbs_removed = int(res.get("removed", 0) or 0)
            except Exception as exc:
                logger.warning("Falha ao limpar cache de miniaturas no Booster: %s", exc)

        priority_ok = self._set_current_process_priority_above_normal()
        if priority_ok:
            self._priority_boosted = True

        ram_after = self.get_ram_info()
        measured_freed = max(0.0, round(float(ram_before.get("used_mb", 0.0)) - float(ram_after.get("used_mb", 0.0)), 1))
        freed_mb = max(measured_freed, round(estimated_closed_mb, 1)) if closed_items else measured_freed

        return {
            "ok": True,
            "ram_before": ram_before,
            "ram_after": ram_after,
            "freed_mb": freed_mb,
            "closed_count": len(closed_items),
            "closed_processes": closed_items,
            "failed_count": failed_count,
            "trimmed_count": trimmed_count,
            "thumbs_removed": thumbs_removed,
            "priority_boosted": bool(priority_ok or self._priority_boosted),
            "include_vpns": bool(include_vpns),
            "vpn_detected_count": len(vpns),
        }

    def get_dns_status(self) -> dict[str, Any]:
        presets_list = [dict(v) for v in DNS_PRESETS.values()]
        if not IS_WINDOWS:
            return {
                "ok": True,
                "adapter": "Não identificado",
                "servers": [],
                "active_preset": "auto",
                "presets": presets_list,
            }
        script = (
            f"$a = @({_ps_physical_adapters_filter()}) | Select-Object -First 1; "
            "if ($null -eq $a) { Write-Output '{\"adapter\":\"\",\"servers\":[]}'; exit 0 }; "
            "$dns = @(Get-DnsClientServerAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | "
            "Select-Object -ExpandProperty ServerAddresses); "
            "@{ adapter = [string]$a.Name; servers = @($dns) } | ConvertTo-Json -Compress"
        )
        rc, out = self._run_powershell_hidden(script, timeout=8.0)
        if rc != 0 or not out:
            return {
                "ok": True,
                "adapter": "Não identificado",
                "servers": [],
                "active_preset": "auto",
                "presets": presets_list,
            }
        try:
            payload = json.loads(out)
            adapter = str(payload.get("adapter") or "").strip() or "Não identificado"
            raw_servers = payload.get("servers") or []
            if isinstance(raw_servers, str):
                raw_servers = [raw_servers]
            servers = [str(s).strip() for s in raw_servers if str(s).strip()]
            return {
                "ok": True,
                "adapter": adapter,
                "servers": servers,
                "active_preset": _classify_dns_preset(servers),
                "presets": presets_list,
            }
        except Exception:
            return {
                "ok": True,
                "adapter": "Não identificado",
                "servers": [],
                "active_preset": "auto",
                "presets": presets_list,
            }

    def benchmark_dns(self) -> dict[str, Any]:
        targets = {"cloudflare": "1.1.1.1", "google": "8.8.8.8"}
        latencies: dict[str, float | None] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futs = {pid: pool.submit(self._probe_dns_udp_ms, ip) for pid, ip in targets.items()}
            for pid, fut in futs.items():
                try:
                    latencies[pid] = fut.result(timeout=4.0)
                except Exception:
                    latencies[pid] = None

        valid = [(pid, ms) for pid, ms in latencies.items() if ms is not None]
        fastest = min(valid, key=lambda pair: pair[1])[0] if valid else None
        return {
            "ok": True,
            "latencies": latencies,
            "fastest_preset": fastest,
        }

    def apply_dns(self, preset_id: str) -> dict[str, Any]:
        key = str(preset_id or "").strip().lower()
        if key not in DNS_PRESETS:
            return {
                "ok": False,
                "uac_cancelled": False,
                "message": "Opção de DNS inválida.",
            }
        preset = DNS_PRESETS[key]
        servers: list[str] = list(preset["servers"])
        if key == "auto":
            action = "Set-DnsClientServerAddress -ResetServerAddresses"
        else:
            joined = ",".join(f"'{ip}'" for ip in servers)
            action = f"Set-DnsClientServerAddress -ServerAddresses ({joined})"

        script = (
            f"$adapters = @({_ps_physical_adapters_filter()}); "
            "if ($adapters.Count -eq 0) { exit 2 }; "
            f"$adapters | {action}; "
            "Clear-DnsClientCache -ErrorAction SilentlyContinue"
        )

        if self._is_admin():
            rc, _out = self._run_powershell_hidden(script, timeout=12.0)
            if rc == 0:
                status = self.get_dns_status()
                return {
                    "ok": True,
                    "uac_cancelled": False,
                    "preset": key,
                    "message": (
                        "DNS restaurado para Automático (DHCP)."
                        if key == "auto"
                        else f"DNS {preset['name']} aplicado com sucesso."
                    ),
                    "dns_status": status,
                }
            return {
                "ok": False,
                "uac_cancelled": False,
                "preset": key,
                "message": (
                    "Nenhum adaptador de rede físico ativo foi encontrado."
                    if rc == 2
                    else f"Falha ao aplicar DNS (código {rc})."
                ),
            }

        elev = self._run_powershell_elevated(script, timeout=15.0)
        if elev.get("ok"):
            status = self.get_dns_status()
            return {
                "ok": True,
                "uac_cancelled": False,
                "preset": key,
                "message": (
                    "DNS restaurado para Automático (DHCP)."
                    if key == "auto"
                    else f"DNS {preset['name']} aplicado com sucesso."
                ),
                "dns_status": status,
            }
        return {
            "ok": False,
            "uac_cancelled": bool(elev.get("uac_cancelled")),
            "preset": key,
            "message": str(elev.get("message") or "Não foi possível alterar o DNS."),
        }
