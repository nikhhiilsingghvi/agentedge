"""
agent/recovery.py — Sensor-failure recovery protocol (§4.9, TABLE IX)
=====================================================================
Failure classes (dependability taxonomy): TIMEOUT, BAD_DATA, DISCONNECT,
BUS_ERROR, UNKNOWN.  Sensor criticality: CRITICAL (mpu6050, ina219) or
NON_CRITICAL (dht22, hcsr04, mq135) — config.SENSOR_CRITICALITY.

Policy (TABLE IX) — each cell is a chain tried left to right:

  class       | critical sensor             | non-critical sensor
  ------------+-----------------------------+------------------------------------
  TIMEOUT     | RETRY → ABORT               | RETRY → SUBSTITUTE (fresh LKG) → SKIP
  BAD_DATA    | RETRY (re-read) → ABORT     | RETRY (re-read) → SUBSTITUTE → SKIP
  DISCONNECT  | ABORT                       | SKIP (degraded mode)
  BUS_ERROR   | RETRY → ABORT               | RETRY → SKIP
  UNKNOWN     | ABORT (treat as critical)   | SKIP (logged)

RETRY uses binary exponential back-off, Eq. (11): t[k] = t0·2^k, t0 = 50 ms,
k = 0,1,2 → 50, 100, 200 ms (worst case 350 ms).
SUBSTITUTE uses the last-known-good value only while it is fresh, Eq. (12):
t_now − t_LKG ≤ τ_max(sensor)  (config.LKG_MAX_AGE_S).
ABORT sets abort_required; the loop then bypasses the planner and drives the
hard-coded safe state. A SKIP or SUBSTITUTE marks the sensor as degraded.
"""
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Dict, List, Optional, Tuple

from config import settings as cfg
from config.settings import MAX_RECOVERY_ATTEMPTS
from core.logger import get_logger

logger = get_logger("RecoveryProtocol")

# Exponential back-off delays, Eq. (11)
_RETRY_DELAYS_S = [cfg.RECOVERY_BASE_DELAY_S * (2 ** k) for k in range(MAX_RECOVERY_ATTEMPTS)]


class FailureType(Enum):
    TIMEOUT     = "TIMEOUT"
    BAD_DATA    = "BAD_DATA"
    DISCONNECT  = "DISCONNECT"
    BUS_ERROR   = "BUS_ERROR"
    UNKNOWN     = "UNKNOWN"


class RecoveryAction(Enum):
    RETRY       = "RETRY"
    SUBSTITUTE  = "SUBSTITUTE"
    SKIP        = "SKIP"
    ABORT       = "ABORT"


class RecoveryOutcome(Enum):
    SUCCESS     = "SUCCESS"    # live value recovered, or fresh substitute used
    PARTIAL     = "PARTIAL"    # sensor skipped — task continues in degraded mode
    FAILED      = "FAILED"     # abort required


@dataclass
class FailureEvent:
    sensor_id:      str
    failure_type:   FailureType
    failure_reason: str
    timestamp:      float
    task_id:        Optional[str] = None
    step_id:        Optional[str] = None


@dataclass
class RecoveryRecord:
    failure_event:       FailureEvent
    action_taken:        RecoveryAction        # first action of the chain
    attempts:            int
    outcome:             RecoveryOutcome
    recovered_value:     Optional[float]
    substitute_age_s:    Optional[float]
    recovery_latency_ms: float
    notes:               str
    timestamp:           float
    criticality:         str = ""
    final_action:        Optional[RecoveryAction] = None
    chain:               Tuple[RecoveryAction, ...] = ()
    degraded:            bool = False

    def to_dict(self) -> dict:
        return {
            "sensor_id":          self.failure_event.sensor_id,
            "criticality":        self.criticality,
            "failure_type":       self.failure_event.failure_type.value,
            "failure_reason":     self.failure_event.failure_reason,
            "action_taken":       self.action_taken.value,
            "final_action":       self.final_action.value if self.final_action else None,
            "policy_chain":       [a.value for a in self.chain],
            "attempts":           self.attempts,
            "outcome":            self.outcome.value,
            "recovered_value":    self.recovered_value,
            "substitute_age_s":   round(self.substitute_age_s, 2) if self.substitute_age_s is not None else None,
            "degraded":           self.degraded,
            "recovery_latency_ms": round(self.recovery_latency_ms, 2),
            "notes":              self.notes,
            "timestamp":          self.timestamp,
        }


R, SUB, SK, AB = RecoveryAction.RETRY, RecoveryAction.SUBSTITUTE, RecoveryAction.SKIP, RecoveryAction.ABORT


class RecoveryProtocol:
    SENSOR_CRITICALITY: Dict[str, str] = dict(cfg.SENSOR_CRITICALITY)

    # TABLE IX as action chains
    POLICY: Dict[str, Dict[str, Tuple[RecoveryAction, ...]]] = {
        "CRITICAL": {
            "TIMEOUT":    (R, AB),
            "BAD_DATA":   (R, AB),
            "DISCONNECT": (AB,),
            "BUS_ERROR":  (R, AB),
            "UNKNOWN":    (AB,),
        },
        "NON_CRITICAL": {
            "TIMEOUT":    (R, SUB, SK),
            "BAD_DATA":   (R, SUB, SK),
            "DISCONNECT": (SK,),
            "BUS_ERROR":  (R, SK),
            "UNKNOWN":    (SK,),
        },
    }

    # First action per cell (kept for reports and older callers)
    RECOVERY_MATRIX: Dict[str, Dict[str, RecoveryAction]] = {
        crit: {ft: chain[0] for ft, chain in cells.items()} for crit, cells in POLICY.items()
    }

    def __init__(self):
        self._last_known_good: Dict[str, float] = {}
        self._last_known_timestamps: Dict[str, float] = {}
        self._recovery_history: list = []
        self._abort_count: int = 0
        self._recovery_count: int = 0
        self._abort_required: bool = False
        self._degraded: set = set()
        logger.info("[recovery] Recovery Protocol initialized (TABLE IX policy)")

    def reset_cycle_history(self) -> None:
        """Reset per-cycle history for benchmark task isolation."""
        self._recovery_history.clear()
        self._abort_count = 0
        self._recovery_count = 0
        self._abort_required = False
        self._degraded.clear()
        logger.debug("[recovery] Cycle history reset")

    def clear_last_known_good(self) -> None:
        self._last_known_good.clear()
        self._last_known_timestamps.clear()

    @property
    def abort_required(self) -> bool:
        """True if the last recovery determined an ABORT is required."""
        return self._abort_required

    @property
    def degraded_sensors(self) -> List[str]:
        return sorted(self._degraded)

    def criticality(self, sensor_id: str) -> str:
        return self.SENSOR_CRITICALITY.get(sensor_id, "NON_CRITICAL")

    def update_last_known_good(self, sensor_id: str, value: float) -> None:
        self._last_known_good[sensor_id] = value
        self._last_known_timestamps[sensor_id] = time.time()
        self._degraded.discard(sensor_id)

    def classify_failure(self, failure_reason: Optional[str]) -> FailureType:
        if not failure_reason:
            return FailureType.UNKNOWN

        r = failure_reason.lower()

        if "timeout" in r or "timed out" in r or "no response" in r or "no echo" in r:
            return FailureType.TIMEOUT
        elif "checksum" in r or "bad data" in r or "out of range" in r or "invalid" in r:
            return FailureType.BAD_DATA
        elif "disconnect" in r or "not found" in r or "no such device" in r:
            return FailureType.DISCONNECT
        elif "bus" in r or "i2c" in r or "spi" in r or "conflict" in r or "nack" in r:
            return FailureType.BUS_ERROR
        else:
            return FailureType.UNKNOWN

    # ── main entry point ─────────────────────────────────────────────────────

    def recover(
        self,
        sensor_id: str,
        failure_reason: Optional[str],
        read_fn: Callable,
        task_id: Optional[str] = None,
        step_id: Optional[str] = None,
    ) -> RecoveryRecord:
        t0 = time.time()
        self._abort_required = False  # reset per call

        failure_type = self.classify_failure(failure_reason)
        criticality = self.criticality(sensor_id)
        chain = self.POLICY[criticality][failure_type.value]

        failure_event = FailureEvent(
            sensor_id=sensor_id,
            failure_type=failure_type,
            failure_reason=failure_reason or "unknown",
            timestamp=t0,
            task_id=task_id,
            step_id=step_id,
        )
        logger.warning(
            "[recovery] 🔴 Sensor failure: %s | Type: %s | Criticality: %s | Policy: %s",
            sensor_id, failure_type.value, criticality, " → ".join(a.value for a in chain),
        )

        outcome = RecoveryOutcome.FAILED
        recovered_value: Optional[float] = None
        substitute_age_s: Optional[float] = None
        attempts = 0
        notes: List[str] = []
        final_action = chain[-1]

        for action in chain:
            final_action = action
            if action == RecoveryAction.RETRY:
                ok, value, attempts, note = self._execute_retry(sensor_id, read_fn)
                notes.append(note)
                if ok:
                    outcome, recovered_value = RecoveryOutcome.SUCCESS, value
                    break
            elif action == RecoveryAction.SUBSTITUTE:
                sub_outcome, value, age, note = self._execute_substitute(sensor_id)
                notes.append(note)
                if sub_outcome == RecoveryOutcome.SUCCESS:
                    outcome, recovered_value, substitute_age_s = sub_outcome, value, age
                    self._degraded.add(sensor_id)
                    break
            elif action == RecoveryAction.SKIP:
                outcome = RecoveryOutcome.PARTIAL
                self._degraded.add(sensor_id)
                notes.append(f"Sensor {sensor_id} skipped — continuing in degraded mode")
                logger.warning("[recovery] ⏭️  Skipping sensor %s — degraded mode", sensor_id)
                break
            elif action == RecoveryAction.ABORT:
                outcome = RecoveryOutcome.FAILED
                self._abort_count += 1
                self._abort_required = True
                notes.append(f"ABORT: critical sensor {sensor_id} unavailable ({failure_type.value}) "
                             f"— entering safe state")
                logger.error("[recovery] 🚨 ABORT required — %s", sensor_id)
                break

        recovery_latency_ms = (time.time() - t0) * 1000
        record = RecoveryRecord(
            failure_event=failure_event,
            action_taken=chain[0],
            attempts=attempts,
            outcome=outcome,
            recovered_value=recovered_value,
            substitute_age_s=substitute_age_s,
            recovery_latency_ms=recovery_latency_ms,
            notes=" | ".join(notes),
            timestamp=time.time(),
            criticality=criticality,
            final_action=final_action,
            chain=chain,
            degraded=sensor_id in self._degraded,
        )
        self._recovery_history.append(record.to_dict())

        if outcome == RecoveryOutcome.SUCCESS:
            self._recovery_count += 1
            logger.info("[recovery] ✅ Recovery SUCCESS via %s — %.1f ms", final_action.value, recovery_latency_ms)
        elif outcome == RecoveryOutcome.PARTIAL:
            logger.warning("[recovery] ⚡ Recovery PARTIAL — %.1f ms", recovery_latency_ms)
        else:
            logger.error("[recovery] ❌ Recovery FAILED — %.1f ms", recovery_latency_ms)

        return record

    def _execute_retry(self, sensor_id: str, read_fn: Callable) -> Tuple[bool, Optional[float], int, str]:
        for attempt in range(1, MAX_RECOVERY_ATTEMPTS + 1):
            delay_s = _RETRY_DELAYS_S[min(attempt - 1, len(_RETRY_DELAYS_S) - 1)]
            logger.info("[recovery] Retry attempt %d/%d for %s (delay: %.0fms)",
                        attempt, MAX_RECOVERY_ATTEMPTS, sensor_id, delay_s * 1000)
            time.sleep(delay_s)
            try:
                reading = read_fn()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[recovery] Retry read raised: %s", exc)
                continue
            if not reading.is_failed and reading.value is not None:
                self.update_last_known_good(sensor_id, reading.value)
                return True, reading.value, attempt, f"Retry succeeded on attempt {attempt} after {delay_s*1000:.0f}ms"
        return False, None, MAX_RECOVERY_ATTEMPTS, f"All {MAX_RECOVERY_ATTEMPTS} retries failed"

    def _execute_substitute(self, sensor_id: str) -> Tuple[RecoveryOutcome, Optional[float], Optional[float], str]:
        """
        Returns (outcome, value, substitute_age_s, notes).
        Uses the last-known-good value only if age ≤ τ_max(sensor), Eq. (12).
        """
        tau_max = cfg.LKG_MAX_AGE_S.get(sensor_id, 30.0)
        if sensor_id in self._last_known_good:
            age_s = time.time() - self._last_known_timestamps.get(sensor_id, 0)
            val = self._last_known_good[sensor_id]
            if age_s <= tau_max:
                logger.warning("[recovery] 🔄 Substitute: %s = %.3f (age %.1fs ≤ τ_max %.0fs)",
                               sensor_id, val, age_s, tau_max)
                return (RecoveryOutcome.SUCCESS, val, age_s,
                        f"Substituted last known good value {val:.3f} (age: {age_s:.1f}s, τ_max {tau_max:.0f}s)")
            logger.warning("[recovery] ⏭️  Substitute stale — %s age %.0fs > τ_max %.0fs", sensor_id, age_s, tau_max)
            return RecoveryOutcome.PARTIAL, None, None, f"Last known good too stale ({age_s:.0f}s > {tau_max:.0f}s)"
        return RecoveryOutcome.PARTIAL, None, None, f"No last known good value for {sensor_id}"

    # ── statistics ───────────────────────────────────────────────────────────

    def get_history(self) -> List[dict]:
        return list(self._recovery_history)

    def get_statistics(self) -> dict:
        total = len(self._recovery_history)
        if total == 0:
            return {"total_failures": 0}

        by_type: Dict[str, int] = {}
        by_action: Dict[str, int] = {}
        by_outcome: Dict[str, int] = {}
        matrix: Dict[str, Dict[str, int]] = {}

        for r in self._recovery_history:
            by_type[r["failure_type"]] = by_type.get(r["failure_type"], 0) + 1
            by_action[r["final_action"]] = by_action.get(r["final_action"], 0) + 1
            by_outcome[r["outcome"]] = by_outcome.get(r["outcome"], 0) + 1
            cell = matrix.setdefault(f"{r['criticality']}/{r['failure_type']}", {})
            cell[r["outcome"]] = cell.get(r["outcome"], 0) + 1

        latencies = [r["recovery_latency_ms"] for r in self._recovery_history]
        # success_rate_pct counts only SUCCESS (live value or fresh substitute).
        # Per-class recovery success against the TABLE IX expectation is
        # computed by experiments/runner.py (RSR).
        return {
            "total_failures":     total,
            "recovery_successes": self._recovery_count,
            "aborts":             self._abort_count,
            "success_rate_pct":   round(self._recovery_count / total * 100, 1),
            "avg_latency_ms":     round(sum(latencies) / len(latencies), 2),
            "by_failure_type":    by_type,
            "by_final_action":    by_action,
            "by_outcome":         by_outcome,
            "matrix":             matrix,
        }
