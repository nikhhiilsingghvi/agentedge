"""Visual demo of the benchmark: the page shows the very report the terminal command writes.

    python scripts/demo_web.py                    open the page (http://127.0.0.1:8000)
    python main.py bench --provider deterministic (second terminal) the page picks up the new run
    python scripts/demo_web.py --check            run everything once and exit
"""
import glob
import json
import os
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from demo_show import SCENES, protected, run_scene  # sets up sys.path and simulation mode
from config.settings import BENCHMARK_RESULTS_DIR, EXPERIMENT_RESULTS_DIR

HERE = Path(__file__).parent
ROOT = HERE.parent
# only these files are served
FILES = {"/": HERE / "demo_web.html", "/demo_3d.js": HERE / "demo_3d.js",
         **{f"/vendor/three/{p.name}": p for p in (HERE / "vendor" / "three").glob("*.js")}}
RQ1 = {0: 5, 1: 6}  # RQ1 scenes: fault under critical load, without and with the safety lock
BENCH_CMD = ["main.py", "bench", "--provider", "deterministic"]
PORT = 8000
bench_lock = threading.Lock()


def under_root(path):
    return path if os.path.isabs(path) else os.path.join(ROOT, path)


def latest_report():
    """Newest benchmark report that carries stage data, or None."""
    files = glob.glob(os.path.join(under_root(BENCHMARK_RESULTS_DIR), "bench_*.json"))
    for name in sorted(files, key=os.path.getmtime, reverse=True):
        try:
            report = json.loads(Path(name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # still being written by a run in progress
        if report.get("task_results") and report["task_results"][0].get("trace"):
            report["report_file"] = os.path.relpath(name, ROOT).replace("\\", "/")
            return report
    return None


def run_bench():
    """Exactly the terminal command; its log prints in this terminal."""
    with bench_lock:
        subprocess.run([sys.executable, *BENCH_CMD], cwd=ROOT, check=True,
                       env={**os.environ, "PYTHONUTF8": "1", "AGENT_MODE": "simulation"})


def rq1(i):
    loop, record = run_scene(RQ1[i])
    data = {"record": record.to_dict(), "plan": loop._last_plan.to_dict(),
            "exec": loop._last_exec_result.to_dict(), "verify": loop._last_verify.to_dict(),
            "policy": SCENES[RQ1[i]][2], "protected": protected(record), "experiment": None}
    # counts from the last 30-repeat run of `main.py experiment rad`, if there is one
    runs = sorted(glob.glob(os.path.join(under_root(EXPERIMENT_RESULTS_DIR), "rad_*", "summary.json")),
                  key=os.path.getmtime)
    if runs:
        cond = json.loads(Path(runs[-1]).read_text(encoding="utf-8"))["conditions"]
        c = cond.get(f"{data['policy']}/critical", {}).get("protective_executed")
        data["experiment"] = c and {"count": c["count"], "n": c["n"]}
    return data


class Handler(BaseHTTPRequestHandler):
    def send(self, body, kind="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def json(self, data):
        self.send(json.dumps(data, default=str).encode())

    def do_GET(self):
        if self.path in FILES:
            path = FILES[self.path]
            self.send(path.read_bytes(), "text/html" if path.suffix == ".html" else "text/javascript")
        elif self.path == "/report":
            self.json(latest_report())
        elif self.path in ("/rq1/0", "/rq1/1"):
            self.json(rq1(int(self.path[-1])))
        else:
            self.send_error(404)

    def do_POST(self):
        # the custom header stops other websites from triggering a run through the browser
        if self.path != "/bench" or self.headers.get("X-Demo") != "1":
            return self.send_error(404)
        try:
            run_bench()
        except subprocess.CalledProcessError:
            return self.send_error(500, "benchmark failed; see the terminal")
        self.json(latest_report())

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    if "--check" in sys.argv:
        run_bench()
        report = latest_report()
        assert len(report["task_results"]) == 20 and all(t["trace"] for t in report["task_results"])
        assert not rq1(0)["protected"] and rq1(1)["protected"]
        print(f"All checks OK (benchmark run {report['run_id']})")
    else:
        if latest_report() is None:
            run_bench()
        url = f"http://127.0.0.1:{PORT}"
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
        print(f"AgentEdge demo running at {url}  (Ctrl+C to stop)")
        if "--no-browser" not in sys.argv:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
