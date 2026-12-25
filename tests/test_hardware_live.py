"""
tests/test_hardware_live.py — Real hardware integration tests (Option A)
=========================================================================
All tests in this file are decorated with @pytest.mark.hardware and are
AUTOMATICALLY SKIPPED unless:
  1. AGENT_MODE=hybrid or AGENT_MODE=hardware is set in the environment
  2. The hardware probe in conftest.py confirms MPU6050 (I2C) + GPIO are
     actually reachable on the Raspberry Pi.

To run these tests on the Pi:
    AGENT_MODE=hybrid pytest tests/test_hardware_live.py -v

To run everything except hardware tests (CI-safe):
    pytest tests/ -m "not hardware"

What these tests verify that the other 118 tests do NOT:
  - Real I2C reads from the physical MPU6050 at 0x68
  - Real GPIO writes to buzzer / LED pins via RPi.GPIO
  - Vibration readings that change with actual physical motion
  - AgentLoop in hybrid mode uses hardware path (not simulator)
  - BenchmarkRunner.probe_hardware() confirms real devices
"""
from __future__ import annotations

import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# All tests here require real hardware — conftest.py will skip them automatically
# when hardware is not reachable. No need to set AGENT_MODE here.

pytestmark = pytest.mark.hardware   # Apply marker to every test in this file


# ═════════════════════════════════════════════════════════════════════════════
# TestRealMPU6050 — live I2C reads from physical MPU6050
# ═════════════════════════════════════════════════════════════════════════════

class TestRealMPU6050:
    """
    Exercises the _MPU6050Driver against the actual MPU6050 chip.
    These tests FAIL if the sensor is not wired correctly.
    """

    def setup_method(self):
        import smbus2  # noqa: PLC0415
        from sensors.hardware_reader import _MPU6050Driver
        self.driver = _MPU6050Driver(bus_num=1, address=0x68)
        # Confirm the bus opens before running any test
        assert self.driver._ensure_open(), (
            f"MPU6050 failed to open: {self.driver._init_error}"
        )

    def teardown_method(self):
        self.driver.close()

    def test_who_am_i_register_returns_known_id(self):
        """
        WHO_AM_I (0x75) must return a known InvenSense ID: 0x68 for a genuine
        MPU-6050, 0x70 for the MPU-6500-family part fitted on the project board.
        This confirms real I2C communication with the chip.
        """
        from sensors.hardware_reader import KNOWN_IMU_IDS
        raw_val = self.driver._bus.read_byte_data(0x68, 0x75)
        assert raw_val in KNOWN_IMU_IDS, (
            f"WHO_AM_I returned 0x{raw_val:02X}, not a known IMU ID {list(map(hex, KNOWN_IMU_IDS))}. "
            "Check SDA→GPIO2 (pin 3), SCL→GPIO3 (pin 5), VCC→3.3V, GND→GND."
        )

    def test_live_vibration_reading_no_error(self):
        """
        read_vibration() against the real chip must return a value with no error.
        The board should be at rest — vibration magnitude should be < 1 g.
        """
        val, raw_data, error = self.driver.read_vibration()
        assert error is None, f"MPU6050 live read failed: {error}"
        assert isinstance(val, float), f"Expected float, got {type(val)}"
        assert raw_data.get("ax_g") is not None, "Missing ax_g in raw_data"

    def test_at_rest_vibration_below_warning_threshold(self):
        """
        On a stationary Pi, dynamic vibration magnitude should be well below
        the VIBRATION_WARNING_MAX=3.0g threshold.
        Takes 5 readings and checks the median.
        """
        from config.settings import VIBRATION_WARNING_MAX
        readings = []
        for _ in range(5):
            val, _, error = self.driver.read_vibration()
            if error is None:
                readings.append(val)
            time.sleep(0.05)

        assert len(readings) >= 3, (
            f"Too many I2C errors — only {len(readings)}/5 reads succeeded"
        )
        median_val = sorted(readings)[len(readings) // 2]
        assert median_val < VIBRATION_WARNING_MAX, (
            f"Stationary vibration {median_val:.3f}g exceeds WARNING threshold "
            f"{VIBRATION_WARNING_MAX}g — check mounting or calibration."
        )

    def test_calibration_runs_after_n_samples(self):
        """
        After _N_CALIBRATION_SAMPLES reads the driver must be calibrated
        and the z-bias must be close to 1.0 g (gravity on flat board).
        """
        from sensors.hardware_reader import _N_CALIBRATION_SAMPLES
        for _ in range(_N_CALIBRATION_SAMPLES + 2):
            self.driver.read_vibration()
            time.sleep(0.02)

        assert self.driver._calibrated is True, (
            f"Driver not calibrated after {_N_CALIBRATION_SAMPLES + 2} reads"
        )
        # z-bias should be close to 1.0 g on a flat board (allow ±0.2 g)
        assert abs(self.driver._bias_z - 1.0) < 0.3, (
            f"z-bias = {self.driver._bias_z:.3f}g — expected ~1.0g on flat board. "
            "Board may be tilted or sensor placement is non-standard."
        )

    def test_multiple_consecutive_reads_succeed(self):
        """
        10 consecutive reads must all succeed (no I2C bus errors).
        Validates stable I2C wiring.
        """
        errors = []
        for i in range(10):
            _, _, error = self.driver.read_vibration()
            if error:
                errors.append(f"read {i}: {error}")
            time.sleep(0.05)

        assert len(errors) == 0, (
            f"{len(errors)}/10 reads failed — unstable I2C bus:\n"
            + "\n".join(errors)
        )


# ═════════════════════════════════════════════════════════════════════════════
# TestRealHybridSensorReader — HybridSensorReader with AGENT_MODE=hybrid
# ═════════════════════════════════════════════════════════════════════════════

class TestRealHybridSensorReader:
    """
    Exercises HybridSensorReader in ACTUAL hybrid mode.
    Unlike TestHybridSensorReader in test_hardware.py which forces simulation,
    these tests verify the real hardware path is taken for MPU6050.
    """

    def setup_method(self):
        os.environ["AGENT_MODE"] = "hybrid"
        import importlib
        import config.settings as cs
        importlib.reload(cs)
        from sensors.hardware_reader import HybridSensorReader
        self.reader = HybridSensorReader()

    def teardown_method(self):
        self.reader.cleanup()
        os.environ["AGENT_MODE"] = "simulation"
        import importlib
        import config.settings as cs
        importlib.reload(cs)

    def test_vibration_reading_comes_from_hardware_not_simulator(self):
        """
        In hybrid mode, read_vibration() must NOT return a simulated value.
        The raw_data dict will contain 'ax_g' key (from real I2C) but NOT
        the 'simulated' key that SensorSimulator attaches.
        """
        from sensors.simulator import SensorStatus
        r = self.reader.read_vibration()
        # Must not be a simulator reading
        assert r.raw_data is None or "simulated" not in str(r.raw_data).lower(), (
            "Vibration reading came from simulator, not hardware. "
            "Check that AGENT_MODE=hybrid and smbus2 is installed."
        )
        assert not r.is_failed, (
            f"Hardware vibration read failed: {r.failure_reason}\n"
            "Check MPU6050 wiring: SDA→GPIO2, SCL→GPIO3, VCC→3.3V, GND→GND."
        )

    def test_read_all_has_hw_source_for_vibration(self):
        """read_all() dict must have exactly 5 sensors with vibration being non-failed."""
        readings = self.reader.read_all()
        assert set(readings.keys()) == {"mpu6050", "dht22", "ina219", "hcsr04", "mq135"}
        vib = readings["mpu6050"]
        assert not vib.is_failed, (
            f"MPU6050 hardware read failed in read_all(): {vib.failure_reason}"
        )
        assert vib.unit == "g"
        assert vib.value is not None and vib.value >= 0.0

    def test_forced_reading_overrides_hardware_value(self):
        """
        force_reading() must override even a real hardware read.
        This validates benchmark injection works in hybrid mode.
        """
        self.reader.force_reading("mpu6050", 3.9)
        r = self.reader.read_vibration()
        assert r.value == pytest.approx(3.9, abs=0.001), (
            f"Forced reading override failed — got {r.value}, expected 3.9"
        )
        self.reader.clear_forced_readings()

    def test_injected_failure_overrides_hardware(self):
        """
        simulate_sensor_failure() must return FAILED even if the real sensor is live.
        This is essential for benchmark Category D (sensor failure tests).
        """
        from sensors.simulator import SensorStatus
        self.reader.simulate_sensor_failure("mpu6050", "TIMEOUT")
        r = self.reader.read_vibration()
        assert r.status == SensorStatus.FAILED, (
            "Injected failure did not override hardware read — "
            "benchmark D-category tests will not work correctly."
        )
        self.reader.restore_sensor("mpu6050")


# ═════════════════════════════════════════════════════════════════════════════
# TestRealGPIOActuator — HardwareActuatorWriter with real RPi.GPIO
# ═════════════════════════════════════════════════════════════════════════════

class TestRealGPIOActuator:
    """
    Exercises HardwareActuatorWriter against actual GPIO pins.
    These tests PHYSICALLY turn on/off LEDs and the buzzer.
    Run only on Pi with correct wiring.
    """

    def setup_method(self):
        os.environ["AGENT_MODE"] = "hybrid"
        # Do NOT inject a stub — use the real RPi.GPIO
        import actuators.hardware_writer as hw
        hw._GPIO_INITIALIZED = False   # Force re-init with real GPIO
        from actuators.hardware_writer import HardwareActuatorWriter
        self.writer = HardwareActuatorWriter()
        assert not self.writer._init_error, (
            f"GPIO init failed: {self.writer._init_error}\n"
            "Check RPi.GPIO is installed (pip install RPi.GPIO) and running on Pi."
        )

    def teardown_method(self):
        self.writer.cleanup()
        os.environ["AGENT_MODE"] = "simulation"

    def test_led_red_on_writes_gpio_high(self):
        """
        led_red:ON must succeed and report state=ON.
        GPIO 24 should physically go HIGH (LED illuminates).
        """
        from actuators.simulator import ActuatorState
        result = self.writer.execute("led_red", "ON")
        assert result.success, f"led_red ON failed: {result.message}"
        assert result.state_after == ActuatorState.ON
        time.sleep(0.1)   # Visible confirmation window

    def test_led_red_off_writes_gpio_low(self):
        """led_red:OFF must succeed and report state=OFF. GPIO 24 goes LOW."""
        from actuators.simulator import ActuatorState
        self.writer.execute("led_red", "ON")
        time.sleep(0.05)
        result = self.writer.execute("led_red", "OFF")
        assert result.success, f"led_red OFF failed: {result.message}"
        assert result.state_after == ActuatorState.OFF

    def test_buzzer_on_then_off(self):
        """
        Buzzer ON then OFF — brief audible beep on physical hardware.
        Duration: 100 ms (GPIO 23).
        """
        from actuators.simulator import ActuatorState
        result_on = self.writer.execute("buzzer", "ON")
        assert result_on.success, f"buzzer ON failed: {result_on.message}"
        time.sleep(0.1)   # 100 ms beep
        result_off = self.writer.execute("buzzer", "OFF")
        assert result_off.success, f"buzzer OFF failed: {result_off.message}"
        assert result_off.state_after == ActuatorState.OFF

    def test_led_grn_on_command(self):
        """led_grn is the normal-operation indicator — must work in hybrid mode."""
        result = self.writer.execute("led_grn", "ON")
        assert result.success, f"led_grn ON failed: {result.message}"

    def test_led_yel_on_command(self):
        """led_yel is the warning indicator — must work in hybrid mode."""
        result = self.writer.execute("led_yel", "ON")
        assert result.success, f"led_yel ON failed: {result.message}"

    def test_relay_still_returns_failure(self):
        """relay is not wired — must return failure even on real hardware."""
        result = self.writer.execute("relay", "OFF")
        assert not result.success
        assert "relay" in result.message.lower()

    def test_state_map_reflects_actual_gpio_writes(self):
        """
        After turning led_red ON then OFF, the internal state map must reflect
        the true physical state (not a stale cached value).
        """
        from actuators.simulator import ActuatorState
        self.writer.execute("led_red", "ON")
        assert self.writer._states["led_red"] == ActuatorState.ON
        self.writer.execute("led_red", "OFF")
        assert self.writer._states["led_red"] == ActuatorState.OFF

    def test_cleanup_turns_all_outputs_off(self):
        """cleanup() must turn ALL GPIO outputs LOW and reflect OFF in state map."""
        from actuators.simulator import ActuatorState
        self.writer.execute("led_red", "ON")
        self.writer.execute("led_yel", "ON")
        self.writer.cleanup()
        for k, v in self.writer._states.items():
            assert v == ActuatorState.OFF, (
                f"{k} is {v} after cleanup — GPIO pin not properly set LOW"
            )

    def test_latency_is_within_acceptable_range_ms(self):
        """
        Real GPIO write latency should be < 10 ms on Pi 4.
        (Typical RPi.GPIO.output is ~0.1 ms)
        """
        result = self.writer.execute("led_grn", "ON")
        assert result.latency_ms < 10.0, (
            f"GPIO write took {result.latency_ms:.2f} ms — unexpectedly slow. "
            "Expected < 10 ms on Raspberry Pi 4."
        )
        self.writer.execute("led_grn", "OFF")


# ═════════════════════════════════════════════════════════════════════════════
# TestRealAgentLoopHybrid — AgentLoop in real hybrid mode
# ═════════════════════════════════════════════════════════════════════════════

class TestRealAgentLoopHybrid:
    """
    Runs a full agent cycle in hybrid mode — real MPU6050 + real GPIO.
    Validates the end-to-end path that the benchmark uses on the Pi.
    """

    def setup_method(self):
        os.environ["AGENT_MODE"] = "hybrid"
        import importlib
        import config.settings as cs
        importlib.reload(cs)
        import actuators.hardware_writer as hw
        hw._GPIO_INITIALIZED = False

    def teardown_method(self):
        os.environ["AGENT_MODE"] = "simulation"
        import importlib
        import config.settings as cs
        importlib.reload(cs)

    def test_hybrid_agent_cycle_uses_real_hardware_reader(self):
        """
        In hybrid mode, AgentLoop.sensor_sim must be a HybridSensorReader
        (not SensorSimulator), confirming real sensor path is wired up.
        """
        from agent.loop import AgentLoop
        from sensors.hardware_reader import HybridSensorReader
        loop = AgentLoop()
        assert isinstance(loop.sensor_sim, HybridSensorReader), (
            f"Expected HybridSensorReader, got {type(loop.sensor_sim).__name__}. "
            "AgentLoop is not using the hardware reader in hybrid mode."
        )
        loop._shutdown()

    def test_hybrid_agent_cycle_uses_real_gpio_writer(self):
        """
        In hybrid mode, AgentLoop.actuator_sim must be a HardwareActuatorWriter
        (not ActuatorSimulator), confirming real GPIO path is wired up.
        """
        from agent.loop import AgentLoop
        from actuators.hardware_writer import HardwareActuatorWriter
        loop = AgentLoop()
        assert isinstance(loop.actuator_sim, HardwareActuatorWriter), (
            f"Expected HardwareActuatorWriter, got {type(loop.actuator_sim).__name__}. "
            "AgentLoop is not using the GPIO writer in hybrid mode."
        )
        loop._shutdown()

    def test_single_cycle_with_real_hardware_completes(self):
        """
        Run one full PERCEIVE→PLAN→EXECUTE→VERIFY cycle with real sensors.
        The vibration reading must come from the physical MPU6050.
        """
        from agent.loop import AgentLoop
        loop = AgentLoop()
        try:
            record = loop.run_single_cycle()
            assert record.cycle_number == 1
            assert record.total_latency_ms > 0
            assert record.plan_severity in ("NORMAL", "WARNING", "FAULT", "CRITICAL")
            # Key assertion: sensor_statuses must include mpu6050 with a real status
            assert "mpu6050" in record.sensor_statuses, (
                "mpu6050 missing from cycle sensor_statuses — hardware perceive failed"
            )
        finally:
            loop._shutdown()


# ═════════════════════════════════════════════════════════════════════════════
# TestBenchmarkProbeHardware — probe_hardware() on real Pi
# ═════════════════════════════════════════════════════════════════════════════

class TestBenchmarkProbeHardware:
    """
    Validates BenchmarkRunner.probe_hardware() returns accurate results
    when tested on the actual Raspberry Pi.
    """

    def setup_method(self):
        os.environ["AGENT_MODE"] = "hybrid"
        import importlib
        import config.settings as cs
        importlib.reload(cs)

    def teardown_method(self):
        os.environ["AGENT_MODE"] = "simulation"
        import importlib
        import config.settings as cs
        importlib.reload(cs)

    def test_probe_reports_connected_in_hybrid_mode(self):
        """
        On a real Pi with MPU6050 wired correctly, probe_hardware()
        must report mpu6050=CONNECTED and gpio=AVAILABLE.
        """
        from benchmark.runner import BenchmarkRunner
        result = BenchmarkRunner.probe_hardware()
        assert result["mode"] == "hybrid"
        assert result["is_hw_mode"] is True
        assert result["mpu6050"] == "CONNECTED", (
            f"probe_hardware() reported MPU6050={result['mpu6050']}. "
            "Expected CONNECTED — check I2C wiring."
        )
        assert result["gpio"] == "AVAILABLE", (
            f"probe_hardware() reported GPIO={result['gpio']}. "
            "Check RPi.GPIO is installed."
        )

    def test_probe_benchmark_data_source_is_hybrid(self):
        """benchmark_data_source string must indicate real hardware, not simulation."""
        from benchmark.runner import BenchmarkRunner
        result = BenchmarkRunner.probe_hardware()
        assert "SIMULATION" not in result["benchmark_data_source"], (
            "benchmark_data_source shows SIMULATION even though AGENT_MODE=hybrid. "
            "Hardware probe reported: "
            + result["benchmark_data_source"]
        )
        assert "REAL" in result["benchmark_data_source"] or "HYBRID" in result["benchmark_data_source"]

