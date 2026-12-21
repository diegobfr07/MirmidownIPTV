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
import os
from pathlib import Path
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
    """Monitor leve continuo com intervalo adaptativo (1.5s visivel / 5s background) e persistencia por fonte."""

    def __init__(
        self,
        *,
        db: Any = None,
        poll_interval_secs: float | None = None,
        active_interval_secs: float = 1.5,
        background_interval_secs: float = 5.0,
        flush_interval_secs: float = 30.0,
        max_samples: int = 240,
    ) -> None:
        if poll_interval_secs is not None:
            self._active_interval = max(0.2, float(poll_interval_secs))
            self._background_interval = max(self._active_interval, float(background_interval_secs))
        else:
            self._active_interval = max(0.5, float(active_interval_secs))
            self._background_interval = max(self._active_interval, float(background_interval_secs))
        self._flush_interval = max(1.0, float(flush_interval_secs))
        self._db = db
        self._panel_visible = False

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._trace_thread: threading.Thread | None = None
        self._running = False

        self._source_id: int | None = None
        self._target_host = FALLBACK_HOST
        self._target_ip = FALLBACK_HOST
        self._target_port = FALLBACK_PORT
        self._protocol_label = f"{FALLBACK_PROTOCOL} / {FALLBACK_PORT}"
        self._is_fallback = True
        self._source_name = ""
        self._started_at: float | None = None
        self._last_flush_ts: float = 0.0

        # Totais persistidos no SQLite por source_id
        self._persisted_duration_secs: float = 0.0
        self._persisted_bytes_sent: int = 0
        self._persisted_bytes_recv: int = 0
        self._session_in_bytes: int = 0
        self._session_out_bytes: int = 0
        self._ping_samples_count: int = 0
        self._ping_sum_ms: float = 0.0
        self._min_ping_ms: float | None = None
        self._max_ping_ms: float | None = None
        self._last_ping_ms: float | None = None
        self._probes_total: int = 0
        self._probes_lost: int = 0
        self._last_jitter_ms: float | None = None
        self._prev_valid_ping_ms: float | None = None

        self._samples: deque[PingSample] = deque(maxlen=max_samples)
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

    @property
    def is_running(self) -> bool:
        with self._lock:
            return bool(self._running)

    @property
    def source_id(self) -> int | None:
        with self._lock:
            return self._source_id

    @property
    def panel_visible(self) -> bool:
        with self._lock:
            return bool(self._panel_visible)

    @property
    def current_interval_secs(self) -> float:
        with self._lock:
            return self._active_interval if self._panel_visible else self._background_interval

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
        tracert_exe = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tracert.exe")
        proc = subprocess.run(
            [tracert_exe, "-d", "-h", "15", "-w", "500", target_ip],
            capture_output=True,
            text=True,
            encoding="cp850",
            errors="replace",
            timeout=35.0,
            creationflags=CREATE_NO_WINDOW,
        )
        return str(proc.stdout or "")

    # ------------------------------------------------------------------
    # Persistencia SQLite por fonte IPTV
    # ------------------------------------------------------------------
    def _reset_accumulators_unlocked(self) -> None:
        self._persisted_duration_secs = 0.0
        self._persisted_bytes_sent = 0
        self._persisted_bytes_recv = 0
        self._session_in_bytes = 0
        self._session_out_bytes = 0
        self._ping_samples_count = 0
        self._ping_sum_ms = 0.0
        self._min_ping_ms = None
        self._max_ping_ms = None
        self._last_ping_ms = None
        self._probes_total = 0
        self._probes_lost = 0
        self._last_jitter_ms = None
        self._prev_valid_ping_ms = None
        self._samples.clear()
        self._recv_bps = 0.0
        self._sent_bps = 0.0

    def _load_stats_from_db(self, source_id: int | None) -> dict[str, Any] | None:
        if self._db is None or source_id is None:
            return None
        try:
            row = self._db.query_one(
                """
                SELECT
                    total_duration_seconds,
                    total_bytes_sent,
                    total_bytes_received,
                    ping_samples_count,
                    ping_sum_ms,
                    min_ping_ms,
                    max_ping_ms,
                    last_ping_ms,
                    probes_total,
                    probes_lost,
                    last_jitter_ms
                FROM source_telemetry_stats
                WHERE source_id = ?
                """,
                (int(source_id),),
            )
            return dict(row) if row is not None else None
        except Exception as exc:
            logger.debug("Aviso ao carregar telemetria persistida da fonte %s: %s", source_id, exc)
            return None

    def flush_to_db(self) -> bool:
        """Persiste totais acumulados da fonte ativa no SQLite de forma segura."""
        if self._db is None:
            return False
        now = time.time()
        with self._lock:
            sid = self._source_id
            if sid is None:
                return False
            if self._running and self._started_at is not None and now > self._started_at:
                self._persisted_duration_secs += max(0.0, now - self._started_at)
                self._started_at = now
            self._persisted_bytes_recv += max(0, int(self._session_in_bytes))
            self._persisted_bytes_sent += max(0, int(self._session_out_bytes))
            self._session_in_bytes = 0
            self._session_out_bytes = 0
            self._last_flush_ts = now
            payload = (
                int(sid),
                float(self._persisted_duration_secs),
                int(self._persisted_bytes_sent),
                int(self._persisted_bytes_recv),
                int(self._ping_samples_count),
                float(self._ping_sum_ms),
                float(self._min_ping_ms) if self._min_ping_ms is not None else None,
                float(self._max_ping_ms) if self._max_ping_ms is not None else None,
                float(self._last_ping_ms) if self._last_ping_ms is not None else None,
                int(self._probes_total),
                int(self._probes_lost),
                float(self._last_jitter_ms) if self._last_jitter_ms is not None else None,
            )
        try:
            with self._db.transaction() as conn:
                exists = conn.execute("SELECT 1 FROM sources WHERE id = ?", (payload[0],)).fetchone()
                if exists is None:
                    return False
                conn.execute(
                    """
                    INSERT INTO source_telemetry_stats (
                        source_id,
                        total_duration_seconds,
                        total_bytes_sent,
                        total_bytes_received,
                        ping_samples_count,
                        ping_sum_ms,
                        min_ping_ms,
                        max_ping_ms,
                        last_ping_ms,
                        probes_total,
                        probes_lost,
                        last_jitter_ms,
                        updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                    ON CONFLICT(source_id) DO UPDATE SET
                        total_duration_seconds = excluded.total_duration_seconds,
                        total_bytes_sent = excluded.total_bytes_sent,
                        total_bytes_received = excluded.total_bytes_received,
                        ping_samples_count = excluded.ping_samples_count,
                        ping_sum_ms = excluded.ping_sum_ms,
                        min_ping_ms = excluded.min_ping_ms,
                        max_ping_ms = excluded.max_ping_ms,
                        last_ping_ms = excluded.last_ping_ms,
                        probes_total = excluded.probes_total,
                        probes_lost = excluded.probes_lost,
                        last_jitter_ms = excluded.last_jitter_ms,
                        updated_at = datetime('now')
                    """,
                    payload,
                )
            return True
        except Exception as exc:
            logger.debug("Aviso ao persistir telemetria da fonte %s: %s", sid, exc)
            return False

    def delete_source_stats(self, source_ids: list[int] | None = None) -> None:
        """Remove historico de telemetria das fontes excluidas (ou de todas quando source_ids=None)."""
        clean_ids: list[int] | None = (
            [int(i) for i in source_ids if i is not None]
            if source_ids is not None
            else None
        )
        stop_current = False
        with self._lock:
            if clean_ids is None or (self._source_id is not None and self._source_id in clean_ids):
                stop_current = True
        if stop_current:
            self.stop(flush=False)
            with self._lock:
                self._source_id = None
                self._reset_accumulators_unlocked()

        if self._db is None:
            return
        try:
            with self._db.transaction() as conn:
                if clean_ids is None:
                    conn.execute("DELETE FROM source_telemetry_stats")
                elif clean_ids:
                    placeholders = ",".join("?" for _ in clean_ids)
                    conn.execute(
                        f"DELETE FROM source_telemetry_stats WHERE source_id IN ({placeholders})",
                        clean_ids,
                    )
        except Exception as exc:
            logger.debug("Aviso ao excluir telemetria das fontes %s: %s", clean_ids, exc)

    def reset_stats(self, source_id: int | None = None) -> dict[str, Any]:
        """Zera manualmente as estatisticas acumuladas da lista sem interromper a coleta."""
        with self._lock:
            target_sid = self._source_id if source_id is None else int(source_id)
            reset_current = (source_id is None) or (target_sid == self._source_id)
            if reset_current:
                self._reset_accumulators_unlocked()
                now = time.time()
                self._started_at = now if self._running else None
                self._last_flush_ts = now
                in_b, out_b = self._read_nic_io_bytes()
                self._last_in_bytes = in_b
                self._last_out_bytes = out_b
                self._last_io_ts = now

        if self._db is not None and target_sid is not None:
            try:
                with self._db.transaction() as conn:
                    conn.execute("DELETE FROM source_telemetry_stats WHERE source_id = ?", (int(target_sid),))
            except Exception as exc:
                logger.debug("Aviso ao zerar telemetria da fonte %s: %s", target_sid, exc)
        return self.get_snapshot(window_secs=60)

    def set_panel_visible(self, visible: bool) -> dict[str, Any]:
        """Alterna o intervalo adaptativo (1.5s visivel / 5s background) sem parar nem zerar a coleta."""
        target_vis = bool(visible)
        with self._lock:
            changed = target_vis != self._panel_visible
            self._panel_visible = target_vis
            running = bool(self._running)
            interval = self._active_interval if self._panel_visible else self._background_interval
        if changed:
            self._wake_event.set()
        return {
            "ok": True,
            "panel_visible": target_vis,
            "interval_secs": interval,
            "running": running,
        }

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

        should_flush = False
        with self._lock:
            self._samples.append(PingSample(ts=now, latency_ms=latency, lost=(latency is None)))
            self._probes_total += 1
            if latency is None:
                self._probes_lost += 1
            else:
                val = float(latency)
                self._ping_samples_count += 1
                self._ping_sum_ms += val
                self._min_ping_ms = val if self._min_ping_ms is None else min(self._min_ping_ms, val)
                self._max_ping_ms = val if self._max_ping_ms is None else max(self._max_ping_ms, val)
                if self._prev_valid_ping_ms is not None:
                    win_stats = compute_ping_stats(list(self._samples), now=now, window_secs=60)
                    if win_stats["jitter_ms"] is not None:
                        self._last_jitter_ms = float(win_stats["jitter_ms"])
                    else:
                        self._last_jitter_ms = round(abs(val - self._prev_valid_ping_ms), 1)
                elif self._last_jitter_ms is None:
                    self._last_jitter_ms = 0.0
                self._prev_valid_ping_ms = val
                self._last_ping_ms = val

            if self._last_io_ts > 0 and now >= self._last_io_ts and (in_b >= self._last_in_bytes and out_b >= self._last_out_bytes):
                delta_in = in_b - self._last_in_bytes
                delta_out = out_b - self._last_out_bytes
                self._session_in_bytes += delta_in
                self._session_out_bytes += delta_out
                if now > self._last_io_ts:
                    dt = now - self._last_io_ts
                    self._recv_bps = max(0.0, delta_in / dt)
                    self._sent_bps = max(0.0, delta_out / dt)
            self._last_in_bytes = in_b
            self._last_out_bytes = out_b
            self._last_io_ts = now
            should_flush = (
                self._db is not None
                and self._source_id is not None
                and (now - self._last_flush_ts) >= self._flush_interval
            )
        if should_flush:
            self.flush_to_db()

    def _worker_loop(self) -> None:
        self._take_sample()
        while not self._stop_event.is_set():
            with self._lock:
                interval = self._active_interval if self._panel_visible else self._background_interval
                was_visible = self._panel_visible
            self._wake_event.clear()
            woken = self._wake_event.wait(timeout=interval)
            if self._stop_event.is_set():
                break
            if woken:
                with self._lock:
                    now_visible = self._panel_visible
                # Se reduziu de ativo -> background, apenas reentra no wait maior sem sonda extra
                if not now_visible and was_visible:
                    continue
            self._take_sample()

    def start(
        self,
        url_or_path: str | None = None,
        source_name: str = "",
        *,
        source_id: int | None = None,
        panel_visible: bool | None = None,
    ) -> dict[str, Any]:
        new_sid = int(source_id) if source_id is not None else None
        target = parse_target_from_url(url_or_path)
        new_host = str(target["host"])
        new_port = int(target["port"])

        with self._lock:
            became_visible = False
            if panel_visible is not None:
                pv = bool(panel_visible)
                became_visible = pv and not self._panel_visible
                self._panel_visible = pv
            same_session = (
                self._running
                and self._worker is not None
                and self._worker.is_alive()
                and new_sid == self._source_id
                and new_host == self._target_host
                and new_port == self._target_port
            )
            if same_session:
                if source_name:
                    self._source_name = str(source_name)
                if became_visible:
                    self._wake_event.set()
                return self.get_snapshot(window_secs=60)

        # Troca de fonte ou primeiro inicio: salva e encerra sessao anterior antes de carregar a nova
        self.stop(flush=True)
        persisted = self._load_stats_from_db(new_sid)

        with self._lock:
            changed = self._configure_target(url_or_path, source_name)
            self._source_id = new_sid
            self._reset_accumulators_unlocked()

            if persisted is not None:
                self._persisted_duration_secs = max(0.0, float(persisted.get("total_duration_seconds") or 0.0))
                self._persisted_bytes_sent = max(0, int(persisted.get("total_bytes_sent") or 0))
                self._persisted_bytes_recv = max(0, int(persisted.get("total_bytes_received") or 0))
                self._ping_samples_count = max(0, int(persisted.get("ping_samples_count") or 0))
                self._ping_sum_ms = max(0.0, float(persisted.get("ping_sum_ms") or 0.0))
                self._min_ping_ms = float(persisted["min_ping_ms"]) if persisted.get("min_ping_ms") is not None else None
                self._max_ping_ms = float(persisted["max_ping_ms"]) if persisted.get("max_ping_ms") is not None else None
                self._last_ping_ms = float(persisted["last_ping_ms"]) if persisted.get("last_ping_ms") is not None else None
                self._probes_total = max(0, int(persisted.get("probes_total") or 0))
                self._probes_lost = max(0, int(persisted.get("probes_lost") or 0))
                self._last_jitter_ms = (
                    float(persisted["last_jitter_ms"]) if persisted.get("last_jitter_ms") is not None else None
                )
                self._prev_valid_ping_ms = self._last_ping_ms

            now = time.time()
            in_b, out_b = self._read_nic_io_bytes()
            self._started_at = now
            self._last_flush_ts = now
            self._last_in_bytes = in_b
            self._last_out_bytes = out_b
            self._last_io_ts = now
            if changed:
                self._trace_hops = []
                self._trace_target_ip = ""
                self._trace_error = ""
                self._trace_updated_at = ""

            self._stop_event.clear()
            self._wake_event.clear()
            self._running = True
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="mirmidown-net-telemetry",
                daemon=True,
            )
            self._worker.start()
            return self.get_snapshot(window_secs=60)

    def stop(self, *, flush: bool = True) -> dict[str, Any]:
        if flush:
            self.flush_to_db()
        worker: threading.Thread | None = None
        with self._lock:
            self._running = False
            self._stop_event.set()
            self._wake_event.set()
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
            session_elapsed = (
                max(0.0, now - self._started_at)
                if (self._running and self._started_at is not None)
                else 0.0
            )
            duration_secs = self._persisted_duration_secs + session_elapsed
            recv_total = max(0, self._persisted_bytes_recv + self._session_in_bytes)
            sent_total = max(0, self._persisted_bytes_sent + self._session_out_bytes)
            win_stats = compute_ping_stats(samples_copy, now=now, window_secs=win)
            points = win_stats["points"]

            avg_ms = (
                round(self._ping_sum_ms / self._ping_samples_count, 1)
                if self._ping_samples_count > 0
                else win_stats["avg_ms"]
            )
            min_ms = round(self._min_ping_ms, 1) if self._min_ping_ms is not None else win_stats["min_ms"]
            max_ms = round(self._max_ping_ms, 1) if self._max_ping_ms is not None else win_stats["max_ms"]
            last_ms = round(self._last_ping_ms, 1) if self._last_ping_ms is not None else win_stats["last_ms"]
            loss_pct = (
                round((self._probes_lost / self._probes_total) * 100.0, 1)
                if self._probes_total > 0
                else 0.0
            )
            jitter_ms = (
                win_stats["jitter_ms"]
                if win_stats["jitter_ms"] is not None
                else (round(self._last_jitter_ms, 1) if self._last_jitter_ms is not None else None)
            )
            ping_stats = {
                "last_ms": last_ms,
                "avg_ms": avg_ms,
                "max_ms": max_ms,
                "min_ms": min_ms,
                "loss_pct": loss_pct,
                "jitter_ms": jitter_ms,
                "sample_count": int(self._probes_total),
                "lost_count": int(self._probes_lost),
            }
            interval_secs = self._active_interval if self._panel_visible else self._background_interval
            return {
                "ok": True,
                "running": bool(self._running),
                "panel_visible": bool(self._panel_visible),
                "interval_secs": interval_secs,
                "window_secs": win,
                "general": {
                    "source_id": self._source_id,
                    "server_host": self._target_host,
                    "server_ip": self._target_ip or self._target_host,
                    "source_name": self._source_name,
                    "is_fallback": bool(self._is_fallback),
                    "duration_secs": round(duration_secs, 1),
                    "duration_str": format_duration_hms(duration_secs),
                    "protocol_label": self._protocol_label,
                    "port": int(self._target_port),
                },
                "ping": ping_stats,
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
