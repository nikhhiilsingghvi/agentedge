"""
agent/loop.py — Perceive → Recover → Plan → Execute → Verify → Recover (Algorithm 1)
====================================================================================
One cycle:
  1  obs ← PERCEIVE(S)                         typed readings with status
  2  for each failed reading: RECOVER(r, C[r])  TABLE IX policy
  4  if ABORT: hard-coded SAFE STATE plan (LLM bypassed)
  5  plan ← PLAN(obs)                           model, validated + supervised
  7  for each step: MONITOR → RAD → EXECUTE     deferred steps carried over
 11  if not VERIFY(step): RECOVER(step)         bounded re-execution, re-verify
 12  LOG(cycle)

Safety: a software watchdog drives the safe state if a cycle stalls; an
optional Linux hardware watchdog resets the Pi if the process hangs or dies.
"""
import json
import os
import signal
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional

from config import settings as cfg
from config.settings import AGENT_LOOP_INTERVAL, LOG_DIR
from core.logger import get_logger, AgentEventLogger
from core.resource_monitor import ResourceMonitor, make_resource_source
from core.watchdog import SoftwareWatchdog, HardwareWatchdog
from sensors.simulator import SensorSimulator, SensorReading, SensorStatus, SENSOR_READ_METHOD
from actuators.simulator import ActuatorSimulator
from agent.planner import LLMPlanner, AgentPlan, PlanStep
from agent.executor import Executor, ExecutionResult
from agent.recovery import RecoveryProtocol, RecoveryOutcome
from agent.verifier import Verifier, VerificationReport

# Hard-coded safe-state plan used when ABORT is required — bypasses the LLM.
_SAFE_STATE_STEPS = [
    PlanStep("SAFE_S1", "Emergency motor shutdown",  "ACTUATOR", "relay",   "OFF",   can_split=False),
    PlanStep("SAFE_S2", "Sound audible alarm",        "ACTUATOR", "buzzer",  "ON",    can_split=False),
    PlanStep("SAFE_S3", "Activate critical fault LED", "ACTUATOR", "led_red", "ON",    can_split=False),
    PlanStep("SAFE_S4", "BLE alert to operator",      "ALERT",    "ble",     "ALERT",
             payload={"message": "CRITICAL SENSOR ABORT — manual inspection required",
                      "severity": "CRITICAL"}, can_split=False),
]

logger = get_logger("AgentLoop", LOG_DIR)


class LoopPhase(Enum):
    IDLE     = "IDLE"
    PERCEIVE = "PERCEIVE"
    PLAN     = "PLAN"
    EXECUTE  = "EXECUTE"
    VERIFY   = "VERIFY"
    RECOVER  = "RECOVER"


@dataclass
class CycleRecord:
    cycle_id:             str
    cycle_number:         int
    phase_latencies:      Dict[str, float]  # phase → ms
    total_latency_ms:     float
    sensor_statuses:      Dict[str, str]
    plan_severity:        str
    plan_steps:           int
    execution_success:    bool
    failures_detected:    int
    recoveries_attempted: int
    peak_ram_percent:     float
    avg_power_w:          float
    total_energy_mj:      float
    timestamp:            float
    verification_success:  bool  = True
    verification_failures: list  = None
    # v1.2 additions
    abort_triggered:       bool = False
    degraded_sensors:      list = None
    executed_actions:      list = None
    failed_steps:          list = None
    deferred_steps:        int = 0
    simplified_steps:      int = 0
    verification_recovered: bool = False
    planner_backend:       str = ""
    model_used:            str = ""
    fallback_used:         bool = False
    supervisor_overrides:  int = 0
    rejected_steps:        int = 0
    model_latency_ms:      float = 0.0
    energy_source:         str = "estimated"
    resource_source:       str = ""
    peak_process_rss_mb:   float = 0.0
    recovery_records:      list = None
    sensor_values:         Dict[str, Optional[float]] = None

    def __post_init__(self):
        for name in ("verification_failures", "degraded_sensors", "executed_actions",
                     "failed_steps", "recovery_records"):
            if getattr(self, name) is None:
                setattr(self, name, [])
        if self.sensor_values is None:
            self.sensor_values = {}

    def to_dict(self) -> dict:
        return self.__dict__.copy()


class AgentLoop:
    def __init__(
        self,
        *,
        planner_backend: Optional[str] = None,
        execution_policy: Optional[str] = None,
        resource_source=None,
        sensor_reader=None,
        actuator=None,
        deterministic_sensors: bool = False,
        install_signal_handlers: bool = True,
    ):
        self.session_id = str(uuid.uuid4())[:8].upper()
        self._cycle_count = 0
        self._cycle_records: list = []
        self._current_phase = LoopPhase.IDLE
        self._stop_requested = False

        logger.info("=" * 60)
        logger.info("  AgentEdge v%s — Session %s", cfg.PROJECT_VERSION, self.session_id)
        logger.info("  Mode: %s", cfg.AGENT_MODE.upper())
        logger.info("=" * 60)

        if sensor_reader is not None:
            self.sensor_sim = sensor_reader
        elif cfg.AGENT_MODE in ("hybrid", "hardware"):
            from sensors.hardware_reader import HybridSensorReader
            self.sensor_sim = HybridSensorReader(deterministic=deterministic_sensors)
        else:
            self.sensor_sim = SensorSimulator(deterministic=deterministic_sensors)

        if actuator is not None:
            self.actuator_sim = actuator
        elif cfg.AGENT_MODE in ("hybrid", "hardware"):
            from actuators.hardware_writer import HardwareActuatorWriter
            self.actuator_sim = HardwareActuatorWriter(sensor_simulator=self.sensor_sim)
        else:
            self.actuator_sim = ActuatorSimulator(sensor_simulator=self.sensor_sim)

        hw = sorted(getattr(self.sensor_sim, "hardware_sensors", []))
        logger.info("[agent] Sensors [HW]: %s | actuators: %s",
                    ", ".join(hw) or "none",
                    "GPIO" if getattr(self.actuator_sim, "is_physical", False) else "simulated")

        relay_available = "relay" in getattr(self.actuator_sim, "available_actuators", lambda: {"relay"})()
        self.resource_mon  = ResourceMonitor(
            simulation_mode=cfg.SIMULATION_MODE,
            source=resource_source if resource_source is not None else make_resource_source(),
        )
        self.recovery      = RecoveryProtocol()
        self.planner       = LLMPlanner(backend=planner_backend, relay_available=relay_available)
        self.executor      = Executor(self.actuator_sim, self.resource_mon, policy=execution_policy)
        self.verifier      = Verifier()
        self.event_logger  = AgentEventLogger(self.session_id, LOG_DIR)
        self._last_plan: Optional[AgentPlan] = None
        self._last_exec_result: Optional[ExecutionResult] = None
        self._last_verify: Optional[VerificationReport] = None
        self._actuator_lock = threading.Lock()

        self.watchdog = SoftwareWatchdog(on_timeout=self._watchdog_safe_state)
        self.hw_watchdog = HardwareWatchdog() if cfg.HW_WATCHDOG_ENABLED else None

        os.makedirs(LOG_DIR, exist_ok=True)
        logger.info("[agent] All components initialized — ready to run")

        if install_signal_handlers and threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT,  self._handle_signal)
            signal.signal(signal.SIGTERM, self._handle_signal)

    # ── lifecycle ────────────────────────────────────────────────────────────

    def _handle_signal(self, signum, frame) -> None:  # noqa: ANN001
        logger.info("[agent] Signal %d received — requesting graceful shutdown", signum)
        self._stop_requested = True

    def _watchdog_safe_state(self) -> None:
        with self._actuator_lock:
            if hasattr(self.actuator_sim, "safe_state"):
                self.actuator_sim.safe_state()

    def run(self, max_cycles: Optional[int] = None) -> None:
        logger.info("[agent] 🚀 Starting agent loop | max_cycles=%s", max_cycles)
        self.watchdog.start()
        if self.hw_watchdog is not None:
            self.hw_watchdog.open()
        try:
            while not self._stop_requested:
                if max_cycles and self._cycle_count >= max_cycles:
                    logger.info("[agent] Reached max_cycles=%d — stopping", max_cycles)
                    break

                cycle_record = self._run_cycle()
                self._cycle_records.append(cycle_record.to_dict())

                if self._stop_requested:
                    break
                if max_cycles is None or self._cycle_count < max_cycles:
                    logger.debug("[agent] Sleeping %.1fs until next cycle", AGENT_LOOP_INTERVAL)
                    self._sleep_with_heartbeat(AGENT_LOOP_INTERVAL)

        except KeyboardInterrupt:
            logger.info("[agent] 🛑 Agent loop stopped by user")
        finally:
            self._shutdown()

    def _sleep_with_heartbeat(self, seconds: float) -> None:
        end = time.time() + seconds
        while not self._stop_requested and time.time() < end:
            self.watchdog.kick()
            if self.hw_watchdog is not None:
                self.hw_watchdog.feed()
            time.sleep(min(0.5, max(0.0, end - time.time())))

    def _shutdown(self, summary: bool = True) -> None:
        """Release hardware resources and save session report."""
        self.watchdog.stop()
        if self.hw_watchdog is not None:
            self.hw_watchdog.close()
        for component in (self.sensor_sim, self.actuator_sim):
            cleanup = getattr(component, "cleanup", None)
            if callable(cleanup):
                try:
                    cleanup()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[agent] cleanup failed: %s", exc)
        self.resource_mon.close()
        self._save_session_report(summary)

    def run_single_cycle(self) -> CycleRecord:
        record = self._run_cycle()
        self._cycle_records.append(record.to_dict())
        return record

    # ── cycle ────────────────────────────────────────────────────────────────

    def _run_cycle(self) -> CycleRecord:
        self._cycle_count += 1
        cycle_id = f"C{self._cycle_count:04d}_{self.session_id}"
        cycle_start = time.time()
        phase_latencies: Dict[str, float] = {}
        self.watchdog.kick()
        if self.hw_watchdog is not None:
            self.hw_watchdog.feed()

        logger.info("")
        logger.info("─" * 50)
        logger.info("  CYCLE %04d  |  Session %s", self._cycle_count, self.session_id)
        logger.info("─" * 50)

        # PHASE 1: PERCEIVE
        self._current_phase = LoopPhase.PERCEIVE
        t = time.time()
        sensor_readings = self._phase_perceive()
        phase_latencies["perceive_ms"] = round((time.time() - t) * 1000, 2)
        failures = {sid: r for sid, r in sensor_readings.items() if r.is_failed}
        logger.info("[agent] PERCEIVE complete | %d sensors | %d failures | %.0f ms",
                    len(sensor_readings), len(failures), phase_latencies["perceive_ms"])

        # PHASE 2: RECOVER (pre-plan)
        self._current_phase = LoopPhase.RECOVER
        t = time.time()
        abort_required = False
        recovery_records: List[dict] = []
        if failures:
            sensor_readings, abort_required, recovery_records = self._phase_recover(
                sensor_readings, failures, cycle_id)
        phase_latencies["recover_ms"] = round((time.time() - t) * 1000, 2)

        # PHASE 3: PLAN
        self._current_phase = LoopPhase.PLAN
        t = time.time()
        self.resource_mon.set_inference_active(True)
        if abort_required:
            plan = self._make_safe_state_plan(cycle_id)
            logger.error("[agent] 🚨 ABORT path — using hardcoded safe-state plan")
        else:
            plan = self._phase_plan(sensor_readings, cycle_id)
        self.resource_mon.set_inference_active(False)
        self._last_plan = plan
        phase_latencies["plan_ms"] = round((time.time() - t) * 1000, 2)
        self.watchdog.kick()
        logger.info("[agent] PLAN complete | Severity: %s | Steps: %d | %.0f ms",
                    plan.severity, len(plan.steps), phase_latencies["plan_ms"])

        # PHASE 4: EXECUTE
        self._current_phase = LoopPhase.EXECUTE
        t = time.time()
        with self._actuator_lock:
            exec_result = self.executor.execute_plan(plan)
        self._last_exec_result = exec_result
        phase_latencies["execute_ms"] = round((time.time() - t) * 1000, 2)
        logger.info("[agent] EXECUTE complete | Success: %s | %.0f ms",
                    exec_result.success, phase_latencies["execute_ms"])

        # PHASE 5: VERIFY (+ recover on mismatch)
        self._current_phase = LoopPhase.VERIFY
        t = time.time()
        verify_report = self._phase_verify(plan, exec_result)
        verification_recovered = False
        if not verify_report.overall_success:
            verify_report, exec_result, verification_recovered = self._recover_verification(
                plan, exec_result, verify_report)
            self._last_exec_result = exec_result
        self._last_verify = verify_report
        phase_latencies["verify_ms"] = round((time.time() - t) * 1000, 2)
        logger.info("[agent] VERIFY complete | success=%s | checked=%d | failed=%d | %.0f ms",
                    verify_report.overall_success, verify_report.total_steps_checked,
                    verify_report.failed, phase_latencies["verify_ms"])

        # METRICS
        cycle_end = time.time()
        total_latency_ms = (cycle_end - cycle_start) * 1000
        window = self.resource_mon.history_since(cycle_start)
        peak_ram = max((s.ram_percent for s in window), default=0.0)
        peak_rss = max((s.process_rss_mb for s in window), default=0.0)
        avg_power = (sum(s.estimated_power_w for s in window) / len(window)) if window else 0.0
        energy_mj = self.resource_mon.energy_between(cycle_start, cycle_end)
        if not window:
            energy_mj = 0.0

        v = plan.validation or {}
        cycle_record = CycleRecord(
            cycle_id=cycle_id,
            cycle_number=self._cycle_count,
            phase_latencies=phase_latencies,
            total_latency_ms=round(total_latency_ms, 2),
            sensor_statuses={sid: r.status.value for sid, r in sensor_readings.items()},
            plan_severity=plan.severity,
            plan_steps=len(plan.steps),
            execution_success=exec_result.success,
            failures_detected=len(failures),
            recoveries_attempted=len(recovery_records),
            peak_ram_percent=round(peak_ram, 2),
            avg_power_w=round(avg_power, 3),
            total_energy_mj=round(energy_mj, 2),
            timestamp=cycle_start,
            verification_success=verify_report.overall_success,
            verification_failures=verify_report.verification_failures,
            abort_triggered=abort_required,
            degraded_sensors=self.recovery.degraded_sensors,
            executed_actions=list(exec_result.executed_actions),
            failed_steps=list(exec_result.failed_steps),
            deferred_steps=exec_result.deferred_count,
            simplified_steps=exec_result.simplified_count,
            verification_recovered=verification_recovered,
            planner_backend=self.planner.backend,
            model_used=plan.model_used,
            fallback_used=bool(v.get("fallback_used")),
            supervisor_overrides=len(v.get("supervisor_overrides", [])),
            rejected_steps=len(v.get("rejected", [])),
            model_latency_ms=round(plan.latency_ms, 2),
            energy_source=self.resource_mon.power_source,
            resource_source=self.resource_mon.source_name,
            peak_process_rss_mb=round(peak_rss, 1),
            recovery_records=recovery_records,
            sensor_values={sid: r.value for sid, r in sensor_readings.items()},
        )

        self.event_logger.log_event(
            "CYCLE_COMPLETE",
            data={**cycle_record.to_dict(), "plan": plan.to_dict(),
                  "execution": exec_result.to_dict(), "verification": verify_report.to_dict()},
            latency_ms=total_latency_ms,
            ram_percent=peak_ram,
            energy_mj=cycle_record.total_energy_mj,
        )

        logger.info(
            "[agent] ⏱️  Cycle %04d complete | Total: %.0f ms | RAM peak: %.1f%% | "
            "Energy: %.1f mJ (%s) | Machine: %s",
            self._cycle_count, total_latency_ms, cycle_record.peak_ram_percent,
            cycle_record.total_energy_mj, cycle_record.energy_source,
            getattr(self.sensor_sim, "machine_state", "?"),
        )
        self.watchdog.kick()
        self._current_phase = LoopPhase.IDLE
        return cycle_record

    # ── phases ───────────────────────────────────────────────────────────────

    def _phase_perceive(self) -> Dict[str, SensorReading]:
        readings = self.sensor_sim.read_all()
        for sid, reading in readings.items():
            if not reading.is_failed and reading.value is not None:
                self.recovery.update_last_known_good(sid, reading.value)
        return readings

    def _read_one(self, sensor_id: str) -> SensorReading:
        if hasattr(self.sensor_sim, "read_sensor"):
            return self.sensor_sim.read_sensor(sensor_id)
        return getattr(self.sensor_sim, SENSOR_READ_METHOD[sensor_id])()

    def _phase_recover(self, readings: Dict[str, SensorReading], failures: dict, cycle_id: str):
        """Returns (updated_readings, abort_required, recovery_records)."""
        abort_required = False
        records: List[dict] = []

        for sid, failed_reading in failures.items():
            logger.warning("[agent] 🔴 Sensor failure: %s — initiating recovery", sid)
            record = self.recovery.recover(
                sensor_id=sid,
                failure_reason=failed_reading.failure_reason,
                read_fn=lambda s=sid: self._read_one(s),
                task_id=cycle_id,
                step_id="PERCEIVE",
            )
            records.append(record.to_dict())

            if self.recovery.abort_required:
                abort_required = True

            if record.recovered_value is not None:
                readings[sid].value = record.recovered_value
                if record.substitute_age_s is not None:
                    readings[sid].status = SensorStatus.SUBSTITUTE
                    readings[sid].is_substitute = True
                    readings[sid].substitute_age_s = record.substitute_age_s
                    readings[sid].failure_reason = f"[SUBSTITUTE age={record.substitute_age_s:.1f}s] {record.notes}"
                else:
                    from sensors.thresholds import classify_status
                    readings[sid].status = classify_status(sid, record.recovered_value)
                    readings[sid].failure_reason = f"[RECOVERED] {record.notes}"
                logger.info("[agent] ✅ Sensor %s recovered: %.3f", sid, record.recovered_value)
            else:
                logger.warning("[agent] ⚡ Sensor %s not recovered — proceeding without it", sid)

        return readings, abort_required, records

    def _phase_plan(self, readings: Dict[str, SensorReading], cycle_id: str) -> AgentPlan:
        context = f"Cycle: {cycle_id} | Machine state: {getattr(self.sensor_sim, 'machine_state', '?')}"
        pending = self.executor.pending_deferred
        if pending:
            context += " | Deferred from previous cycle: " + ", ".join(s.action_key for s in pending)
        degraded = self.recovery.degraded_sensors
        if degraded:
            context += " | Degraded sensors: " + ", ".join(degraded)
        return self.planner.plan(readings, context=context)

    def _make_safe_state_plan(self, cycle_id: str) -> AgentPlan:
        """Hard-coded emergency plan used when ABORT is required."""
        return AgentPlan(
            plan_id=f"SAFE_{cycle_id}",
            situation="Critical sensor abort — safe state activated",
            severity="CRITICAL",
            steps=[PlanStep(s.step_id, s.description, s.action_type, s.target, s.command,
                            dict(s.payload) if s.payload else None, s.can_split)
                   for s in _SAFE_STATE_STEPS],
            reasoning="ABORT protocol: critical sensor unavailable, bypassing LLM for safety.",
            latency_ms=0.0,
            model_used="SAFE_STATE_HARDCODED",
            token_count=0,
            validation={"planner": "safe_state_abort"},
        )

    def _phase_execute(self, plan: AgentPlan) -> ExecutionResult:
        return self.executor.execute_plan(plan)

    def _phase_verify(self, plan: AgentPlan, exec_result: ExecutionResult) -> VerificationReport:
        return self.verifier.verify_plan(plan, exec_result, self.actuator_sim)

    def _recover_verification(self, plan: AgentPlan, exec_result: ExecutionResult,
                              report: VerificationReport):
        """
        Algorithm 1, line 11: a step whose verification failed is re-executed
        once (bounded) and verified again. Steps whose actuator is not fitted
        (e.g. relay) will fail again — that is reported, not hidden.
        """
        failed_ids = set(report.verification_failures)
        retry_steps = [s for s in plan.steps if s.step_id in failed_ids
                       and s.action_type in ("ACTUATOR", "ALERT")]
        if not retry_steps:
            return report, exec_result, False

        logger.warning("[agent] 🔁 Verification failed for %s — re-executing once",
                       [s.action_key for s in retry_steps])
        with self._actuator_lock:
            retry_result = self.executor.execute_steps(retry_steps, f"{plan.plan_id}_VRETRY")

        # Merge: retried steps replace their earlier results
        retried = {s.step_id for s in retry_steps}
        merged_results = [r for r in exec_result.step_results
                          if r.base_step_id not in retried or r.carried_over] + retry_result.step_results
        merged = Executor._summarise(self.executor, plan.plan_id, exec_result.total_steps, [], time.time())
        merged.step_results = merged_results
        merged.completed = sum(1 for r in merged_results if r.executed)
        failed = [r for r in merged_results if r.outcome.value == "FAILED"]
        merged.failed_count = len(failed)
        merged.failed_steps = [r.base_step_id for r in failed]
        merged.success = not failed
        merged.deferred_count = sum(1 for r in merged_results if r.outcome.value == "SKIPPED")
        merged.simplified_count = sum(1 for r in merged_results if r.outcome.value == "SPLIT")
        merged.split_count = merged.deferred_count + merged.simplified_count
        merged.executed_actions = [r.action_key for r in merged_results if r.executed and r.action_key]
        merged.total_latency_ms = exec_result.total_latency_ms + retry_result.total_latency_ms

        new_report = self.verifier.verify_plan(plan, merged, self.actuator_sim)
        recovered = new_report.overall_success
        if recovered:
            logger.info("[agent] ✅ Verification recovered after re-execution")
        else:
            logger.error("[agent] ❌ Verification still failing: %s", new_report.verification_failures)
        return new_report, merged, recovered

    # ── reporting ────────────────────────────────────────────────────────────

    def _save_session_report(self, summary: bool = True) -> None:
        report = {
            "session_id":     self.session_id,
            "agent_mode":     cfg.AGENT_MODE,
            "total_cycles":   self._cycle_count,
            "planner_stats":  self.planner.get_statistics(),
            "executor_stats": self.executor.get_statistics(),
            "resource_stats": self.resource_mon.get_statistics(),
            "recovery_stats": self.recovery.get_statistics(),
            "rad_metrics":    self.executor.get_rad_metrics(),
            "watchdog_trips": self.watchdog.trip_count,
            "event_summary":  self.event_logger.get_session_summary(),
            "cycle_records":  self._cycle_records,
        }
        os.makedirs(LOG_DIR, exist_ok=True)
        report_path = os.path.join(LOG_DIR, f"session_{self.session_id}_report.json")
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, default=str)

        logger.info("[agent] 📊 Session report saved: %s", report_path)
        if summary:
            self._print_summary(report)

    def _print_summary(self, report: dict) -> None:
        from rich.console import Console
        from rich.table import Table
        from rich.panel import Panel

        console = Console()
        console.print("\n")
        console.print(Panel.fit(
            f"[bold cyan]AgentEdge Session Report[/bold cyan]\n"
            f"Session ID: [yellow]{self.session_id}[/yellow]\n"
            f"Total Cycles: [green]{report['total_cycles']}[/green]",
            title="Summary",
        ))

        table = Table(title="Performance Metrics")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="green")

        ps = report["planner_stats"]
        rs = report["resource_stats"]
        rc = report["recovery_stats"]
        ex = report["executor_stats"]

        table.add_row("Planner", f"{ps.get('backend')} ({ps.get('model')})")
        table.add_row("Avg Plan Latency", f"{ps.get('avg_latency_ms', 0):.0f} ms")
        table.add_row("Avg Tokens/Plan", f"{ps.get('avg_tokens_per_plan', 0):.0f}")
        table.add_row("Malformed Plans", f"{ps.get('malformed_plan_rate_pct', 0):.1f}%")
        table.add_row("Fallback Plans", f"{ps.get('fallbacks', 0)}")
        table.add_row("Supervisor Overrides", f"{ps.get('supervisor_overrides', 0)}")
        table.add_row("Peak RAM", f"{rs.get('ram_peak_percent', 0):.1f}% ({rs.get('resource_source', '?')})")
        table.add_row("Avg Power", f"{rs.get('estimated_avg_power_w', 0):.2f} W ({rs.get('power_source', '?')})")
        table.add_row("Sensor Failures", f"{rc.get('total_failures', 0)}")
        table.add_row("Recovery Success Rate",
                      f"{rc['success_rate_pct']:.1f}%" if "success_rate_pct" in rc else "n/a")
        table.add_row("RAD Simplified (WARN)", f"{ex.get('total_splits_warn', 0)}")
        table.add_row("RAD Deferred (CRITICAL)", f"{ex.get('total_deferred', 0)}")
        table.add_row("RAD Adaptation Rate", f"{ex.get('split_rate_pct', 0):.1f}%")
        table.add_row("Failed Steps", f"{ex.get('total_failed', 0)}")

        console.print(table)
