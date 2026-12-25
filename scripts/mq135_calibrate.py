"""
scripts/mq135_calibrate.py — MQ-135 R0 calibration in clean air (§4.8)
======================================================================
Pre-heat the sensor (at least 24 h burn-in for a new sensor, 15–30 min
otherwise), then run in clean outdoor-like air:

    python scripts/mq135_calibrate.py [--minutes 5] [--clean-air-ppm 400]

R0 = Rs_clean / (clean_ppm / A)^(1/B),  using the same curve as the driver
(ppm = A·(Rs/R0)^B, A = 116.6020682, B = −2.769034857).
Prints the value to put in the environment:  MQ135_R0_KOHM=<value>
and saves the measurements in logs/hardware/.
"""
import argparse
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import settings as cfg  # noqa: E402


def r0_from_rs(rs_kohm: float, clean_ppm: float) -> float:
    from sensors.hardware_reader import _MQ135Driver
    return rs_kohm / ((clean_ppm / _MQ135Driver._A) ** (1.0 / _MQ135Driver._B))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=5.0)
    ap.add_argument("--clean-air-ppm", type=float, default=400.0,
                    help="CO2-equivalent of the reference air (≈400–420 ppm outdoors)")
    args = ap.parse_args()

    from sensors.hardware_reader import _MQ135Driver
    drv = _MQ135Driver()
    rs_values = []
    end = time.time() + args.minutes * 60
    print(f"Sampling for {args.minutes:.1f} min — keep the sensor in clean air...")
    while time.time() < end:
        data, err = drv.read()
        if err:
            print(f"  read error: {err}")
        else:
            rs_values.append(data["rs_kohm"])
            print(f"  V_out {data['v_out']:.3f} V   Rs {data['rs_kohm']:.2f} kΩ", end="\r")
        time.sleep(1.0)
    drv.close()

    if len(rs_values) < 10:
        print("\nNot enough valid samples — check wiring, divider ratio and heater supply.")
        return 1
    rs_med = statistics.median(rs_values)
    r0 = r0_from_rs(rs_med, args.clean_air_ppm)
    result = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "samples": len(rs_values),
        "rs_median_kohm": rs_med,
        "rs_iqr_kohm": statistics.quantiles(rs_values, n=4)[2] - statistics.quantiles(rs_values, n=4)[0],
        "clean_air_ppm": args.clean_air_ppm,
        "r0_kohm": r0,
        "load_kohm": cfg.MQ135_LOAD_KOHM,
        "supply_v": cfg.MQ135_SUPPLY_V,
        "divider_ratio": cfg.MQ135_DIVIDER_RATIO,
    }
    os.makedirs(os.path.join("logs", "hardware"), exist_ok=True)
    path = os.path.join("logs", "hardware", f"mq135_r0_{time.strftime('%Y%m%d_%H%M%S')}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    print(f"\n\nRs (median) = {rs_med:.2f} kΩ  →  R0 = {r0:.2f} kΩ")
    print(f"Set it with:  MQ135_R0_KOHM={r0:.2f}   (e.g. in .env)")
    print(f"Saved: {path}")
    print("Note: MQ-135 readings are an uncalibrated air-quality index unless checked "
          "against a reference instrument; report them as such.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
