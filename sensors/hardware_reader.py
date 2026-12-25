"""
sensors/hardware_reader.py — AgentEdge hardware sensor drivers + hybrid reader
==============================================================================
HybridSensorReader is a drop-in replacement for SensorSimulator. Each sensor
is read either from physical hardware or from the simulator:

  AGENT_MODE=simulation → no hardware
  AGENT_MODE=hybrid     → sensors listed in HW_SENSORS (default: mpu6050)
  AGENT_MODE=hardware   → all five sensors

A hardware sensor that fails returns a FAILED reading with a classifiable
failure_reason (timeout / bad data / not found / bus error), so the
RecoveryProtocol handles real faults exactly like injected ones. It is NEVER
silently replaced by a simulated value — earlier versions did that, which hid
real I²C faults from the recovery protocol.

Drivers
-------
  _MPU6050Driver  I²C accelerometer (MPU-6050 or MPU-6500 family, identified
                  from WHO_AM_I). Burst-samples a window and reports three
                  vibration metrics: residual (Eq. 2), RMS (Eq. 4) and
                  high-pass-filtered RMS (Eq. 5). Also reads gyro and die
                  temperature.
  _INA219Driver   I²C bus voltage / shunt current.
  _DHT22Driver    single-wire temperature / humidity (adafruit-circuitpython-dht).
  _HCSR04Driver   GPIO trigger/echo ultrasonic distance.
  _MQ135Driver    analog gas sensor through an ADS1115 I²C ADC.

Every driver imports its library lazily so this module loads on any machine.

Vibration metric derivation
---------------------------
  1. Read X, Y, Z in g (±2 g range, 16 384 LSB/g — same for MPU-6050/6500).
  2. Optionally apply six-orientation calibration (offset/scale per axis).
  3. The first N_CALIBRATION_SAMPLES samples give the static bias b (Eqs. 3.6–3.7).
  4. Residual magnitude per sample (Eq. 3.8):
        r[k] = sqrt((ax−bx)² + (ay−by)² + (az−bz)²)
  5. Over a burst window of N samples:
        residual = mean(r[k])
        rms      = sqrt(mean(r[k]²))                               (Eq. 4)
        hp_rms   = RMS of |y[k]| with y[k] = α(y[k−1] + x[k] − x[k−1]),
                   α = 1/(1 + 2π·f_c·Δt), applied per axis          (Eq. 5)
  VIBRATION_METRIC selects which becomes the reading value; all three are
  logged in raw_data so they can be compared in Phase II.
"""
from __future__ import annotations

import errno
import json
import math
import os
import statistics
import time
from typing import Dict, Optional, Tuple

from config import settings as cfg
from sensors.simulator import (
    SENSOR_READ_METHOD,
    SensorReading,
    SensorSimulator,
    SensorStatus,
)
from sensors.thresholds import classify_status
from core.logger import get_logger

logger = get_logger("HardwareReader")

# ── MPU6050 register addresses ───────────────────────────────────────────────
_PWR_MGMT_1   = 0x6B   # Power management — write 0x00 to wake
_ACCEL_XOUT_H = 0x3B   # First of 6 accel bytes (XH, XL, YH, YL, ZH, ZL)
_TEMP_OUT_H   = 0x41
_GYRO_XOUT_H  = 0x43   # First of 6 gyro bytes
_ACCEL_FS_SEL = 0x1C   # Accel full-scale config register
_GYRO_FS_SEL  = 0x1B   # Gyro full-scale config register
_WHO_AM_I     = 0x75

# ±2 g full-scale → 16 384 LSB/g; ±250 °/s → 131 LSB/(°/s)
_ACCEL_SENSITIVITY = 16_384.0
_GYRO_SENSITIVITY = 131.0

# Number of samples to average for gravity bias calibration at startup
_N_CALIBRATION_SAMPLES = 30

# WHO_AM_I values of InvenSense parts with the same accelerometer register map.
# 0x70 is what the project's module returned (report §3, §4.3).
KNOWN_IMU_IDS: Dict[int, str] = {
    0x68: "MPU-6050/MPU-6000",
    0x70: "MPU-6500",
    0x71: "MPU-9250",
    0x73: "MPU-9255",
}


def _temp_formula(identity: Optional[str]):
    """Die-temperature conversion differs between the two families."""
    if identity and identity.startswith("MPU-6050"):
        return lambda raw: raw / 340.0 + 36.53          # MPU-6000/6050 register map
    return lambda raw: raw / 333.87 + 21.0              # MPU-6500 family register map


# ── Lazy library imports ─────────────────────────────────────────────────────
try:
    import smbus2 as _smbus2_mod
    _SMBUS_AVAILABLE = True
except ImportError:
    _SMBUS_AVAILABLE = False
    _smbus2_mod = None  # type: ignore

try:
    import RPi.GPIO as _GPIO
    _GPIO_AVAILABLE = True
except (ImportError, RuntimeError):
    _GPIO = None  # type: ignore
    _GPIO_AVAILABLE = False


def _make_failed(sensor_id: str, sensor_type: str, unit: str, reason: str) -> SensorReading:
    return SensorReading(
        sensor_id=sensor_id,
        sensor_type=sensor_type,
        value=None,
        unit=unit,
        status=SensorStatus.FAILED,
        timestamp=time.time(),
        raw_data={"source": "HW"},
        failure_reason=reason,
    )


def i2c_error_reason(device: str, exc: BaseException) -> str:
    """
    Turn an smbus2 OSError into a reason string RecoveryProtocol can classify.
      errno 110 (ETIMEDOUT)          → TIMEOUT
      errno 121 (EREMOTEIO) / 5 (EIO) → BUS_ERROR (NACK / bus fault)
      errno 2, 6, 19 (no device)     → DISCONNECT
    """
    err = getattr(exc, "errno", None)
    text = str(exc)
    if (err in (110, errno.ETIMEDOUT) or isinstance(exc, TimeoutError)
            or "timed out" in text.lower() or "timeout" in text.lower()):
        return f"{device} I2C timeout — no response ({text})"
    if err in (121, 5, getattr(errno, "EREMOTEIO", 121), errno.EIO):
        return f"{device} I2C bus error (NACK / remote I/O) — {text}"
    if err in (2, 6, 19, errno.ENOENT, errno.ENXIO, errno.ENODEV):
        return f"{device} not found — device disconnected ({text})"
    return f"{device} I2C read error: {text}"


# ═════════════════════════════════════════════════════════════════════════════
# MPU6050 / MPU-6500
# ═════════════════════════════════════════════════════════════════════════════

class _MPU6050Driver:
    """
    Low-level I2C driver for the MPU6050 (and MPU-6500-family parts).

    Opened lazily on first read — __init__ never raises even if the device is
    absent; the first read returns an error string instead.
    """

    def __init__(self, bus_num: int = 1, address: int = 0x68) -> None:
        self._bus_num = bus_num
        self._address = address
        self._bus: Optional[object] = None  # smbus2.SMBus instance
        self._initialized = False
        self._init_error: Optional[str] = None
        self._who_am_i: Optional[int] = None
        self._identity: Optional[str] = None

        # Gravity-bias calibration state
        self._bias_x: float = 0.0
        self._bias_y: float = 0.0
        self._bias_z: float = 1.0   # Assume gravity on Z axis before calibration
        self._calibrated = False
        self._cal_samples: list = []

        self._window = cfg.VIB_WINDOW_SAMPLES
        self._rate_hz = cfg.VIB_SAMPLE_RATE_HZ
        self._six_orient = self._load_six_orientation(cfg.MPU_CALIBRATION_FILE)

    # ── Identity / calibration file ─────────────────────────────────────────

    @staticmethod
    def _load_six_orientation(path: str) -> Optional[dict]:
        """Load offset/scale produced by scripts/mpu_six_orientation.py."""
        if not path or not os.path.exists(path):
            return None
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            offset = [float(v) for v in data["offset_g"]]
            scale = [float(v) for v in data["scale"]]
            if len(offset) != 3 or len(scale) != 3 or any(s == 0 for s in scale):
                raise ValueError("offset_g and scale must be 3 non-zero values")
            logger.info("[hw-mpu6050] Six-orientation calibration loaded from %s", path)
            return {"offset": offset, "scale": scale}
        except Exception as exc:  # noqa: BLE001
            logger.warning("[hw-mpu6050] Ignoring calibration file %s: %s", path, exc)
            return None

    @property
    def identity(self) -> Optional[str]:
        return getattr(self, "_identity", None)

    @property
    def who_am_i(self) -> Optional[int]:
        return getattr(self, "_who_am_i", None)

    def _identify(self) -> None:
        try:
            who = self._bus.read_byte_data(self._address, _WHO_AM_I)
        except OSError as exc:
            logger.warning("[hw-mpu6050] WHO_AM_I read failed: %s", exc)
            return
        self._who_am_i = who
        self._identity = KNOWN_IMU_IDS.get(who)
        if self._identity:
            logger.info("[hw-mpu6050] WHO_AM_I=0x%02X → %s", who, self._identity)
        else:
            logger.warning(
                "[hw-mpu6050] WHO_AM_I=0x%02X is not a known InvenSense ID — "
                "accelerometer scaling assumed to be 16384 LSB/g; verify the part.", who,
            )

    # ── Connection ──────────────────────────────────────────────────────────

    def _ensure_open(self) -> bool:
        """
        Open the I2C bus and wake the device.
        Returns True on success, False on failure (sets self._init_error).
        Safe to call repeatedly.
        """
        if self._initialized:
            return True
        if not _SMBUS_AVAILABLE:
            self._init_error = (
                "smbus2 not installed. "
                "On Pi: pip install smbus2  (inside virtualenv)"
            )
            return False
        try:
            self._bus = _smbus2_mod.SMBus(self._bus_num)
            self._bus.write_byte_data(self._address, _PWR_MGMT_1, 0x00)    # wake
            self._bus.write_byte_data(self._address, _ACCEL_FS_SEL, 0x00)  # ±2 g
            self._bus.write_byte_data(self._address, _GYRO_FS_SEL, 0x00)   # ±250 °/s
            time.sleep(0.1)   # Allow sensor to stabilise
            self._identify()
            self._initialized = True
            self._init_error = None
            logger.info(
                "[hw-mpu6050] Initialised on bus %d, address 0x%02X",
                self._bus_num, self._address,
            )
            return True
        except FileNotFoundError:
            self._init_error = (
                f"I2C bus {self._bus_num} not found. "
                "Enable I2C: sudo raspi-config → Interface Options → I2C"
            )
        except OSError as exc:
            self._init_error = (
                f"MPU6050 not found at 0x{self._address:02X} on bus "
                f"{self._bus_num}: {exc}. "
                "Check wiring: SDA→GPIO2 (pin 3), SCL→GPIO3 (pin 5), "
                "VCC→3.3 V, GND→GND."
            )
        return False

    def close(self) -> None:
        if self._bus is not None:
            try:
                self._bus.close()
            except Exception:  # noqa: BLE001
                pass
            self._bus = None
        self._initialized = False

    # ── Raw I2C reads ────────────────────────────────────────────────────────

    def _read_word_2c(self, reg: int) -> int:
        """Read a 16-bit signed two's-complement value from two consecutive registers."""
        high = self._bus.read_byte_data(self._address, reg)
        low  = self._bus.read_byte_data(self._address, reg + 1)
        val  = (high << 8) | low
        if val >= 0x8000:
            val -= 0x10000
        return val

    def _read_accel_raw(self) -> Tuple[float, float, float]:
        """Return (ax, ay, az) in g-units (±2 g full-scale), calibrated if available."""
        ax = self._read_word_2c(_ACCEL_XOUT_H    ) / _ACCEL_SENSITIVITY
        ay = self._read_word_2c(_ACCEL_XOUT_H + 2) / _ACCEL_SENSITIVITY
        az = self._read_word_2c(_ACCEL_XOUT_H + 4) / _ACCEL_SENSITIVITY
        cal = getattr(self, "_six_orient", None)
        if cal:
            ox, oy, oz = cal["offset"]
            sx, sy, sz = cal["scale"]
            ax, ay, az = (ax - ox) / sx, (ay - oy) / sy, (az - oz) / sz
        return ax, ay, az

    def _read_gyro_dps(self) -> Tuple[float, float, float]:
        gx = self._read_word_2c(_GYRO_XOUT_H    ) / _GYRO_SENSITIVITY
        gy = self._read_word_2c(_GYRO_XOUT_H + 2) / _GYRO_SENSITIVITY
        gz = self._read_word_2c(_GYRO_XOUT_H + 4) / _GYRO_SENSITIVITY
        return gx, gy, gz

    def _read_temp_c(self) -> float:
        return _temp_formula(self.identity)(self._read_word_2c(_TEMP_OUT_H))

    # ── Calibration ──────────────────────────────────────────────────────────

    def _update_calibration(self, ax: float, ay: float, az: float) -> None:
        """
        Accumulate samples and compute the mean bias once enough have been
        collected.  The sensor must be at rest during this phase.
        """
        self._cal_samples.append((ax, ay, az))
        if len(self._cal_samples) >= _N_CALIBRATION_SAMPLES:
            xs = [s[0] for s in self._cal_samples]
            ys = [s[1] for s in self._cal_samples]
            zs = [s[2] for s in self._cal_samples]
            self._bias_x = sum(xs) / len(xs)
            self._bias_y = sum(ys) / len(ys)
            self._bias_z = sum(zs) / len(zs)
            self._calibrated = True
            logger.info(
                "[hw-mpu6050] Gravity bias calibrated: bx=%.4f by=%.4f bz=%.4f g",
                self._bias_x, self._bias_y, self._bias_z,
            )

    def recalibrate(self) -> None:
        """Discard the bias and collect a new one (board must be at rest)."""
        self._calibrated = False
        self._cal_samples = []

    # ── Metrics ──────────────────────────────────────────────────────────────

    @staticmethod
    def window_metrics(samples, bias, dt_s: float, fc_hz: float) -> dict:
        """
        Compute residual (Eq. 2), RMS (Eq. 4) and high-pass RMS (Eq. 5) for a
        list of (ax, ay, az) samples in g.
        """
        bx, by, bz = bias
        residuals = [
            math.sqrt((ax - bx) ** 2 + (ay - by) ** 2 + (az - bz) ** 2)
            for ax, ay, az in samples
        ]
        n = len(residuals)
        residual = sum(residuals) / n
        rms = math.sqrt(sum(r * r for r in residuals) / n)

        alpha = 1.0 / (1.0 + 2.0 * math.pi * fc_hz * dt_s) if dt_s > 0 else 1.0
        y = [0.0, 0.0, 0.0]
        prev = samples[0]
        hp_sq = []
        for i, cur in enumerate(samples):
            if i > 0:
                y = [alpha * (y[a] + cur[a] - prev[a]) for a in range(3)]
            hp_sq.append(y[0] ** 2 + y[1] ** 2 + y[2] ** 2)
            prev = cur
        hp_rms = math.sqrt(sum(hp_sq) / n)

        return {
            "residual_g": residual,
            "rms_g": rms,
            "hp_rms_g": hp_rms,
            "peak_g": max(residuals),
            "alpha": alpha,
        }

    # ── Public read ──────────────────────────────────────────────────────────

    def read_vibration(self) -> Tuple[float, dict, Optional[str]]:
        """
        Returns (vibration_g, raw_data_dict, error_string_or_None).

        Takes a burst of VIB_WINDOW_SAMPLES samples at VIB_SAMPLE_RATE_HZ and
        returns the metric selected by VIBRATION_METRIC.
        """
        if not self._ensure_open():
            return 0.0, {}, self._init_error

        window = max(1, int(getattr(self, "_window", cfg.VIB_WINDOW_SAMPLES)))
        rate = float(getattr(self, "_rate_hz", cfg.VIB_SAMPLE_RATE_HZ)) or 200.0
        period = 1.0 / rate

        try:
            samples = []
            t_start = time.perf_counter()
            for i in range(window):
                ax, ay, az = self._read_accel_raw()
                if not self._calibrated:
                    self._update_calibration(ax, ay, az)
                samples.append((ax, ay, az))
                if i < window - 1:
                    time.sleep(period)
            elapsed = time.perf_counter() - t_start
            dt = elapsed / (window - 1) if window > 1 else period

            gyro = None
            temp_c = None
            try:
                gyro = self._read_gyro_dps()
                temp_c = self._read_temp_c()
            except OSError:
                pass   # auxiliary channels — the accel window is what matters
            except (TypeError, AttributeError):
                pass   # mocked buses in tests may not provide these registers

        except OSError as exc:
            # Re-attempt open next time
            self._initialized = False
            return 0.0, {}, i2c_error_reason("MPU6050", exc)

        bias = (self._bias_x, self._bias_y, self._bias_z)
        metrics = self.window_metrics(samples, bias, dt, cfg.VIB_HPF_CUTOFF_HZ)
        metric_key = {
            "residual": "residual_g", "rms": "rms_g", "hp_rms": "hp_rms_g",
        }.get(cfg.VIBRATION_METRIC, "residual_g")
        value = round(metrics[metric_key], 4)

        ax, ay, az = samples[-1]
        raw_data = {
            "source": "HW",
            "ax_g": round(ax, 4),
            "ay_g": round(ay, 4),
            "az_g": round(az, 4),
            "bias_calibrated": self._calibrated,
            "bias_x": round(self._bias_x, 4),
            "bias_y": round(self._bias_y, 4),
            "bias_z": round(self._bias_z, 4),
            "dynamic_magnitude_g": round(metrics["residual_g"], 4),
            "residual_g": round(metrics["residual_g"], 4),
            "rms_g": round(metrics["rms_g"], 4),
            "hp_rms_g": round(metrics["hp_rms_g"], 4),
            "peak_g": round(metrics["peak_g"], 4),
            "metric": cfg.VIBRATION_METRIC,
            "window_samples": window,
            "sample_interval_ms": round(dt * 1000, 3),
            "hpf_cutoff_hz": cfg.VIB_HPF_CUTOFF_HZ,
            "who_am_i": f"0x{self.who_am_i:02X}" if self.who_am_i is not None else None,
            "identity": self.identity,
            "six_orientation_calibrated": bool(getattr(self, "_six_orient", None)),
        }
        if gyro is not None:
            raw_data.update({
                "gx_dps": round(gyro[0], 3), "gy_dps": round(gyro[1], 3), "gz_dps": round(gyro[2], 3),
            })
        if temp_c is not None:
            raw_data["die_temp_c"] = round(temp_c, 2)
        return value, raw_data, None


# ═════════════════════════════════════════════════════════════════════════════
# INA219 — bus voltage and shunt current
# ═════════════════════════════════════════════════════════════════════════════

class _INA219Driver:
    """
    TI INA219 over I²C. Current is computed directly from the shunt voltage
    (I = V_shunt / R_shunt), so the calibration register is not needed.
      Shunt voltage register 0x01: signed, LSB = 10 µV
      Bus voltage register 0x02:   bits 15..3, LSB = 4 mV; bit 0 = overflow
    """
    _REG_CONFIG = 0x00
    _REG_SHUNT  = 0x01
    _REG_BUS    = 0x02
    _CONFIG     = 0x399F   # 32 V range, ±320 mV PGA, 12-bit, continuous

    def __init__(self, bus_num: int, address: int, shunt_ohms: float, name: str = "INA219") -> None:
        self._bus_num = bus_num
        self._address = address
        self._shunt_ohms = shunt_ohms
        self._name = name
        self._bus = None
        self._initialized = False
        self._init_error: Optional[str] = None

    def _ensure_open(self) -> bool:
        if self._initialized:
            return True
        if not _SMBUS_AVAILABLE:
            self._init_error = f"{self._name}: smbus2 not installed (pip install smbus2)"
            return False
        try:
            self._bus = _smbus2_mod.SMBus(self._bus_num)
            self._bus.write_i2c_block_data(
                self._address, self._REG_CONFIG,
                [(self._CONFIG >> 8) & 0xFF, self._CONFIG & 0xFF],
            )
            self._initialized = True
            self._init_error = None
            logger.info("[hw-ina219] %s initialised at 0x%02X", self._name, self._address)
            return True
        except FileNotFoundError:
            self._init_error = f"{self._name}: I2C bus {self._bus_num} not found — enable I2C"
        except OSError as exc:
            self._init_error = (
                f"{self._name} not found at address 0x{self._address:02X} — "
                f"disconnect or wiring fault ({exc})"
            )
        return False

    def _read_u16(self, reg: int) -> int:
        hi, lo = self._bus.read_i2c_block_data(self._address, reg, 2)
        return (hi << 8) | lo

    def read(self) -> Tuple[Optional[dict], Optional[str]]:
        """Returns ({current_a, bus_v, shunt_mv, power_w}, None) or (None, error)."""
        if not self._ensure_open():
            return None, self._init_error
        try:
            shunt_raw = self._read_u16(self._REG_SHUNT)
            if shunt_raw >= 0x8000:
                shunt_raw -= 0x10000
            bus_raw = self._read_u16(self._REG_BUS)
        except OSError as exc:
            self._initialized = False
            return None, i2c_error_reason(self._name, exc)

        if bus_raw & 0x0001:
            return None, f"{self._name} math overflow — out of range, bad data"
        shunt_v = shunt_raw * 10e-6
        bus_v = (bus_raw >> 3) * 0.004
        current_a = shunt_v / self._shunt_ohms
        return {
            "current_a": current_a,
            "bus_v": bus_v,
            "shunt_mv": shunt_v * 1000.0,
            "power_w": bus_v * current_a,
        }, None

    def close(self) -> None:
        if self._bus is not None:
            try:
                self._bus.close()
            except Exception:  # noqa: BLE001
                pass
        self._bus = None
        self._initialized = False


# ═════════════════════════════════════════════════════════════════════════════
# DHT22 — temperature / humidity
# ═════════════════════════════════════════════════════════════════════════════

class _DHT22Driver:
    """
    DHT22 through adafruit-circuitpython-dht (bit-banged timing in Python is
    unreliable on Linux). The sensor must not be polled faster than every
    2 s; within that interval the last good reading is returned.
    """
    _MIN_INTERVAL_S = 2.0

    def __init__(self, gpio_pin: int) -> None:
        self._pin = gpio_pin
        self._device = None
        self._init_error: Optional[str] = None
        self._last: Optional[Tuple[float, float, float]] = None   # (t, temp, hum)

    def _ensure_open(self) -> bool:
        if self._device is not None:
            return True
        try:
            import adafruit_dht  # type: ignore
            import board  # type: ignore
        except (ImportError, NotImplementedError, RuntimeError) as exc:
            self._init_error = (
                "DHT22 library not available — pip install adafruit-circuitpython-dht "
                f"and sudo apt install libgpiod2 ({exc})"
            )
            return False
        try:
            pin = getattr(board, f"D{self._pin}")
            self._device = adafruit_dht.DHT22(pin, use_pulseio=False)
            return True
        except Exception as exc:  # noqa: BLE001
            self._init_error = f"DHT22 not found on GPIO{self._pin} — {exc}"
            return False

    def read(self) -> Tuple[Optional[dict], Optional[str]]:
        now = time.time()
        if self._last and now - self._last[0] < self._MIN_INTERVAL_S:
            return {"temperature_c": self._last[1], "humidity_pct": self._last[2], "cached": True}, None
        if not self._ensure_open():
            return None, self._init_error
        try:
            temp = self._device.temperature
            hum = self._device.humidity
        except RuntimeError as exc:
            msg = str(exc).lower()
            if "checksum" in msg:
                return None, f"DHT22 checksum error — bad data ({exc})"
            if "not found" in msg:
                return None, f"DHT22 sensor not found — disconnect ({exc})"
            return None, f"DHT22 timeout — no response ({exc})"
        except OSError as exc:
            return None, f"DHT22 bus error — {exc}"
        if temp is None or hum is None:
            return None, "DHT22 timeout — no response (empty reading)"
        if not (-40.0 <= temp <= 80.0) or not (0.0 <= hum <= 100.0):
            return None, f"DHT22 out of range — bad data (T={temp}, RH={hum})"
        self._last = (now, float(temp), float(hum))
        return {"temperature_c": float(temp), "humidity_pct": float(hum), "cached": False}, None

    def close(self) -> None:
        if self._device is not None:
            try:
                self._device.exit()
            except Exception:  # noqa: BLE001
                pass
        self._device = None


# ═════════════════════════════════════════════════════════════════════════════
# HC-SR04 — ultrasonic distance
# ═════════════════════════════════════════════════════════════════════════════

class _HCSR04Driver:
    """
    10 µs trigger pulse, then time the echo pulse: d = t_echo · 34300 / 2 cm.
    The ECHO pin outputs 5 V — it MUST go through a divider before the Pi.
    Takes the median of three pings to reject single bad echoes.
    """
    _ECHO_TIMEOUT_S = 0.03     # ≈ 5 m round trip
    _MIN_CM, _MAX_CM = 2.0, 400.0
    _PINGS = 3

    def __init__(self, trig_pin: int, echo_pin: int) -> None:
        self._trig = trig_pin
        self._echo = echo_pin
        self._ready = False
        self._init_error: Optional[str] = None

    def _ensure_open(self) -> bool:
        if self._ready:
            return True
        if not _GPIO_AVAILABLE:
            self._init_error = "HC-SR04: RPi.GPIO not available (pip install RPi.GPIO)"
            return False
        try:
            _GPIO.setmode(_GPIO.BCM)
            _GPIO.setwarnings(False)
            _GPIO.setup(self._trig, _GPIO.OUT, initial=_GPIO.LOW)
            _GPIO.setup(self._echo, _GPIO.IN)
            time.sleep(0.05)
            self._ready = True
            return True
        except Exception as exc:  # noqa: BLE001
            self._init_error = f"HC-SR04 GPIO setup failed — bus error ({exc})"
            return False

    def _ping(self) -> Tuple[Optional[float], Optional[str]]:
        _GPIO.output(self._trig, _GPIO.HIGH)
        time.sleep(10e-6)
        _GPIO.output(self._trig, _GPIO.LOW)

        t0 = time.perf_counter()
        while _GPIO.input(self._echo) == 0:
            if time.perf_counter() - t0 > self._ECHO_TIMEOUT_S:
                return None, "HC-SR04 timeout — no echo pulse received"
        start = time.perf_counter()
        while _GPIO.input(self._echo) == 1:
            if time.perf_counter() - start > self._ECHO_TIMEOUT_S:
                return None, "HC-SR04 timeout — echo stuck high (no response)"
        duration = time.perf_counter() - start
        return duration * 34300.0 / 2.0, None

    def read(self) -> Tuple[Optional[dict], Optional[str]]:
        if not self._ensure_open():
            return None, self._init_error
        distances, last_err = [], None
        for i in range(self._PINGS):
            try:
                d, err = self._ping()
            except Exception as exc:  # noqa: BLE001
                d, err = None, f"HC-SR04 bus error — {exc}"
            if d is not None:
                distances.append(d)
            else:
                last_err = err
            if i < self._PINGS - 1:
                time.sleep(0.06)    # datasheet: ≥ 60 ms between measurements
        if not distances:
            return None, last_err or "HC-SR04 timeout — no echo"
        dist = statistics.median(distances)
        if not (self._MIN_CM <= dist <= self._MAX_CM):
            return None, f"HC-SR04 out of range — bad data ({dist:.1f} cm)"
        return {"distance_cm": dist, "pings": len(distances)}, None

    def close(self) -> None:
        self._ready = False   # GPIO.cleanup() is done once by the actuator writer


# ═════════════════════════════════════════════════════════════════════════════
# MQ-135 through ADS1115
# ═════════════════════════════════════════════════════════════════════════════

class _MQ135Driver:
    """
    MQ-135 analog output read by an ADS1115 (single-shot, ±4.096 V, 128 SPS).

      V_out = V_adc · divider_ratio
      R_s   = R_L · (V_c − V_out) / V_out
      ppm   = 116.6020682 · (R_s / R_0)^−2.769034857   (CO₂-equivalent curve)

    R_0 must be measured in clean air (scripts/mq135_calibrate.py). Until then
    the ppm value is uncalibrated and flagged so in raw_data. The heater needs
    a long burn-in (24–48 h) before readings are meaningful.
    If the module runs from 5 V and the ADS1115 from 3.3 V, the analog output
    must be divided down (set MQ135_DIVIDER_RATIO accordingly).
    """
    _REG_CONV = 0x00
    _REG_CONF = 0x01
    _FS_V = 4.096
    _A, _B = 116.6020682, -2.769034857

    def __init__(self) -> None:
        self._bus = None
        self._initialized = False
        self._init_error: Optional[str] = None

    @staticmethod
    def config_word(channel: int) -> int:
        return (
            0x8000                      # OS: start single conversion
            | ((4 + channel) << 12)     # MUX: AINx vs GND
            | (0b001 << 9)              # PGA: ±4.096 V
            | 0x0100                    # MODE: single-shot
            | (0b100 << 5)              # DR: 128 SPS
            | 0x0003                    # comparator disabled
        )

    @classmethod
    def ppm_from_voltage(cls, v_out: float, supply_v: float, load_kohm: float, r0_kohm: float):
        rs = load_kohm * (supply_v - v_out) / v_out
        return cls._A * (rs / r0_kohm) ** cls._B, rs

    def _ensure_open(self) -> bool:
        if self._initialized:
            return True
        if not _SMBUS_AVAILABLE:
            self._init_error = "MQ-135/ADS1115: smbus2 not installed (pip install smbus2)"
            return False
        try:
            self._bus = _smbus2_mod.SMBus(cfg.I2C_BUS)
            self._initialized = True
            return True
        except FileNotFoundError:
            self._init_error = f"ADS1115: I2C bus {cfg.I2C_BUS} not found — enable I2C"
        except OSError as exc:
            self._init_error = f"ADS1115 bus error — {exc}"
        return False

    def read(self) -> Tuple[Optional[dict], Optional[str]]:
        if not self._ensure_open():
            return None, self._init_error
        conf = self.config_word(cfg.MQ135_ADC_CHANNEL)
        try:
            self._bus.write_i2c_block_data(cfg.ADS1115_ADDR, self._REG_CONF, [conf >> 8, conf & 0xFF])
            time.sleep(0.01)     # 128 SPS → 7.8 ms conversion
            hi, lo = self._bus.read_i2c_block_data(cfg.ADS1115_ADDR, self._REG_CONV, 2)
        except OSError as exc:
            self._initialized = False
            return None, i2c_error_reason("MQ-135 ADS1115", exc)
        raw = (hi << 8) | lo
        if raw >= 0x8000:
            raw -= 0x10000
        v_adc = raw * self._FS_V / 32768.0
        v_out = v_adc * cfg.MQ135_DIVIDER_RATIO
        if v_out <= 0.02:
            return None, f"MQ-135 ADC out of range — bad data (V={v_out:.3f} V; check heater/wiring)"
        if v_out >= cfg.MQ135_SUPPLY_V - 0.02:
            return None, f"MQ-135 ADC out of range — bad data (V={v_out:.3f} V saturated)"
        ppm, rs = self.ppm_from_voltage(v_out, cfg.MQ135_SUPPLY_V, cfg.MQ135_LOAD_KOHM, cfg.MQ135_R0_KOHM)
        return {
            "ppm": ppm, "adc_raw": raw, "v_adc": v_adc, "v_out": v_out,
            "rs_kohm": rs, "r0_kohm": cfg.MQ135_R0_KOHM,
            "calibrated": "MQ135_R0_KOHM" in os.environ,
        }, None

    def close(self) -> None:
        if self._bus is not None:
            try:
                self._bus.close()
            except Exception:  # noqa: BLE001
                pass
        self._bus = None
        self._initialized = False


# ── Module-level MPU singleton — one driver per process ──────────────────────
_mpu6050 = _MPU6050Driver(
    bus_num=cfg.MPU6050_I2C_BUS,
    address=cfg.MPU6050_ADDR,
)

_SENSOR_META = {
    "mpu6050": ("vibration",   "g"),
    "dht22":   ("temperature", "Celsius"),
    "ina219":  ("current",     "Amps"),
    "hcsr04":  ("distance",    "cm"),
    "mq135":   ("gas",         "ppm"),
}


# ═════════════════════════════════════════════════════════════════════════════
# HybridSensorReader
# ═════════════════════════════════════════════════════════════════════════════

class HybridSensorReader:
    """
    Drop-in replacement for SensorSimulator in hybrid/hardware mode.

    Same public API as SensorSimulator:
      read_all() / read_vibration() / read_temperature() / read_current() /
      read_distance() / read_gas() / read_sensor(id)
      force_reading() / clear_forced_readings()
      simulate_sensor_failure() / restore_sensor() / reset_state()
      inject_recovery() / set_deterministic() / machine_state
    """

    def __init__(self, hw_sensors=None, deterministic: bool = False) -> None:
        self._sim = SensorSimulator(deterministic=deterministic)
        self._hw = frozenset(
            hw_sensors if hw_sensors is not None
            else cfg.hardware_sensors_for_mode(cfg.AGENT_MODE)
        )
        self._forced: dict = {}
        self._drivers: dict = {}

        hw = ", ".join(sorted(self._hw)) or "none"
        sim = ", ".join(s for s in cfg.ALL_SENSORS if s not in self._hw) or "none"
        logger.info("[hybrid-reader] Started — [HW]: %s | [SIM]: %s", hw, sim)

    @property
    def hardware_sensors(self) -> frozenset:
        return self._hw

    # ── Benchmark / experiment interface ─────────────────────────────────────

    def force_reading(self, sensor_id: str, value: float) -> None:
        self._forced[sensor_id] = value
        self._sim.force_reading(sensor_id, value)

    def clear_forced_readings(self) -> None:
        self._forced.clear()
        self._sim.clear_forced_readings()

    def simulate_sensor_failure(self, sensor_id: str, failure_type: str = "TIMEOUT",
                                fail_reads: Optional[int] = None) -> None:
        self._sim.simulate_sensor_failure(sensor_id, failure_type, fail_reads=fail_reads)

    def restore_sensor(self, sensor_id: str) -> None:
        self._sim.restore_sensor(sensor_id)

    def reset_state(self) -> None:
        self._forced.clear()
        self._sim.reset_state()

    def set_deterministic(self, enabled: bool, seed: Optional[int] = None) -> None:
        self._sim.set_deterministic(enabled, seed)

    def inject_recovery(self) -> None:
        self._sim.inject_recovery()

    @property
    def machine_state(self) -> str:
        return self._sim.machine_state

    # ── Hardware reads ───────────────────────────────────────────────────────

    def _driver(self, sensor_id: str):
        if sensor_id == "mpu6050":
            return _mpu6050
        if sensor_id not in self._drivers:
            self._drivers[sensor_id] = {
                "ina219": lambda: _INA219Driver(cfg.I2C_BUS, cfg.INA219_ADDR, cfg.INA219_SHUNT_OHMS),
                "dht22":  lambda: _DHT22Driver(cfg.DHT22_GPIO_PIN),
                "hcsr04": lambda: _HCSR04Driver(cfg.HCSR04_TRIG_PIN, cfg.HCSR04_ECHO_PIN),
                "mq135":  _MQ135Driver,
            }[sensor_id]()
        return self._drivers[sensor_id]

    def _read_hw(self, sensor_id: str) -> SensorReading:
        sensor_type, unit = _SENSOR_META[sensor_id]
        driver = self._driver(sensor_id)

        if sensor_id == "mpu6050":
            val, raw, err = driver.read_vibration()
            if err:
                logger.warning("[hw-mpu6050] Read failed: %s", err)
                return _make_failed(sensor_id, sensor_type, unit, err)
        else:
            data, err = driver.read()
            if err:
                logger.warning("[hw-%s] Read failed: %s", sensor_id, err)
                return _make_failed(sensor_id, sensor_type, unit, err)
            raw = {"source": "HW", **{k: (round(v, 4) if isinstance(v, float) else v)
                                      for k, v in data.items()}}
            val = {
                "dht22":  data.get("temperature_c"),
                "ina219": data.get("current_a"),
                "hcsr04": data.get("distance_cm"),
                "mq135":  data.get("ppm"),
            }[sensor_id]
            val = round(float(val), 4)

        status = classify_status(sensor_id, val)
        logger.debug("[hw-%s] [HW] %s=%.4f %s status=%s", sensor_id, sensor_type, val, unit, status.value)
        return SensorReading(
            sensor_id=sensor_id, sensor_type=sensor_type,
            value=val, unit=unit, status=status,
            timestamp=time.time(), raw_data=raw,
        )

    def read_sensor(self, sensor_id: str) -> SensorReading:
        # 1. Injected failure (benchmark / fault injection) — same for HW and SIM
        reason = self._sim.injected_failure_reason(sensor_id)
        if reason:
            sensor_type, unit = _SENSOR_META[sensor_id]
            reading = _make_failed(sensor_id, sensor_type, unit, reason)
            reading.raw_data = {"source": "INJECTED"}
            return reading
        # 2. Forced value or simulated sensor
        if sensor_id in self._forced or sensor_id not in self._hw:
            reading = self._sim.read_sensor(sensor_id)
            reading.raw_data = {**(reading.raw_data or {}),
                                "source": "FORCED" if sensor_id in self._forced else "SIM"}
            return reading
        # 3. Physical sensor
        return self._read_hw(sensor_id)

    def read_vibration(self) -> SensorReading:
        return self.read_sensor("mpu6050")

    def read_temperature(self) -> SensorReading:
        return self.read_sensor("dht22")

    def read_current(self) -> SensorReading:
        return self.read_sensor("ina219")

    def read_distance(self) -> SensorReading:
        return self.read_sensor("hcsr04")

    def read_gas(self) -> SensorReading:
        return self.read_sensor("mq135")

    def read_all(self) -> Dict[str, SensorReading]:
        return {sid: self.read_sensor(sid) for sid in SENSOR_READ_METHOD}

    def cleanup(self) -> None:
        """Release I2C/GPIO resources cleanly."""
        _mpu6050.close()
        for drv in self._drivers.values():
            try:
                drv.close()
            except Exception:  # noqa: BLE001
                pass
        logger.info("[hybrid-reader] Hardware resources released")


# ── Legacy alias — do not use in new code ─────────────────────────────────────
HardwareSensorReader = HybridSensorReader
