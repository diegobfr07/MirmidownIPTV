"""Servico leve de telemetria de conexao IPTV (100% stdlib + Win32 ctypes, sem psutil).

Monitora sob demanda o servidor da fonte IPTV ativa (ou 1.1.1.1 como fallback):
- Status gerais: hostname, IP resolvido, duracao HH:MM:SS e protocolo/porta.
- Ping TCP connect periodico: ultimo, medio, maior, menor, jitter e perda de pacotes %.
- Trafego da interface fisica ativa via iphlpapi.GetIfTable2 / MIB_IF_ROW2 (sem psutil).
- Buffer circular de historico para graficos de 1 min e 5 min.
- Traceroute sob demanda via `tracert -d -h 15 -w 500 <ip>` com CREATE_NO_WINDOW.
"""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
import logging
import re
import socket
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger("mirmidown.telemetry")

IS_WINDOWS = sys.platform == "win32"
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

_VIRTUAL_ADAPTER_RE = re.compile(
    r"Virtual|VMware|Hyper-V|TAP|Wintun|WireGuard|OpenVPN|Tailscale|ZeroTier|"
    r"Hamachi|Radmin|Loopback|Bluetooth|Npcap|WAN Miniport|Teredo|ISATAP",
    re.IGNORECASE,
)
_SAFE_TARGET_RE = re.compile(r"^[A-Za-z0-9.\-:]+$")
_HOP_LINE_RE = re.compile(r"^\s*(\d{1,2})\s+(.*)$")
_PROBE_MS_RE = re.compile(r"(?:<\s*(\d+)|(\d+))\s*ms", re.IGNORECASE)
_IP_TOKEN_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

FALLBACK_HOST = "1.1.1.1"
FALLBACK_PORT = 443
FALLBACK_PROTOCOL = "TCP"


@dataclass(slots=True)
class PingSample:
    ts: float
    latency_ms: float | None
    lost: bool = False


def parse_target_from_url(url_or_path: str | None) -> dict[str, Any]:
    """Extrai host, porta e protocolo de uma URL IPTV; usa 1.1.1.1:443 como fallback seguro."""
    raw = str(url_or_path or "").strip()
    if raw:
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").strip()
        if host and scheme in {"http", "https", "rtmp", "rtmps", "rtsp", "tcp", "udp"} and ("." in host or host == "localhost"):
            if parsed.port is not None:
                port = int(parsed.port)
            elif scheme in {"https", "rtmps"}:
                port = 443
            elif scheme == "rtsp":
                port = 554
            elif scheme == "rtmp":
                port = 1935
            else:
                port = 80
            proto = scheme.upper() or "TCP"
            return {
                "host": host,
                "port": port,
                "protocol": proto,
                "protocol_label": f"{proto} / {port}",
                "is_fallback": False,
            }
    return {
        "host": FALLBACK_HOST,
        "port": FALLBACK_PORT,
        "protocol": FALLBACK_PROTOCOL,
        "protocol_label": f"{FALLBACK_PROTOCOL} / {FALLBACK_PORT}",
        "is_fallback": True,
    }


def format_duration_hms(seconds: float) -> str:
    total = max(0, int(seconds))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def compute_ping_stats(
    samples: list[PingSample],
    *,
    now: float | None = None,
    window_secs: int = 60,
) -> dict[str, Any]:
    """Calcula estatisticas de ping, jitter, perda de pacotes e pontos para grafico."""
    ref_now = time.time() if now is None else float(now)
    win = 300 if int(window_secs) >= 300 else 60
    cutoff = ref_now - win

    filtered = [s for s in samples if s.ts >= cutoff]
    valid_ms = [float(s.latency_ms) for s in filtered if not s.lost and s.latency_ms is not None]
    lost_count = sum(1 for s in filtered if s.lost or s.latency_ms is None)
    total_count = len(filtered)

    last_ms: float | None = None
    if filtered:
        for s in reversed(filtered):
            if not s.lost and s.latency_ms is not None:
                last_ms = round(float(s.latency_ms), 1)
                break

    avg_ms = round(sum(valid_ms) / len(valid_ms), 1) if valid_ms else None
    max_ms = round(max(valid_ms), 1) if valid_ms else None
    min_ms = round(min(valid_ms), 1) if valid_ms else None
    loss_pct = round((lost_count / total_count) * 100.0, 1) if total_count > 0 else 0.0

    if len(valid_ms) >= 2:
        diffs = [abs(valid_ms[i] - valid_ms[i - 1]) for i in range(1, len(valid_ms))]
        jitter_ms = round(sum(diffs) / len(diffs), 1)
    else:
        jitter_ms = 0.0 if valid_ms else None

    points = [
        {
            "ts": round(float(s.ts), 2),
            "time_str": datetime.fromtimestamp(s.ts).strftime("%H:%M:%S"),
            "ms": round(float(s.latency_ms), 1) if (not s.lost and s.latency_ms is not None) else None,
            "lost": bool(s.lost or s.latency_ms is None),
        }
        for s in filtered
    ]

    return {
        "last_ms": last_ms,
        "avg_ms": avg_ms,
        "max_ms": max_ms,
        "min_ms": min_ms,
        "loss_pct": loss_pct,
        "jitter_ms": jitter_ms,
        "sample_count": total_count,
        "lost_count": lost_count,
        "points": points,
    }


def parse_tracert_output(raw_text: str) -> list[dict[str, Any]]:
    """Converte a saida textual do Windows tracert (PT-BR ou EN) em lista estruturada de saltos."""
    hops: list[dict[str, Any]] = []
    for line in str(raw_text or "").splitlines():
        m = _HOP_LINE_RE.match(line)
        if not m:
            continue
        hop_num = int(m.group(1))
        rest = m.group(2).strip()
        if not rest:
            continue

        # Ignora linhas de cabecalho/rodape que por ventura comecem com numero
        if "ms" not in rest.lower() and "*" not in rest:
            continue

        # Extrai as 3 sondas (cada uma e "<N> ms", "N ms" ou "*")
        ms_values: list[float] = []
        lost = 0
        # Remove o host/IP final temporariamente para nao confundir "*" isolado
        ip_match = _IP_TOKEN_RE.search(rest)
        host = ip_match.group(0) if ip_match else ""
        if not host:
            # Verifica se existe hostname no final apos os tempos (ignora mensagens de timeout PT-BR/EN)
            rest_low = rest.lower()
            is_timeout_line = (
                "esgotado" in rest_low
                or "tempo limite" in rest_low
                or "timed out" in rest_low
            )
            if not is_timeout_line:
                tokens = rest.split()
                last_tok = tokens[-1].rstrip(".") if tokens else ""
                if last_tok not in {"*", "ms"} and not last_tok.isdigit() and re.search(r"[A-Za-z]", last_tok):
                    host = last_tok
            if not host:
                host = "*"

        for pm in _PROBE_MS_RE.finditer(rest):
            if pm.group(1) is not None:
                ms_values.append(float(pm.group(1)) if float(pm.group(1)) > 0 else 1.0)
            elif pm.group(2) is not None:
                ms_values.append(float(pm.group(2)))

        # Cada salto do Windows tracert tem 3 tentativas
        probe_prefix = rest[: ip_match.start()] if ip_match else rest
        star_count = len(re.findall(r"(?<!\S)\*(?!\S)", probe_prefix))
        if star_count > 0:
            lost = min(3, star_count)
        total_probes = len(ms_values) + lost
        if total_probes == 0:
            total_probes = 3
            lost = 3
        elif total_probes < 3 and lost > 0:
            total_probes = 3

        loss_pct = round((lost / total_probes) * 100.0, 1) if total_probes > 0 else 100.0
        last_ms = round(ms_values[-1], 1) if ms_values else None
        avg_ms = round(sum(ms_values) / len(ms_values), 1) if ms_values else None
        min_ms = round(min(ms_values), 1) if ms_values else None
        max_ms = round(max(ms_values), 1) if ms_values else None

        hops.append({
            "hop": hop_num,
            "host": host,
            "last_ms": last_ms,
            "avg_ms": avg_ms,
            "min_ms": min_ms,
            "max_ms": max_ms,
            "loss_pct": loss_pct,
        })
    return hops


if IS_WINDOWS:
    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _MIB_IF_ROW2(ctypes.Structure):
        _fields_ = [
            ("InterfaceLuid", ctypes.c_uint64),
            ("InterfaceIndex", wintypes.DWORD),
            ("InterfaceGuid", _GUID),
            ("Alias", wintypes.WCHAR * 257),
            ("Description", wintypes.WCHAR * 257),
            ("PhysicalAddressLength", wintypes.DWORD),
            ("PhysicalAddress", ctypes.c_ubyte * 32),
            ("PermanentPhysicalAddress", ctypes.c_ubyte * 32),
            ("Mtu", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TunnelType", wintypes.DWORD),
            ("MediaType", wintypes.DWORD),
            ("PhysicalMediumType", wintypes.DWORD),
            ("AccessType", wintypes.DWORD),
            ("DirectionType", wintypes.DWORD),
            ("InterfaceAndOperStatusFlags", ctypes.c_ubyte),
            ("OperStatus", wintypes.DWORD),
            ("AdminStatus", wintypes.DWORD),
            ("MediaConnectState", wintypes.DWORD),
            ("NetworkGuid", _GUID),
            ("ConnectionType", wintypes.DWORD),
            ("TransmitLinkSpeed", ctypes.c_uint64),
            ("ReceiveLinkSpeed", ctypes.c_uint64),
            ("InOctets", ctypes.c_uint64),
            ("InUcastPkts", ctypes.c_uint64),
            ("InNUcastPkts", ctypes.c_uint64),
            ("InDiscards", ctypes.c_uint64),
            ("InErrors", ctypes.c_uint64),
            ("InUnknownProtos", ctypes.c_uint64),
            ("InUcastOctets", ctypes.c_uint64),
            ("InMulticastOctets", ctypes.c_uint64),
            ("InBroadcastOctets", ctypes.c_uint64),
            ("OutOctets", ctypes.c_uint64),
            ("OutUcastPkts", ctypes.c_uint64),
            ("OutNUcastPkts", ctypes.c_uint64),
            ("OutDiscards", ctypes.c_uint64),
            ("OutErrors", ctypes.c_uint64),
            ("OutUcastOctets", ctypes.c_uint64),
            ("OutMulticastOctets", ctypes.c_uint64),
            ("OutBroadcastOctets", ctypes.c_uint64),
            ("OutQLen", ctypes.c_uint64),
        ]


class NetworkTelemetryService:
    """Monitor leve sob demanda para a sub-aba Detalhes da Conexao no Booster."""

    def __init__(self, *, poll_interval_secs: float = 1.5, max_samples: int = 400) -> None:
        self._poll_interval = max(0.5, float(poll_interval_secs))
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._trace_thread: threading.Thread | None = None
        self._running = False

        self._target_host = FALLBACK_HOST
        self._target_ip = FALLBACK_HOST
        self._target_port = FALLBACK_PORT
        self._protocol_label = f"{FALLBACK_PROTOCOL} / {FALLBACK_PORT}"
        self._is_fallback = True
        self._source_name = ""
        self._started_at: float | None = None

        self._samples: deque[PingSample] = deque(maxlen=max_samples)
        self._base_in_bytes = 0
        self._base_out_bytes = 0
        self._last_in_bytes = 0
        self._last_out_bytes = 0
        self._last_io_ts = 0.0
        self._recv_bps = 0.0
        self._sent_bps = 0.0

        self._trace_running = False
        self._trace_target_ip = ""
        self._trace_hops: list[dict[str, Any]] = []
        self._trace_error = ""
        self._trace_updated_at = ""

    # ------------------------------------------------------------------
    # Primitivas de rede/SO (mockaveis em testes unitarios)
    # ------------------------------------------------------------------
    def _resolve_ip(self, host: str) -> str:
        try:
            return socket.gethostbyname(host)
        except Exception:
            return host

    def _probe_tcp_ms(self, ip: str, port: int, timeout: float = 1.2) -> float | None:
        sock: socket.socket | None = None
        try:
            t0 = time.perf_counter()
            sock = socket.create_connection((ip, int(port)), timeout=timeout)
            return round((time.perf_counter() - t0) * 1000.0, 1)
        except OSError:
            return None
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    def _read_nic_io_bytes(self) -> tuple[int, int]:
        """Le bytes (recebido, enviado) apenas de interfaces fisicas ativas via iphlpapi.GetIfTable2."""
        if not IS_WINDOWS:
            return (0, 0)
        iphlpapi = ctypes.windll.iphlpapi
        tbl_ptr = ctypes.c_void_p()
        rc = iphlpapi.GetIfTable2(ctypes.byref(tbl_ptr))
        if rc != 0 or not tbl_ptr.value:
            return (0, 0)
        row_size = ctypes.sizeof(_MIB_IF_ROW2)
        total_in = 0
        total_out = 0
        try:
            num = ctypes.c_ulong.from_address(tbl_ptr.value).value
            base = tbl_ptr.value + 8
            for i in range(num):
                row = _MIB_IF_ROW2.from_address(base + i * row_size)
                if row.OperStatus != 1 or row.Type not in (6, 71):
                    continue
                flags = int(row.InterfaceAndOperStatusFlags)
                is_hw = bool(flags & 0x01)
                is_filter = bool(flags & 0x02)
                if not is_hw or is_filter:
                    continue
                alias = str(row.Alias or "")
                desc = str(row.Description or "")
                if _VIRTUAL_ADAPTER_RE.search(alias) or _VIRTUAL_ADAPTER_RE.search(desc):
                    continue
                total_in += int(row.InOctets)
                total_out += int(row.OutOctets)
        except Exception as exc:
            logger.debug("Falha lendo MIB_IF_ROW2: %s", exc)
        finally:
            iphlpapi.FreeMibTable(tbl_ptr)
        return (total_in, total_out)

    def _run_tracert_cmd(self, target_ip: str) -> str:
        if not IS_WINDOWS:
            return ""
        proc = subprocess.run(
            ["tracert", "-d", "-h", "15", "-w", "500", target_ip],
            capture_output=True,
            text=True,
            encoding="cp850",
            errors="replace",
            timeout=35.0,
            creationflags=CREATE_NO_WINDOW,
        )
        return str(proc.stdout or "")

    # ------------------------------------------------------------------
    # Ciclo de vida
    # ------------------------------------------------------------------
    def _configure_target(self, url_or_path: str | None, source_name: str = "") -> bool:
        target = parse_target_from_url(url_or_path)
        host = str(target["host"])
        port = int(target["port"])
        proto_lbl = str(target["protocol_label"])
        is_fb = bool(target["is_fallback"])
        changed = (host != self._target_host or port != self._target_port)
        self._target_host = host
        self._target_port = port
        self._protocol_label = proto_lbl
        self._is_fallback = is_fb
        self._source_name = str(source_name or "")
        if changed or not self._target_ip:
            self._target_ip = self._resolve_ip(host)
        return changed

    def _take_sample(self) -> None:
        with self._lock:
            ip = self._target_ip or self._target_host
            port = self._target_port
        now = time.time()
        latency = self._probe_tcp_ms(ip, port)
        in_b, out_b = self._read_nic_io_bytes()

        with self._lock:
            self._samples.append(PingSample(ts=now, latency_ms=latency, lost=(latency is None)))
            if self._last_io_ts > 0 and now > self._last_io_ts and (in_b >= self._last_in_bytes and out_b >= self._last_out_bytes):
                dt = now - self._last_io_ts
                self._recv_bps = max(0.0, (in_b - self._last_in_bytes) / dt)
                self._sent_bps = max(0.0, (out_b - self._last_out_bytes) / dt)
            self._last_in_bytes = in_b
            self._last_out_bytes = out_b
            self._last_io_ts = now

    def _worker_loop(self) -> None:
        self._take_sample()
        while not self._stop_event.wait(self._poll_interval):
            self._take_sample()

    def start(self, url_or_path: str | None = None, source_name: str = "") -> dict[str, Any]:
        with self._lock:
            changed = self._configure_target(url_or_path, source_name)
            if self._running and not changed and self._worker is not None and self._worker.is_alive():
                return self.get_snapshot(window_secs=60)

            self.stop()
            now = time.time()
            in_b, out_b = self._read_nic_io_bytes()
            self._samples.clear()
            self._started_at = now
            self._base_in_bytes = in_b
            self._base_out_bytes = out_b
            self._last_in_bytes = in_b
            self._last_out_bytes = out_b
            self._last_io_ts = now
            self._recv_bps = 0.0
            self._sent_bps = 0.0
            if changed:
                self._trace_hops = []
                self._trace_target_ip = ""
                self._trace_error = ""
                self._trace_updated_at = ""

            self._stop_event.clear()
            self._running = True
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="mirmidown-net-telemetry",
                daemon=True,
            )
            self._worker.start()
            return self.get_snapshot(window_secs=60)

    def stop(self) -> dict[str, Any]:
        worker: threading.Thread | None = None
        with self._lock:
            self._running = False
            self._stop_event.set()
            worker = self._worker
            self._worker = None
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=1.5)
        return {"ok": True, "running": False}

    def get_snapshot(self, window_secs: int = 60) -> dict[str, Any]:
        now = time.time()
        win = 300 if int(window_secs or 60) >= 300 else 60
        with self._lock:
            samples_copy = list(self._samples)
            duration_secs = (now - self._started_at) if (self._running and self._started_at is not None) else 0.0
            recv_total = max(0, self._last_in_bytes - self._base_in_bytes)
            sent_total = max(0, self._last_out_bytes - self._base_out_bytes)
            stats = compute_ping_stats(samples_copy, now=now, window_secs=win)
            points = stats.pop("points")
            return {
                "ok": True,
                "running": bool(self._running),
                "window_secs": win,
                "general": {
                    "server_host": self._target_host,
                    "server_ip": self._target_ip or self._target_host,
                    "source_name": self._source_name,
                    "is_fallback": bool(self._is_fallback),
                    "duration_secs": round(duration_secs, 1),
                    "duration_str": format_duration_hms(duration_secs),
                    "protocol_label": self._protocol_label,
                    "port": int(self._target_port),
                },
                "ping": stats,
                "traffic": {
                    "sent_bytes": int(sent_total),
                    "recv_bytes": int(recv_total),
                    "sent_bps": round(float(self._sent_bps), 1),
                    "recv_bps": round(float(self._recv_bps), 1),
                },
                "points": points,
                "trace": {
                    "running": bool(self._trace_running),
                    "target_ip": self._trace_target_ip,
                    "hops": list(self._trace_hops),
                    "error": self._trace_error,
                    "updated_at": self._trace_updated_at,
                },
            }

    def _trace_worker(self, target_ip: str) -> None:
        try:
            raw = self._run_tracert_cmd(target_ip)
            hops = parse_tracert_output(raw)
            with self._lock:
                self._trace_hops = hops
                self._trace_target_ip = target_ip
                self._trace_error = "" if hops else "Não foi possível obter saltos da rota."
                self._trace_updated_at = datetime.now().strftime("%H:%M:%S")
        except Exception as exc:
            with self._lock:
                self._trace_error = f"Falha ao traçar rota: {exc}"
        finally:
            with self._lock:
                self._trace_running = False

    def trace_route(self, force: bool = False, url_or_path: str | None = None, source_name: str = "") -> dict[str, Any]:
        with self._lock:
            if url_or_path is not None and not self._running:
                self._configure_target(url_or_path, source_name)
            target_ip = (self._target_ip or self._target_host or FALLBACK_HOST).strip()
            if not _SAFE_TARGET_RE.match(target_ip):
                return {
                    "ok": False,
                    "running": False,
                    "target_ip": "",
                    "hops": [],
                    "error": "Endereço de servidor inválido para traceroute.",
                    "updated_at": "",
                }
            if self._trace_running:
                return {
                    "ok": True,
                    "running": True,
                    "target_ip": self._trace_target_ip or target_ip,
                    "hops": list(self._trace_hops),
                    "error": "",
                    "updated_at": self._trace_updated_at,
                }
            if not force and self._trace_hops and self._trace_target_ip == target_ip:
                return {
                    "ok": True,
                    "running": False,
                    "target_ip": self._trace_target_ip,
                    "hops": list(self._trace_hops),
                    "error": self._trace_error,
                    "updated_at": self._trace_updated_at,
                }
            self._trace_running = True
            self._trace_target_ip = target_ip
            self._trace_error = ""
            self._trace_thread = threading.Thread(
                target=self._trace_worker,
                args=(target_ip,),
                name="mirmidown-tracert",
                daemon=True,
            )
            self._trace_thread.start()
            return {
                "ok": True,
                "running": True,
                "target_ip": target_ip,
                "hops": list(self._trace_hops),
                "error": "",
                "updated_at": self._trace_updated_at,
            }
