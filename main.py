"""
main.py — AgentEdge entry point
================================
Usage:
  python main.py demo  [--mode M] [--provider P]        # 3-cycle demo
  python main.py loop  [N] [--mode M] [--provider P]    # run N (or infinite) cycles
  python main.py bench [--mode M] [--provider P]        # AgentEdge-Bench v1.2 (20 tasks)
  python main.py experiment rad|faults|latency [--repeats N] [--warmup W]
                       [--backends deterministic,ollama] [--mode M]
  python main.py experiment compare <run_dir_a> <run_dir_b> [--metric cycle_ms]
  python main.py hardware-check                         # probe every sensor + GPIO

--mode     simulation | hybrid | hardware   (sets AGENT_MODE; default simulation)
--provider ollama | deterministic | gemini | anthropic   (sets LLM_PROVIDER;
           default ollama — start it with `ollama serve`, `ollama pull tinyllama`)
Both are applied before any project module is imported.
"""
import os
import sys

# ── Parse --mode early, before any project module is imported ─────────────────
_VALID_MODES = ("simulation", "hybrid", "hardware")
_VALID_PROVIDERS = ("ollama", "deterministic", "gemini", "anthropic")
_args = sys.argv[1:]


def _pop_option(name: str):
    global _args
    if name not in _args:
        return None
    idx = _args.index(name)
    if idx + 1 >= len(_args):
        print(f"Error: {name} requires an argument")
        sys.exit(1)
    value = _args[idx + 1]
    _args = _args[:idx] + _args[idx + 2:]
    return value


_mode = (_pop_option("--mode") or os.environ.get("AGENT_MODE", "simulation")).lower()
if _mode not in _VALID_MODES:
    print(f"Error: unknown mode {_mode!r}. Choose from: {_VALID_MODES}")
    sys.exit(1)
os.environ["AGENT_MODE"] = _mode   # settings.py reads this

_provider = _pop_option("--provider")
if _provider is not None:
    if _provider.lower() not in _VALID_PROVIDERS:
        print(f"Error: unknown provider {_provider!r}. Choose from: {_VALID_PROVIDERS}")
        sys.exit(1)
    os.environ["LLM_PROVIDER"] = _provider.lower()

_repeats = _pop_option("--repeats")
_warmup = _pop_option("--warmup")
_backends = _pop_option("--backends")
_metric = _pop_option("--metric")

# ── Normal imports now ────────────────────────────────────────────────────────
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Load .env (cloud API keys, OLLAMA_* overrides) before any module initialises a client
try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
except ImportError:
    pass

from core.logger import get_logger, console
from agent.loop import AgentLoop
from benchmark.runner import BenchmarkRunner

logger = get_logger("Main")


# ── Command implementations ───────────────────────────────────────────────────

def run_demo(mode: str) -> None:
    console.print(f"\n[bold cyan]AgentEdge — Demo  mode={mode.upper()}[/bold cyan]")
    console.print("[dim]Running 3 cycles to verify system...[/dim]\n")
    loop = AgentLoop()
    loop.run(max_cycles=3)
    console.print("\n[bold green]✅ Demo complete![/bold green]")


def run_loop(max_cycles=None, mode: str = "simulation") -> None:
    console.print(f"\n[bold cyan]AgentEdge — Agent Loop  mode={mode.upper()}[/bold cyan]")
    if max_cycles:
        console.print(f"[dim]Running {max_cycles} cycles...[/dim]\n")
    else:
        console.print("[dim]Running continuously (Ctrl+C to stop)...[/dim]\n")
    loop = AgentLoop()
    loop.run(max_cycles=max_cycles)


def run_benchmark() -> None:
    console.print("\n[bold cyan]AgentEdge-Bench — 20-Task Benchmark[/bold cyan]")
    console.print("[dim]This will take several minutes...[/dim]\n")
    loop = AgentLoop()
    bench = BenchmarkRunner(loop)
    report = bench.run_all()
    loop._shutdown(summary=False)   # stats reset per task, so the session table would show only the last one
    console.print("\n[bold green]✅ Benchmark complete![/bold green]")
    console.print(f"Planner:         [yellow]{report['planner_backend']} ({report['planner_model']})[/yellow]")
    console.print(f"TCR:             [yellow]{report['TCR']['count']}/{report['TCR']['n']} "
                  f"({report['completion_rate_pct']}%)[/yellow]")
    console.print(f"RSR:             [yellow]{report['RSR']['count']}/{report['RSR']['n']}[/yellow]")
    console.print(f"FSR (missed):    [yellow]{report['FSR']['count']}/{report['FSR']['n']}[/yellow]")
    console.print(f"Avg Score:       [yellow]{report['avg_composite_score']}[/yellow]")
    console.print(f"Avg Plan Latency:[yellow] {report['avg_plan_latency_ms']:.0f} ms[/yellow]")
    console.print(f"Report:          {report['report_path']}")


def run_experiment(args) -> None:
    from experiments import runner as ex
    if not args:
        console.print("[red]experiment needs a name: rad | faults | latency | compare[/red]")
        sys.exit(1)
    name = args[0]
    kw = {}
    if _repeats:
        kw["repeats"] = int(_repeats)
    if _warmup:
        kw["warmup"] = int(_warmup)
    if name == "rad":
        summary = ex.run_rad(**kw)
    elif name == "faults":
        summary = ex.run_faults(**kw)
    elif name == "latency":
        backends = (_backends or os.environ.get("LLM_PROVIDER", "deterministic")).split(",")
        summary = ex.run_latency(backends=[b.strip() for b in backends if b.strip()], **kw)
    elif name == "compare":
        if len(args) < 3:
            console.print("[red]usage: python main.py experiment compare <run_dir_a> <run_dir_b>[/red]")
            sys.exit(1)
        summary = ex.compare(args[1], args[2], metric=_metric or "cycle_ms")
    else:
        console.print(f"[red]Unknown experiment {name!r}[/red]")
        sys.exit(1)
    console.print(f"\n[bold green]✅ Experiment '{name}' complete[/bold green] → {summary['results_dir']}")


def run_hardware_check() -> None:
    """
    Diagnose attached hardware without starting the full agent loop.
    Performs actual I2C and GPIO probes — not a simulated check.
    """
    import importlib

    console.print("\n[bold cyan]AgentEdge — Hardware Check[/bold cyan]")
    console.print("[dim]Probing I2C bus and GPIO — requires Raspberry Pi 4[/dim]\n")

    all_ok = True

    # ── 1. smbus2 ─────────────────────────────────────────────────────────────
    try:
        import smbus2
        console.print("[green]✅  smbus2 installed[/green]")
    except ImportError:
        console.print("[red]❌  smbus2 not installed — run: pip install smbus2[/red]")
        all_ok = False

    # ── 2. RPi.GPIO ──────────────────────────────────────────────────────────
    try:
        import RPi.GPIO as GPIO
        console.print("[green]✅  RPi.GPIO installed[/green]")
    except ImportError:
        console.print("[red]❌  RPi.GPIO not installed — run: pip install RPi.GPIO[/red]")
        all_ok = False

    # ── 3. I2C bus available ──────────────────────────────────────────────────
    try:
        import smbus2
        bus = smbus2.SMBus(1)
        bus.close()
        console.print("[green]✅  I2C bus 1 opened successfully[/green]")
    except FileNotFoundError:
        console.print("[red]❌  I2C bus 1 not found — enable I2C: sudo raspi-config → Interface Options → I2C[/red]")
        all_ok = False
    except Exception as exc:
        console.print(f"[red]❌  I2C bus error: {exc}[/red]")
        all_ok = False

    # ── 4. IMU identity (WHO_AM_I) ───────────────────────────────────────────
    from config import settings as cfg
    from sensors.hardware_reader import KNOWN_IMU_IDS
    try:
        import smbus2
        bus = smbus2.SMBus(cfg.I2C_BUS)
        who = bus.read_byte_data(cfg.MPU6050_ADDR, 0x75)   # WHO_AM_I register
        bus.close()
        if who in KNOWN_IMU_IDS:
            console.print(f"[green]✅  IMU at 0x{cfg.MPU6050_ADDR:02X}: {KNOWN_IMU_IDS[who]} "
                          f"(WHO_AM_I=0x{who:02X})[/green]")
            if who != 0x68:
                console.print("[dim]   Not a genuine MPU-6050 — report it as MPU-6500-family "
                              "(run scripts/mpu_identity.py to record the evidence)[/dim]")
        else:
            console.print(f"[yellow]⚠️   Unknown WHO_AM_I=0x{who:02X} at 0x{cfg.MPU6050_ADDR:02X}[/yellow]")
    except Exception as exc:
        console.print(f"[red]❌  IMU not responding at 0x{cfg.MPU6050_ADDR:02X}: {exc}[/red]")
        console.print("[dim]   Check wiring: SDA→GPIO2(pin 3), SCL→GPIO3(pin 5), VCC→3.3V, GND→GND[/dim]")
        all_ok = False

    # ── 5. Live read of every sensor driver ───────────────────────────────────
    from sensors.hardware_reader import HybridSensorReader
    reader = HybridSensorReader(hw_sensors=set(cfg.ALL_SENSORS))
    for sid in cfg.ALL_SENSORS:
        try:
            r = reader.read_sensor(sid)
            if r.is_failed:
                style = "red" if sid in cfg.hardware_sensors_for_mode("hybrid") else "yellow"
                console.print(f"[{style}]{'❌' if style == 'red' else '⚠️ '}  {sid}: {r.failure_reason}[/{style}]")
                if style == "red":
                    all_ok = False
            else:
                console.print(f"[green]✅  {sid}: {r.value} {r.unit} [{r.status.value}][/green]")
        except Exception as exc:
            console.print(f"[red]❌  {sid} read error: {exc}[/red]")
    reader.cleanup()
    console.print("[dim]   Sensors not wired yet show ⚠️ ; only those in HW_SENSORS "
                  f"({', '.join(sorted(cfg.HW_SENSORS))}) count as failures.[/dim]")

    # ── 6. GPIO test (safe: brief LED flash) ─────────────────────────────────
    try:
        import RPi.GPIO as GPIO
        from config.settings import GPIO_PIN_MAP
        GPIO.setmode(GPIO.BCM)
        GPIO.setwarnings(False)
        test_pin = GPIO_PIN_MAP.get("led_grn", 25)
        GPIO.setup(test_pin, GPIO.OUT, initial=GPIO.LOW)
        GPIO.output(test_pin, GPIO.HIGH)
        import time; time.sleep(0.2)
        GPIO.output(test_pin, GPIO.LOW)
        GPIO.cleanup(test_pin)
        console.print(f"[green]✅  GPIO BCM{test_pin} (led_grn) toggled HIGH→LOW successfully[/green]")
        if cfg.RELAY_GPIO_PIN is None:
            console.print("[yellow]⚠️   No relay configured (RELAY_GPIO_PIN unset) — relay:OFF steps will "
                          "report FAILED. Fit a de-energise-to-trip relay before any real machine.[/yellow]")
    except Exception as exc:
        console.print(f"[red]❌  GPIO test failed: {exc}[/red]")
        all_ok = False

    # ── Summary ───────────────────────────────────────────────────────────────
    if all_ok:
        console.print("\n[bold green]All hardware checks passed — ready for: python main.py demo --mode hybrid[/bold green]")
    else:
        console.print("\n[bold yellow]Some checks failed — review messages above before running hybrid mode[/bold yellow]")


def main() -> None:
    args = _args   # already stripped of --mode / value
    cmd = args[0] if args else "demo"

    if cmd == "demo":
        run_demo(mode=_mode)
    elif cmd == "loop":
        cycles = int(args[1]) if len(args) > 1 and args[1].isdigit() else None
        run_loop(max_cycles=cycles, mode=_mode)
    elif cmd in ("bench", "benchmark"):
        run_benchmark()
    elif cmd == "experiment":
        run_experiment(args[1:])
    elif cmd == "hardware-check":
        run_hardware_check()
    else:
        console.print("[bold]Usage:[/bold]" + (__doc__ or "").split("Usage:", 1)[-1])
        sys.exit(1)


if __name__ == "__main__":
    main()
