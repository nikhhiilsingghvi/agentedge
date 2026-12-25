"""
scripts/mpu_six_orientation.py — six-orientation accelerometer calibration (§4.8)
=================================================================================
Place the board still in six orientations (each axis pointing up, then down).
For each axis:  offset = (a_up + a_down) / 2,   scale = (a_up − a_down) / 2
The driver then reports  a_cal = (a_raw − offset) / scale.

    python scripts/mpu_six_orientation.py [--samples 400]
Writes config/mpu_calibration.json (path from MPU_CALIBRATION_FILE), which
sensors/hardware_reader.py loads automatically, and a copy of the raw
measurements in logs/hardware/.
"""
import argparse
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import settings as cfg  # noqa: E402

POSES = [
    ("+X", 0, +1, "X axis pointing UP (board standing on its edge)"),
    ("-X", 0, -1, "X axis pointing DOWN"),
    ("+Y", 1, +1, "Y axis pointing UP"),
    ("-Y", 1, -1, "Y axis pointing DOWN"),
    ("+Z", 2, +1, "board flat, component side UP"),
    ("-Z", 2, -1, "board flat, component side DOWN"),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=400)
    ap.add_argument("--out", default=cfg.MPU_CALIBRATION_FILE)
    args = ap.parse_args()

    from sensors.hardware_reader import _MPU6050Driver
    drv = _MPU6050Driver(cfg.I2C_BUS, cfg.MPU6050_ADDR)
    drv._six_orient = None              # measure raw, uncalibrated values
    if not drv._ensure_open():
        print(f"Cannot open IMU: {drv._init_error}")
        return 1
    print(f"IMU: {drv.identity or 'unknown'}")

    readings = {}
    for name, axis, sign, hint in POSES:
        input(f"\n[{name}] Place the board with {hint}. Keep it still and press Enter...")
        time.sleep(0.5)
        vals = []
        for _ in range(args.samples):
            vals.append(drv._read_accel_raw()[axis])
            time.sleep(1.0 / cfg.VIB_SAMPLE_RATE_HZ)
        mean = statistics.fmean(vals)
        sd = statistics.pstdev(vals)
        readings[name] = {"mean_g": mean, "std_g": sd}
        print(f"  mean {mean:+.4f} g   std {sd:.4f} g")
        if abs(abs(mean) - 1.0) > 0.25 or (mean > 0) != (sign > 0):
            print("  ⚠️  Expected about {:+.0f} g on this axis — check the orientation and repeat.".format(sign))

    offset, scale = [], []
    for axis_name in ("X", "Y", "Z"):
        up, down = readings[f"+{axis_name}"]["mean_g"], readings[f"-{axis_name}"]["mean_g"]
        offset.append(round((up + down) / 2, 6))
        scale.append(round((up - down) / 2, 6))

    cal = {
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "imu": drv.identity,
        "samples_per_pose": args.samples,
        "offset_g": offset,
        "scale": scale,
        "poses": readings,
        "formula": "a_cal = (a_raw - offset_g) / scale",
    }
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(cal, f, indent=2)
    os.makedirs(os.path.join("logs", "hardware"), exist_ok=True)
    with open(os.path.join("logs", "hardware", f"mpu_calibration_{time.strftime('%Y%m%d_%H%M%S')}.json"),
              "w", encoding="utf-8") as f:
        json.dump(cal, f, indent=2)
    drv.close()

    print(f"\nOffsets (g): {offset}\nScale:       {scale}\nSaved: {args.out}")
    if any(abs(s - 1.0) > 0.1 for s in scale):
        print("⚠️  A scale factor differs from 1 by more than 10 % — check the mounting and repeat.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
