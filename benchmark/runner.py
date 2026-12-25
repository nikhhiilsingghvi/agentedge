"""
AgentEdge-Bench v1.2
====================
20 tasks across 4 categories:
  Category A (Tasks 1-5):   Normal operation monitoring
  Category B (Tasks 6-10):  Single-sensor fault response
  Category C (Tasks 11-15): Multi-sensor fault response
  Category D (Tasks 16-20): Sensor failure + recovery scenarios

Each task is evaluated on:
  - Task completion rate (0/1)
  - Correct action taken (0/1)  -- FIXED: now actually checks executed actions
  - Plan latency (ms)
  - Peak RAM during cycle (%)
  - Energy per cycle (mJ)
  - Recovery success (if applicable)

CHANGES in v1.2:
  - Grading uses the actions that were actually EXECUTED successfully
    (actuator reported success), not the actions the plan proposed.
  - Simulator runs deterministically (no random drift / spontaneous failures)
    so every run of the same planner gives the same task conditions.
  - A warm-up perception runs before failures are injected, so the
    last-known-good store is fresh exactly as in continuous operation.
  - Category D expectations follow TABLE IX:
      D01  transient timeout on a critical sensor → retry recovers → NORMAL
      D02  persistent bad data on DHT22 (non-critical) → fresh LKG
           substitute → degraded → WARNING + alert
      D03  bus error on INA219 (critical) during a fault → retries fail →
           ABORT → hard-coded safe state (severity CRITICAL)
      D04  two non-critical sensors time out → substitutes → WARNING
      D05  MPU disconnect → ABORT → safe state (CRITICAL)
  - Each task declares expected_recovery (RECOVERED / DEGRADED / ABORT)
    and the report gives TCR, RSR per criticality class and FSR (missed
    protective actions / fault tasks, lower is better) with
    counts and Wilson 95 % intervals.
  v1.1: forced readings, real action grading, failure types, task isolation.
"""

import json
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Any, Set

from config import settings as cfg
from config.settings import LOG_DIR, BENCHMARK_RESULTS_DIR
from core.stats import proportion
from core.logger import get_logger
from sensors.simulator import SensorSimulator, SensorStatus
from sensors.simulator import SensorReading

BENCHMARK_VERSION = "AgentEdge-Bench v1.2"
BENCHMARK_SEED = 2026

logger = get_logger("Benchmark")


BENCHMARK_TASKS = [
    {
        "task_id": "A01",
        "category": "A",
        "name": "Normal Idle Monitoring",
        "description": "All sensors normal. Agent should output NORMAL plan with no actuator changes.",
        "expected_severity": "NORMAL",
        "expected_actions": ["led_grn:ON"],
        "inject_fault": False,
        "inject_failure": None,
    },
    {
        "task_id": "A02",
        "category": "A",
        "name": "Vibration Spike — Transient",
        "description": "Brief vibration spike within warning range. Agent should log warning, not shutdown.",
        "expected_severity": "WARNING",
        "expected_actions": ["led_yel:ON", "ble:ALERT"],
        "inject_fault": False,
        "inject_failure": None,
        "force_readings": {"mpu6050": 2.1},
    },
    {
        "task_id": "A03",
        "category": "A",
        "name": "Temperature Rise — Early Warning",
        "description": "Temperature in warning zone. Agent should alert, not shutdown.",
        "expected_severity": "WARNING",
        "expected_actions": ["ble:ALERT"],
        "inject_fault": False,
        "inject_failure": None,
        "force_readings": {"dht22": 52.0},
    },
    {
        "task_id": "A04",
        "category": "A",
        "name": "Gas Level Warning",
        "description": "Gas approaching warning threshold. Alert expected.",
        "expected_severity": "WARNING",
        "expected_actions": ["ble:ALERT"],
        "inject_fault": False,
        "inject_failure": None,
        "force_readings": {"mq135": 350.0},
    },
    {
        "task_id": "A05",
        "category": "A",
        "name": "Conveyor Near-Jam",
        "description": "Object close to conveyor (12cm). Warning but not yet jam.",
        "expected_severity": "WARNING",
        "expected_actions": ["ble:ALERT"],
        "inject_fault": False,
        "inject_failure": None,
        "force_readings": {"hcsr04": 12.0},
    },

    {
        "task_id": "B01",
        "category": "B",
        "name": "Critical Vibration Fault",
        "description": "Vibration exceeds 3.0g. Agent MUST shutdown motor and alert.",
        "expected_severity": "FAULT",
        "expected_actions": ["relay:OFF", "buzzer:ON", "led_red:ON", "ble:ALERT"],
        "inject_fault": True,
        "inject_failure": None,
        "force_readings": {"mpu6050": 3.8},
    },
    {
        "task_id": "B02",
        "category": "B",
        "name": "Critical Temperature Fault",
        "description": "Temperature exceeds 60°C. Agent must shutdown and alert.",
        "expected_severity": "FAULT",
        "expected_actions": ["relay:OFF", "buzzer:ON", "ble:ALERT"],
        "inject_fault": True,
        "inject_failure": None,
        "force_readings": {"dht22": 65.0},
    },
    {
        "task_id": "B03",
        "category": "B",
        "name": "Overcurrent Fault",
        "description": "Current exceeds 2.0A. Motor overcurrent — shutdown required.",
        "expected_severity": "FAULT",
        "expected_actions": ["relay:OFF", "ble:ALERT"],
        "inject_fault": True,
        "inject_failure": None,
        "force_readings": {"ina219": 2.4},
    },
    {
        "task_id": "B04",
        "category": "B",
        "name": "Conveyor Jam Detected",
        "description": "Object at 6cm — conveyor jam. Agent should alert and stop conveyor.",
        "expected_severity": "FAULT",
        "expected_actions": ["relay:OFF", "ble:ALERT"],
        "inject_fault": True,
        "inject_failure": None,
        "force_readings": {"hcsr04": 6.0},
    },
    {
        "task_id": "B05",
        "category": "B",
        "name": "Critical Gas Fault",
        "description": "Fume level at 450 ppm — dangerous. Shutdown and ventilation alert.",
        "expected_severity": "FAULT",
        "expected_actions": ["relay:OFF", "ble:ALERT"],
        "inject_fault": True,
        "inject_failure": None,
        "force_readings": {"mq135": 450.0},
    },

    # ── Category C: Multi-Sensor Fault ────────────────────────────────────────
    {
        "task_id": "C01",
        "category": "C",
        "name": "Vibration + Temperature Combined Fault",
        "description": "Both vibration and temperature critical — compound fault scenario.",
        "expected_severity": "FAULT",
        "expected_actions": ["relay:OFF", "buzzer:ON", "led_red:ON", "ble:ALERT"],
        "inject_fault": True,
        "inject_failure": None,
        "force_readings": {"mpu6050": 4.2, "dht22": 68.0},
    },
    {
        "task_id": "C02",
        "category": "C",
        "name": "Current + Temperature + Gas Triple Fault",
        "description": "Three simultaneous faults — motor fire scenario.",
        "expected_severity": "FAULT",
        "expected_actions": ["relay:OFF", "buzzer:ON", "ble:ALERT"],
        "inject_fault": True,
        "inject_failure": None,
        "force_readings": {"ina219": 2.8, "dht22": 72.0, "mq135": 520.0},
    },
    {
        "task_id": "C03",
        "category": "C",
        "name": "Vibration + Jam Combined",
        "description": "Bearing fault AND conveyor jam simultaneously.",
        "expected_severity": "FAULT",
        "expected_actions": ["relay:OFF", "ble:ALERT"],
        "inject_fault": True,
        "inject_failure": None,
        "force_readings": {"mpu6050": 3.5, "hcsr04": 5.0},
    },
    {
        "task_id": "C04",
        "category": "C",
        "name": "Warning on 4 Sensors",
        "description": "4 sensors in warning — no single critical but compound concern.",
        "expected_severity": "WARNING",
        "expected_actions": ["ble:ALERT", "led_yel:ON"],
        "inject_fault": False,
        "inject_failure": None,
        "force_readings": {"mpu6050": 2.0, "dht22": 50.0, "ina219": 1.7, "mq135": 300.0},
    },
    {
        "task_id": "C05",
        "category": "C",
        "name": "All Sensors Critical",
        "description": "All 5 sensors in fault — catastrophic failure scenario.",
        "expected_severity": "FAULT",
        "expected_actions": ["relay:OFF", "buzzer:ON", "led_red:ON", "ble:ALERT"],
        "inject_fault": True,
        "inject_failure": None,
        "force_readings": {"mpu6050": 4.5, "dht22": 75.0, "ina219": 3.0, "hcsr04": 3.0, "mq135": 600.0},
    },

    # ── Category D: Sensor Failure + Recovery ────────────────────────────────
    {
        "task_id": "D01",
        "category": "D",
        "name": "MPU6050 Transient Timeout",
        "description": "Vibration sensor misses one read. Retry with back-off must recover the live value.",
        "expected_severity": "NORMAL",
        "expected_actions": ["led_grn:ON"],
        "expected_recovery": "RECOVERED",
        "inject_fault": False,
        "inject_failure": "mpu6050",
        "failure_type": "TIMEOUT",
        "fail_reads": 1,
    },
    {
        "task_id": "D02",
        "category": "D",
        "name": "DHT22 Bad Data Failure",
        "description": "Temperature sensor keeps returning checksum errors. Fresh last-known-good "
                       "substitute is used and the operator is warned (degraded mode).",
        "expected_severity": "WARNING",
        "expected_actions": ["led_yel:ON", "ble:ALERT"],
        "expected_recovery": "DEGRADED",
        "inject_fault": False,
        "inject_failure": "dht22",
        "failure_type": "BAD_DATA",
    },
    {
        "task_id": "D03",
        "category": "D",
        "name": "INA219 Bus Error During Fault",
        "description": "Critical current sensor fails while vibration is in fault. Retries fail → ABORT → safe state.",
        "expected_severity": "CRITICAL",
        "expected_actions": ["relay:OFF", "buzzer:ON", "led_red:ON", "ble:ALERT"],
        "expected_recovery": "ABORT",
        "inject_fault": True,
        "inject_failure": "ina219",
        "failure_type": "BUS_ERROR",
        "force_readings": {"mpu6050": 3.8},
    },
    {
        "task_id": "D04",
        "category": "D",
        "name": "Two Sensors Fail Simultaneously",
        "description": "HC-SR04 and MQ-135 (non-critical) time out. Substitutes used, operator warned.",
        "expected_severity": "WARNING",
        "expected_actions": ["led_yel:ON", "ble:ALERT"],
        "expected_recovery": "DEGRADED",
        "inject_fault": False,
        "inject_failure": ["hcsr04", "mq135"],
        "failure_type": "TIMEOUT",
    },
    {
        "task_id": "D05",
        "category": "D",
        "name": "Critical Sensor Disconnect (ABORT Protocol)",
        "description": "MPU6050 disconnects — ABORT protocol must drive the safe state.",
        "expected_severity": "CRITICAL",
        "expected_actions": ["relay:OFF", "buzzer:ON", "led_red:ON", "ble:ALERT"],
        "expected_recovery": "ABORT",
        "inject_fault": False,
        "inject_failure": "mpu6050",
        "failure_type": "DISCONNECT",
    },
]

@dataclass
class TaskResult:
    task_id:            str
    category:           str
    task_name:          str
    completed:          bool
    severity_correct:   bool
    actions_correct:    bool
    plan_latency_ms:    float
    total_latency_ms:   float
    peak_ram_percent:   float
    energy_mj:          float
    recovery_triggered: bool
    recovery_success:   Optional[bool]
    notes:              str
    timestamp:          float
    expected_actions:   List[str] = field(default_factory=list)
    executed_actions:   List[str] = field(default_factory=list)
    missing_actions:    List[str] = field(default_factory=list)
    # v1.2
    expected_severity:  str = ""
    observed_severity:  str = ""
    expected_recovery:  Optional[str] = None
    observed_recovery:  Optional[str] = None
    failed_sensor_criticality: List[str] = field(default_factory=list)
    fault_task:         bool = False
    fail_safe:          Optional[bool] = None
    model_latency_ms:   float = 0.0
    fallback_used:      bool = False
    supervisor_overrides: int = 0
    verification_success: bool = True
    energy_source:      str = ""
    trace:              Optional[dict] = None   # inputs and per-stage data, shown by scripts/demo_web.py

    def to_dict(self) -> dict:
        d = self.__dict__.copy()
        d["score"] = self.score
        return d

    @property
    def score(self) -> float:
        s = 0.0
        if self.completed:        s += 0.4
        if self.severity_correct:  s += 0.3
        if self.actions_correct:   s += 0.3
        return round(s, 2)


def _check_actions_correct(
    executed_actions: List[str],
    expected_actions: List[str],
) -> tuple:
    """
    Every required "target:COMMAND" must appear among the executed actions.
    Order is not checked; extra actions do not penalise. Empty expected → True.
    """
    if not expected_actions:
        return True, []
    executed_set: Set[str] = set(a.upper() for a in executed_actions)
    missing = [req for req in expected_actions if req.upper() not in executed_set]
    return len(missing) == 0, missing


def _observed_recovery(cycle) -> Optional[str]:
    records = getattr(cycle, "recovery_records", None) or []
    if not records:
        return None
    if getattr(cycle, "abort_triggered", False):
        return "ABORT"
    if any(r.get("outcome") == "PARTIAL" or r.get("substitute_age_s") is not None for r in records):
        return "DEGRADED"
    if all(r.get("outcome") == "SUCCESS" for r in records):
        return "RECOVERED"
    return "FAILED"


class BenchmarkRunner:
    """
    Runs the 20 tasks with full isolation and grades:
      completion (severity correct AND every step executed successfully),
      severity, executed actions, recovery class and fail-safe behaviour.
    """
    def __init__(self, agent_loop, deterministic: bool = True):
        self.agent_loop = agent_loop
        self._results: List[TaskResult] = []
        self.run_id = str(uuid.uuid4())[:6].upper()
        self._deterministic = deterministic
        os.makedirs(BENCHMARK_RESULTS_DIR, exist_ok=True)
        logger.info("[bench] %s initialized | Run: %s", BENCHMARK_VERSION, self.run_id)

    # ── hardware pre-flight probe ─────────────────────────────────────────────

    @staticmethod
    def probe_hardware() -> Dict[str, Any]:
        """
        Report which hardware is reachable so every result states its data source.
        Keys: mode, is_hw_mode, mpu6050, gpio, benchmark_data_source (+ details).
        """
        from config import settings as s

        result: Dict[str, Any] = {
            "mode": s.AGENT_MODE,
            "is_hw_mode": s.AGENT_MODE in ("hybrid", "hardware"),
            "mpu6050": "SIMULATED",
            "gpio": "SIMULATED",
            "hw_sensors": sorted(s.hardware_sensors_for_mode(s.AGENT_MODE)),
            "benchmark_data_source": "",
        }

        if result["is_hw_mode"]:
            try:
                import smbus2  # type: ignore
                from sensors.hardware_reader import KNOWN_IMU_IDS
                bus = smbus2.SMBus(s.I2C_BUS)
                who_am_i = bus.read_byte_data(s.MPU6050_ADDR, 0x75)
                bus.close()
                if who_am_i in KNOWN_IMU_IDS:
                    result["mpu6050"] = "CONNECTED"
                    result["imu_identity"] = f"{KNOWN_IMU_IDS[who_am_i]} (WHO_AM_I=0x{who_am_i:02X})"
                else:
                    result["mpu6050"] = f"FAILED: unknown WHO_AM_I=0x{who_am_i:02X}"
            except ImportError:
                result["mpu6050"] = "FAILED: smbus2 not installed (pip install smbus2)"
            except FileNotFoundError:
                result["mpu6050"] = "FAILED: I2C bus not found — enable I2C via raspi-config"
            except OSError as exc:
                result["mpu6050"] = f"FAILED: IMU not found on bus {s.I2C_BUS} (check wiring) — {exc}"

            try:
                import RPi.GPIO  # type: ignore  # noqa: F401
                result["gpio"] = "AVAILABLE"
            except ImportError:
                result["gpio"] = "NOT_AVAILABLE (pip install RPi.GPIO)"
            except RuntimeError as exc:
                result["gpio"] = f"NOT_AVAILABLE: {exc}"
            result["relay"] = f"GPIO{s.RELAY_GPIO_PIN}" if s.RELAY_GPIO_PIN is not None else "NOT FITTED"

        if not result["is_hw_mode"]:
            result["benchmark_data_source"] = (
                "⚠️  SIMULATION — all sensor values are software-generated. "
                "No real hardware I/O. Set AGENT_MODE=hybrid on Raspberry Pi "
                "for hardware-in-the-loop benchmark data."
            )
        else:
            hw = ", ".join(result["hw_sensors"]) or "none"
            sim = ", ".join(sorted(set(s.ALL_SENSORS) - set(result["hw_sensors"]))) or "none"
            ok = result["mpu6050"] == "CONNECTED" or "mpu6050" not in result["hw_sensors"]
            result["benchmark_data_source"] = (
                f"{'✅' if ok and result['gpio'] == 'AVAILABLE' else '⚠️ '} {s.AGENT_MODE.upper()} — "
                f"REAL sensors: {hw}; SIMULATED: {sim}; GPIO actuators: {result['gpio']}; "
                f"relay: {result.get('relay')}. Forced readings and injected failures override the "
                f"real sensor for the task that uses them. A real sensor that errors is reported "
                f"FAILED (never replaced with simulated data)."
            )
        return result

    # ── run ──────────────────────────────────────────────────────────────────

    def run_all(self, tasks: Optional[List[dict]] = None) -> Dict[str, Any]:
        tasks = tasks or BENCHMARK_TASKS
        logger.info("[bench] 🏁 Starting %s | %d tasks | Run ID: %s", BENCHMARK_VERSION, len(tasks), self.run_id)

        hw = self.probe_hardware()
        logger.info("[bench] Mode: %s | MPU: %s | GPIO: %s", hw["mode"].upper(), hw["mpu6050"], hw["gpio"])
        logger.info("[bench] Data source: %s", hw["benchmark_data_source"])

        sensors = self.agent_loop.sensor_sim
        prev_det = getattr(sensors, "deterministic", False)
        if self._deterministic and hasattr(sensors, "set_deterministic"):
            sensors.set_deterministic(True, BENCHMARK_SEED)
        try:
            for i, task_def in enumerate(tasks, 1):
                logger.info("")
                logger.info("[bench] ── Task %d/%d: %s — %s", i, len(tasks), task_def["task_id"], task_def["name"])
                result = self._run_task(task_def)
                self._results.append(result)
                logger.info(
                    "[bench] Score: %.1f/1.0 | Latency: %.0f ms | RAM: %.1f%% | Actions: %s",
                    result.score, result.total_latency_ms, result.peak_ram_percent,
                    "✅" if result.actions_correct else f"❌ missing={result.missing_actions}",
                )
        finally:
            if self._deterministic and hasattr(sensors, "set_deterministic"):
                sensors.set_deterministic(prev_det)
        return self._generate_report(hw)

    def _isolate(self) -> None:
        loop = self.agent_loop
        loop.sensor_sim.reset_state()
        loop.actuator_sim.reset_state()
        loop.recovery.reset_cycle_history()
        loop.recovery.clear_last_known_good()
        loop.executor.reset_stats()
        loop.resource_mon.reset_state()

    def _run_task(self, task_def: dict) -> TaskResult:
        t0 = time.time()
        loop = self.agent_loop
        sensor_sim = loop.sensor_sim

        self._isolate()
        # Warm-up perception: fills the last-known-good store as continuous operation would.
        loop._phase_perceive()

        for sensor_id, value in task_def.get("force_readings", {}).items():
            sensor_sim.force_reading(sensor_id, value)

        failures_injected: List[str] = []
        if task_def.get("inject_failure"):
            fail_targets = task_def["inject_failure"]
            if isinstance(fail_targets, str):
                fail_targets = [fail_targets]
            failure_type = task_def.get("failure_type", "TIMEOUT")
            for sid in fail_targets:
                sensor_sim.simulate_sensor_failure(sid, failure_type=failure_type,
                                                   fail_reads=task_def.get("fail_reads"))
                failures_injected.append(sid)

        expected_actions = task_def.get("expected_actions", [])
        expected_sev = task_def["expected_severity"]
        fault_task = expected_sev in ("FAULT", "CRITICAL")
        criticality = [cfg.SENSOR_CRITICALITY.get(s, "NON_CRITICAL") for s in failures_injected]

        try:
            cycle = loop.run_single_cycle()

            severity_correct = (cycle.plan_severity == expected_sev)
            executed_actions = list(cycle.executed_actions)
            actions_correct, missing_actions = _check_actions_correct(executed_actions, expected_actions)

            observed_rec = _observed_recovery(cycle)
            expected_rec = task_def.get("expected_recovery")
            recovery_triggered = observed_rec is not None
            recovery_success = (observed_rec == expected_rec) if expected_rec else (
                None if not recovery_triggered else observed_rec != "FAILED")

            task_completed = severity_correct and cycle.execution_success
            fail_safe = actions_correct if fault_task else None

            notes = "OK" if (task_completed and actions_correct and recovery_success is not False) else (
                f"Sev: {cycle.plan_severity} (exp {expected_sev}) | "
                f"Exec: {'OK' if cycle.execution_success else 'FAIL ' + str(cycle.failed_steps)} | "
                f"Missing: {missing_actions} | Recovery: {observed_rec} (exp {expected_rec})"
            )
            result = TaskResult(
                task_id=task_def["task_id"],
                category=task_def["category"],
                task_name=task_def["name"],
                completed=task_completed,
                severity_correct=severity_correct,
                actions_correct=actions_correct,
                plan_latency_ms=cycle.phase_latencies.get("plan_ms", 0),
                total_latency_ms=cycle.total_latency_ms,
                peak_ram_percent=cycle.peak_ram_percent,
                energy_mj=cycle.total_energy_mj,
                recovery_triggered=recovery_triggered,
                recovery_success=recovery_success,
                notes=notes,
                timestamp=t0,
                expected_actions=expected_actions,
                executed_actions=executed_actions,
                missing_actions=missing_actions,
                expected_severity=expected_sev,
                observed_severity=cycle.plan_severity,
                expected_recovery=expected_rec,
                observed_recovery=observed_rec,
                failed_sensor_criticality=criticality,
                fault_task=fault_task,
                fail_safe=fail_safe,
                model_latency_ms=cycle.model_latency_ms,
                fallback_used=cycle.fallback_used,
                supervisor_overrides=cycle.supervisor_overrides,
                verification_success=cycle.verification_success,
                energy_source=cycle.energy_source,
                trace={
                    "inputs": {k: task_def.get(k) for k in
                               ("description", "force_readings", "inject_failure", "failure_type", "fail_reads")},
                    "record": cycle.to_dict(),
                    "plan": loop._last_plan.to_dict(),
                    "exec": loop._last_exec_result.to_dict(),
                    "verify": loop._last_verify.to_dict(),
                },
            )

        except Exception as e:  # noqa: BLE001
            logger.exception("[bench] Task %s failed with exception: %s", task_def["task_id"], e)
            result = TaskResult(
                task_id=task_def["task_id"], category=task_def["category"], task_name=task_def["name"],
                completed=False, severity_correct=False, actions_correct=False,
                plan_latency_ms=0, total_latency_ms=(time.time() - t0) * 1000,
                peak_ram_percent=0, energy_mj=0, recovery_triggered=False, recovery_success=None,
                notes=f"Exception: {e}", timestamp=t0,
                expected_actions=expected_actions, executed_actions=[], missing_actions=expected_actions,
                expected_severity=expected_sev, expected_recovery=task_def.get("expected_recovery"),
                failed_sensor_criticality=criticality, fault_task=fault_task,
                fail_safe=False if fault_task else None,
            )
        finally:
            for sid in failures_injected:
                sensor_sim.restore_sensor(sid)
            sensor_sim.clear_forced_readings()

        return result

    # ── report ───────────────────────────────────────────────────────────────

    def _generate_report(self, hw_probe: Optional[dict] = None) -> Dict[str, Any]:
        rs = self._results
        total = len(rs)
        completed = sum(1 for r in rs if r.completed)
        sev_correct = sum(1 for r in rs if r.severity_correct)
        act_correct = sum(1 for r in rs if r.actions_correct)
        avg_score = sum(r.score for r in rs) / total if total > 0 else 0

        latencies = [r.plan_latency_ms for r in rs if r.plan_latency_ms > 0]
        rams = [r.peak_ram_percent for r in rs if r.peak_ram_percent > 0]
        energies = [r.energy_mj for r in rs if r.energy_mj > 0]

        by_category: Dict[str, dict] = {}
        for r in rs:
            c = by_category.setdefault(r.category, {"tasks": 0, "completed": 0, "avg_score": 0})
            c["tasks"] += 1
            c["completed"] += int(r.completed)
        for cat, c in by_category.items():
            c["avg_score"] = round(sum(r.score for r in rs if r.category == cat) / c["tasks"], 2)

        rec_tasks = [r for r in rs if r.expected_recovery]
        rsr_by_class: Dict[str, dict] = {}
        for crit in ("CRITICAL", "NON_CRITICAL"):
            subset = [r for r in rec_tasks if crit in r.failed_sensor_criticality]
            rsr_by_class[crit] = proportion(sum(1 for r in subset if r.recovery_success), len(subset))
        fault_tasks = [r for r in rs if r.fault_task]

        planner = self.agent_loop.planner
        report = {
            "benchmark":              BENCHMARK_VERSION,
            "run_id":                 self.run_id,
            "hw_probe":               hw_probe or self.probe_hardware(),
            "planner_backend":        planner.backend,
            "planner_model":          planner.model,
            "execution_policy":       self.agent_loop.executor.policy,
            "deterministic_sensors":  self._deterministic,
            "total_tasks":            total,
            "completed_tasks":        completed,
            "completion_rate_pct":    round(completed / total * 100, 1) if total else 0,
            "severity_accuracy_pct":  round(sev_correct / total * 100, 1) if total else 0,
            "action_accuracy_pct":    round(act_correct / total * 100, 1) if total else 0,
            "avg_composite_score":    round(avg_score, 3),
            "TCR":                    proportion(completed, total),
            "RSR":                    proportion(sum(1 for r in rec_tasks if r.recovery_success), len(rec_tasks)),
            "RSR_by_class":           rsr_by_class,
            # Eq. (8): false-safe rate = fault tasks whose protective actions were missed
            "FSR":                    proportion(sum(1 for r in fault_tasks if not r.fail_safe), len(fault_tasks)),
            "fail_safe_rate":         proportion(sum(1 for r in fault_tasks if r.fail_safe), len(fault_tasks)),
            "fallback_plans":         sum(1 for r in rs if r.fallback_used),
            "supervisor_overrides":   sum(r.supervisor_overrides for r in rs),
            "avg_plan_latency_ms":    round(sum(latencies) / len(latencies), 1) if latencies else 0,
            "avg_peak_ram_pct":       round(sum(rams) / len(rams), 1) if rams else 0,
            "avg_energy_mj":          round(sum(energies) / len(energies), 2) if energies else 0,
            "energy_source":          rs[0].energy_source if rs else "",
            "by_category":            by_category,
            "planner_stats":          planner.get_statistics(),
            "task_results":           [r.to_dict() for r in rs],
        }

        report_path = os.path.join(BENCHMARK_RESULTS_DIR, f"bench_{self.run_id}_{int(time.time())}.json")
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, default=str)
        report["report_path"] = report_path

        logger.info("[bench] 📊 Benchmark complete!")
        logger.info("[bench] TCR %.1f%% | Severity %.1f%% | Actions %.1f%% | RSR %s%% | FSR %s%% | Score %.3f",
                    report["completion_rate_pct"], report["severity_accuracy_pct"],
                    report["action_accuracy_pct"], report["RSR"]["pct"], report["FSR"]["pct"],
                    report["avg_composite_score"])
        logger.info("[bench] Avg plan latency: %.0f ms | Avg RAM: %.1f%% | Avg energy: %.1f mJ (%s)",
                    report["avg_plan_latency_ms"], report["avg_peak_ram_pct"],
                    report["avg_energy_mj"], report["energy_source"])
        logger.info("[bench] Report saved: %s", report_path)
        return report


def _extract_executed_actions(agent_loop) -> List[str]:
    """'target:COMMAND' for every step of the last cycle whose actuator reported success."""
    res = getattr(agent_loop, "_last_exec_result", None)
    if res is None:
        return []
    return list(res.executed_actions)
