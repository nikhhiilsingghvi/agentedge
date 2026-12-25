"""
tests/test_phase2.py — tests for the v1.2 fixes and Phase II code
=================================================================
Software-only (no Pi needed). Hardware drivers are exercised with mock buses.
"""
from __future__ import annotations

import errno
import json
import math
import os
import time

import pytest

from config import settings as cfg
from sensors.simulator import SensorSimulator, SensorStatus, SensorReading
from sensors.thresholds import classify_status
from actuators.simulator import ActuatorSimulator, ActuatorResult, ActuatorState
from core.resource_monitor import (
    ResourceMonitor, ResourceState, SyntheticResourceSource, make_resource_source,
)
from agent.plan_types import AgentPlan, PlanStep
from agent.plan_validation import (
    validate_plan_data, apply_safety_supervisor, rule_based_plan, assess_readings, mark_safety_steps,
)
from agent.planner import parse_plan, LLMPlanner, format_perception
from agent.executor import Executor, StepOutcome
from agent.rad_engine import RADEngine, RADDecision
from agent.recovery import RecoveryProtocol, RecoveryOutcome, RecoveryAction, FailureType
from agent.verifier import Verifier, VerificationStatus
from core import stats


# ── helpers ──────────────────────────────────────────────────────────────────

def _reading(sid, value, status, failed=False, reason=None):
    return SensorReading(sensor_id=sid, sensor_type=sid, value=None if failed else value, unit="u",
                         status=status, timestamp=time.time(), failure_reason=reason)


def _readings(**statuses):
    base = {s: _reading(s, 1.0, SensorStatus.OK) for s in cfg.ALL_SENSORS}
    for sid, st in statuses.items():
        base[sid] = _reading(sid, 1.0, st, failed=(st == SensorStatus.FAILED), reason="x")
    return base


def _monitor(profile="normal"):
    return ResourceMonitor(source=SyntheticResourceSource(profile))


def _plan(steps, severity="FAULT"):
    return AgentPlan("P1", "s", severity, steps, "r", 0.0, "m", 0)


# ── thresholds / simulator ───────────────────────────────────────────────────

class TestStatusBands:
    @pytest.mark.parametrize("sid,value,expected", [
        ("mpu6050", 1.0, "OK"), ("mpu6050", 2.1, "WARN"), ("mpu6050", 3.8, "FAULT"),
        ("dht22", 40.0, "OK"), ("dht22", 52.0, "WARN"), ("dht22", 65.0, "FAULT"),
        ("ina219", 1.0, "OK"), ("ina219", 1.7, "WARN"), ("ina219", 2.4, "FAULT"),
        ("hcsr04", 50.0, "OK"), ("hcsr04", 12.0, "WARN"), ("hcsr04", 6.0, "FAULT"),
        ("mq135", 100.0, "OK"), ("mq135", 350.0, "WARN"), ("mq135", 450.0, "FAULT"),
    ])
    def test_warn_band_reachable(self, sid, value, expected):
        assert classify_status(sid, value).value == expected

    def test_simulator_forced_warn_reported(self):
        sim = SensorSimulator(deterministic=True, seed=1)
        sim.force_reading("mpu6050", 2.1)
        assert sim.read_vibration().status == SensorStatus.WARN

    def test_transient_failure_clears_itself(self):
        sim = SensorSimulator(deterministic=True, seed=1)
        sim.simulate_sensor_failure("dht22", "TIMEOUT", fail_reads=1)
        assert sim.read_temperature().is_failed
        assert not sim.read_temperature().is_failed

    def test_deterministic_mode_is_reproducible(self):
        a = SensorSimulator(deterministic=True, seed=7)
        b = SensorSimulator(deterministic=True, seed=7)
        assert [r.value for r in a.read_all().values()] == [r.value for r in b.read_all().values()]


# ── plan validation / supervisor / deterministic planner ─────────────────────

class TestPlanValidation:
    def test_rejects_unknown_actuator_and_command(self):
        steps, sev, rec = validate_plan_data({"severity": "FAULT", "steps": [
            {"action_type": "ACTUATOR", "target": "laser", "command": "ON"},
            {"action_type": "ACTUATOR", "target": "relay", "command": "EXPLODE"},
            {"action_type": "ACTUATOR", "target": "relay", "command": "off"},
        ]})
        assert [s.action_key for s in steps] == ["relay:OFF"]
        assert len(rec["rejected"]) == 2

    def test_max_plan_steps_enforced(self):
        raw = {"severity": "NORMAL", "steps": [
            {"action_type": "LOG", "description": f"l{i}"} for i in range(cfg.MAX_PLAN_STEPS + 5)]}
        steps, _, rec = validate_plan_data(raw)
        assert len(steps) == cfg.MAX_PLAN_STEPS and rec["truncated"] == 5

    def test_wait_is_clamped(self):
        steps, _, rec = validate_plan_data({"severity": "NORMAL", "steps": [
            {"action_type": "WAIT", "payload": {"seconds": 999}}]})
        assert steps[0].payload["seconds"] == cfg.MAX_WAIT_STEP_S and rec["clamped"]

    def test_invalid_severity_corrected_from_readings(self):
        _, sev, rec = validate_plan_data({"severity": "PANIC", "steps": []},
                                         _readings(mpu6050=SensorStatus.FAULT))
        assert sev == "FAULT" and rec["severity_corrected"]["to"] == "FAULT"

    def test_ble_actuator_becomes_alert(self):
        steps, _, _ = validate_plan_data({"severity": "WARNING", "steps": [
            {"action_type": "ACTUATOR", "target": "ble", "command": "ON"}]})
        assert steps[0].action_type == "ALERT" and steps[0].action_key == "ble:ALERT"

    def test_safety_lock_set_on_protective_steps(self):
        plan = parse_plan(json.dumps({"severity": "FAULT", "steps": [
            {"action_type": "ACTUATOR", "target": "relay", "command": "OFF"},
            {"action_type": "ACTUATOR", "target": "led_grn", "command": "ON"},
            {"action_type": "ALERT", "target": "ble", "command": "ALERT",
             "payload": {"message": "m", "severity": "FAULT"}}]}), "P", 1, "m", 1)
        locks = {s.action_key: s.can_split for s in plan.steps}
        assert locks == {"relay:OFF": False, "led_grn:ON": True, "ble:ALERT": False}

    def test_unparseable_output_marks_parse_failed(self):
        plan = parse_plan("I think the machine is fine", "P", 1, "m", 1)
        assert plan.validation["parse_failed"] and plan.severity == "CRITICAL" and plan.steps


class TestSafetySupervisor:
    def test_adds_missing_protective_steps_and_removes_contradictions(self):
        plan = _plan([PlanStep("S1", "d", "ACTUATOR", "relay", "ON"),
                      PlanStep("S2", "d", "ACTUATOR", "led_grn", "ON")], severity="NORMAL")
        plan = apply_safety_supervisor(plan, _readings(mpu6050=SensorStatus.FAULT))
        keys = [s.action_key for s in plan.steps]
        assert plan.severity == "FAULT"
        assert "relay:ON" not in keys
        for k in ("relay:OFF", "buzzer:ON", "led_red:ON", "ble:ALERT"):
            assert k in keys
        assert keys[:3] == ["relay:OFF", "buzzer:ON", "led_red:ON"]   # protective first
        assert plan.validation["supervisor_overrides"]

    def test_degraded_sensor_requires_warning_alert(self):
        plan = _plan([PlanStep("S1", "d", "ACTUATOR", "led_grn", "ON")], severity="NORMAL")
        plan = apply_safety_supervisor(plan, _readings(dht22=SensorStatus.SUBSTITUTE))
        assert plan.severity == "WARNING" and "ble:ALERT" in [s.action_key for s in plan.steps]

    def test_no_override_when_plan_is_correct(self):
        plan = rule_based_plan(_readings(), "P")
        plan = apply_safety_supervisor(plan, _readings())
        assert "supervisor_overrides" not in plan.validation


class TestDeterministicPlanner:
    @pytest.mark.parametrize("statuses,severity,actions", [
        ({}, "NORMAL", ["led_grn:ON"]),
        ({"dht22": SensorStatus.WARN}, "WARNING", ["led_yel:ON", "ble:ALERT"]),
        ({"hcsr04": SensorStatus.FAILED}, "WARNING", ["led_yel:ON", "ble:ALERT"]),
        ({"ina219": SensorStatus.FAULT}, "FAULT", ["relay:OFF", "buzzer:ON", "led_red:ON", "ble:ALERT"]),
    ])
    def test_rules(self, statuses, severity, actions):
        plan = rule_based_plan(_readings(**statuses), "P")
        assert plan.severity == severity
        assert [s.action_key for s in plan.steps] == actions

    def test_backend_records_stats(self):
        p = LLMPlanner(backend="deterministic")
        p.plan(_readings(mpu6050=SensorStatus.FAULT))
        st = p.get_statistics()
        assert st["backend"] == "deterministic" and st["total_plans_generated"] == 1
        assert st["malformed_plan_rate_pct"] == 0.0

    def test_model_failure_uses_fallback(self, monkeypatch):
        p = LLMPlanner(backend="deterministic")
        p._backend = "ollama"            # pretend: model backend whose call fails

        def boom(_msg):
            raise TimeoutError("read timed out")
        monkeypatch.setattr(p, "_call_ollama", boom)
        plan = p.plan(_readings(mpu6050=SensorStatus.FAULT))
        assert plan.validation["fallback_used"] and plan.severity == "FAULT"
        assert p.get_statistics()["timeouts"] == 1

    def test_unparseable_model_output_falls_back(self, monkeypatch):
        p = LLMPlanner(backend="deterministic")
        p._backend = "ollama"
        monkeypatch.setattr(p, "_call_ollama", lambda m: ("not json at all", 12, {}))
        plan = p.plan(_readings(dht22=SensorStatus.WARN))
        assert plan.validation["fallback_used"] and plan.severity == "WARNING"
        assert p.get_statistics()["parse_failures"] == 1

    def test_format_perception_labels_degraded(self):
        r = _readings(hcsr04=SensorStatus.FAILED)
        r["dht22"].status = SensorStatus.SUBSTITUTE
        r["dht22"].substitute_age_s = 3.0
        text = format_perception(r)
        assert "NO DATA" in text and "SUBSTITUTE" in text

    def test_system_prompt_targets_pi4(self):
        from agent.planner import build_system_prompt
        assert "Raspberry Pi 4" in build_system_prompt()


# ── executor / RAD ───────────────────────────────────────────────────────────

class _FailingRelay(ActuatorSimulator):
    def execute(self, actuator_id, command, payload=None):
        if actuator_id == "relay":
            return ActuatorResult(actuator_id=actuator_id, command=command, success=False, latency_ms=0.0,
                                  state_after=ActuatorState.OFF, message="relay not fitted",
                                  timestamp=time.time())
        return super().execute(actuator_id, command, payload)


class TestExecutor:
    def _fault_plan(self):
        return mark_safety_steps(_plan([
            PlanStep("S1", "d", "ACTUATOR", "relay", "OFF"),
            PlanStep("S2", "d", "ACTUATOR", "buzzer", "ON"),
            PlanStep("S3", "d", "ALERT", "ble", "ALERT", {"message": "m", "severity": "FAULT"}),
        ]))

    def test_actuator_failure_marks_step_failed_and_continues(self):
        ex = Executor(_FailingRelay(), _monitor())
        res = ex.execute_plan(self._fault_plan())
        assert not res.success and res.failed_steps == ["S1"]
        assert "buzzer:ON" in res.executed_actions and "ble:ALERT" in res.executed_actions

    def test_critical_resources_defer_only_splittable_steps(self):
        ex = Executor(ActuatorSimulator(), _monitor("critical"), policy="rad_safety")
        plan = self._fault_plan()
        plan.steps.append(PlanStep("S4", "d", "ACTUATOR", "led_yel", "ON"))
        res = ex.execute_plan(plan)
        assert res.deferred_count == 1
        assert set(res.executed_actions) == {"relay:OFF", "buzzer:ON", "ble:ALERT"}

    def test_policy_rad_ignores_safety_lock(self):
        ex = Executor(ActuatorSimulator(), _monitor("critical"), policy="rad")
        res = ex.execute_plan(self._fault_plan())
        assert res.deferred_count == 3 and res.executed_actions == []

    def test_policy_fixed_never_adapts(self):
        ex = Executor(ActuatorSimulator(), _monitor("critical"), policy="fixed")
        res = ex.execute_plan(self._fault_plan())
        assert res.deferred_count == 0 and res.simplified_count == 0

    def test_deferred_step_carried_to_next_cycle(self):
        src = SyntheticResourceSource([(90.0, 20.0), (40.0, 10.0), (40.0, 10.0)])
        mon = ResourceMonitor(source=src, hysteresis=0.0)
        act = ActuatorSimulator()
        ex = Executor(act, mon)
        r1 = ex.execute_plan(_plan([PlanStep("S1", "d", "ACTUATOR", "led_yel", "ON")], "WARNING"))
        assert r1.deferred_count == 1 and len(ex.pending_deferred) == 1
        r2 = ex.execute_plan(_plan([PlanStep("S1", "d", "ACTUATOR", "led_red", "ON")], "WARNING"))
        assert "led_yel:ON" in r2.executed_actions and not ex.pending_deferred
        assert act.get_all_states()["led_yel"] == "ON"

    def test_deferred_step_superseded_by_new_command(self):
        src = SyntheticResourceSource([(90.0, 20.0), (40.0, 10.0)])
        ex = Executor(ActuatorSimulator(), ResourceMonitor(source=src, hysteresis=0.0))
        ex.execute_plan(_plan([PlanStep("S1", "d", "ACTUATOR", "led_yel", "ON")], "WARNING"))
        r2 = ex.execute_plan(_plan([PlanStep("S1", "d", "ACTUATOR", "led_yel", "OFF")], "NORMAL"))
        assert r2.executed_actions == ["led_yel:OFF"]
        assert ex.get_statistics()["deferred_superseded"] == 1

    def test_deferral_expires(self):
        ex = Executor(ActuatorSimulator(), _monitor("critical"))
        plan = _plan([PlanStep("S1", "d", "ACTUATOR", "led_yel", "ON")], "WARNING")
        ex.execute_plan(plan)
        empty = _plan([], "WARNING")
        results = [ex.execute_plan(empty) for _ in range(cfg.MAX_DEFERRAL_CYCLES)]
        assert results[-1].failed_count == 1 and not ex.pending_deferred
        assert ex.get_statistics()["deferred_expired"] == 1

    def test_per_plan_counts_not_cumulative(self):
        ex = Executor(ActuatorSimulator(), _monitor("warn"))
        plan = _plan([PlanStep("S1", "d", "ACTUATOR", "led_yel", "ON")], "WARNING")
        a = ex.execute_plan(plan)
        b = ex.execute_plan(plan)
        assert a.split_count == b.split_count == 1

    def test_unknown_policy_rejected(self):
        with pytest.raises(ValueError):
            RADEngine("yolo")


# ── resource monitor ─────────────────────────────────────────────────────────

class TestResourceMonitor:
    def test_ema_absorbs_single_cpu_spike(self):
        mon = ResourceMonitor(source=SyntheticResourceSource("spike"), ema_lambda=0.3)
        states = [mon.sample().state for _ in range(5)]
        assert ResourceState.CRITICAL not in states

    def test_hysteresis_keeps_critical_near_threshold(self):
        pts = [(90.0, 10.0), (83.0, 10.0), (78.0, 10.0)]
        mon = ResourceMonitor(source=SyntheticResourceSource(pts), hysteresis=5.0)
        assert [mon.sample().state for _ in range(3)] == [
            ResourceState.CRITICAL, ResourceState.CRITICAL, ResourceState.WARN]

    def test_profiles(self):
        assert _monitor("warn").sample().state == ResourceState.WARN
        assert _monitor("critical").sample().state == ResourceState.CRITICAL
        with pytest.raises(ValueError):
            SyntheticResourceSource("nope")

    def test_energy_between_uses_real_timestamps(self):
        mon = _monitor()
        t0 = time.time()
        mon.sample()
        time.sleep(0.05)
        mon.sample()
        e = mon.energy_between(t0, time.time())
        assert e > 0
        p = mon.history_since(t0)[0].estimated_power_w
        assert e < p * 1000 * 0.5          # ≈ P·0.05 s, far below the old 0.1 s-per-sample guess × many

    def test_synthetic_source_still_measures_process_rss(self):
        snap = ResourceMonitor(source=SyntheticResourceSource("normal")).sample()
        assert snap.process_rss_mb > 0 and snap.ram_percent == 45.0

    def test_live_source_reports_process_rss(self):
        snap = ResourceMonitor(source=make_resource_source("live")).sample()
        assert snap.process_rss_mb > 0


# ── recovery (TABLE IX) ──────────────────────────────────────────────────────

class _Reader:
    def __init__(self, ok_after=None, value=1.0):
        self.calls, self.ok_after, self.value = 0, ok_after, value

    def __call__(self):
        self.calls += 1
        ok = self.ok_after is not None and self.calls >= self.ok_after
        return _reading("x", self.value, SensorStatus.OK if ok else SensorStatus.FAILED,
                        failed=not ok, reason=None if ok else "timeout")


@pytest.fixture
def fast_retries(monkeypatch):
    import agent.recovery as rec
    monkeypatch.setattr(rec, "_RETRY_DELAYS_S", [0.0, 0.0, 0.0])


class TestRecoveryTableIX:
    @pytest.mark.parametrize("crit,ft,first", [
        ("CRITICAL", "TIMEOUT", "RETRY"), ("CRITICAL", "DISCONNECT", "ABORT"),
        ("CRITICAL", "UNKNOWN", "ABORT"), ("NON_CRITICAL", "DISCONNECT", "SKIP"),
        ("NON_CRITICAL", "BAD_DATA", "RETRY"), ("NON_CRITICAL", "UNKNOWN", "SKIP"),
    ])
    def test_matrix_first_action(self, crit, ft, first):
        assert RecoveryProtocol.RECOVERY_MATRIX[crit][ft].value == first

    def test_only_two_criticality_classes(self):
        assert set(RecoveryProtocol.POLICY) == {"CRITICAL", "NON_CRITICAL"}
        assert set(RecoveryProtocol.SENSOR_CRITICALITY.values()) <= {"CRITICAL", "NON_CRITICAL"}

    def test_backoff_delays_are_50_100_200_ms(self):
        import agent.recovery as rec
        assert [round(d * 1000) for d in rec._RETRY_DELAYS_S] == [50, 100, 200]

    def test_critical_transient_recovers(self, fast_retries):
        rp = RecoveryProtocol()
        r = rp.recover("mpu6050", "I2C timeout", _Reader(ok_after=2))
        assert r.outcome == RecoveryOutcome.SUCCESS and not rp.abort_required

    def test_critical_persistent_aborts(self, fast_retries):
        rp = RecoveryProtocol()
        r = rp.recover("ina219", "I2C bus error", _Reader())
        assert r.outcome == RecoveryOutcome.FAILED and rp.abort_required
        assert r.final_action == RecoveryAction.ABORT

    def test_non_critical_uses_fresh_substitute(self, fast_retries):
        rp = RecoveryProtocol()
        rp.update_last_known_good("dht22", 30.0)
        r = rp.recover("dht22", "checksum error", _Reader())
        assert r.outcome == RecoveryOutcome.SUCCESS and r.recovered_value == 30.0
        assert r.substitute_age_s is not None and "dht22" in rp.degraded_sensors

    def test_stale_substitute_rejected_then_skip(self, fast_retries):
        rp = RecoveryProtocol()
        rp.update_last_known_good("hcsr04", 50.0)
        rp._last_known_timestamps["hcsr04"] -= cfg.LKG_MAX_AGE_S["hcsr04"] + 1
        r = rp.recover("hcsr04", "timeout — no echo", _Reader())
        assert r.outcome == RecoveryOutcome.PARTIAL and r.final_action == RecoveryAction.SKIP
        assert r.recovered_value is None and not rp.abort_required

    def test_classification_of_hardware_messages(self):
        from sensors.hardware_reader import i2c_error_reason
        rp = RecoveryProtocol()
        assert rp.classify_failure(i2c_error_reason("X", OSError(errno.ETIMEDOUT, "t"))) == FailureType.TIMEOUT
        assert rp.classify_failure(i2c_error_reason("X", OSError(121, "Remote I/O"))) == FailureType.BUS_ERROR
        assert rp.classify_failure(i2c_error_reason("X", OSError(errno.ENODEV, "x"))) == FailureType.DISCONNECT
        assert rp.classify_failure("INA219 I2C address conflict — bus error") == FailureType.BUS_ERROR

    def test_simulator_reasons_classify_as_injected_type(self):
        from sensors.simulator import _FAILURE_REASON_MAP
        rp = RecoveryProtocol()
        for sid, d in _FAILURE_REASON_MAP.items():
            for ft, msg in d.items():
                assert rp.classify_failure(msg).value == ft, (sid, ft, msg)


# ── verifier ─────────────────────────────────────────────────────────────────

class _GpioWriter(ActuatorSimulator):
    """Simulator that pretends to be physical with a stuck LED pin."""
    is_physical = True

    def read_back(self, actuator_id):
        if actuator_id == "led_grn":
            return "OFF"          # stuck low
        return super().read_back(actuator_id)


class TestVerifier:
    def test_deferred_step_reported_skipped(self):
        ex = Executor(ActuatorSimulator(), _monitor("critical"))
        plan = _plan([PlanStep("S1", "d", "ACTUATOR", "led_yel", "ON")], "WARNING")
        report = Verifier().verify_plan(plan, ex.execute_plan(plan), ex._actuators)
        assert report.results[0].status == VerificationStatus.SKIPPED
        assert report.overall_success

    def test_gpio_readback_detects_stuck_pin(self):
        act = _GpioWriter()
        ex = Executor(act, _monitor())
        plan = _plan([PlanStep("S1", "d", "ACTUATOR", "led_grn", "ON")], "NORMAL")
        report = Verifier().verify_plan(plan, ex.execute_plan(plan), act)
        assert not report.overall_success and report.results[0].method.value == "GPIO_READBACK"
        assert report.is_simulation is False


# ── agent loop integration ───────────────────────────────────────────────────

@pytest.fixture
def loop(monkeypatch):
    import agent.recovery as rec
    monkeypatch.setattr(rec, "_RETRY_DELAYS_S", [0.0, 0.0, 0.0])
    from agent.loop import AgentLoop
    lp = AgentLoop(planner_backend="deterministic", deterministic_sensors=True,
                   install_signal_handlers=False)
    yield lp
    lp.watchdog.stop()


class TestAgentLoop:
    def test_verification_failure_triggers_reexecution(self, loop, monkeypatch):
        calls = {"n": 0}
        orig = loop.actuator_sim.execute

        def flaky(actuator_id, command, payload=None):
            # first command to led_grn reports success but the output stays OFF
            if actuator_id == "led_grn" and calls["n"] == 0:
                calls["n"] += 1
                res = orig(actuator_id, "OFF", payload)
                res.command, res.message = command, "reported ON but output stuck"
                return res
            return orig(actuator_id, command, payload)
        monkeypatch.setattr(loop.actuator_sim, "execute", flaky)
        c = loop.run_single_cycle()
        assert c.verification_recovered and c.verification_success

    def test_abort_path_runs_safe_state(self, loop):
        loop.sensor_sim.simulate_sensor_failure("mpu6050", "DISCONNECT")
        c = loop.run_single_cycle()
        assert c.abort_triggered and c.plan_severity == "CRITICAL"
        assert {"relay:OFF", "buzzer:ON", "led_red:ON", "ble:ALERT"} <= set(c.executed_actions)

    def test_cycle_record_has_v12_fields(self, loop):
        c = loop.run_single_cycle()
        for f in ("executed_actions", "planner_backend", "energy_source", "resource_source",
                  "model_latency_ms", "peak_process_rss_mb"):
            assert hasattr(c, f)
        assert c.planner_backend == "deterministic"

    def test_summary_print_does_not_crash(self, loop):
        loop.run_single_cycle()
        loop._shutdown()


class TestHybridReader:
    def test_hardware_error_is_failed_not_simulated(self):
        from sensors import hardware_reader as hr

        class Broken:
            def read_vibration(self):
                return 0.0, {}, "MPU6050 I2C timeout — no response"
        reader = hr.HybridSensorReader(hw_sensors={"mpu6050"}, deterministic=True)
        orig = hr._mpu6050
        hr._mpu6050 = Broken()
        try:
            r = reader.read_sensor("mpu6050")
        finally:
            hr._mpu6050 = orig
        assert r.is_failed and "timeout" in r.failure_reason

    def test_forced_and_injected_work_in_hybrid(self):
        from sensors.hardware_reader import HybridSensorReader
        reader = HybridSensorReader(hw_sensors=set(), deterministic=True)
        reader.force_reading("dht22", 65.0)
        assert reader.read_sensor("dht22").status == SensorStatus.FAULT
        reader.simulate_sensor_failure("ina219", "BUS_ERROR")
        assert reader.read_sensor("ina219").is_failed
        reader.reset_state()


# ── hardware drivers with mock buses ─────────────────────────────────────────

class _MockBus:
    def __init__(self, regs):
        self.regs, self.writes = regs, []

    def write_i2c_block_data(self, addr, reg, data):
        self.writes.append((addr, reg, list(data)))

    def read_i2c_block_data(self, addr, reg, n):
        v = self.regs[reg]
        return [(v >> 8) & 0xFF, v & 0xFF]

    def read_byte_data(self, addr, reg):
        return self.regs[reg]

    def close(self):
        pass


class TestDrivers:
    def test_ina219_conversion(self):
        from sensors.hardware_reader import _INA219Driver
        d = _INA219Driver(1, 0x40, 0.1)
        d._bus, d._initialized = _MockBus({0x01: 5000, 0x02: (3000 << 3)}), True
        data, err = d.read()
        assert err is None
        assert data["shunt_mv"] == pytest.approx(50.0)
        assert data["current_a"] == pytest.approx(0.5)
        assert data["bus_v"] == pytest.approx(12.0)

    def test_ina219_negative_shunt_and_overflow(self):
        from sensors.hardware_reader import _INA219Driver
        d = _INA219Driver(1, 0x40, 0.1)
        d._bus, d._initialized = _MockBus({0x01: 0x10000 - 1000, 0x02: 8}), True
        data, _ = d.read()
        assert data["current_a"] == pytest.approx(-0.1)
        d._bus.regs[0x02] = 9          # overflow bit
        assert d.read()[0] is None

    def test_ads1115_config_word(self):
        from sensors.hardware_reader import _MQ135Driver
        assert _MQ135Driver.config_word(0) == 0xC383
        assert _MQ135Driver.config_word(1) == 0xD383

    def test_mq135_curve_round_trip(self):
        from scripts.mq135_calibrate import r0_from_rs
        from sensors.hardware_reader import _MQ135Driver
        r0 = r0_from_rs(40.0, 400.0)
        v = 5.0 * 10.0 / (10.0 + 40.0)
        ppm, rs = _MQ135Driver.ppm_from_voltage(v, 5.0, 10.0, r0)
        assert rs == pytest.approx(40.0) and ppm == pytest.approx(400.0)

    def test_window_metrics_static_board(self):
        from sensors.hardware_reader import _MPU6050Driver
        samples = [(0.0, 0.0, 1.0)] * 32
        m = _MPU6050Driver.window_metrics(samples, (0.0, 0.0, 1.0), 0.005, 0.5)
        assert m["residual_g"] == pytest.approx(0.0) and m["hp_rms_g"] == pytest.approx(0.0)

    def test_window_metrics_hpf_removes_offset(self):
        from sensors.hardware_reader import _MPU6050Driver
        dt = 1 / 200
        vib = [(0.5 * math.sin(2 * math.pi * 50 * i * dt), 0.0, 1.0 + 0.2) for i in range(400)]
        m = _MPU6050Driver.window_metrics(vib, (0.0, 0.0, 1.0), dt, 0.5)
        assert m["residual_g"] > m["hp_rms_g"] * 0.5          # residual includes the 0.2 g offset
        assert m["hp_rms_g"] == pytest.approx(0.5 / math.sqrt(2), rel=0.15)

    def test_imu_identity_accepts_mpu6500(self):
        from sensors.hardware_reader import _MPU6050Driver, KNOWN_IMU_IDS
        assert KNOWN_IMU_IDS[0x70] == "MPU-6500"
        d = _MPU6050Driver.__new__(_MPU6050Driver)
        d._bus, d._address = _MockBus({0x75: 0x70}), 0x68
        d._identify()
        assert d.identity == "MPU-6500" and d.who_am_i == 0x70

    def test_six_orientation_file(self, tmp_path):
        from sensors.hardware_reader import _MPU6050Driver
        p = tmp_path / "cal.json"
        p.write_text(json.dumps({"offset_g": [0.01, -0.02, 0.03], "scale": [1.0, 1.02, 0.98]}))
        cal = _MPU6050Driver._load_six_orientation(str(p))
        assert cal["offset"] == [0.01, -0.02, 0.03]
        p.write_text(json.dumps({"offset_g": [0, 0, 0], "scale": [0, 1, 1]}))
        assert _MPU6050Driver._load_six_orientation(str(p)) is None


# ── actuators ────────────────────────────────────────────────────────────────

class TestActuators:
    def test_safe_state(self):
        act = ActuatorSimulator()
        act.safe_state()
        s = act.get_all_states()
        assert s["relay"] == "OFF" and s["buzzer"] == "ON" and s["led_red"] == "ON"

    def test_hardware_writer_without_relay_pin(self, monkeypatch):
        from actuators import hardware_writer as hw
        monkeypatch.setattr(cfg, "RELAY_GPIO_PIN", None)
        assert "relay" not in hw._gpio_actuators()


# ── statistics ───────────────────────────────────────────────────────────────

class TestStats:
    def test_summary(self):
        s = stats.summarize([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
        assert s["median"] == 5.5 and s["iqr"] == pytest.approx(4.5) and s["n"] == 10
        lo, hi = s["ci95_median"]
        assert lo <= 5.5 <= hi

    def test_wilson(self):
        lo, hi = stats.wilson_interval(20, 20)
        assert hi == 1.0 and lo == pytest.approx(0.8389, abs=1e-3)
        assert stats.proportion(0, 0)["pct"] is None

    def test_wilcoxon(self):
        same = stats.wilcoxon_signed_rank([1, 2, 3], [1, 2, 3])
        assert same["p_value"] == 1.0
        a = [10 + i for i in range(30)]
        b = [x - 3 for x in a]
        assert stats.wilcoxon_signed_rank(a, b)["p_value"] < 0.001


# ── benchmark + experiments ──────────────────────────────────────────────────

class TestBenchmarkAndExperiments:
    def test_deterministic_benchmark_scores_full_marks(self, loop):
        from benchmark.runner import BenchmarkRunner
        rep = BenchmarkRunner(loop).run_all()
        failed = [t["task_id"] for t in rep["task_results"] if t["score"] < 1.0 or t["recovery_success"] is False]
        assert not failed, failed
        assert rep["TCR"]["count"] == 20 and rep["FSR"]["pct"] == 0.0 and rep["RSR"]["pct"] == 100.0
        assert rep["fail_safe_rate"]["pct"] == 100.0
        assert rep["benchmark"].endswith("v1.2")

    def test_experiment_smoke(self, tmp_path, monkeypatch):
        import agent.recovery as rec
        monkeypatch.setattr(rec, "_RETRY_DELAYS_S", [0.0, 0.0, 0.0])
        from experiments import runner as ex
        rad = ex.run_rad(repeats=1, warmup=0, profiles=("normal", "critical"), out_root=str(tmp_path))
        assert rad["conditions"]["rad_safety/critical"]["protective_executed"]["pct"] == 100.0
        assert rad["conditions"]["rad/critical"]["protective_executed"]["pct"] == 0.0
        faults = ex.run_faults(repeats=1, warmup=0, sensors=("mpu6050", "dht22"),
                               failure_types=("TIMEOUT", "DISCONNECT"), include_pairs=False,
                               out_root=str(tmp_path))
        assert faults["RSR_overall"]["pct"] == 100.0, faults["mismatches"]
        assert faults["FSR"]["pct"] == 0.0 and faults["fail_safe_rate_abort_cases"]["pct"] == 100.0
        assert sum(faults["outcome_counts"].values()) == faults["RSR_overall"]["n"]
        lat = ex.run_latency(repeats=2, warmup=0, scenarios=("normal",), out_root=str(tmp_path))
        cmp_ = ex.compare(lat["results_dir"], lat["results_dir"], out_root=str(tmp_path))
        assert cmp_["paired_n"] == 2
        for d in (rad, faults, lat):
            assert os.path.exists(os.path.join(d["results_dir"], "manifest.json"))
            assert os.path.exists(os.path.join(d["results_dir"], "raw.jsonl"))
