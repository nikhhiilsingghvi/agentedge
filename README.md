# AgentEdge

**Agentic AI planning on a resource-constrained embedded system (Raspberry Pi 4).**

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue)](https://python.org)
[![License](https://img.shields.io/badge/License-MIT-green)](LICENSE)
[![Status](https://img.shields.io/badge/Phase%20I-simulation-orange)](#status)

**[▶ Live demo](https://agentedge-demo.vercel.app)**: a 3D walk-through of all 20 benchmark tasks, replaying a recorded run.

---

## What it does

AgentEdge watches a machine through five sensors and drives LEDs, a buzzer, a relay and operator alerts.
A small local language model (TinyLlama through Ollama) proposes an action plan each cycle.
**Deterministic code decides what actually runs.**

```
Acquire → Recover → Plan → Validate → Execute → Verify → Log
```

| Stage | What happens | Code |
|---|---|---|
| Acquire | Read vibration, current, temperature, distance and gas sensors | `sensors/` |
| Recover | Failed readings are retried, substituted, skipped, or force a hard-coded safe state | `agent/recovery.py` |
| Plan | The model, or a rule-based planner, turns readings into actions | `agent/planner.py` |
| Validate | Model output is untrusted: schema and command whitelist, safety supervisor, safety lock | `agent/plan_validation.py` |
| Execute | Resource-Adaptive Decomposition (RAD) runs each step in full, simplified, or deferred | `agent/rad_engine.py`, `agent/executor.py` |
| Verify | Output state is compared with the request; one re-execution on failure | `agent/verifier.py` |
| Log | A record of every cycle, with watchdogs for stalled cycles | `core/` |

### The safety lock

Under high RAM or CPU load, RAD postpones steps. The safety lock marks protective steps
(relay off, buzzer on, red LED, serious alerts) so they always run in full. It is a software rule,
not a hardware interlock.

---

## Status

All results come from **simulation**. Hardware drivers for the Raspberry Pi are included, but full
hardware integration and testing is Phase II work. BLE alerts are logged, not transmitted.

| Measure (rule-based planner) | Result |
|---|---|
| AgentEdge-Bench: task completion | 20/20 |
| AgentEdge-Bench: recovery success | 5/5 |
| AgentEdge-Bench: missed protective actions | 0/11 |
| Overload, RAD **without** safety lock: protective actions ran | 0/30 |
| Overload, RAD **with** safety lock: protective actions ran | 30/30 |

The rule-based planner encodes the same rules that define the expected answers, so the full benchmark
score checks the pipeline, not the intelligence of a language model.

---

## Quick start

No model or hardware is needed for these.

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python scripts/demo_web.py                             # 3D demo in the browser
python main.py bench --provider deterministic          # AgentEdge-Bench v1.2 (20 tasks)
python main.py demo --provider deterministic           # 3 agent cycles
python -m pytest tests/ -q                             # tests (Pi-only tests skip elsewhere)
```

With a local model:

```bash
ollama serve &                                         # or open the Ollama app
ollama pull tinyllama
python main.py demo
```

If Ollama is not running, each plan falls back to the rule-based planner, and the fallback is counted.
Cloud backends (`--provider gemini|anthropic`) are optional comparisons and need
`pip install google-genai` or `anthropic`, plus an API key.

### Experiments

```bash
python main.py experiment rad --repeats 30             # RQ1: RAD and the safety lock
python main.py experiment faults --repeats 30          # RQ2: fault injection
python main.py experiment latency --backends deterministic,ollama --repeats 30   # RQ3
python main.py experiment compare logs/experiments/<run_a> logs/experiments/<run_b>   # RQ4
```

### On the Raspberry Pi 4

```bash
sudo raspi-config                                      # Interface Options → I2C → Enable
pip install smbus2 RPi.GPIO adafruit-circuitpython-dht
python scripts/pi_diagnostics.py
python scripts/mpu_identity.py                         # records WHO_AM_I (0x70 = MPU-6500 family)
python scripts/mpu_six_orientation.py                  # writes config/mpu_calibration.json
python scripts/mq135_calibrate.py                      # prints MQ135_R0_KOHM for .env
python main.py hardware-check
HW_SENSORS=mpu6050,ina219 python main.py demo --mode hybrid
AGENT_MODE=hybrid python -m pytest tests/ -m hardware -v
```

`--mode hybrid` reads the sensors in `HW_SENSORS` from hardware and simulates the rest. A hardware
sensor that fails goes through recovery and is never replaced with simulated data. Set
`RELAY_GPIO_PIN` when a relay is fitted; without it, `relay:OFF` steps are reported as failed.

---

## Sensor thresholds

| Sensor | Quantity | OK | WARN | FAULT | Criticality | Max age of substitute |
|---|---|---|---|---|---|---|
| MPU6050 | vibration (g) | < 1.5 | 1.5–3.0 | ≥ 3.0 | critical | 2 s |
| INA219 | current (A) | < 1.5 | 1.5–2.0 | ≥ 2.0 | critical | 2 s |
| DHT22 | temperature (°C) | < 45 | 45–60 | ≥ 60 | non-critical | 60 s |
| HC-SR04 | distance (cm) | ≥ 15 | 10–15 | < 10 | non-critical | 5 s |
| MQ-135 | gas index (ppm) | < 200 | 200–400 | ≥ 400 | non-critical | 30 s |

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_MODE` | simulation | simulation / hybrid / hardware |
| `HW_SENSORS` | mpu6050 | real sensors in hybrid mode |
| `LLM_PROVIDER` | ollama | ollama / deterministic / gemini / anthropic |
| `OLLAMA_MODEL`, `OLLAMA_BASE_URL` | tinyllama, http://127.0.0.1:11434 | local model |
| `PLANNER_FALLBACK` | deterministic | deterministic / safe_state |
| `SAFETY_SUPERVISOR` | 1 | 0 to measure raw model behaviour |
| `EXECUTION_POLICY` | rad_safety | fixed / rad / rad_safety |
| `RESOURCE_SOURCE`, `RESOURCE_PROFILE` | synthetic in simulation, live on Pi; normal | resource input |
| `RESOURCE_EMA_LAMBDA`, `RESOURCE_HYSTERESIS_PERCENT` | 0.5, 5 | CPU smoothing |
| `RELAY_GPIO_PIN`, `RELAY_ACTIVE_HIGH` | unset, 1 | relay output |
| `POWER_METER_INA219_ADDR` | unset | measured power for energy (else estimated) |
| `HW_WATCHDOG_ENABLED` | 0 | feed `/dev/watchdog` |
| `AGENTEDGE_LOG_LEVEL` | INFO | console log level |

## Project structure

```
agentedge/
├── main.py              # CLI: demo | loop | bench | experiment | hardware-check
├── config/              # settings, overridable by environment variables
├── sensors/             # simulator with failure injection, hardware drivers, thresholds
├── actuators/           # simulator and RPi.GPIO writer
├── agent/               # loop, planner, validation, executor, RAD, recovery, verifier
├── core/                # logger, resource monitor, watchdog, statistics, manifest
├── benchmark/           # AgentEdge-Bench v1.2
├── experiments/         # RQ1–RQ4 protocol
├── scripts/             # demos, Pi diagnostics, sensor calibration
└── tests/
```

---

## Team

Final-year major project, Department of Electronics & Communication Engineering,
Dayananda Sagar College of Engineering, Bengaluru. Roles are listed in [CONTRIBUTORS.md](CONTRIBUTORS.md).

## Background reading

- S. Yao et al., *ReAct: Synergizing reasoning and acting in language models*, ICLR 2023. [arXiv](https://arxiv.org/abs/2210.03629)
- P. Zhang et al., *TinyLlama: An open-source small language model*, 2024. [arXiv](https://arxiv.org/abs/2401.02385)
- X. Liu et al., *AgentBench: Evaluating LLMs as agents*, ICLR 2024. [arXiv](https://arxiv.org/abs/2308.03688)
- C. R. Banbury et al., *MLPerf Tiny benchmark*, 2021. [arXiv](https://arxiv.org/abs/2106.07597)

## Disclaimer

A research prototype. It is not a certified safety system and must not be the only protection on a
real machine: an independent de-energise-to-trip relay and an emergency stop are required.

## License

MIT. See [LICENSE](LICENSE).
