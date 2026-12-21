"""Sinal leve thread-safe em Python puro (sem dependencia de Qt) para comunicacao entre servicos."""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable

logger = logging.getLogger("mirmidown.events")


class EventSignal:
    """Emissor de eventos thread-safe compativel com .connect() / .emit()."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._callbacks: list[Callable[..., Any]] = []

    def connect(self, callback: Callable[..., Any]) -> None:
        with self._lock:
            if callback not in self._callbacks:
                self._callbacks.append(callback)

    def disconnect(self, callback: Callable[..., Any]) -> None:
        with self._lock:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

    def emit(self, *args: Any, **kwargs: Any) -> None:
        with self._lock:
            listeners = list(self._callbacks)
        for cb in listeners:
            try:
                cb(*args, **kwargs)
            except Exception as exc:
                logger.debug("Erro em listener EventSignal: %s", exc)
                continue
