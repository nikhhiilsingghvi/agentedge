"""
agent/executor.py — Plan executor with Resource-Adaptive Decomposition (RAD)
============================================================================
For each step:
  1. Sample the resource state (ResourceMonitor, EMA + hysteresis).
  2. RADEngine decides the tier under the configured execution policy:
       NORMAL_EXECUTION   → full step
       SIMPLIFIED_PAYLOAD → payload trimmed, command semantics preserved (WARN)
       DEFERRED_EXECUTION → not executed now; queued for the next cycle (CRITICAL)
  3. The actuator result decides the outcome: an actuator that reports
     failure (e.g. relay not fitted, GPIO error) makes the step FAILED.

Deferred steps are re-attempted at the start of the next execute_plan()
call unless the new plan already commands the same actuator (superseded).
A step deferred more than MAX_DEFERRAL_CYCLES times expires and is reported
as FAILED — deferral never silently drops a step.

Execution never stops at the first failure: in a fault the remaining
protective steps (alarm, alert) must still run even if, say, the relay is
missing.
"""
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional

from agent.plan_types import AgentPlan, PlanStep
from agent.rad_engine import RADEngine, RADDecision
from config import settings as cfg
from core.resource_monitor import ResourceMonitor
from core.logger import get_logger

logger = get_logger("Executor")


class StepOutcome(Enum):
    SUCCESS  = "SUCCESS"
    SPLIT    = "SPLIT"      # executed with simplified payload (WARN tier)
    FAILED   = "FAILED"
    SKIPPED  = "SKIPPED"    # deferred (CRITICAL tier) — not executed this cycle


@dataclass
class StepResult:
    step_id:       str
    outcome:       StepOutcome
    actuator_results: list
    resource_snapshot: dict
    latency_ms:    float
    notes:         str
    timestamp:     float
    base_step_id:  str = ""
    action_key:    str = ""
    rad_decision:  str = ""
    carried_over:  bool = False

    def to_dict(self) -> dict:
        return {
            "step_id":           self.step_id,
            "base_step_id":      self.base_step_id,
            "action_key":        self.action_key,
            "outcome":           self.outcome.value,
            "rad_decision":      self.rad_decision,
            "carried_over":      self.carried_over,
            "actuator_results":  [r.to_dict() if hasattr(r, 'to_dict') else r for r in self.actuator_results],
            "resource_snapshot": self.resource_snapshot,
            "latency_ms":        round(self.latency_ms, 2),
            "notes":             self.notes,
            "timestamp":         self.timestamp,
        }

    @property
    def executed(self) -> bool:
        return self.outcome in (StepOutcome.SUCCESS, StepOutcome.SPLIT)


@dataclass
class ExecutionResult:
    plan_id:       str
    total_steps:   int
    completed:     int
    split_count:   int
    failed_count:  int
    step_results:  List[StepResult]
    total_latency_ms: float
    success:       bool
    deferred_count:   int = 0
    simplified_count: int = 0
    executed_actions: List[str] = field(default_factory=list)
    failed_steps:     List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "plan_id":          self.plan_id,
            "total_steps":      self.total_steps,
            "completed":        self.completed,
            "split_count":      self.split_count,
            "simplified_count": self.simplified_count,
            "deferred_count":   self.deferred_count,
            "failed_count":     self.failed_count,
            "failed_steps":     self.failed_steps,
            "executed_actions": self.executed_actions,
            "step_results":     [r.to_dict() for r in self.step_results],
            "total_latency_ms": round(self.total_latency_ms, 2),
            "success":          self.success,
        }


@dataclass
class _Deferred:
    step: PlanStep
    plan_id: str
    deferrals: int = 1


class Executor:
    def __init__(self, actuator_simulator, resource_monitor: ResourceMonitor,
                 policy: Optional[str] = None):
        self._actuators = actuator_simulator
        self._resources = resource_monitor
        self._rad = RADEngine(policy)
        self._deferred_queue: List[_Deferred] = []
        self._reset_counters()
        logger.info("[executor] Executor initialized — RAD policy=%s", self._rad.policy)

    def _reset_counters(self) -> None:
        self._split_count = 0           # legacy name: deferrals
        self._warn_split_count = 0      # WARN-tier simplifications
        self._deferred_count = 0
        self._total_steps_executed = 0
        self._failed_total = 0
        self._expired_count = 0
        self._carried_executed = 0
        self._superseded_count = 0

    @property
    def policy(self) -> str:
        return self._rad.policy

    @property
    def pending_deferred(self) -> List[PlanStep]:
        return [d.step for d in self._deferred_queue]

    # ── plan execution ───────────────────────────────────────────────────────

    def execute_plan(self, plan: AgentPlan) -> ExecutionResult:
        """Execute carried-over deferred steps, then every step of the plan."""
        t0 = time.time()
        results: List[StepResult] = []

        logger.info("[executor] ▶️  Executing plan %s | %d steps | Severity: %s | carried over: %d",
                    plan.plan_id, len(plan.steps), plan.severity, len(self._deferred_queue))

        results.extend(self._run_carried_over(plan))
        for step in plan.steps:
            results.append(self._execute_step(step, plan.plan_id))

        return self._summarise(plan.plan_id, len(plan.steps), results, t0)

    def execute_steps(self, steps: List[PlanStep], plan_id: str) -> ExecutionResult:
        """Execute an ad-hoc list of steps (used by verification recovery)."""
        t0 = time.time()
        results = [self._execute_step(s, plan_id) for s in steps]
        return self._summarise(plan_id, len(steps), results, t0)

    def _summarise(self, plan_id: str, n_steps: int, results: List[StepResult], t0: float) -> ExecutionResult:
        completed = sum(1 for r in results if r.executed)
        failed = [r for r in results if r.outcome == StepOutcome.FAILED]
        deferred = sum(1 for r in results if r.outcome == StepOutcome.SKIPPED)
        simplified = sum(1 for r in results if r.outcome == StepOutcome.SPLIT)
        self._total_steps_executed += len(results)
        self._failed_total += len(failed)
        total_latency = (time.time() - t0) * 1000

        logger.info(
            "[executor] Plan %s complete | ✅ %d/%d | ❌ %d | simplified %d | deferred %d | %.0f ms",
            plan_id, completed, len(results), len(failed), simplified, deferred, total_latency,
        )
        return ExecutionResult(
            plan_id=plan_id,
            total_steps=n_steps,
            completed=completed,
            split_count=simplified + deferred,
            failed_count=len(failed),
            step_results=results,
            total_latency_ms=total_latency,
            success=not failed,
            deferred_count=deferred,
            simplified_count=simplified,
            executed_actions=[r.action_key for r in results if r.executed and r.action_key],
            failed_steps=[r.base_step_id for r in failed],
        )

    def _run_carried_over(self, plan: AgentPlan) -> List[StepResult]:
        if not self._deferred_queue:
            return []
        new_targets = {s.action_key.split(":")[0] for s in plan.steps if s.action_type in ("ACTUATOR", "ALERT")}
        queue, self._deferred_queue = self._deferred_queue, []
        results = []
        for item in queue:
            target = item.step.action_key.split(":")[0]
            if target in new_targets:
                self._superseded_count += 1
                logger.info("[executor] Deferred %s superseded by new plan %s", item.step.action_key, plan.plan_id)
                continue
            res = self._execute_step(item.step, item.plan_id, carried=item)
            res.carried_over = True
            if res.executed:
                self._carried_executed += 1
            results.append(res)
        return results

    # ── single step ──────────────────────────────────────────────────────────

    def _execute_step(self, step: PlanStep, plan_id: str, carried: Optional[_Deferred] = None) -> StepResult:
        t0 = time.time()
        self._resources.set_inference_active(False)
        res_state, snap = self._resources.check_before_step(step.description)

        decision = self._rad.decide(step, res_state, snap.ram_percent)
        self._rad.record(decision)

        if decision == RADDecision.SIMPLIFIED_PAYLOAD:
            substeps = self._rad.decompose(step, decision)
            self._warn_split_count += 1
            logger.info("[executor] 🔁 RAD WARN-tier: step %s — RAM: %.1f%%", step.step_id, snap.ram_percent)
            payload = substeps[0].payload if substeps else step.payload
            result = self._execute_simplified_step(step, snap, t0, payload)
        elif decision == RADDecision.DEFERRED_EXECUTION:
            self._split_count += 1
            self._deferred_count += 1
            result = self._execute_deferred_step(step, snap, t0, plan_id, carried)
        else:
            result = self._execute_full(step, snap, t0)

        result.base_step_id = step.step_id
        result.action_key = step.action_key if step.action_type in ("ACTUATOR", "ALERT") else ""
        result.rad_decision = decision.value
        return result

    def _actuate(self, step: PlanStep, payload: Optional[dict]):
        if step.action_type == "ALERT":
            return self._actuators.execute(
                actuator_id="ble", command="ALERT",
                payload=payload or {"message": step.description, "severity": "INFO"},
            )
        return self._actuators.execute(actuator_id=step.target, command=step.command, payload=payload)

    def _execute_full(self, step: PlanStep, snap, t0: float) -> StepResult:
        """Tier 1: full execution — complete payload."""
        actuator_results = []
        outcome = StepOutcome.SUCCESS
        notes = ""

        try:
            if step.action_type in ("ACTUATOR", "ALERT"):
                result = self._actuate(step, step.payload)
                actuator_results.append(result)
                notes = result.message
                if not result.success:
                    outcome = StepOutcome.FAILED
            elif step.action_type == "LOG":
                notes = f"Logged: {step.description}"
                logger.info("[executor] 📝 LOG: %s", step.description)
            elif step.action_type == "VERIFY":
                notes = f"Verification step: {step.description}"
                logger.info("[executor] 🔍 VERIFY: %s", step.description)
            elif step.action_type == "WAIT":
                wait_s = float((step.payload or {}).get("seconds", 1.0))
                wait_s = max(0.0, min(wait_s, cfg.MAX_WAIT_STEP_S))
                time.sleep(wait_s)
                notes = f"Waited {wait_s}s"
            else:
                outcome = StepOutcome.FAILED
                notes = f"Unknown action_type {step.action_type!r}"
        except Exception as e:  # noqa: BLE001
            outcome = StepOutcome.FAILED
            notes = f"Execution error: {e}"

        if outcome == StepOutcome.SUCCESS:
            logger.info("[executor] ✅ Step %s: %s", step.step_id, notes)
        else:
            logger.error("[executor] ❌ Step %s failed: %s", step.step_id, notes)

        return StepResult(
            step_id=step.step_id,
            outcome=outcome,
            actuator_results=actuator_results,
            resource_snapshot=snap.to_dict(),
            latency_ms=(time.time() - t0) * 1000,
            notes=notes,
            timestamp=time.time(),
        )

    def _execute_simplified_step(self, step: PlanStep, snap, t0: float,
                                 simplified_payload: Optional[dict] = None) -> StepResult:
        """Tier 2 (WARN): simplified payload, command semantics preserved."""
        if step.action_type not in ("ACTUATOR", "ALERT"):
            return self._execute_full(step, snap, t0)   # LOG / VERIFY / WAIT unaffected

        if simplified_payload is None:
            simplified_payload = self._simplify_payload(step.payload)
        actuator_results = []
        try:
            result = self._actuate(step, simplified_payload)
            actuator_results.append(result)
            outcome = StepOutcome.SPLIT if result.success else StepOutcome.FAILED
            notes = f"[WARN-tier] Simplified payload | RAM {snap.ram_percent:.1f}% | {result.message}"
        except Exception as e:  # noqa: BLE001
            outcome = StepOutcome.FAILED
            notes = f"WARN-tier execution failed: {e}"
        if outcome == StepOutcome.FAILED:
            logger.error("[executor] ❌ WARN-tier step %s failed: %s", step.step_id, notes)

        return StepResult(
            step_id=f"{step.step_id}_WARN",
            outcome=outcome,
            actuator_results=actuator_results,
            resource_snapshot=snap.to_dict(),
            latency_ms=(time.time() - t0) * 1000,
            notes=notes,
            timestamp=time.time(),
        )

    @staticmethod
    def _simplify_payload(payload: Optional[dict]) -> Optional[dict]:
        """WARN-tier payload reduction (same rules as RADEngine)."""
        return RADEngine._simplify_payload(payload)

    def _execute_deferred_step(self, step: PlanStep, snap, t0: float, plan_id: str,
                               carried: Optional[_Deferred]) -> StepResult:
        """Tier 3 (CRITICAL): not executed now; queued for the next cycle or expired."""
        deferrals = (carried.deferrals + 1) if carried else 1
        if deferrals > cfg.MAX_DEFERRAL_CYCLES:
            self._expired_count += 1
            notes = (f"[DEFERRAL EXPIRED] {step.action_key} deferred {deferrals - 1} cycles under "
                     f"CRITICAL resources — not executed")
            logger.error("[executor] ⌛ %s", notes)
            return StepResult(
                step_id=f"{step.step_id}_EXPIRED", outcome=StepOutcome.FAILED,
                actuator_results=[], resource_snapshot=snap.to_dict(),
                latency_ms=(time.time() - t0) * 1000, notes=notes, timestamp=time.time(),
            )

        self._deferred_queue.append(_Deferred(step=step, plan_id=plan_id, deferrals=deferrals))
        notes = (f"[DEFERRED] Not executed — RAM {snap.ram_percent:.1f}% / CPU(EMA) "
                 f"{snap.cpu_smoothed_percent:.1f}% (CRITICAL). Queued for next cycle "
                 f"(deferral {deferrals}/{cfg.MAX_DEFERRAL_CYCLES}).")
        logger.warning("[executor] ⏸️ %s %s", step.step_id, notes)
        return StepResult(
            step_id=f"{step.step_id}_DEFERRED", outcome=StepOutcome.SKIPPED,
            actuator_results=[], resource_snapshot=snap.to_dict(),
            latency_ms=(time.time() - t0) * 1000, notes=notes, timestamp=time.time(),
        )

    # ── statistics ───────────────────────────────────────────────────────────

    def get_statistics(self) -> dict:
        adaptations = self._warn_split_count + self._deferred_count
        return {
            "execution_policy":      self._rad.policy,
            "total_steps_executed":  self._total_steps_executed,
            "total_failed":          self._failed_total,
            "total_splits_warn":     self._warn_split_count,
            "total_deferred":        self._deferred_count,
            "deferred_expired":      self._expired_count,
            "deferred_superseded":   self._superseded_count,
            "carried_over_executed": self._carried_executed,
            "pending_deferred":      len(self._deferred_queue),
            "total_rad_adaptations": adaptations,
            "rad_triggered":         adaptations > 0,
            "split_rate_pct":        round(adaptations / max(self._total_steps_executed, 1) * 100, 1),
        }

    def get_rad_metrics(self) -> dict:
        return self._rad.metrics.to_dict()

    def reset_stats(self) -> None:
        """Reset statistics and the deferred queue (benchmark task isolation)."""
        self._reset_counters()
        self._deferred_queue.clear()
        self._rad.reset_metrics()
        logger.debug("[executor] Execution stats reset")
