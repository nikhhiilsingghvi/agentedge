"""
sensors/thresholds.py — one place that turns a sensor value into a status.

Status bands (config/settings.py):
    value <  NORMAL_MAX               → OK
    NORMAL_MAX ≤ value < CRITICAL     → WARN
    value ≥ CRITICAL                  → FAULT
Distance is inverted (a closer object is worse):
    distance <  DISTANCE_JAM_THRESHOLD      → FAULT
    distance <  DISTANCE_WARNING_THRESHOLD  → WARN

Earlier versions compared WARN against *_WARNING_MAX, which equals *_CRITICAL,
so WARN could never be produced. Every reader now uses classify_status().
"""
from config import settings as cfg


def _bands(sensor_id: str):
    return {
        "mpu6050": (cfg.VIBRATION_NORMAL_MAX, cfg.VIBRATION_CRITICAL),
        "dht22":   (cfg.TEMPERATURE_NORMAL_MAX, cfg.TEMPERATURE_CRITICAL),
        "ina219":  (cfg.CURRENT_NORMAL_MAX, cfg.CURRENT_CRITICAL),
        "mq135":   (cfg.GAS_NORMAL_MAX, cfg.GAS_CRITICAL),
    }.get(sensor_id)


def classify_status(sensor_id: str, value: float):
    """Return the SensorStatus for a valid (non-failed) reading."""
    from sensors.simulator import SensorStatus  # local import avoids a cycle

    if sensor_id == "hcsr04":
        if value < cfg.DISTANCE_JAM_THRESHOLD:
            return SensorStatus.FAULT
        if value < cfg.DISTANCE_WARNING_THRESHOLD:
            return SensorStatus.WARN
        return SensorStatus.OK

    bands = _bands(sensor_id)
    if bands is None:
        return SensorStatus.OK
    normal_max, critical = bands
    if value >= critical:
        return SensorStatus.FAULT
    if value >= normal_max:
        return SensorStatus.WARN
    return SensorStatus.OK
