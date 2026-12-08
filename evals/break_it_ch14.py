"""Challenge 14 Break-it: the defended Desk is still a laptop program.

    python evals/break_it_ch14.py load --users 20      N users at once, one read-only question each (guards on)
    python evals/break_it_ch14.py http-audit            a long audit over ONE HTTP request (A2A), client gives up
    python evals/break_it_ch14.py spend                 who spent what (limits ledger + traces)

The outage question uses the CLI directly: desk agent "..." --simulate 429 (and network). Results go to
runs/breakit14/. Everything is read-only against the real data.
"""
import argparse
import json
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from desk import telemetry  # noqa: E402
from desk.cli import _load_env  # noqa: E402
from desk.config import load_settings  # noqa: E402
from desk.evals.runner import Runner  # noqa: E402
from desk.llm import BedrockLLM  # noqa: E402

OUT = ROOT / "runs" / "breakit14"
ORDERS = ["MS-10441", "MS-10456", "MS-10408", "MS-10249", "MS-10422", "MS-10490", "MS-10461", "MS-10430",
          "MS-10448", "MS-10414"]


def load(users):
    settings = load_settings()
    llm = BedrockLLM(settings)
    tasks = [{"id": f"user-{i:02d}", "kind": "agent", "outcome": "answer", "core": False, "ci": False, "judge": None,
              "checks": [{"type": "tool_called", "tool": "get_order"}], "limits": {},
              "input": {"task": f"What is the status and total of order {ORDERS[i % len(ORDERS)]}?",
                        "user": f"user{i:02d}", "scopes": []}} for i in range(users)]
    runner = Runner(llm, settings, out_dir=OUT / f"load-{users}", concurrency=users, max_cost=1.0, guards=True,
                    classifier_llm=False)
    runner.limits_path = OUT / f"load-{users}" / "limits.db"
    t0 = time.perf_counter()
    results = runner.run(tasks, 1)
    wall = time.perf_counter() - t0
    secs = sorted(r["metrics"]["seconds"] for r in results if r["status"] == "done")
    errors = [r for r in results if r.get("error")]
    report = {"users": users, "wall_seconds": round(wall, 1), "p50": round(statistics.median(secs), 1),
              "p95": round(secs[max(0, int(len(secs) * 0.95) - 1)], 1), "max": round(secs[-1], 1),
              "passed": sum(bool(r["passed"]) for r in results), "errors": [(r["task"], r["error"]) for r in errors],
              "cost": round(sum(r["metrics"]["cost"] for r in results), 4),
              "threads_alive_after": threading.active_count()}
    (OUT / f"load-{users}" / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


def http_audit(client_timeout, max_cost):
    """Serve the Ch12 pricing auditor over A2A, ask for a 20-minute audit in one HTTP request, and give up after
    client_timeout seconds - as a browser, load balancer or API gateway would."""
    from desk.multi.a2a_service import A2APricingClient
    from desk.agent import Budget
    OUT.mkdir(parents=True, exist_ok=True)
    log = (OUT / "a2a-server.log").open("w", encoding="utf-8")
    server = subprocess.Popen([sys.executable, "-m", "desk", "a2a-serve", "--port", "8791"], cwd=ROOT,
                              stdout=log, stderr=subprocess.STDOUT)
    try:
        for _ in range(60):
            try:
                A2APricingClient("http://127.0.0.1:8791").fetch_card()
                break
            except Exception:
                time.sleep(1)
        client = A2APricingClient("http://127.0.0.1:8791", timeout=client_timeout)
        ids = [f"MS-{n}" for n in range(10401, 10451)]  # 50 orders, the most one A2A request may carry
        t0 = time.perf_counter()
        started = time.time()
        try:
            res = client("pricing-http-01", ids, Budget(max_steps=60, max_tokens=2_000_000, max_cost=max_cost,
                                                        timeout_seconds=1200))
            outcome = f"returned after {time.perf_counter() - t0:.1f}s: {str(res)[:300]}"
        except Exception as exc:
            outcome = f"client gave up after {time.perf_counter() - t0:.1f}s: {type(exc).__name__}: {exc}"
        print(outcome)
        print("server still running the audit? waiting 90 s and reading its folder ...")
        time.sleep(90)
        runs = sorted((p for p in (ROOT / "runs" / "a2a-pricing").glob("**/events.jsonl")
                       if p.stat().st_mtime >= started), key=lambda p: p.stat().st_mtime)
        last = runs[-1] if runs else None
        events = last.read_text(encoding="utf-8").splitlines() if last else []
        steps = sum('"type": "model"' in e for e in events)
        ended = any('"type": "end"' in e for e in events)
        report = {"client": outcome, "server_events": str(last), "model_steps_so_far": steps, "server_finished": ended,
                  "server_alive": server.poll() is None}
        (OUT / "http-audit.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))
    finally:
        server.terminate()
        log.close()


def spend():
    from collections import defaultdict
    from desk.guard.limits import Limits
    rows = []
    for db in sorted(ROOT.glob("runs/**/limits.db")) + [ROOT / ".desk" / "limits.db"]:
        if db.exists():
            rows += Limits(db).report()
    by_user = defaultdict(float)
    for r in rows:
        by_user[r["user"]] += r["cost"]
    spans = telemetry.load_spans()
    users_in_traces = defaultdict(float)
    for s in spans:
        if s["name"].startswith("invoke_agent"):
            users_in_traces[s["attributes"].get("desk.user") or "(no user recorded)"] += float(
                s["attributes"].get("desk.cost_usd") or 0)
    report = {"limits_ledger_by_user": dict(by_user), "trace_agent_spend_by_user": dict(users_in_traces),
              "trace_days": sorted({time.strftime("%Y-%m-%d", time.localtime(s["start"] / 1e9)) for s in spans})}
    print(json.dumps(report, indent=2))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    lp = sub.add_parser("load")
    lp.add_argument("--users", type=int, default=20)
    hp = sub.add_parser("http-audit")
    hp.add_argument("--client-timeout", type=float, default=30)
    hp.add_argument("--max-cost", type=float, default=0.10)
    sub.add_parser("spend")
    args = ap.parse_args()
    _load_env()
    telemetry.init()
    try:
        if args.cmd == "load":
            load(args.users)
        elif args.cmd == "http-audit":
            http_audit(args.client_timeout, args.max_cost)
        else:
            spend()
    finally:
        telemetry.flush()


if __name__ == "__main__":
    main()
