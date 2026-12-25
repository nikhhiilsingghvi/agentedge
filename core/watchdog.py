"""
core/watchdog.py — safety watchdogs (§4.10)
===========================================
SoftwareWatchdog
    A background thread. The agent loop calls kick() at the start and end of
    every cycle. If no kick arrives within WATCHDOG_TIMEOUT_S (the LLM hung,
    an I²C call blocked, …) the watchdog drives the actuators to the safe state
    once and logs it. It runs in the same process, so it is NOT an independent
    protection layer — it only covers hangs, not crashes.

HardwareWatchdog  (opt-in, HW_WATCHDOG_ENABLED=1)
    Feeds the Linux watchdog device (/dev/watchdog, bcm2835_wdt on the Pi).
    If the process hangs or dies, the SoC resets the board. On a clean
    shutdown the "magic close" character 'V' disarms it. This is the
    independent path required for verification level 3 — it still needs a
    de-energise-to-trip relay and E-stop on the machine side before any real
    machine is connected.
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional

from config import settings as cfg
from core.logger import get_logger

logger = get_logger("Watchdog")


class SoftwareWatchdog:
    def __init__(self, on_timeout: Callable[[], None], timeout_s: Optional[float] = None) -> None:
        self._timeout = cfg.WATCHDOG_TIMEOUT_S if timeout_s is None else timeout_s
        self._on_timeout = on_timeout
        self._last_kick = time.monotonic()
        self._tripped = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.trip_count = 0

    def start(self) -> None:
        if self._thread is not None or self._timeout <= 0:
            return
        self._last_kick = time.monotonic()
        self._thread = threading.Thread(target=self._run, name="agentedge-watchdog", daemon=True)
        self._thread.start()
        logger.info("[watchdog] Software watchdog armed — timeout %.0fs", self._timeout)

    def kick(self) -> None:
        self._last_kick = time.monotonic()
        if self._tripped:
            logger.info("[watchdog] Loop alive again after a trip")
        self._tripped = False

    def _run(self) -> None:
        poll = min(1.0, self._timeout / 4)
        while not self._stop.wait(poll):
            if not self._tripped and time.monotonic() - self._last_kick > self._timeout:
                self._tripped = True
                self.trip_count += 1
                logger.error("[watchdog] 🚨 No cycle progress for %.0fs — driving SAFE STATE", self._timeout)
                try:
                    self._on_timeout()
                except Exception as exc:  # noqa: BLE001
                    logger.error("[watchdog] Safe-state action failed: %s", exc)

    @property
    def tripped(self) -> bool:
        return self._tripped

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


class HardwareWatchdog:
    def __init__(self, device: Optional[str] = None) -> None:
        self._device = device or cfg.HW_WATCHDOG_DEVICE
        self._fh = None

    def open(self) -> bool:
        try:
            self._fh = open(self._device, "wb", buffering=0)
            logger.warning("[watchdog] Hardware watchdog %s armed — a hang will reset the Pi", self._device)
            return True
        except OSError as exc:
            logger.error("[watchdog] Cannot open %s: %s (run as root / enable dtparam=watchdog=on)",
                         self._device, exc)
            self._fh = None
            return False

    def feed(self) -> None:
        if self._fh is not None:
            try:
                self._fh.write(b"\0")
            except OSError as exc:
                logger.error("[watchdog] feed failed: %s", exc)

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.write(b"V")    # magic close: disarm on clean exit
                self._fh.close()
            except OSError:
                pass
            self._fh = None
            logger.info("[watchdog] Hardware watchdog disarmed")
