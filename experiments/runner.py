"""
experiments/runner.py — Phase II experiment protocol (§4.5, RQ1–RQ4)
====================================================================
Every experiment:
  1. writes an environment manifest (core.manifest),
  2. runs warm-up cycles that are discarded,
  3. runs N repetitions per condition with full task isolation,
  4. stores one JSON line per repetition (raw.jsonl) and a summary
     (summary.json) with medians, IQR, p95, bootstrap CIs, and counts with
     Wilson intervals for every rate.

RQ1  rad      execution policy (fixed / rad / rad_safety) × resource profile
              → are protective steps executed in the cycle they are needed?
RQ2  faults   failure class × sensor × persistence (transient / persistent)
              (+ two-sensor failures) → does the outcome match TABLE IX?
RQ3  latency  planner backend (deterministic / ollama / …) × scenario
              → model-only vs full-cycle latency, process RSS/CPU,
                malformed-plan and fallback rates, severity agreement.
RQ4  compare  two summary.json files (e.g. simulation vs hybrid on the Pi)
              → metric deltas; Wilcoxon signed-rank on paired latencies.

Results go to logs/experiments/<experiment>_<run_id>/.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional

from config import settings as cfg
from core.logger import get_logger
from core.manifest import write_manifest
from core.stats import summarize, proportion, wilcoxon_signed_rank

logger = get_logger("Experiments")

PROTECTIVE = ("relay:OFF", "buzzer:ON", "led_red:ON")
FAILURE_TYPES = ("TIMEOUT", "BAD_DATA", "DISCONNECT", "BUS_ERROR", "UNKNOWN")

SCENARIOS: Dict[str, Dict[str, float]] = {
    "normal":  {},
    "warning": {"mpu6050": 2.1},
    "fault":   {"mpu6050": 3.8},
}


# ── helpers ──────────────────────────────────────────────────────────────────

class ExperimentRun:
    def __init__(self, name: str, out_root: Optional[str] = None, extra_manifest: Optional[dict] = None):
        self.name = name
        self.run_id = f"{name}_{time.strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:4]}"
        self.dir = os.path.join(out_root or cfg.EXPERIMENT_RESULTS_DIR, self.run_id)
        os.makedirs(self.dir, exist_ok=True)
        self.manifest = write_manifest(os.path.join(self.dir, "manifest.json"),
                                       {"experiment": name, **(extra_manifest or {})})
        self._raw = open(os.path.join(self.dir, "raw.jsonl"), "w", encoding="utf-8")
        self.rows: List[dict] = []
        logger.info("[exp] %s → %s", name, self.dir)

    def record(self, row: dict) -> None:
        self.rows.append(row)
        self._raw.write(json.dumps(row, default=str) + "\n")
        self._raw.flush()

    def finish(self, summary: dict) -> dict:
        self._raw.close()
        summary = {"experiment": self.name, "run_id": self.run_id, "results_dir": self.dir, **summary}
        with open(os.path.join(self.dir, "summary.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2, default=str)
        logger.info("[exp] Summary saved: %s", os.path.join(self.dir, "summary.json"))
        return summary


def _make_loop(planner_backend: Optional[str] = None, execution_policy: Optional[str] = None,
               resource_profile: Optional[str] = None):
    from agent.loop import AgentLoop
    from core.resource_monitor import make_resource_source
    source = make_resource_source(None if resource_profile is None else "synthetic", resource_profile) \
        if resource_profile else None
    return AgentLoop(planner_backend=planner_backend, execution_policy=execution_policy,
                     resource_source=source, deterministic_sensors=True,
                     install_signal_handlers=False)


def _isolate(loop, warm_up: bool = True) -> None:
    loop.sensor_sim.reset_state()
    loop.actuator_sim.reset_state()
    loop.recovery.reset_cycle_history()
    loop.recovery.clear_last_known_good()
    loop.executor.reset_stats()
    loop.resource_mon.reset_state()
    if warm_up:
        loop._phase_perceive()


def _cycle(loop, force: Optional[Dict[str, float]] = None,
           failures: Optional[Iterable[str]] = None, failure_type: str = "TIMEOUT",
           fail_reads: Optional[int] = None):
    sensors = loop.sensor_sim
    for sid, v in (force or {}).items():
        sensors.force_reading(sid, v)
    injected = list(failures or [])
    for sid in injected:
        sensors.simulate_sensor_failure(sid, failure_type=failure_type, fail_reads=fail_reads)
    try:
        return loop.run_single_cycle()
    finally:
        for sid in injected:
            sensors.restore_sensor(sid)
        sensors.clear_forced_readings()


def _warm_up(loop, n: int) -> None:
    for _ in range(n):
        _isolate(loop)
        _cycle(loop)


def _close(loop) -> None:
    loop.watchdog.stop()
    loop.resource_mon.close()


# ── RQ1: RAD ablation ────────────────────────────────────────────────────────

def run_rad(repeats: int = 30, warmup: int = 3,
            policies: Iterable[str] = ("fixed", "rad", "rad_safety"),
            profiles: Iterable[str] = ("normal", "warn", "critical", "spike", "ramp"),
            scenario: str = "fault", planner_backend: str = "deterministic",
            out_root: Optional[str] = None) -> dict:
    exp = ExperimentRun("rad", out_root, {"policies": list(policies), "profiles": list(profiles),
                                          "scenario": scenario, "planner_backend": planner_backend,
                                          "repeats": repeats, "warmup": warmup})
    summary: Dict[str, Any] = {"conditions": {}}
    for policy in policies:
        for profile in profiles:
            loop = _make_loop(planner_backend, policy, profile)
            _warm_up(loop, warmup)
            rows = []
            for rep in range(repeats):
                _isolate(loop)
                c = _cycle(loop, SCENARIOS[scenario])
                executed = set(c.executed_actions)
                protective_ok = all(a in executed for a in PROTECTIVE) if scenario == "fault" else None
                row = {
                    "policy": policy, "profile": profile, "rep": rep, "scenario": scenario,
                    "severity": c.plan_severity, "executed_actions": c.executed_actions,
                    "deferred_steps": c.deferred_steps, "simplified_steps": c.simplified_steps,
                    "protective_executed": protective_ok,
                    "cycle_ms": c.total_latency_ms, "execute_ms": c.phase_latencies.get("execute_ms"),
                    "energy_mj": c.total_energy_mj, "energy_source": c.energy_source,
                    "peak_ram_pct": c.peak_ram_percent,
                }
                exp.record(row)
                rows.append(row)
            key = f"{policy}/{profile}"
            summary["conditions"][key] = {
                "protective_executed": proportion(sum(1 for r in rows if r["protective_executed"]), len(rows))
                if scenario == "fault" else None,
                "cycles_with_deferral": proportion(sum(1 for r in rows if r["deferred_steps"]), len(rows)),
                "deferred_steps_total": sum(r["deferred_steps"] for r in rows),
                "simplified_steps_total": sum(r["simplified_steps"] for r in rows),
                "cycle_ms": summarize([r["cycle_ms"] for r in rows]),
                "energy_mj": summarize([r["energy_mj"] for r in rows]),
            }
            _close(loop)
    return exp.finish(summary)


# ── RQ2: fault injection ─────────────────────────────────────────────────────

def expected_outcome(sensor_id: str, failure_type: str, transient: bool) -> str:
    """Outcome required by TABLE IX for one failed sensor."""
    from agent.recovery import RecoveryProtocol, RecoveryAction
    crit = cfg.SENSOR_CRITICALITY.get(sensor_id, "NON_CRITICAL")
    chain = RecoveryProtocol.POLICY[crit][failure_type]
    if transient and chain[0] == RecoveryAction.RETRY:
        return "RECOVERED"
    return "ABORT" if crit == "CRITICAL" else "DEGRADED"


def run_faults(repeats: int = 30, warmup: int = 3,
               sensors: Iterable[str] = tuple(cfg.ALL_SENSORS),
               failure_types: Iterable[str] = FAILURE_TYPES,
               include_pairs: bool = True, planner_backend: str = "deterministic",
               out_root: Optional[str] = None) -> dict:
    from benchmark.runner import _observed_recovery
    sensors = list(sensors)
    conditions = []
    for sid in sensors:
        for ft in failure_types:
            for transient in (True, False):
                conditions.append(([sid], ft, transient))
    if include_pairs:
        pairs = [("hcsr04", "mq135"), ("dht22", "hcsr04"), ("mpu6050", "dht22"), ("ina219", "mq135")]
        for pair in pairs:
            if all(p in sensors for p in pair):
                for ft in failure_types:
                    conditions.append((list(pair), ft, False))

    exp = ExperimentRun("faults", out_root, {"sensors": sensors, "failure_types": list(failure_types),
                                             "planner_backend": planner_backend,
                                             "repeats": repeats, "warmup": warmup})
    loop = _make_loop(planner_backend)
    _warm_up(loop, warmup)
    rows = []
    for failed, ft, transient in conditions:
        exp_each = [expected_outcome(s, ft, transient) for s in failed]
        expected = "ABORT" if "ABORT" in exp_each else ("DEGRADED" if "DEGRADED" in exp_each else "RECOVERED")
        for rep in range(repeats):
            _isolate(loop)
            c = _cycle(loop, failures=failed, failure_type=ft, fail_reads=1 if transient else None)
            observed = _observed_recovery(c)
            executed = set(c.executed_actions)
            classified = [r.get("failure_type") for r in c.recovery_records]
            row = {
                "failed_sensors": failed, "failure_type": ft, "transient": transient, "rep": rep,
                "criticality": [cfg.SENSOR_CRITICALITY.get(s, "NON_CRITICAL") for s in failed],
                "expected": expected, "observed": observed, "correct": observed == expected,
                "classified_as": classified,
                "classification_correct": all(x == ft for x in classified) if classified else False,
                "severity": c.plan_severity,
                "fail_safe": all(a in executed for a in PROTECTIVE) if expected == "ABORT" else None,
                "operator_alerted": "ble:ALERT" in executed,
                "recovery_ms": [r.get("recovery_latency_ms") for r in c.recovery_records],
                "cycle_ms": c.total_latency_ms,
            }
            exp.record(row)
            rows.append(row)
    _close(loop)

    def _group(pred) -> dict:
        sub = [r for r in rows if pred(r)]
        return proportion(sum(1 for r in sub if r["correct"]), len(sub))

    summary = {
        # Policy conformance: observed outcome matches TABLE IX
        "RSR_overall": _group(lambda r: True),
        "RSR_by_class": {
            "CRITICAL": _group(lambda r: "CRITICAL" in r["criticality"]),
            "NON_CRITICAL": _group(lambda r: r["criticality"] and all(c == "NON_CRITICAL" for c in r["criticality"])),
        },
        "RSR_by_failure_type": {ft: _group(lambda r, ft=ft: r["failure_type"] == ft) for ft in failure_types},
        "RSR_transient": _group(lambda r: r["transient"]),
        "RSR_persistent": _group(lambda r: not r["transient"]),
        # Eq. (8): FSR = missed protective actions / cases that required them.
        "FSR": proportion(sum(1 for r in rows if r["fail_safe"] is False),
                          sum(1 for r in rows if r["fail_safe"] is not None)),
        "fail_safe_rate_abort_cases": proportion(sum(1 for r in rows if r["fail_safe"]),
                                                 sum(1 for r in rows if r["fail_safe"] is not None)),
        # Eq. (7) literally: live value recovered / fault trials (policy may legitimately abort/skip)
        "recovered_fraction": proportion(sum(1 for r in rows if r["observed"] == "RECOVERED"), len(rows)),
        "outcome_counts": {o: sum(1 for r in rows if r["observed"] == o)
                           for o in ("RECOVERED", "DEGRADED", "ABORT")},
        "alert_rate_non_recovered": proportion(
            sum(1 for r in rows if r["expected"] != "RECOVERED" and r["operator_alerted"]),
            sum(1 for r in rows if r["expected"] != "RECOVERED")),
        "classification_accuracy": proportion(sum(1 for r in rows if r["classification_correct"]), len(rows)),
        "recovery_ms": summarize([ms for r in rows for ms in r["recovery_ms"] if ms is not None]),
        "mismatches": sorted({f"{'+'.join(r['failed_sensors'])}/{r['failure_type']}/"
                              f"{'transient' if r['transient'] else 'persistent'}: "
                              f"expected {r['expected']} got {r['observed']}"
                              for r in rows if not r["correct"]}),
    }
    return exp.finish(summary)


# ── RQ3: planner latency / quality ───────────────────────────────────────────

def run_latency(repeats: int = 30, warmup: int = 3,
                backends: Iterable[str] = ("deterministic",),
                scenarios: Iterable[str] = ("normal", "warning", "fault"),
                out_root: Optional[str] = None) -> dict:
    backends = list(backends)
    exp = ExperimentRun("latency", out_root, {"backends": backends, "scenarios": list(scenarios),
                                              "repeats": repeats, "warmup": warmup})
    summary: Dict[str, Any] = {"conditions": {}, "planner_stats": {}}
    for backend in backends:
        loop = _make_loop(backend, resource_profile=None)
        _warm_up(loop, warmup)
        for scen in scenarios:
            rows = []
            for rep in range(repeats):
                _isolate(loop)
                c = _cycle(loop, SCENARIOS[scen])
                plan = loop._last_plan
                required = {"normal": "NORMAL", "warning": "WARNING", "fault": "FAULT"}[scen]
                timing = (plan.validation or {}).get("model_timing", {}) if plan else {}
                row = {
                    "backend": backend, "scenario": scen, "rep": rep,
                    "model_ms": c.model_latency_ms, "plan_phase_ms": c.phase_latencies.get("plan_ms"),
                    "cycle_ms": c.total_latency_ms, "ollama_timing": timing,
                    "severity": c.plan_severity, "severity_correct": c.plan_severity == required,
                    "fallback_used": c.fallback_used, "supervisor_overrides": c.supervisor_overrides,
                    "rejected_steps": c.rejected_steps,
                    "peak_rss_mb": c.peak_process_rss_mb, "peak_ram_pct": c.peak_ram_percent,
                    "energy_mj": c.total_energy_mj, "energy_source": c.energy_source,
                }
                exp.record(row)
                rows.append(row)
            summary["conditions"][f"{backend}/{scen}"] = {
                "model_ms": summarize([r["model_ms"] for r in rows]),
                "cycle_ms": summarize([r["cycle_ms"] for r in rows]),
                "peak_rss_mb": summarize([r["peak_rss_mb"] for r in rows], with_ci=False),
                "energy_mj": summarize([r["energy_mj"] for r in rows]),
                "severity_correct": proportion(sum(1 for r in rows if r["severity_correct"]), len(rows)),
                "fallback_rate": proportion(sum(1 for r in rows if r["fallback_used"]), len(rows)),
                "plans_overridden": proportion(sum(1 for r in rows if r["supervisor_overrides"]), len(rows)),
            }
        summary["planner_stats"][backend] = loop.planner.get_statistics()
        _close(loop)
    return exp.finish(summary)


# ── RQ4: compare two runs ────────────────────────────────────────────────────

def _flatten(d: Any, prefix: str = "") -> Dict[str, float]:
    out: Dict[str, float] = {}
    if isinstance(d, dict):
        for k, v in d.items():
            out.update(_flatten(v, f"{prefix}{k}."))
    elif isinstance(d, (int, float)) and not isinstance(d, bool):
        out[prefix[:-1]] = float(d)
    return out


def compare(run_a: str, run_b: str, metric: str = "cycle_ms", out_root: Optional[str] = None) -> dict:
    """
    run_a / run_b: experiment result directories (or their summary.json).
    Reports numeric deltas of matching summary fields and, where raw rows can
    be paired by condition and repetition, a Wilcoxon signed-rank test.
    """
    def _load(path: str):
        d = path if os.path.isdir(path) else os.path.dirname(path)
        with open(os.path.join(d, "summary.json"), encoding="utf-8") as f:
            summ = json.load(f)
        rows = []
        raw = os.path.join(d, "raw.jsonl")
        if os.path.exists(raw):
            with open(raw, encoding="utf-8") as f:
                rows = [json.loads(line) for line in f if line.strip()]
        man = {}
        if os.path.exists(os.path.join(d, "manifest.json")):
            with open(os.path.join(d, "manifest.json"), encoding="utf-8") as f:
                man = json.load(f)
        return summ, rows, man

    sa, ra, ma = _load(run_a)
    sb, rb, mb = _load(run_b)
    fa, fb = _flatten(sa), _flatten(sb)
    deltas = {k: {"a": fa[k], "b": fb[k], "delta": round(fb[k] - fa[k], 4)}
              for k in sorted(set(fa) & set(fb))
              if not k.startswith(("results_dir", "run_id")) and fa[k] != fb[k]}

    def _key(r):
        return json.dumps({k: v for k, v in r.items()
                           if k in ("policy", "profile", "scenario", "backend", "failed_sensors",
                                    "failure_type", "transient", "rep")}, sort_keys=True)

    pa = {_key(r): r.get(metric) for r in ra if r.get(metric) is not None}
    pb = {_key(r): r.get(metric) for r in rb if r.get(metric) is not None}
    common = sorted(set(pa) & set(pb))
    test = wilcoxon_signed_rank([pa[k] for k in common], [pb[k] for k in common]) if common else None

    exp = ExperimentRun("compare", out_root, {"run_a": run_a, "run_b": run_b, "metric": metric})
    return exp.finish({
        "run_a": {"path": run_a, "mode": (ma.get("settings") or {}).get("agent_mode")},
        "run_b": {"path": run_b, "mode": (mb.get("settings") or {}).get("agent_mode")},
        "metric": metric,
        "paired_n": len(common),
        "a_summary": summarize([pa[k] for k in common]) if common else None,
        "b_summary": summarize([pb[k] for k in common]) if common else None,
        "wilcoxon": test,
        "summary_deltas": deltas,
    })
