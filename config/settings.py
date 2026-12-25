"""
AgentEdge — Configuration Settings
====================================
Every value here can be overridden by an environment variable of the same
name (or the one noted beside it), so experiments can be scripted without
editing code.

AGENT_MODE controls which hardware is used:

  simulation  All sensors and actuators are simulated (default / CI safe).
  hybrid      Sensors listed in HW_SENSORS (default: mpu6050) are read from
              real hardware; the rest are simulated and labelled [SIM].
              GPIO LEDs/buzzer are driven for real.
  hardware    All five sensors are read from real hardware. A sensor that
              cannot be reached returns a FAILED reading (it is never
              silently replaced by simulated data).

Set via environment variable:   export AGENT_MODE=hybrid
Or via CLI argument:            python main.py demo --mode hybrid

SIMULATION_MODE is kept for backwards compatibility with existing callers:
  SIMULATION_MODE=True  <=>  AGENT_MODE in ("simulation", "hybrid")
"""
import os
from typing import Dict, Optional


def _env_str(name: str, default: str) -> str:
    return os.environ.get(name, default).strip()


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default), 0)
    except (TypeError, ValueError):
        return default


def _env_opt_int(name: str) -> Optional[int]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw, 0)
    except ValueError:
        return None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# ── Operating Mode ───────────────────────────────────────────────────────────
AGENT_MODE: str = _env_str("AGENT_MODE", "simulation").lower()
if AGENT_MODE not in ("simulation", "hybrid", "hardware"):
    raise ValueError(
        f"Invalid AGENT_MODE={AGENT_MODE!r}. "
        "Choose 'simulation', 'hybrid', or 'hardware'."
    )

# Backwards-compatible flag — True unless we are in full hardware mode
SIMULATION_MODE: bool = AGENT_MODE != "hardware"

ALL_SENSORS = ("mpu6050", "dht22", "ina219", "hcsr04", "mq135")


def hardware_sensors_for_mode(mode: str) -> frozenset:
    """Which sensors are read from physical hardware in a given mode."""
    if mode == "simulation":
        return frozenset()
    if mode == "hardware":
        return frozenset(ALL_SENSORS)
    raw = os.environ.get("HW_SENSORS", "mpu6050")
    chosen = {s.strip().lower() for s in raw.split(",") if s.strip()}
    unknown = chosen - set(ALL_SENSORS)
    if unknown:
        raise ValueError(f"HW_SENSORS contains unknown sensors: {sorted(unknown)}")
    return frozenset(chosen)


HW_SENSORS: frozenset = hardware_sensors_for_mode(AGENT_MODE)

# ── LLM Provider ─────────────────────────────────────────────────────────────
# ollama        — local TinyLlama (or any Ollama model) — the thesis default
# deterministic — rule-based planner, no model (baseline / offline tests)
# gemini        — Google cloud API (needs GEMINI_API_KEY) — optional comparison
# anthropic     — Anthropic cloud API (needs ANTHROPIC_API_KEY) — optional
LLM_PROVIDER: str = _env_str("LLM_PROVIDER", "ollama").lower()
if LLM_PROVIDER not in ("ollama", "deterministic", "gemini", "anthropic"):
    raise ValueError(
        f"Invalid LLM_PROVIDER={LLM_PROVIDER!r}. "
        "Choose 'ollama', 'deterministic', 'gemini' or 'anthropic'."
    )

_DEFAULT_CLOUD_MODEL = {
    "gemini": "gemini-3.1-flash-lite",
    "anthropic": "claude-haiku-5-5",
}
LLM_MODEL: str = _env_str("LLM_MODEL", _DEFAULT_CLOUD_MODEL.get(LLM_PROVIDER, ""))
LLM_MAX_TOKENS: int = _env_int("LLM_MAX_TOKENS", 512)
LLM_TEMPERATURE: float = _env_float("LLM_TEMPERATURE", 0.1)
LLM_TIMEOUT_S: float = _env_float("LLM_TIMEOUT_S", 120.0)

OLLAMA_BASE_URL: str = _env_str("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL: str = _env_str("OLLAMA_MODEL", "tinyllama")

# What the planner does when the model output is unusable (timeout, network
# error, unparseable or empty plan):
#   deterministic — use the rule-based planner (recorded as a fallback)
#   safe_state    — sound the alarm and raise a CRITICAL alert
PLANNER_FALLBACK: str = _env_str("PLANNER_FALLBACK", "deterministic").lower()

# Safety supervisor: deterministic logic that checks every model plan and adds
# any protective action the model missed ("model proposes, logic disposes").
# Every override is counted, so the raw model behaviour stays measurable.
SAFETY_SUPERVISOR: bool = _env_bool("SAFETY_SUPERVISOR", True)

MAX_PLAN_STEPS: int = _env_int("MAX_PLAN_STEPS", 10)
MAX_WAIT_STEP_S: float = _env_float("MAX_WAIT_STEP_S", 5.0)

# ── Resource Monitor ─────────────────────────────────────────────────────────
RAM_WARN_THRESHOLD_PERCENT: float = _env_float("RAM_WARN_THRESHOLD_PERCENT", 70.0)
RAM_CRITICAL_THRESHOLD_PERCENT: float = _env_float("RAM_CRITICAL_THRESHOLD_PERCENT", 85.0)
CPU_CRITICAL_THRESHOLD_PERCENT: float = _env_float("CPU_CRITICAL_THRESHOLD_PERCENT", 80.0)
# Old name kept for compatibility — it has always been the CPU *critical* trigger.
CPU_WARN_THRESHOLD_PERCENT: float = CPU_CRITICAL_THRESHOLD_PERCENT

# Eq. (10): c_hat[k] = λ·c[k] + (1−λ)·c_hat[k−1]. λ = 1 disables smoothing.
RESOURCE_EMA_LAMBDA: float = _env_float("RESOURCE_EMA_LAMBDA", 0.5)
# Exit thresholds sit this many percentage points below the entry thresholds.
RESOURCE_HYSTERESIS_PERCENT: float = _env_float("RESOURCE_HYSTERESIS_PERCENT", 5.0)

# live      — psutil readings of the real machine
# synthetic — scripted snapshots (load-independent tests and RAD experiments)
# Simulation mode defaults to synthetic so results do not depend on whatever
# else the laptop is doing; hybrid/hardware always default to live.
RESOURCE_SOURCE: str = _env_str(
    "RESOURCE_SOURCE", "synthetic" if AGENT_MODE == "simulation" else "live"
).lower()
RESOURCE_PROFILE: str = _env_str("RESOURCE_PROFILE", "normal").lower()

# RAD execution policy (RQ1):
#   fixed       — RAD disabled, every step runs with its full payload
#   rad         — RAD tiers applied to every step (no safety lock)
#   rad_safety  — RAD tiers, but can_split=False steps always run in full
EXECUTION_POLICY: str = _env_str("EXECUTION_POLICY", "rad_safety").lower()
MAX_DEFERRAL_CYCLES: int = _env_int("MAX_DEFERRAL_CYCLES", 3)

# ── Sensor Thresholds ─────────────────────────────────────────────────────────
# Status bands:  value < NORMAL_MAX → OK,  NORMAL_MAX ≤ value < CRITICAL → WARN,
#                value ≥ CRITICAL → FAULT.
# Vibration metric is dynamic acceleration (gravity removed), unit: g.
VIBRATION_NORMAL_MAX: float = 1.5
VIBRATION_WARNING_MAX: float = 3.0
VIBRATION_CRITICAL: float = 3.0

TEMPERATURE_NORMAL_MAX: float = 45.0
TEMPERATURE_WARNING_MAX: float = 60.0
TEMPERATURE_CRITICAL: float = 60.0

CURRENT_NORMAL_MAX: float = 1.5
CURRENT_WARNING_MAX: float = 2.0
CURRENT_CRITICAL: float = 2.0

# Distance is inverted: smaller is worse.
DISTANCE_JAM_THRESHOLD: float = 10.0        # < 10 cm → FAULT (jam)
DISTANCE_WARNING_THRESHOLD: float = 15.0    # < 15 cm → WARN (near-jam)

GAS_NORMAL_MAX: float = 200.0
GAS_WARNING_MAX: float = 400.0
GAS_CRITICAL: float = 400.0

# ── Sensor-failure recovery (TABLE IX) ────────────────────────────────────────
SENSOR_CRITICALITY: Dict[str, str] = {
    "mpu6050": "CRITICAL",
    "ina219":  "CRITICAL",
    "dht22":   "NON_CRITICAL",
    "hcsr04":  "NON_CRITICAL",
    "mq135":   "NON_CRITICAL",
}
# Eq. (12): a last-known-good value is only used while
#   t_now − t_LKG ≤ τ_max(sensor)   [seconds]
# Chosen from the signal dynamics: temperature drifts slowly, distance and
# gas change faster, vibration/current are never substituted (critical).
LKG_MAX_AGE_S: Dict[str, float] = {
    "mpu6050": 2.0,
    "ina219":  2.0,
    "dht22":   60.0,
    "hcsr04":  5.0,
    "mq135":   30.0,
}
MAX_RECOVERY_ATTEMPTS: int = 3
RECOVERY_BASE_DELAY_S: float = 0.05      # Eq. (11): t[k] = t0 · 2^k
RECOVERY_WAIT_SECONDS: float = 1.0       # legacy, unused (replaced by back-off)

# ── Simulation Timing ─────────────────────────────────────────────────────────
SIM_SENSOR_UPDATE_INTERVAL: float = 2.0
SIM_FAULT_PROBABILITY: float = 0.15
SIM_SENSOR_FAILURE_PROB: float = 0.05
AGENT_LOOP_INTERVAL: float = _env_float("AGENT_LOOP_INTERVAL", 3.0)

# ── Benchmark / experiments ──────────────────────────────────────────────────
BENCHMARK_TASKS_FILE: str = "benchmark/tasks.json"
BENCHMARK_RESULTS_DIR: str = "logs/benchmark_results"
EXPERIMENT_RESULTS_DIR: str = "logs/experiments"

# ── Logging ──────────────────────────────────────────────────────────────────
LOG_DIR: str = "logs"
LOG_LEVEL: str = _env_str("LOG_LEVEL", "DEBUG")
LOG_TO_FILE: bool = True
LOG_ROTATION_MB: int = 10

# ── Power model (used only when no power meter is fitted) ────────────────────
# These are assumptions, not measurements. Reports label them "estimated".
SIM_ACTUATOR_LATENCY_MS: float = _env_float("SIM_ACTUATOR_LATENCY_MS", 50.0)
SIM_IDLE_POWER_WATTS: float = 4.5
SIM_INFERENCE_POWER_WATTS: float = 7.2
SIM_GPIO_POWER_WATTS: float = 0.1

# Optional INA219 on the Pi supply rail, used as ground truth for Eq. (9).
# Leave unset if not fitted. Must differ from INA219_ADDR (machine current).
POWER_METER_INA219_ADDR: Optional[int] = _env_opt_int("POWER_METER_INA219_ADDR")
POWER_METER_SHUNT_OHMS: float = _env_float("POWER_METER_SHUNT_OHMS", 0.1)

# ── GPIO Pin Map (BCM numbering) ──────────────────────────────────────────────
GPIO_PIN_MAP: dict = {
    "buzzer":  23,   # GPIO23 (pin 16) → NPN transistor base if buzzer > 16 mA
    "led_red": 24,   # GPIO24 (pin 18) → 330 Ω → LED → GND
    "led_grn": 25,   # GPIO25 (pin 22) → 330 Ω → LED → GND
    "led_yel": 12,   # GPIO12 (pin 32) → 330 Ω → LED → GND
}
# The relay is not fitted in the current setup. Set RELAY_GPIO_PIN (BCM) once a
# relay module with a proper driver is connected; until then relay commands
# return an explicit failure.
RELAY_GPIO_PIN: Optional[int] = _env_opt_int("RELAY_GPIO_PIN")
RELAY_ACTIVE_HIGH: bool = _env_bool("RELAY_ACTIVE_HIGH", True)

# ── Sensor hardware ──────────────────────────────────────────────────────────
I2C_BUS: int = _env_int("I2C_BUS", 1)

# MPU6050 / MPU-6500-family accelerometer
MPU6050_I2C_BUS: int = I2C_BUS
MPU6050_ADDR: int = _env_int("MPU6050_ADDR", 0x68)   # 0x69 if AD0 pulled HIGH
# Burst window used per reading (Eqs. 2, 4, 5)
VIB_WINDOW_SAMPLES: int = _env_int("VIB_WINDOW_SAMPLES", 32)
VIB_SAMPLE_RATE_HZ: float = _env_float("VIB_SAMPLE_RATE_HZ", 200.0)
VIB_HPF_CUTOFF_HZ: float = _env_float("VIB_HPF_CUTOFF_HZ", 0.5)
# Which metric becomes the reading value: residual | rms | hp_rms
# (all three are always logged in raw_data for the Phase II comparison)
VIBRATION_METRIC: str = _env_str("VIBRATION_METRIC", "residual").lower()
# Optional six-orientation calibration (scripts/mpu_six_orientation.py)
MPU_CALIBRATION_FILE: str = _env_str("MPU_CALIBRATION_FILE", "config/mpu_calibration.json")

# INA219 measuring the machine/load current
INA219_ADDR: int = _env_int("INA219_ADDR", 0x40)
INA219_SHUNT_OHMS: float = _env_float("INA219_SHUNT_OHMS", 0.1)

# DHT22 single-wire data line (needs adafruit-circuitpython-dht)
DHT22_GPIO_PIN: int = _env_int("DHT22_GPIO_PIN", 4)          # GPIO4, pin 7

# HC-SR04 — ECHO is 5 V: use a divider (e.g. 1 kΩ / 2 kΩ) before the Pi pin
HCSR04_TRIG_PIN: int = _env_int("HCSR04_TRIG_PIN", 17)       # GPIO17, pin 11
HCSR04_ECHO_PIN: int = _env_int("HCSR04_ECHO_PIN", 27)       # GPIO27, pin 13

# MQ-135 through an ADS1115 ADC (the Pi has no analog inputs)
ADS1115_ADDR: int = _env_int("ADS1115_ADDR", 0x48)
MQ135_ADC_CHANNEL: int = _env_int("MQ135_ADC_CHANNEL", 0)
MQ135_DIVIDER_RATIO: float = _env_float("MQ135_DIVIDER_RATIO", 1.0)  # Vout/Vadc
MQ135_SUPPLY_V: float = _env_float("MQ135_SUPPLY_V", 5.0)
MQ135_LOAD_KOHM: float = _env_float("MQ135_LOAD_KOHM", 10.0)
MQ135_R0_KOHM: float = _env_float("MQ135_R0_KOHM", 76.63)   # uncalibrated default

# ── Safety watchdog ──────────────────────────────────────────────────────────
# Software watchdog: if a cycle does not finish within this time the outputs
# are driven to the safe state (buzzer + red LED on, relay off if fitted).
WATCHDOG_TIMEOUT_S: float = _env_float("WATCHDOG_TIMEOUT_S", 180.0)
# Optional Linux hardware watchdog (/dev/watchdog). If enabled and the
# process hangs or dies, the Pi reboots. Off by default.
HW_WATCHDOG_ENABLED: bool = _env_bool("HW_WATCHDOG_ENABLED", False)
HW_WATCHDOG_DEVICE: str = _env_str("HW_WATCHDOG_DEVICE", "/dev/watchdog")

# ── Project Metadata ──────────────────────────────────────────────────────────
PROJECT_NAME: str = "AgentEdge"
PROJECT_VERSION: str = "1.2.0"
INSTITUTION: str = "DSCE ECE Dept, Bengaluru"
HARDWARE_TARGET: str = "Raspberry Pi 4 Model B"
