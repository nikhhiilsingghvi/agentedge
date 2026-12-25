"""
core/resource_monitor.py — CPU/RAM monitor and resource-state machine
======================================================================
State classification, Eq. (3.9) with the Phase II refinements (§4.8):

  ĉ[k] = λ·c[k] + (1 − λ)·ĉ[k−1]                     (Eq. 10, EMA on CPU)

  entry:  CRITICAL  if  M ≥ RAM_CRIT  or  ĉ ≥ CPU_CRIT
          WARN      if  M ≥ RAM_WARN
  exit (hysteresis h): a state is only left when the values fall h points
          below the entry thresholds, so a single sample at the boundary
          does not make the state chatter.

The source of the readings is injectable:
  LiveResourceSource       — psutil on the real machine (system + this process)
  SyntheticResourceSource  — scripted snapshots (profiles: normal, warn,
                             critical, spike, ramp, or an explicit list)
so tests and RAD experiments are load-independent and repeatable.

Energy
------
If POWER_METER_INA219_ADDR is set, supply-rail power is measured with an
INA219 and integrated (Eq. 9):  E = Σ V[k]·I[k]·Δt.  Otherwise power is the
assumption-based estimate and every report labels it "estimated".
Energy is integrated with the trapezoidal rule over the real sample times.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from enum import Enum
from itertools import cycle
from typing import List, Optional, Tuple

import psutil

from config import settings as cfg
from config.settings import SIM_IDLE_POWER_WATTS, SIM_INFERENCE_POWER_WATTS
from core.logger import get_logger

logger = get_logger("ResourceMonitor")


class ResourceState(Enum):
    NORMAL   = "NORMAL"
    WARN     = "WARN"
    CRITICAL = "CRITICAL"


@dataclass
class RawResourceReading:
    ram_percent: float
    cpu_percent: float
    ram_used_mb: float
    ram_total_mb: float
    process_rss_mb: float = 0.0
    process_cpu_percent: float = 0.0


@dataclass
class ResourceSnapshot:
    timestamp: float
    ram_used_mb: float
    ram_total_mb: float
    ram_percent: float
    cpu_percent: float
    state: ResourceState
    estimated_power_w: float
    cpu_smoothed_percent: float = 0.0
    process_rss_mb: float = 0.0
    process_cpu_percent: float = 0.0
    power_source: str = "estimated"
    resource_source: str = "live"

    def to_dict(self) -> dict:
        return {
            "timestamp": self.timestamp,
            "ram_used_mb": round(self.ram_used_mb, 1),
            "ram_total_mb": round(self.ram_total_mb, 1),
            "ram_percent": round(self.ram_percent, 2),
            "cpu_percent": round(self.cpu_percent, 1),
            "cpu_smoothed_percent": round(self.cpu_smoothed_percent, 1),
            "process_rss_mb": round(self.process_rss_mb, 1),
            "process_cpu_percent": round(self.process_cpu_percent, 1),
            "state": self.state.value,
            "estimated_power_w": round(self.estimated_power_w, 3),
            "power_source": self.power_source,
            "resource_source": self.resource_source,
        }


# ── Resource sources ─────────────────────────────────────────────────────────

class LiveResourceSource:
    name = "live"

    def __init__(self, cpu_interval_s: float = 0.1) -> None:
        self._interval = cpu_interval_s
        self._proc = psutil.Process(os.getpid())
        self._proc.cpu_percent(None)   # prime the per-process counter

    def read(self) -> RawResourceReading:
        ram = psutil.virtual_memory()
        cpu = psutil.cpu_percent(interval=self._interval)
        try:
            rss = self._proc.memory_info().rss / (1024 ** 2)
            pcpu = self._proc.cpu_percent(None)
        except psutil.Error:
            rss, pcpu = 0.0, 0.0
        return RawResourceReading(
            ram_percent=float(ram.percent),
            cpu_percent=float(cpu),
            ram_used_mb=ram.used / (1024 ** 2),
            ram_total_mb=ram.total / (1024 ** 2),
            process_rss_mb=rss,
            process_cpu_percent=float(pcpu),
        )


# (ram %, cpu %) sequences for scripted profiles
SYNTHETIC_PROFILES = {
    "normal":   [(45.0, 20.0)],
    "warn":     [(75.0, 30.0)],
    "critical": [(90.0, 50.0)],
    "cpu_critical": [(50.0, 95.0)],
    # one isolated CPU spike in otherwise normal load — EMA should absorb it
    "spike":    [(45.0, 20.0), (45.0, 20.0), (45.0, 100.0), (45.0, 20.0), (45.0, 20.0)],
    # RAM climbing through WARN into CRITICAL and back down
    "ramp":     [(50.0, 20.0), (65.0, 25.0), (72.0, 30.0), (80.0, 40.0),
                 (88.0, 60.0), (80.0, 40.0), (72.0, 30.0), (60.0, 20.0)],
}


class SyntheticResourceSource:
    """Repeats a scripted list of (ram %, cpu %) snapshots."""

    def __init__(self, profile="normal", ram_total_mb: float = 4096.0) -> None:
        if isinstance(profile, str):
            if profile not in SYNTHETIC_PROFILES:
                raise ValueError(
                    f"Unknown resource profile {profile!r}. "
                    f"Choose from {sorted(SYNTHETIC_PROFILES)} or pass a list."
                )
            points = SYNTHETIC_PROFILES[profile]
            self.name = f"synthetic:{profile}"
        else:
            points = list(profile)
            if not points:
                raise ValueError("A synthetic profile needs at least one point")
            self.name = "synthetic:scripted"
        self._points = list(points)
        self._iter = cycle(self._points)
        self._ram_total = ram_total_mb
        self._proc = psutil.Process(os.getpid())

    def read(self) -> RawResourceReading:
        ram, cpu = next(self._iter)
        # Only the system RAM/CPU percentages that drive the state machine are
        # scripted; the agent's own resident memory is still measured.
        try:
            rss = self._proc.memory_info().rss / (1024 ** 2)
        except psutil.Error:
            rss = 0.0
        return RawResourceReading(
            ram_percent=float(ram),
            cpu_percent=float(cpu),
            ram_used_mb=self._ram_total * ram / 100.0,
            ram_total_mb=self._ram_total,
            process_rss_mb=rss,
            process_cpu_percent=float(cpu),
        )

    def reset(self) -> None:
        self._iter = cycle(self._points)


def make_resource_source(kind: Optional[str] = None, profile: Optional[str] = None):
    kind = (kind or cfg.RESOURCE_SOURCE).lower()
    if kind == "live":
        return LiveResourceSource()
    if kind == "synthetic":
        return SyntheticResourceSource(profile or cfg.RESOURCE_PROFILE)
    raise ValueError(f"Unknown RESOURCE_SOURCE {kind!r} (live | synthetic)")


# ── Optional supply-rail power meter ─────────────────────────────────────────

class PowerMeter:
    """INA219 on the Pi supply rail. read_w() returns None on any error."""

    def __init__(self, address: int, shunt_ohms: float) -> None:
        from sensors.hardware_reader import _INA219Driver
        self._drv = _INA219Driver(cfg.I2C_BUS, address, shunt_ohms, name="PowerMeter-INA219")

    def read_w(self) -> Optional[float]:
        data, err = self._drv.read()
        if err:
            logger.debug("[resource] power meter read failed: %s", err)
            return None
        return data["power_w"]

    def close(self) -> None:
        self._drv.close()


# ── Monitor ──────────────────────────────────────────────────────────────────

class ResourceMonitor:
    def __init__(
        self,
        simulation_mode: bool = True,
        source=None,
        ema_lambda: Optional[float] = None,
        hysteresis: Optional[float] = None,
        power_meter: Optional[PowerMeter] = None,
    ):
        self.simulation_mode = simulation_mode
        self._source = source if source is not None else make_resource_source()
        self._lambda = cfg.RESOURCE_EMA_LAMBDA if ema_lambda is None else ema_lambda
        if not 0.0 < self._lambda <= 1.0:
            raise ValueError("EMA λ must satisfy 0 < λ ≤ 1")
        self._hyst = cfg.RESOURCE_HYSTERESIS_PERCENT if hysteresis is None else hysteresis
        self._history: List[ResourceSnapshot] = []
        self._inference_active: bool = False
        self._cpu_ema: Optional[float] = None
        self._state = ResourceState.NORMAL

        self._power_meter = power_meter
        if self._power_meter is None and cfg.POWER_METER_INA219_ADDR is not None:
            self._power_meter = PowerMeter(cfg.POWER_METER_INA219_ADDR, cfg.POWER_METER_SHUNT_OHMS)

        logger.info(
            "[resource] ResourceMonitor initialized — source=%s λ=%.2f hysteresis=%.1f%% power=%s",
            self.source_name, self._lambda, self._hyst,
            "INA219" if self._power_meter else "estimated",
        )

    # ── configuration ────────────────────────────────────────────────────────

    @property
    def source_name(self) -> str:
        return getattr(self._source, "name", type(self._source).__name__)

    @property
    def power_source(self) -> str:
        return "measured_ina219" if self._power_meter else "estimated"

    def set_source(self, source) -> None:
        """Swap the reading source (e.g. between experiment conditions)."""
        self._source = source
        self.reset_state()

    def reset_state(self) -> None:
        self._cpu_ema = None
        self._state = ResourceState.NORMAL
        if hasattr(self._source, "reset"):
            self._source.reset()

    def set_inference_active(self, active: bool) -> None:
        self._inference_active = active

    # ── classification ───────────────────────────────────────────────────────

    def _classify(self, ram: float, cpu_s: float) -> ResourceState:
        h = self._hyst
        ram_crit, ram_warn = cfg.RAM_CRITICAL_THRESHOLD_PERCENT, cfg.RAM_WARN_THRESHOLD_PERCENT
        cpu_crit = cfg.CPU_CRITICAL_THRESHOLD_PERCENT

        enter_crit = ram >= ram_crit or cpu_s >= cpu_crit
        enter_warn = ram >= ram_warn

        if self._state == ResourceState.CRITICAL:
            if ram >= ram_crit - h or cpu_s >= cpu_crit - h:
                return ResourceState.CRITICAL
            return ResourceState.WARN if ram >= ram_warn - h else ResourceState.NORMAL
        if enter_crit:
            return ResourceState.CRITICAL
        if self._state == ResourceState.WARN:
            return ResourceState.WARN if ram >= ram_warn - h else ResourceState.NORMAL
        return ResourceState.WARN if enter_warn else ResourceState.NORMAL

    def _estimate_power(self, cpu: float) -> Tuple[float, str]:
        if self._power_meter is not None:
            w = self._power_meter.read_w()
            if w is not None:
                return w, "measured_ina219"
        if self._inference_active:
            return SIM_INFERENCE_POWER_WATTS * (cpu / 100.0) + SIM_IDLE_POWER_WATTS, "estimated"
        return SIM_IDLE_POWER_WATTS + (cpu / 100.0) * 1.5, "estimated"

    def sample(self) -> ResourceSnapshot:
        raw = self._source.read()
        cpu = raw.cpu_percent
        self._cpu_ema = cpu if self._cpu_ema is None else (
            self._lambda * cpu + (1.0 - self._lambda) * self._cpu_ema
        )
        self._state = self._classify(raw.ram_percent, self._cpu_ema)
        power_w, power_src = self._estimate_power(cpu)

        snapshot = ResourceSnapshot(
            timestamp=time.time(),
            ram_used_mb=raw.ram_used_mb,
            ram_total_mb=raw.ram_total_mb,
            ram_percent=raw.ram_percent,
            cpu_percent=float(cpu),
            state=self._state,
            estimated_power_w=power_w,
            cpu_smoothed_percent=self._cpu_ema,
            process_rss_mb=raw.process_rss_mb,
            process_cpu_percent=raw.process_cpu_percent,
            power_source=power_src,
            resource_source=self.source_name,
        )
        self._history.append(snapshot)
        return snapshot

    def check_before_step(self, step_description: str) -> Tuple[ResourceState, ResourceSnapshot]:
        snap = self.sample()

        if snap.state == ResourceState.CRITICAL:
            logger.warning(
                "[resource] ⚠️  CRITICAL — RAM: %.1f%% CPU: %.1f%% (EMA %.1f%%) — step: '%s'",
                snap.ram_percent, snap.cpu_percent, snap.cpu_smoothed_percent, step_description,
            )
        elif snap.state == ResourceState.WARN:
            logger.warning(
                "[resource] ⚡ WARN — RAM: %.1f%% CPU: %.1f%% — step: '%s'",
                snap.ram_percent, snap.cpu_percent, step_description,
            )
        else:
            logger.debug(
                "[resource] ✅ NORMAL — RAM: %.1f%% CPU: %.1f%%",
                snap.ram_percent, snap.cpu_percent,
            )
        return snap.state, snap

    # ── energy / statistics ──────────────────────────────────────────────────

    def history_since(self, t0: float) -> List[ResourceSnapshot]:
        return [s for s in self._history if s.timestamp >= t0]

    def energy_between(self, t0: float, t1: float) -> float:
        """
        Energy in mJ between t0 and t1 (Eq. 9), trapezoidal over the samples
        in that interval. With fewer than two samples the mean power is
        multiplied by the interval.
        """
        pts = [(s.timestamp, s.estimated_power_w) for s in self._history if t0 <= s.timestamp <= t1]
        if not pts:
            return 0.0
        if len(pts) == 1:
            return pts[0][1] * max(t1 - t0, 0.0) * 1000.0
        energy_j = 0.0
        for (ta, pa), (tb, pb) in zip(pts, pts[1:]):
            energy_j += 0.5 * (pa + pb) * (tb - ta)
        # extend the first/last sample to the interval ends
        energy_j += pts[0][1] * (pts[0][0] - t0) + pts[-1][1] * (t1 - pts[-1][0])
        return energy_j * 1000.0

    def get_statistics(self) -> dict:
        if not self._history:
            return {}

        rams = [s.ram_percent for s in self._history]
        cpus = [s.cpu_percent for s in self._history]
        powers = [s.estimated_power_w for s in self._history]
        rss = [s.process_rss_mb for s in self._history]
        criticals = sum(1 for s in self._history if s.state == ResourceState.CRITICAL)
        warns = sum(1 for s in self._history if s.state == ResourceState.WARN)
        t0, t1 = self._history[0].timestamp, self._history[-1].timestamp

        return {
            "total_samples": len(self._history),
            "resource_source": self.source_name,
            "ram_avg_percent": round(sum(rams) / len(rams), 2),
            "ram_peak_percent": round(max(rams), 2),
            "cpu_avg_percent": round(sum(cpus) / len(cpus), 2),
            "cpu_peak_percent": round(max(cpus), 2),
            "process_rss_peak_mb": round(max(rss), 1),
            "critical_events": criticals,
            "warn_events": warns,
            "power_source": self.power_source,
            "estimated_avg_power_w": round(sum(powers) / len(powers), 3),
            "estimated_total_energy_mj": round(self.energy_between(t0, t1), 2),
        }

    def close(self) -> None:
        if self._power_meter is not None:
            self._power_meter.close()
