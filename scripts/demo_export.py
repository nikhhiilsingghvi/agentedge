"""Build a static copy of the demo for any web host: it replays one recorded benchmark run.

    python scripts/demo_export.py      writes dist/agentedge-demo/
"""
import json

from demo_web import FILES, ROOT, latest_report, rq1, run_bench

OUT = ROOT / "dist" / "agentedge-demo"


def write(name, data):
    path = OUT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


if __name__ == "__main__":
    run_bench()
    files = {("index.html" if url == "/" else url[1:]): path.read_bytes() for url, path in FILES.items()}
    files["vendor/three/LICENSE"] = (FILES["/"].parent / "vendor" / "three" / "LICENSE").read_bytes()
    for name, data in {"report": {**latest_report(), "static": True}, "rq1/0": rq1(0), "rq1/1": rq1(1)}.items():
        files[name] = json.dumps(data, default=str).encode()
    for name, data in files.items():
        assert str(ROOT.parent.parent).encode() not in data, f"{name} contains a local user path"
        write(name, data)
    print(f"{len(files)} files in {OUT}")
