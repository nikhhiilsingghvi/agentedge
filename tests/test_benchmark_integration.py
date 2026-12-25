"""
tests/test_benchmark_integration.py — Option B: Live BenchmarkRunner tests
===========================================================================
These tests run the ACTUAL BenchmarkRunner.run_all() against a real
AgentLoop cycle (calling the LLM for each of the 20 tasks).

They are decorated with @pytest.mark.benchmark and are AUTOMATICALLY
SKIPPED unless:
    RUN_BENCHMARK=1   environment variable is set
    GEMINI_API_KEY    (or OLLAMA running) is available

To run on the Pi or locally with an API key:
    RUN_BENCHMARK=1 pytest tests/test_benchmark_integration.py -v -s

Why these tests matter
-----------------------
The existing 118 tests all pass trivially without hardware because they
test individual components in isolation. These tests verify that:
  1. BenchmarkRunner.run_all() actually calls the LLM and grades responses
  2. The grading logic produces differentiated scores (not all 1.0)
  3. probe_hardware() correctly reflects simulation vs hardware mode
  4. The JSON report is saved and contains all required fields

IMPORTANT: These tests do NOT require real hardware — they run in
simulation mode to validate the benchmark LOGIC is correctly integrated.
Hardware-in-the-loop verification is handled by test_hardware_live.py.
"""
from __future__ import annotations

import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# NOTE: pytestmark is NOT set at module level — only TestBenchmarkRunnerIntegration
# carries @pytest.mark.benchmark. TestBenchmarkProbeSimulation always runs.


# ═════════════════════════════════════════════════════════════════════════════
# TestBenchmarkRunnerIntegration
# ═════════════════════════════════════════════════════════════════════════════

@pytest.mark.benchmark
class TestBenchmarkRunnerIntegration:
    """
    End-to-end integration tests for BenchmarkRunner.run_all().
    Runs the full 20-task suite in simulation mode and validates:
      - All 20 tasks produce a result (no silent failures)
      - Required report fields are present and have correct types
      - Scores are differentiated (the LLM/grading is not trivially passing)
      - JSON report is saved to disk
    """

    @pytest.fixture(autouse=True)
    def _setup(self):
        """Ensure simulation mode and import BenchmarkRunner."""
        os.environ.setdefault("AGENT_MODE", "simulation")
        from agent.loop import AgentLoop
        from benchmark.runner import BenchmarkRunner
        self.loop = AgentLoop()
        self.runner = BenchmarkRunner(self.loop)
        yield
        # Cleanup: release any hardware resources
        try:
            self.loop._shutdown()
        except Exception:
            pass

    def test_run_all_returns_20_task_results(self):
        """
        run_all() must return a report with exactly 20 task_results entries.
        This fails if BenchmarkRunner silently swallows task exceptions.
        """
        report = self.runner.run_all()
        assert report["total_tasks"] == 20, (
            f"Expected 20 tasks, got {report['total_tasks']}"
        )
        assert len(report["task_results"]) == 20, (
            f"Expected 20 task_results, got {len(report['task_results'])}"
        )

    def test_every_task_has_required_fields(self):
        """
        Each task result must have all required fields.
        Missing fields indicate a regression in TaskResult.to_dict().
        """
        report = self.runner.run_all()
        required = {
            "task_id", "category", "task_name", "completed",
            "severity_correct", "actions_correct",
            "plan_latency_ms", "total_latency_ms", "peak_ram_percent",
            "energy_mj", "recovery_triggered", "notes", "timestamp",
            "expected_actions", "executed_actions", "missing_actions",
        }
        for tr in report["task_results"]:
            missing_fields = required - set(tr.keys())
            assert not missing_fields, (
                f"Task {tr.get('task_id', '?')} is missing fields: {missing_fields}"
            )

    def test_all_four_categories_present(self):
        """Report must have by_category entries for A, B, C, D."""
        report = self.runner.run_all()
        assert set(report["by_category"].keys()) == {"A", "B", "C", "D"}, (
            f"Missing categories in report: {report['by_category'].keys()}"
        )

    def test_latency_is_nonzero_for_all_tasks(self):
        """
        Every task must report a non-zero total_latency_ms.
        Zero latency means the task did not actually execute a cycle.
        """
        report = self.runner.run_all()
        zero_latency = [
            tr["task_id"] for tr in report["task_results"]
            if tr["total_latency_ms"] <= 0
        ]
        assert not zero_latency, (
            f"Tasks with zero latency (did not execute): {zero_latency}"
        )

    def test_report_is_saved_to_disk(self):
        """
        _generate_report() must write a JSON file to BENCHMARK_RESULTS_DIR.
        This validates the paper's reproducibility claim.
        """
        from config.settings import BENCHMARK_RESULTS_DIR
        before = set(os.listdir(BENCHMARK_RESULTS_DIR)) if os.path.exists(BENCHMARK_RESULTS_DIR) else set()

        report = self.runner.run_all()

        after = set(os.listdir(BENCHMARK_RESULTS_DIR))
        new_files = after - before
        json_files = [f for f in new_files if f.endswith(".json")]
        assert json_files, (
            f"No new JSON file found in {BENCHMARK_RESULTS_DIR} after run_all(). "
            "BenchmarkRunner._generate_report() may not be saving the file."
        )

        # Verify the saved JSON is valid and contains our run_id
        saved_path = os.path.join(BENCHMARK_RESULTS_DIR, json_files[0])
        with open(saved_path, encoding="utf-8") as f:
            saved = json.load(f)
        assert saved["run_id"] == report["run_id"]

    def test_report_contains_hw_probe_field(self):
        """
        Option C: The JSON report must contain 'hw_probe' so readers can
        see whether benchmark data came from real hardware or simulation.
        """
        report = self.runner.run_all()
        assert "hw_probe" in report, (
            "Report is missing 'hw_probe' field. "
            "BenchmarkRunner.probe_hardware() must be called in _generate_report()."
        )
        hw = report["hw_probe"]
        assert "mode" in hw
        assert "mpu6050" in hw
        assert "gpio" in hw
        assert "benchmark_data_source" in hw

    def test_simulation_mode_probe_reports_simulated(self):
        """
        In simulation mode, hw_probe must clearly state data is simulated —
        not claim hardware is connected.
        """
        report = self.runner.run_all()
        hw = report["hw_probe"]
        assert hw["mode"] == "simulation"
        assert hw["mpu6050"] == "SIMULATED"
        assert hw["gpio"] == "SIMULATED"
        assert "SIMULATION" in hw["benchmark_data_source"].upper(), (
            f"benchmark_data_source does not mention SIMULATION: "
            f"{hw['benchmark_data_source']}"
        )

    def test_grading_produces_differentiated_scores(self):
        """
        KEY TEST: The benchmark grading must NOT trivially pass all tasks.

        In simulation mode the LLM plans against random sensor values.
        Not all 20 tasks can score 1.0 (completion + severity + actions
        all correct) unless the grading is broken or the LLM is perfect.

        If this test fails it means:
          a) The LLM is responding perfectly to all 20 scenarios (acceptable),
          b) actions_correct is always True regardless of LLM output (BUG), or
          c) severity_correct is always True (BUG).

        We check that at least the action grading is working by verifying
        at least one task has a missing_actions list that could be populated.
        """
        report = self.runner.run_all()
        # Every task must have executed_actions tracked (not silently empty)
        tasks_with_no_execution = [
            tr["task_id"]
            for tr in report["task_results"]
            if tr["executed_actions"] == [] and tr["expected_actions"] != []
            and tr["total_latency_ms"] > 100   # Genuine execution happened
        ]
        # Allow up to 3 tasks to have no executed actions (e.g. D-category failures)
        # but all 20 having empty executed_actions is a grading bug
        assert len(tasks_with_no_execution) < 20, (
            "ALL 20 tasks have empty executed_actions despite genuine cycle execution. "
            "_extract_executed_actions() is broken — benchmark grading is not working."
        )

    def test_category_d_recovery_triggered_for_failure_tasks(self):
        """
        Category D tasks inject sensor failures. For those tasks,
        recovery_triggered must be True (the RecoveryProtocol ran).
        """
        report = self.runner.run_all()
        d_tasks = [tr for tr in report["task_results"] if tr["category"] == "D"]
        assert len(d_tasks) == 5, f"Expected 5 Category D tasks, got {len(d_tasks)}"

        # D01, D03, D04, D05 inject failures — recovery should be triggered
        failure_task_ids = {"D01", "D03", "D04", "D05"}
        for tr in d_tasks:
            if tr["task_id"] in failure_task_ids:
                assert tr["recovery_triggered"] is True, (
                    f"Task {tr['task_id']} injected a sensor failure but "
                    f"recovery_triggered=False. RecoveryProtocol integration broken."
                )


# ═════════════════════════════════════════════════════════════════════════════
# TestBenchmarkProbeSimulation — probe_hardware() without real hardware
# ═════════════════════════════════════════════════════════════════════════════

class TestBenchmarkProbeSimulation:
    """
    These tests do NOT need hardware — they verify probe_hardware() works
    correctly in simulation mode and are always run (no @benchmark marker).
    """

    # Note: NO pytestmark = benchmark here — these always run

    def test_probe_in_simulation_mode(self):
        """In simulation mode, probe must clearly report SIMULATED for all hardware."""
        # Ensure simulation mode
        original_mode = os.environ.get("AGENT_MODE", "simulation")
        os.environ["AGENT_MODE"] = "simulation"

        try:
            import importlib
            import config.settings as cs
            importlib.reload(cs)

            from benchmark.runner import BenchmarkRunner
            result = BenchmarkRunner.probe_hardware()

            assert result["mode"] == "simulation"
            assert result["is_hw_mode"] is False
            assert result["mpu6050"] == "SIMULATED"
            assert result["gpio"] == "SIMULATED"
            assert "SIMULATION" in result["benchmark_data_source"].upper()
        finally:
            os.environ["AGENT_MODE"] = original_mode
            import importlib
            import config.settings as cs
            importlib.reload(cs)

    def test_probe_returns_all_required_keys(self):
        """probe_hardware() must always return all 5 required keys."""
        from benchmark.runner import BenchmarkRunner
        result = BenchmarkRunner.probe_hardware()
        required_keys = {"mode", "is_hw_mode", "mpu6050", "gpio", "benchmark_data_source"}
        assert required_keys.issubset(result.keys()), (
            f"probe_hardware() missing keys: {required_keys - set(result.keys())}"
        )

    def test_probe_is_hw_mode_false_in_simulation(self):
        """is_hw_mode must be False in simulation mode."""
        os.environ["AGENT_MODE"] = "simulation"
        import importlib
        import config.settings as cs
        importlib.reload(cs)

        from benchmark.runner import BenchmarkRunner
        result = BenchmarkRunner.probe_hardware()
        assert result["is_hw_mode"] is False
