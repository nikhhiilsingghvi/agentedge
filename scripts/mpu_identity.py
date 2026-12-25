"""
scripts/mpu_identity.py — record the IMU identity evidence (§4.8)
=================================================================
Reads WHO_AM_I (register 0x75) N times and saves the distribution together
with the I²C address, so the report can state which part is fitted.
A genuine MPU-6050 answers 0x68; MPU-6500-family parts answer 0x70.

    python scripts/mpu_identity.py [--reads 100] [--addr 0x68]
Writes logs/hardware/mpu_identity_<timestamp>.json
"""
import argparse
import json
import os
import sys
import time
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import settings as cfg  # noqa: E402
from sensors.hardware_reader import KNOWN_IMU_IDS  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reads", type=int, default=100)
    ap.add_argument("--addr", type=lambda x: int(x, 0), default=cfg.MPU6050_ADDR)
    ap.add_argument("--bus", type=int, default=cfg.I2C_BUS)
    args = ap.parse_args()

    try:
        import smbus2
    except ImportError:
        print("smbus2 not installed — pip install smbus2")
        return 1

    counts: Counter = Counter()
    errors: Counter = Counter()
    with smbus2.SMBus(args.bus) as bus:
        for _ in range(args.reads):
            try:
                counts[bus.read_byte_data(args.addr, 0x75)] += 1
            except OSError as exc:
                errors[f"errno {exc.errno}"] += 1
            time.sleep(0.005)

    dist = {f"0x{k:02X}": v for k, v in sorted(counts.items())}
    mode = counts.most_common(1)[0][0] if counts else None
    result = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "bus": args.bus,
        "address": f"0x{args.addr:02X}",
        "reads": args.reads,
        "who_am_i_distribution": dist,
        "read_errors": dict(errors),
        "identified_as": KNOWN_IMU_IDS.get(mode, "unknown") if mode is not None else None,
        "consistent": len(counts) == 1 and not errors,
        "pi_model": open("/proc/device-tree/model").read().strip("\x00\n") if os.path.exists("/proc/device-tree/model") else None,
    }
    out_dir = os.path.join("logs", "hardware")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"mpu_identity_{time.strftime('%Y%m%d_%H%M%S')}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)

    print(json.dumps(result, indent=2))
    print(f"\nSaved: {path}")
    if mode is not None and mode != 0x68:
        print("NOTE: this is not a genuine MPU-6050. Describe it as an MPU-6500-family IMU "
              "in the report (register map and ±2 g sensitivity are the same).")
    return 0 if result["consistent"] else 2


if __name__ == "__main__":
    sys.exit(main())
