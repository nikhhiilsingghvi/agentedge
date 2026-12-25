"""Live Phase-I demo (simulation). Run from the project folder: python scripts/demo_show.py"""
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["AGENT_MODE"] = "simulation"

from experiments.runner import PROTECTIVE, SCENARIOS, _close, _cycle, _isolate, _make_loop

logging.disable(logging.CRITICAL)  # hide the detailed log; only the summary is shown

# (title, what to inject, execution policy, CPU/RAM load profile)
SCENES = [
    ("Healthy machine", {}, "rad_safety", "normal"),
    ("High vibration (3.8 g)", {"force": SCENARIOS["fault"]}, "rad_safety", "normal"),
    ("Vibration sensor drops one reading", {"failures": ["mpu6050"], "fail_reads": 1}, "rad_safety", "normal"),
    ("Temperature sensor disconnected", {"failures": ["dht22"], "failure_type": "DISCONNECT"}, "rad_safety", "normal"),
    ("Vibration sensor disconnected", {"failures": ["mpu6050"], "failure_type": "DISCONNECT"}, "rad_safety", "normal"),
    ("High vibration, overloaded board, NO safety lock", {"force": SCENARIOS["fault"]}, "rad", "critical"),
    ("Same situation WITH safety lock", {"force": SCENARIOS["fault"]}, "rad_safety", "critical"),
]


def run_scene(i):
    """Run one real agent cycle. Returns (loop, cycle record)."""
    _, inject, policy, load = SCENES[i]
    loop = _make_loop("deterministic", policy, load)
    _isolate(loop)
    record = _cycle(loop, **inject)
    _close(loop)
    return loop, record


def protected(c):
    return all(a in c.executed_actions for a in PROTECTIVE)


def show(i):
    if sys.stdin.isatty():
        input("\nPress Enter for the next scene...")
    _, c = run_scene(i)
    print(f"\n=== {i + 1}. {SCENES[i][0]} ===")
    print(f"  CPU/RAM load   : {SCENES[i][3].upper()}")
    print(f"  Severity       : {c.plan_severity}")
    print(f"  Actions taken  : {', '.join(c.executed_actions) or 'none'}")
    print(f"  Steps deferred : {c.deferred_steps}")
    if c.degraded_sensors:
        print(f"  Degraded       : {', '.join(c.degraded_sensors)}")
    if c.abort_triggered:
        print("  SAFE STATE     : triggered")
    return c


def check(results):
    """The demo fails loudly if the behaviour it claims is not what happened."""
    normal, fault, blip, minor, major, unlocked, locked = results
    assert not protected(normal) and protected(fault)
    assert not blip.abort_triggered
    assert minor.degraded_sensors and not minor.abort_triggered
    assert major.abort_triggered
    assert not protected(unlocked) and protected(locked)


if __name__ == "__main__":
    print("AgentEdge - Phase-I demo (simulated sensors, actuators and load)")
    check([show(i) for i in range(len(SCENES))])
    print("\nDemo complete: all expected behaviours observed.")
