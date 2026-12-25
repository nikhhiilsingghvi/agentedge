"""agent/plan_types.py — plan data structures shared by planner, executor and verifier."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class PlanStep:
    step_id:      str
    description:  str
    action_type:  str
    target:       str
    command:      str
    payload:      Optional[Dict] = None
    can_split:    bool = True

    def to_dict(self) -> dict:
        return {
            "step_id":     self.step_id,
            "description": self.description,
            "action_type": self.action_type,
            "target":      self.target,
            "command":     self.command,
            "payload":     self.payload,
            "can_split":   self.can_split,
        }

    @property
    def action_key(self) -> str:
        """'target:COMMAND' as used by the benchmark grader."""
        target = "ble" if self.action_type == "ALERT" else self.target.lower()
        command = "ALERT" if self.action_type == "ALERT" else self.command.upper()
        return f"{target}:{command}"


@dataclass
class AgentPlan:
    plan_id:       str
    situation:     str
    severity:      str
    steps:         List[PlanStep]
    reasoning:     str
    latency_ms:    float
    model_used:    str
    token_count:   int
    # Validation / supervision record: parse failures, rejected steps,
    # truncation, severity corrections, supervisor overrides, fallback use.
    validation:    Dict[str, Any] = field(default_factory=dict)
    raw_output:    Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "plan_id":     self.plan_id,
            "situation":   self.situation,
            "severity":    self.severity,
            "steps":       [s.to_dict() for s in self.steps],
            "reasoning":   self.reasoning,
            "latency_ms":  round(self.latency_ms, 2),
            "model_used":  self.model_used,
            "token_count": self.token_count,
            "validation":  self.validation,
        }
