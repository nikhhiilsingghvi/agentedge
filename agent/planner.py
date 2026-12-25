"""
agent/planner.py — Language model as advisory planner (§4.4)
=============================================================
Backends (LLM_PROVIDER):
  ollama         local model through Ollama's REST API (TinyLlama by default)
  deterministic  rule-based planner, no model (baseline / offline)
  gemini         Google cloud API (optional comparison, needs GEMINI_API_KEY)
  anthropic      Anthropic cloud API (optional comparison, needs ANTHROPIC_API_KEY)

Pipeline for every plan:
  model call → JSON extraction → schema/whitelist validation (plan_validation)
  → safety supervisor (optional, recorded) → safety-lock marking.
If the model call fails, times out or produces unparseable output, the
PLANNER_FALLBACK policy is applied and the plan is marked as a fallback.

get_statistics() reports the malformed-plan rate, parse failures, timeouts,
fallbacks and supervisor overrides needed for RQ3.
"""
import json
import os
import re
import time
from typing import Optional, Dict, Any, List

try:
    from dotenv import load_dotenv as _load_dotenv
    _load_dotenv(override=False)   # don't overwrite keys already set in shell
except ImportError:
    pass

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:
    httpx = None  # type: ignore
    HTTPX_AVAILABLE = False

from config import settings as cfg
from core.logger import get_logger
from agent.plan_types import PlanStep, AgentPlan  # re-exported for callers
from agent.plan_validation import (
    validate_plan_data, mark_safety_steps, apply_safety_supervisor, rule_based_plan,
)

logger = get_logger("LLMPlanner")

__all__ = [
    "PlanStep", "AgentPlan", "LLMPlanner", "parse_plan", "format_perception",
    "build_system_prompt", "SYSTEM_PROMPT",
]


def build_system_prompt(relay_available: bool = True) -> str:
    relay_note = "" if relay_available else (
        " NOTE: no relay is fitted in this setup; still include relay OFF for faults so the "
        "missing shutdown path is recorded."
    )
    return f"""You are AgentEdge, an industrial monitoring agent on a Raspberry Pi 4.
Read the sensor statuses and return ONE JSON action plan.

SENSORS (status already computed: OK, WARN, FAULT, SUBSTITUTE=stale value, NO DATA=failed):
- mpu6050 vibration g: WARN >= {cfg.VIBRATION_NORMAL_MAX}, FAULT >= {cfg.VIBRATION_CRITICAL}
- dht22 temperature C: WARN >= {cfg.TEMPERATURE_NORMAL_MAX}, FAULT >= {cfg.TEMPERATURE_CRITICAL}
- ina219 current A: WARN >= {cfg.CURRENT_NORMAL_MAX}, FAULT >= {cfg.CURRENT_CRITICAL}
- hcsr04 distance cm: WARN < {cfg.DISTANCE_WARNING_THRESHOLD}, FAULT (jam) < {cfg.DISTANCE_JAM_THRESHOLD}
- mq135 gas ppm: WARN >= {cfg.GAS_NORMAL_MAX}, FAULT >= {cfg.GAS_CRITICAL}

ACTUATORS: relay (ON/OFF, motor power), buzzer (ON/OFF), led_red (ON/OFF),
led_grn (ON/OFF), led_yel (ON/OFF), ble (ALERT with payload message and severity).{relay_note}

RULES:
1. Any FAULT -> severity FAULT; steps: relay OFF, buzzer ON, led_red ON, ble ALERT.
2. Any WARN, SUBSTITUTE or NO DATA (and no FAULT) -> severity WARNING; steps: led_yel ON, ble ALERT.
3. Otherwise severity NORMAL; step: led_grn ON.
4. Use at most 4 steps. Output JSON only.

FORMAT:
{{"situation": "one sentence", "severity": "NORMAL|WARNING|FAULT", "reasoning": "one or two sentences",
 "steps": [{{"step_id": "S1", "description": "...", "action_type": "ACTUATOR|ALERT",
 "target": "led_grn", "command": "ON", "payload": null}}]}}"""


SYSTEM_PROMPT = build_system_prompt()


def format_perception(sensor_readings: dict) -> str:
    lines = ["CURRENT SENSOR READINGS:"]
    for sid, reading in sensor_readings.items():
        status = reading.status.value
        if reading.is_failed or reading.value is None:
            lines.append(f"  {sid.upper()}: NO DATA (sensor failed: {reading.failure_reason})")
        elif status == "SUBSTITUTE":
            age = reading.substitute_age_s or 0.0
            lines.append(f"  {sid.upper()}: {reading.value} {reading.unit} [SUBSTITUTE, {age:.1f}s old]")
        else:
            lines.append(f"  {sid.upper()}: {reading.value} {reading.unit} [{status}]")
    return "\n".join(lines)


def _extract_json(raw: str) -> Optional[dict]:
    if not raw:
        return None
    clean = raw.strip()
    if clean.startswith("```"):
        clean = re.sub(r"^```(?:json)?\s*\n?", "", clean, flags=re.IGNORECASE)
        clean = re.sub(r"\n?```\s*$", "", clean).strip()

    def _as_dict(obj):
        return obj if isinstance(obj, dict) else None

    try:
        return _as_dict(json.loads(clean))
    except json.JSONDecodeError:
        pass

    fixed = re.sub(r",(\s*[}\]])", r"\1", clean)
    try:
        return _as_dict(json.loads(fixed))
    except json.JSONDecodeError:
        pass

    match = re.search(r'\{.*\}', fixed, re.DOTALL)
    if match:
        try:
            return _as_dict(json.loads(match.group()))
        except json.JSONDecodeError:
            pass

    # Truncated output: keep every complete step object
    steps_match = re.search(r'"steps"\s*:\s*\[', fixed)
    if steps_match:
        try:
            steps_start = steps_match.end()
            depth = 0
            in_string = False
            escape_next = False
            step_ends = []
            i = steps_start
            while i < len(fixed):
                ch = fixed[i]
                if escape_next:
                    escape_next = False
                elif ch == '\\' and in_string:
                    escape_next = True
                elif ch == '"':
                    in_string = not in_string
                elif not in_string:
                    if ch == '{':
                        depth += 1
                    elif ch == '}':
                        depth -= 1
                        if depth == 0:
                            step_ends.append(i)
                i += 1

            if step_ends:
                recovered = fixed[:steps_start] + fixed[steps_start:step_ends[-1] + 1] + "\n  ]\n}"
                recovered = re.sub(r",(\s*[}\]])", r"\1", recovered)
                return _as_dict(json.loads(recovered))
        except Exception:  # noqa: BLE001
            pass

    return None


def _safe_default_plan(plan_id, latency_ms, model, tokens) -> AgentPlan:
    plan = AgentPlan(
        plan_id=plan_id,
        situation="Planner output could not be used — safe state activated",
        severity="CRITICAL",
        steps=[
            PlanStep("S1", "Sound alarm", "ACTUATOR", "buzzer", "ON"),
            PlanStep("S2", "BLE alert", "ALERT", "ble", "ALERT",
                     payload={"message": "Agent planner error — manual inspection required",
                              "severity": "CRITICAL"}),
        ],
        reasoning="Planner failure — defaulting to safe state protocol.",
        latency_ms=latency_ms,
        model_used=model,
        token_count=tokens,
        validation={"planner": "safe_state_default"},
    )
    return mark_safety_steps(plan)


def parse_plan(
    raw_json: str, plan_id: str, latency_ms: float, model: str, tokens: int,
    readings: Optional[dict] = None,
) -> AgentPlan:
    """
    Parse and validate model output. Unparseable output gives the safe default
    plan with validation["parse_failed"] = True (the caller may substitute a
    fallback plan).
    """
    data = _extract_json(raw_json)

    if data is None:
        logger.error("[planner] All parse strategies failed. Raw (first 300 chars): %s",
                     (raw_json or "")[:300])
        plan = _safe_default_plan(plan_id, latency_ms, model, tokens)
        plan.validation["parse_failed"] = True
        plan.raw_output = raw_json
        return plan

    steps, severity, record = validate_plan_data(data, readings)
    record["parse_failed"] = False
    plan = AgentPlan(
        plan_id=plan_id,
        situation=str(data.get("situation", "Unknown"))[:300],
        severity=severity,
        steps=steps,
        reasoning=str(data.get("reasoning", ""))[:600],
        latency_ms=latency_ms,
        model_used=model,
        token_count=tokens,
        validation=record,
        raw_output=raw_json,
    )
    if record.get("rejected"):
        logger.warning("[planner] Rejected %d invalid step(s): %s", len(record["rejected"]),
                       [r["reason"] for r in record["rejected"]])
    if record.get("truncated"):
        logger.warning("[planner] Plan truncated to MAX_PLAN_STEPS=%d", cfg.MAX_PLAN_STEPS)
    return mark_safety_steps(plan)


class PlannerTimeout(Exception):
    pass


class LLMPlanner:
    def __init__(self, backend: Optional[str] = None, relay_available: bool = True):
        self._backend = (backend or cfg.LLM_PROVIDER).lower()
        self._client = None
        self._system_prompt = build_system_prompt(relay_available)
        self._stats: Dict[str, Any] = {
            "calls": 0, "parse_failures": 0, "timeouts": 0, "errors": 0,
            "fallbacks": 0, "plans_with_rejections": 0, "rejected_steps": 0,
            "truncated_plans": 0, "severity_corrections": 0,
            "supervisor_override_plans": 0, "supervisor_overrides": 0,
        }
        self._total_latency_ms = 0.0
        self._total_tokens = 0
        self._model_latencies: List[float] = []

        if self._backend == "anthropic":
            try:
                import anthropic
            except ImportError as exc:
                raise RuntimeError("LLM_PROVIDER=anthropic but the 'anthropic' package is not installed") from exc
            self._client = anthropic.Anthropic()
            self._model = cfg.LLM_MODEL
        elif self._backend == "gemini":
            try:
                from google import genai as google_genai
            except ImportError as exc:
                raise RuntimeError("LLM_PROVIDER=gemini but 'google-genai' is not installed") from exc
            self._client = google_genai.Client(api_key=os.environ.get("GEMINI_API_KEY", ""))
            self._model = cfg.LLM_MODEL
        elif self._backend == "ollama":
            if not HTTPX_AVAILABLE:
                raise RuntimeError("LLM_PROVIDER=ollama needs the 'httpx' package")
            self._model = cfg.OLLAMA_MODEL
            self._check_ollama()
        elif self._backend == "deterministic":
            self._model = "deterministic-rules"
        else:
            raise RuntimeError(f"Unsupported LLM backend {self._backend!r}")

        logger.info("[planner] Backend: %s (%s) | fallback=%s | supervisor=%s",
                    self._backend, self._model, cfg.PLANNER_FALLBACK,
                    "on" if cfg.SAFETY_SUPERVISOR else "off")

    @property
    def backend(self) -> str:
        return self._backend

    @property
    def model(self) -> str:
        return self._model

    def _check_ollama(self) -> None:
        try:
            with httpx.Client(timeout=3.0) as client:
                resp = client.get(f"{cfg.OLLAMA_BASE_URL}/api/tags")
                resp.raise_for_status()
                names = [m.get("name", "") for m in resp.json().get("models", [])]
            wanted = self._model if ":" in self._model else f"{self._model}:latest"
            if wanted in names:
                return
            same_base = sorted(n for n in names if n.split(":")[0] == self._model.split(":")[0])
            if ":" not in self._model and len(same_base) == 1:
                # e.g. OLLAMA_MODEL=tinyllama but only tinyllama:1.1b is pulled
                logger.info("[planner] Using installed tag %s for OLLAMA_MODEL=%s", same_base[0], self._model)
                self._model = same_base[0]
            elif same_base:
                logger.warning("[planner] %r is not pulled; installed tags: %s — set OLLAMA_MODEL to one of them",
                               self._model, same_base)
            else:
                logger.warning("[planner] Ollama is running but model %r is not pulled — run: ollama pull %s",
                               self._model, self._model)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[planner] Ollama not reachable at %s (%s). Plans will use the %s fallback "
                "until it is started (ollama serve).", cfg.OLLAMA_BASE_URL, exc, cfg.PLANNER_FALLBACK,
            )

    # ── planning ─────────────────────────────────────────────────────────────

    def plan(self, sensor_readings: dict, context: Optional[str] = None) -> AgentPlan:
        self._stats["calls"] += 1
        plan_id = f"PLAN_{self._stats['calls']:04d}_{int(time.time())}"

        if self._backend == "deterministic":
            t0 = time.perf_counter()
            plan = rule_based_plan(sensor_readings, plan_id)
            plan.latency_ms = (time.perf_counter() - t0) * 1000
            self._record(plan, plan.latency_ms, 0)
            return plan

        perception_text = format_perception(sensor_readings)
        user_message = perception_text + (f"\n\nCONTEXT: {context}" if context else "")
        logger.info("[planner] 🧠 Generating plan %s (%s) ...", plan_id, self._backend)
        logger.debug("[planner] Perception:\n%s", perception_text)

        t0 = time.perf_counter()
        extra: Dict[str, Any] = {}
        try:
            if self._backend == "anthropic":
                raw, tokens = self._call_anthropic(user_message)
            elif self._backend == "gemini":
                raw, tokens = self._call_gemini(user_message)
            else:
                raw, tokens, extra = self._call_ollama(user_message)
        except Exception as exc:  # noqa: BLE001
            latency_ms = (time.perf_counter() - t0) * 1000
            is_timeout = isinstance(exc, PlannerTimeout) or "timeout" in type(exc).__name__.lower()
            self._stats["timeouts" if is_timeout else "errors"] += 1
            logger.error("[planner] ❌ Model call failed (%s): %s", "timeout" if is_timeout else "error", exc)
            plan = self._fallback(sensor_readings, plan_id, latency_ms,
                                  f"{'timeout' if is_timeout else 'error'}: {exc}")
            self._record(plan, latency_ms, 0)
            return plan

        latency_ms = (time.perf_counter() - t0) * 1000
        self._model_latencies.append(latency_ms)
        plan = parse_plan(raw, plan_id, latency_ms, self._model, tokens, readings=sensor_readings)
        if extra:
            plan.validation["model_timing"] = extra

        if plan.validation.get("parse_failed"):
            self._stats["parse_failures"] += 1
            plan = self._fallback(sensor_readings, plan_id, latency_ms, "unparseable model output",
                                  raw=raw, tokens=tokens)

        if cfg.SAFETY_SUPERVISOR and not plan.validation.get("fallback_used"):
            plan = apply_safety_supervisor(plan, sensor_readings)

        self._record(plan, latency_ms, tokens)
        logger.info(
            "[planner] ✅ Plan ready: %s | Severity: %s | Steps: %d | Latency: %.0f ms | Tokens: %d%s",
            plan_id, plan.severity, len(plan.steps), latency_ms, tokens,
            f" | overrides: {len(plan.validation.get('supervisor_overrides', []))}"
            if plan.validation.get("supervisor_overrides") else "",
        )
        logger.info("[planner] Situation: %s", plan.situation)
        return plan

    def _fallback(self, readings, plan_id, latency_ms, reason, raw=None, tokens=0) -> AgentPlan:
        self._stats["fallbacks"] += 1
        if cfg.PLANNER_FALLBACK == "safe_state":
            plan = _safe_default_plan(plan_id, latency_ms, f"{self._model} → fallback:safe_state", tokens)
        else:
            plan = rule_based_plan(readings, plan_id, latency_ms,
                                   model_used=f"{self._model} → fallback:deterministic")
            plan.token_count = tokens
        plan.validation.update({"fallback_used": True, "fallback_reason": reason,
                                "parse_failed": raw is not None})
        plan.raw_output = raw
        logger.warning("[planner] Using %s fallback plan (%s)", cfg.PLANNER_FALLBACK, reason)
        return plan

    def _record(self, plan: AgentPlan, latency_ms: float, tokens: int) -> None:
        v = plan.validation
        self._total_latency_ms += latency_ms
        self._total_tokens += tokens
        if v.get("rejected"):
            self._stats["plans_with_rejections"] += 1
            self._stats["rejected_steps"] += len(v["rejected"])
        if v.get("truncated"):
            self._stats["truncated_plans"] += 1
        if v.get("severity_corrected"):
            self._stats["severity_corrections"] += 1
        if v.get("supervisor_overrides"):
            self._stats["supervisor_override_plans"] += 1
            self._stats["supervisor_overrides"] += len(v["supervisor_overrides"])

    # ── backends ─────────────────────────────────────────────────────────────

    def _call_anthropic(self, user_message: str):
        response = self._client.messages.create(
            model=self._model,
            max_tokens=cfg.LLM_MAX_TOKENS,
            system=self._system_prompt,
            messages=[{"role": "user", "content": user_message}],
        )
        text = response.content[0].text
        tokens = response.usage.input_tokens + response.usage.output_tokens
        return text, tokens

    def _call_gemini(self, user_message: str):
        response = self._client.models.generate_content(
            model=self._model,
            contents=user_message,
            config={
                "system_instruction": self._system_prompt,
                "max_output_tokens": cfg.LLM_MAX_TOKENS,
                "temperature": cfg.LLM_TEMPERATURE,
            },
        )
        text = response.text
        tokens = response.usage_metadata.total_token_count if response.usage_metadata else 0
        return text, tokens

    def _call_ollama(self, user_message: str):
        payload = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": self._system_prompt},
                {"role": "user", "content": user_message},
            ],
            "stream": False,
            "format": "json",       # constrain small models to valid JSON
            "options": {"num_predict": cfg.LLM_MAX_TOKENS, "temperature": cfg.LLM_TEMPERATURE},
        }
        try:
            with httpx.Client(timeout=cfg.LLM_TIMEOUT_S) as client:
                resp = client.post(f"{cfg.OLLAMA_BASE_URL}/api/chat", json=payload)
                resp.raise_for_status()
                data = resp.json()
        except httpx.TimeoutException as exc:
            raise PlannerTimeout(f"Ollama did not answer within {cfg.LLM_TIMEOUT_S:.0f}s") from exc

        text = data.get("message", {}).get("content", "")
        tokens = data.get("prompt_eval_count", 0) + data.get("eval_count", 0)
        ns = 1e-6   # Ollama reports durations in nanoseconds → ms
        timing = {
            "total_ms": round(data.get("total_duration", 0) * ns, 2),
            "load_ms": round(data.get("load_duration", 0) * ns, 2),
            "prompt_eval_ms": round(data.get("prompt_eval_duration", 0) * ns, 2),
            "eval_ms": round(data.get("eval_duration", 0) * ns, 2),
            "prompt_tokens": data.get("prompt_eval_count", 0),
            "output_tokens": data.get("eval_count", 0),
        }
        return text, tokens, timing

    # ── statistics ───────────────────────────────────────────────────────────

    def get_statistics(self) -> dict:
        calls = max(self._stats["calls"], 1)
        malformed = (self._stats["parse_failures"] + self._stats["plans_with_rejections"])
        return {
            "total_plans_generated": self._stats["calls"],
            "avg_latency_ms": round(self._total_latency_ms / calls, 2),
            "total_tokens_used": self._total_tokens,
            "avg_tokens_per_plan": round(self._total_tokens / calls, 1),
            "backend": self._backend,
            "model": self._model,
            "fallback_policy": cfg.PLANNER_FALLBACK,
            "safety_supervisor": cfg.SAFETY_SUPERVISOR,
            "malformed_plan_rate_pct": round(100.0 * malformed / calls, 2),
            **self._stats,
        }

    @property
    def model_latencies_ms(self) -> List[float]:
        return list(self._model_latencies)
