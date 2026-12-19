"""Monitor leve de memoria RAM via Win32 psapi.GetProcessMemoryInfo (ctypes) com limpeza segura de caches ociosos."""

from __future__ import annotations

import ctypes
import gc
import logging
import sys
import threading
import time
from typing import Callable

logger = logging.getLogger("mirmidown.ram")

DEFAULT_RAM_THRESHOLD_BYTES = 950 * 1024 * 1024  # 950 MB
DEFAULT_CHECK_INTERVAL_SECS = 20.0
DEFAULT_TRIM_COOLDOWN_SECS = 30.0


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def get_process_working_set_bytes() -> int:
    """Retorna o Working Set atual do processo em bytes via Win32 psapi.GetProcessMemoryInfo (0 fora do Windows)."""
    if sys.platform != "win32":
        return 0
    try:
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        h_proc = kernel32.GetCurrentProcess()
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        ok = psapi.GetProcessMemoryInfo(
            h_proc,
            ctypes.byref(counters),
            counters.cb,
        )
        if ok:
            return int(counters.WorkingSetSize)
    except Exception as exc:
        logger.debug("Aviso ao consultar GetProcessMemoryInfo: %s", exc)
    return 0


class RamWatchdog:
    """Watchdog daemon leve que apara caches ociosos + gc.collect() acima do teto sem interromper o playback."""

    def __init__(
        self,
        *,
        on_trim: Callable[[], dict[str, int] | None],
        threshold_bytes: int = DEFAULT_RAM_THRESHOLD_BYTES,
        check_interval_secs: float = DEFAULT_CHECK_INTERVAL_SECS,
        cooldown_secs: float = DEFAULT_TRIM_COOLDOWN_SECS,
        memory_reader: Callable[[], int] = get_process_working_set_bytes,
    ) -> None:
        self._on_trim = on_trim
        self._threshold_bytes = max(64 * 1024 * 1024, int(threshold_bytes))
        self._check_interval_secs = max(1.0, float(check_interval_secs))
        self._cooldown_secs = max(0.0, float(cooldown_secs))
        self._memory_reader = memory_reader
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_trim_mono = 0.0
        self._trim_count = 0

    @property
    def threshold_bytes(self) -> int:
        return self._threshold_bytes

    @property
    def trim_count(self) -> int:
        return self._trim_count

    def check_once(self, *, force: bool = False) -> bool:
        """Executa uma verificacao imediata de RAM e aciona limpeza de caches se acima do teto."""
        working_set = max(0, int(self._memory_reader() or 0))
        if not force and working_set < self._threshold_bytes:
            return False
        now = time.monotonic()
        if not force and self._last_trim_mono > 0.0 and (now - self._last_trim_mono) < self._cooldown_secs:
            return False

        self._last_trim_mono = now
        self._trim_count += 1
        stats: dict[str, int] | None = None
        try:
            stats = self._on_trim()
        except Exception as exc:
            logger.debug("Aviso durante limpeza automatica de caches ociosos: %s", exc)
        gc.collect()
        after_ws = max(0, int(self._memory_reader() or 0))
        logger.info(
            "Watchdog RAM acionado: %.1f MB -> %.1f MB (teto %.0f MB, detalhes=%s)",
            working_set / (1024 * 1024),
            after_ws / (1024 * 1024),
            self._threshold_bytes / (1024 * 1024),
            stats or {},
        )
        return True

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="mirmidown2-ram-watchdog",
            daemon=True,
        )
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop_event.wait(timeout=self._check_interval_secs):
            try:
                self.check_once()
            except Exception as exc:
                logger.debug("Aviso no loop do Watchdog RAM: %s", exc)

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None
