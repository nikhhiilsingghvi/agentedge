"""
conftest.py — shared pytest configuration.

Loads the project's .env file before any test module is imported so that
environment variables like GEMINI_API_KEY are available to all tests.

Hardware-gated marker
----------------------
Tests decorated with @pytest.mark.hardware require a real Raspberry Pi.
They are automatically SKIPPED unless the AGENT_MODE environment variable
is set to "hybrid" or "hardware" AND the hardware probe confirms the
devices are reachable.

To run hardware tests on the Pi:
    AGENT_MODE=hybrid pytest tests/ -m hardware -v

To run only software tests (CI-safe, default):
    pytest tests/                   # hardware tests are auto-skipped
    pytest tests/ -m "not hardware" # explicit exclusion
"""
import os
import sys
from pathlib import Path

import pytest

# Walk up from tests/ to find the project root (where .env lives)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(_PROJECT_ROOT / ".env", override=False)
except ImportError:
    pass  # python-dotenv not installed — keys must be set in shell

# Software tests must not depend on a running Ollama server or a cloud key:
# default to the deterministic planner unless the caller chose a provider.
os.environ.setdefault("LLM_PROVIDER", "deterministic")
os.environ.setdefault("AGENTEDGE_LOG_LEVEL", "WARNING")


# ── Register custom markers ───────────────────────────────────────────────────

def pytest_configure(config: pytest.Config) -> None:
    """Register project-level markers so pytest --markers shows them."""
    config.addinivalue_line(
        "markers",
        "hardware: requires real Raspberry Pi hardware (MPU6050 over I2C, RPi.GPIO). "
        "Skipped automatically unless AGENT_MODE=hybrid|hardware and hardware is reachable.",
    )
    config.addinivalue_line(
        "markers",
        "benchmark: runs the full 20-task BenchmarkRunner end-to-end. "
        "Slow (~LLM latency × 20). Skipped unless AGENT_MODE is set and RUN_BENCHMARK=1.",
    )


# ── Hardware availability probe ───────────────────────────────────────────────

def _probe_hardware() -> dict:
    """
    Check which hardware components are actually reachable.

    Returns a dict with keys:
        mode        — current AGENT_MODE value
        mpu6050     — "CONNECTED" | "SIMULATED" | "FAILED: <reason>"
        gpio        — "AVAILABLE" | "SIMULATED" | "NOT_AVAILABLE"
        is_hw_mode  — True when AGENT_MODE in ("hybrid", "hardware")
    """
    from config.settings import AGENT_MODE

    result: dict = {
        "mode": AGENT_MODE,
        "mpu6050": "SIMULATED",
        "gpio": "SIMULATED",
        "is_hw_mode": AGENT_MODE in ("hybrid", "hardware"),
    }

    if not result["is_hw_mode"]:
        return result

    # ── MPU6050 probe via smbus2 ──────────────────────────────────────────────
    try:
        import smbus2  # noqa: PLC0415
        bus = smbus2.SMBus(1)
        who_am_i = bus.read_byte_data(0x68, 0x75)   # WHO_AM_I register
        bus.close()
        # 0x68 = MPU-6050; 0x70 = MPU-6500 family (the board fitted on the project Pi)
        if who_am_i in (0x68, 0x70, 0x71, 0x73):
            result["mpu6050"] = "CONNECTED"
        else:
            result["mpu6050"] = f"FAILED: unknown WHO_AM_I=0x{who_am_i:02X}"
    except ImportError:
        result["mpu6050"] = "FAILED: smbus2 not installed (pip install smbus2)"
    except FileNotFoundError:
        result["mpu6050"] = "FAILED: I2C bus not found — enable I2C via raspi-config"
    except OSError as exc:
        result["mpu6050"] = f"FAILED: MPU6050 not found on I2C bus 1 — {exc}"

    # ── RPi.GPIO probe ────────────────────────────────────────────────────────
    try:
        import RPi.GPIO  # noqa: F401, PLC0415
        result["gpio"] = "AVAILABLE"
    except ImportError:
        result["gpio"] = "NOT_AVAILABLE (pip install RPi.GPIO)"
    except RuntimeError as exc:
        result["gpio"] = f"NOT_AVAILABLE: {exc}"

    return result


# Cache the probe result once per session
_HW_PROBE: dict | None = None


def _get_hw_probe() -> dict:
    global _HW_PROBE
    if _HW_PROBE is None:
        _HW_PROBE = _probe_hardware()
    return _HW_PROBE


# ── Auto-skip hardware tests when hardware is unavailable ─────────────────────

def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """
    Walk the collected test items and attach skip markers where needed.

    Rules
    -----
    @pytest.mark.hardware
        Skipped if AGENT_MODE is not hybrid/hardware, OR if the hardware
        probe shows MPU6050 or GPIO is not reachable.

    @pytest.mark.benchmark
        Skipped unless the env var RUN_BENCHMARK=1 is set.
        (These tests call BenchmarkRunner.run_all() which is slow and
        requires a live LLM API key.)
    """
    probe = _get_hw_probe()

    hw_connected = (
        probe["is_hw_mode"]
        and probe["mpu6050"] == "CONNECTED"
        and probe["gpio"] == "AVAILABLE"
    )

    run_benchmark = os.environ.get("RUN_BENCHMARK", "0").strip() == "1"

    for item in items:
        # ── Hardware marker ───────────────────────────────────────────────────
        if "hardware" in item.keywords:
            if not hw_connected:
                reason = (
                    f"Hardware not connected — "
                    f"AGENT_MODE={probe['mode']!r}, "
                    f"MPU6050={probe['mpu6050']}, "
                    f"GPIO={probe['gpio']}. "
                    f"Set AGENT_MODE=hybrid on a Raspberry Pi to run hardware tests."
                )
                item.add_marker(pytest.mark.skip(reason=reason))

        # ── Benchmark marker ──────────────────────────────────────────────────
        if "benchmark" in item.keywords:
            if not run_benchmark:
                item.add_marker(pytest.mark.skip(
                    reason=(
                        "Full benchmark skipped — set RUN_BENCHMARK=1 to run. "
                        "This calls BenchmarkRunner.run_all() (slow, needs LLM API key)."
                    )
                ))


# ── Session-start hardware status report ──────────────────────────────────────

def pytest_sessionstart(session: pytest.Session) -> None:  # noqa: ARG001
    """Print a one-line hardware status banner at the start of each test run."""
    probe = _get_hw_probe()
    banner = (
        f"\n[AgentEdge] Hardware probe: "
        f"mode={probe['mode']} | "
        f"MPU6050={probe['mpu6050']} | "
        f"GPIO={probe['gpio']}\n"
    )
    # Use print (not logger) so it always appears even with -p no:logging
    print(banner, flush=True)

