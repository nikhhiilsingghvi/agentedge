"""
agent/plan_validation.py — "the model proposes, deterministic logic disposes"
=============================================================================
Everything between the language model and the executor (§4.4, §4.6):

validate_plan()       Treats model output as untrusted input. Checks the
                      schema, the allowed action types, the actuator/command
                      whitelist, WAIT limits and MAX_PLAN_STEPS. Invalid steps
                      are dropped and recorded — never executed.
mark_safety_steps()   Sets can_split=False on protective commands so RAD can
                      never defer or simplify them (the safety lock).
apply_safety_supervisor()
                      Compares the plan with the sensor readings. If a sensor
                      is in FAULT the plan must stop the machine and raise the
                      alarm; if a sensor is degraded or in WARN the operator
                      must be alerted. Missing protective steps are added and
                      contradicting steps removed. Every change is recorded in
                      plan.validation["supervisor_overrides"], so the raw
                      model behaviour remains measurable (RQ3) and the
                      supervisor can be switched off (SAFETY_SUPERVISOR=0).
rule_based_plan()     The deterministic planner: the same rules, no model.
                      Used as the RQ3 baseline and as the fallback when the
                      model output is unusable.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from agent.plan_types import AgentPlan, PlanStep
from config import settings as cfg

SEVERITIES = ("NORMAL", "WARNING", "CRITICAL", "FAULT")
SEVERITY_RANK = {"NORMAL": 0, "WARNING": 1, "CRITICAL": 2, "FAULT": 2}
ACTION_TYPES = ("ACTUATOR", "ALERT", "LOG", "VERIFY", "WAIT")

ACTUATOR_COMMANDS: Dict[str, Tuple[str, ...]] = {
    "relay":   ("ON", "OFF"),
    "buzzer":  ("ON", "OFF"),
    "led_red": ("ON", "OFF"),
    "led_grn": ("ON", "OFF"),
    "led_yel": ("ON", "OFF"),
    "ble":     ("ALERT",),
}

# Commands that protect the machine/operator — never deferred or simplified.
PROTECTIVE_ACTIONS = {"relay:OFF", "buzzer:ON", "led_red:ON"}
# Commands that contradict a FAULT response and are removed by the supervisor.
CONTRADICTS_FAULT = {"relay:ON", "buzzer:OFF", "led_red:OFF"}

FAULT_RESPONSE = [
    ("relay",   "OFF", "Stop the machine — fault detected"),
    ("buzzer",  "ON",  "Sound audible alarm"),
    ("led_red", "ON",  "Show fault indicator"),
]
WARNING_RESPONSE = [("led_yel", "ON", "Show warning indicator")]
NORMAL_RESPONSE = [("led_grn", "ON", "Show normal-operation indicator")]

_SENSOR_LABEL = {
    "mpu6050": "vibration", "dht22": "temperature", "ina219": "current",
    "hcsr04": "distance", "mq135": "gas",
}


# ── Sensor assessment ────────────────────────────────────────────────────────

def assess_readings(readings: Optional[dict]) -> dict:
    """
    Summarise readings for the rules:
      faults   — sensors in FAULT
      warnings — sensors in WARN
      degraded — sensors with no live value (SUBSTITUTE or unrecovered FAILED)
      required — minimum severity the plan must have
    """
    faults, warnings, degraded = [], [], []
    for sid, r in (readings or {}).items():
        status = getattr(getattr(r, "status", None), "value", str(getattr(r, "status", "")))
        if status == "FAULT":
            faults.append(sid)
        elif status == "WARN":
            warnings.append(sid)
        elif status in ("SUBSTITUTE", "FAILED"):
            degraded.append(sid)
    if faults:
        required = "FAULT"
    elif warnings or degraded:
        required = "WARNING"
    else:
        required = "NORMAL"
    return {"faults": faults, "warnings": warnings, "degraded": degraded, "required": required}


def _alert_message(assessment: dict) -> str:
    parts = []
    if assessment["faults"]:
        parts.append("FAULT: " + ", ".join(f"{s} ({_SENSOR_LABEL.get(s, s)})" for s in assessment["faults"]))
    if assessment["warnings"]:
        parts.append("WARN: " + ", ".join(assessment["warnings"]))
    if assessment["degraded"]:
        parts.append("DEGRADED (no live data): " + ", ".join(assessment["degraded"]))
    return "; ".join(parts) or "All sensors normal"


# ── Validation ───────────────────────────────────────────────────────────────

def _reject(record: dict, idx: int, step: dict, reason: str) -> None:
    record.setdefault("rejected", []).append({"index": idx, "step": step, "reason": reason})


def validate_plan_data(data: dict, readings: Optional[dict] = None) -> Tuple[List[PlanStep], str, dict]:
    """
    Validate parsed model JSON. Returns (steps, severity, record).
    The record lists every rejection/correction for the malformed-plan rate.
    """
    record: dict = {"rejected": [], "truncated": 0, "severity_corrected": None}

    severity = str(data.get("severity", "")).strip().upper()
    if severity not in SEVERITIES:
        corrected = assess_readings(readings)["required"] if readings else "WARNING"
        record["severity_corrected"] = {"from": data.get("severity"), "to": corrected}
        severity = corrected

    raw_steps = data.get("steps", [])
    if not isinstance(raw_steps, list):
        _reject(record, -1, {"steps": raw_steps}, "steps is not a list")
        raw_steps = []

    steps: List[PlanStep] = []
    seen = set()
    for i, s in enumerate(raw_steps):
        if not isinstance(s, dict):
            _reject(record, i, {"raw": s}, "step is not an object")
            continue
        action = str(s.get("action_type", "")).strip().upper()
        target = str(s.get("target", "") or "").strip().lower()
        command = str(s.get("command", "") or "").strip().upper()
        payload = s.get("payload") if isinstance(s.get("payload"), dict) else None
        desc = str(s.get("description", "") or "")[:200]

        # ACTUATOR ble:ALERT is an alert
        if action == "ACTUATOR" and target == "ble":
            action, command = "ALERT", "ALERT"

        if action not in ACTION_TYPES:
            _reject(record, i, s, f"unknown action_type {action!r}")
            continue

        if action == "ACTUATOR":
            if target not in ACTUATOR_COMMANDS:
                _reject(record, i, s, f"unknown actuator {target!r}")
                continue
            if command not in ACTUATOR_COMMANDS[target]:
                _reject(record, i, s, f"command {command!r} not allowed for {target}")
                continue
            payload = None
        elif action == "ALERT":
            target, command = "ble", "ALERT"
            payload = dict(payload or {})
            msg = payload.get("message") or desc or "AgentEdge alert"
            payload["message"] = str(msg)[:200]
            sev = str(payload.get("severity", severity)).upper()
            payload["severity"] = sev if sev in SEVERITIES else severity
        elif action == "WAIT":
            try:
                secs = float((payload or {}).get("seconds", 1.0))
            except (TypeError, ValueError):
                _reject(record, i, s, "WAIT seconds is not a number")
                continue
            if secs < 0:
                _reject(record, i, s, "negative WAIT")
                continue
            if secs > cfg.MAX_WAIT_STEP_S:
                record.setdefault("clamped", []).append({"index": i, "from": secs, "to": cfg.MAX_WAIT_STEP_S})
                secs = cfg.MAX_WAIT_STEP_S
            payload = {"seconds": secs}
            target, command = "", ""
        else:   # LOG / VERIFY have no side effects
            target, command, payload = "", "", None

        key = (action, target, command)
        if key in seen and action in ("ACTUATOR", "ALERT"):
            _reject(record, i, s, "duplicate step")
            continue
        seen.add(key)
        steps.append(PlanStep(
            step_id=f"S{len(steps) + 1}",
            description=desc or f"{action} {target} {command}".strip(),
            action_type=action, target=target, command=command, payload=payload,
        ))

    if len(steps) > cfg.MAX_PLAN_STEPS:
        record["truncated"] = len(steps) - cfg.MAX_PLAN_STEPS
        steps = steps[: cfg.MAX_PLAN_STEPS]

    if not record["rejected"]:
        record.pop("rejected")
    return steps, severity, record


def mark_safety_steps(plan: AgentPlan) -> AgentPlan:
    """Safety lock: protective commands and high-severity alerts are can_split=False."""
    high = plan.severity in ("CRITICAL", "FAULT")
    for step in plan.steps:
        if step.action_key in PROTECTIVE_ACTIONS:
            step.can_split = False
        elif step.action_type == "ALERT":
            sev = str((step.payload or {}).get("severity", "")).upper()
            if high or sev in ("CRITICAL", "FAULT"):
                step.can_split = False
    return plan


# ── Supervisor ───────────────────────────────────────────────────────────────

def _renumber(steps: List[PlanStep]) -> None:
    for i, s in enumerate(steps, 1):
        s.step_id = f"S{i}"


def apply_safety_supervisor(plan: AgentPlan, readings: Optional[dict]) -> AgentPlan:
    if readings is None:
        return plan
    a = assess_readings(readings)
    overrides: List[dict] = []
    required = a["required"]

    if SEVERITY_RANK.get(plan.severity, 0) < SEVERITY_RANK[required]:
        overrides.append({"type": "severity_raised", "from": plan.severity, "to": required})
        plan.severity = required

    keys = {s.action_key for s in plan.steps}
    new_steps = list(plan.steps)

    if required == "FAULT":
        kept = [s for s in new_steps if s.action_key not in CONTRADICTS_FAULT]
        for s in new_steps:
            if s.action_key in CONTRADICTS_FAULT:
                overrides.append({"type": "removed_contradicting_step", "action": s.action_key})
        new_steps = kept
        additions = [
            PlanStep("", desc, "ACTUATOR", t, c, None, can_split=False)
            for t, c, desc in FAULT_RESPONSE if f"{t}:{c}" not in keys
        ]
        # Protective steps go first so they run before anything else.
        new_steps = additions + new_steps
        for st in additions:
            overrides.append({"type": "added_protective_step", "action": st.action_key})

    if required == "FAULT":
        for s in new_steps:
            if s.action_type == "ALERT" and s.payload is not None:
                if SEVERITY_RANK.get(str(s.payload.get("severity", "")).upper(), 0) < 2:
                    overrides.append({"type": "alert_severity_raised",
                                      "from": s.payload.get("severity"), "to": "FAULT"})
                    s.payload["severity"] = "FAULT"

    if required in ("FAULT", "WARNING") and "ble:ALERT" not in keys:
        sev = "FAULT" if required == "FAULT" else "WARNING"
        new_steps.append(PlanStep(
            "", "Alert operator", "ALERT", "ble", "ALERT",
            {"message": _alert_message(a), "severity": sev},
            can_split=(sev != "FAULT"),
        ))
        overrides.append({"type": "added_alert", "action": "ble:ALERT"})

    if overrides:
        _renumber(new_steps)
        plan.steps = new_steps[: max(cfg.MAX_PLAN_STEPS, len(FAULT_RESPONSE) + 1)]
        plan.validation.setdefault("supervisor_overrides", []).extend(overrides)
    return mark_safety_steps(plan)


# ── Deterministic planner ────────────────────────────────────────────────────

def rule_based_plan(
    readings: Optional[dict], plan_id: str, latency_ms: float = 0.0,
    model_used: str = "deterministic-rules",
) -> AgentPlan:
    a = assess_readings(readings)
    severity = a["required"]
    steps: List[PlanStep] = []
    if severity == "FAULT":
        for t, c, desc in FAULT_RESPONSE:
            steps.append(PlanStep("", desc, "ACTUATOR", t, c))
    elif severity == "WARNING":
        for t, c, desc in WARNING_RESPONSE:
            steps.append(PlanStep("", desc, "ACTUATOR", t, c))
    else:
        for t, c, desc in NORMAL_RESPONSE:
            steps.append(PlanStep("", desc, "ACTUATOR", t, c))
    if severity in ("FAULT", "WARNING"):
        steps.append(PlanStep(
            "", "Alert operator", "ALERT", "ble", "ALERT",
            {"message": _alert_message(a), "severity": severity},
        ))
    _renumber(steps)

    situation = _alert_message(a)
    plan = AgentPlan(
        plan_id=plan_id,
        situation=situation,
        severity=severity,
        steps=steps,
        reasoning="Deterministic threshold rules applied to the current sensor statuses.",
        latency_ms=latency_ms,
        model_used=model_used,
        token_count=0,
        validation={"planner": "deterministic"},
    )
    return mark_safety_steps(plan)
