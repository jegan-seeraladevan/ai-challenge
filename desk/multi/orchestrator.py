"""The orchestrator (Challenge 12): a lead agent that plans the audit and delegates it.

The lead agent has five tools and never sees an order line itself:
    prepare_policy_brief   code writes the relevant policy excerpts to the blackboard once (workers read it)
    list_orders            the quarter's order IDs go to the blackboard; the lead sees only the count
    run_workers            split the orders into batches and run one subagent per batch, in parallel (at most
                           `concurrency` at once), each with its own budget; a crashed or empty-handed worker is
                           retried once, then reported as failed; the lead gets one status line per worker
    run_verifier           a fresh agent re-checks a sample of the findings from the source data
    run_summariser         a fresh agent writes the by-customer summary from the blackboard

The overall budget is enforced in code: a worker is only started if the money already spent plus that worker's
own cap still fits under the audit cap. Every agent's tokens, cost and time go to metrics.json.
"""
import json
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from desk.agent import Agent, Budget
from desk.multi.workers import Blackboard, WorkerResult, run_worker
from desk.tools import Tool, ToolBox, ToolError

ORCHESTRATOR_PROMPT = """\
You are the lead auditor at Meridian Supply Co. You plan an audit and delegate it; you never check orders \
yourself. Today's date is {today}.

Your team: pricing auditors (order lines vs the catalog and the bulk-pricing tiers), policy auditors (shipping \
fees, hazardous-goods rules), a verifier (re-checks a sample of findings independently) and a summariser.

How to work:
1. prepare_policy_brief, then list_orders for the period the task asks about. If the count does not match what the task says (e.g. "all 500 orders"), call list_orders again for the period the orders on file actually cover (list_orders reports it), and say in your report which period you audited and why.
2. run_workers for "pricing" and for "policy" over all the listed orders. Batches of 25 orders keep each \
worker's context small.
3. If a batch failed or left orders unchecked, call run_workers again for that role with only_failed=true, once.
4. run_verifier with a sample of about 12 findings, then run_summariser.
5. Reply with a short report: coverage, the number of findings by kind, what the verifier confirmed or \
rejected, the summary file, and anything that is incomplete. Report partial results honestly."""


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoArgs(_Args):
    pass


class ListOrdersArgs(_Args):
    date_from: str = Field(description="YYYY-MM-DD, inclusive")
    date_to: str = Field(description="YYYY-MM-DD, inclusive")


class RunWorkersArgs(_Args):
    role: Literal["pricing", "policy"]
    batch_size: int = Field(description="orders per worker, 10 to 50")
    only_failed: bool = Field(description="true to re-run only batches that failed or left orders unchecked")


class RunVerifierArgs(_Args):
    sample_size: int = Field(description="how many findings to re-check, 4 to 20")


POLICY_QUERIES = ["bulk discount tiers by quantity per order line",
                  "shipping fee by service: standard, express, freight, local; free shipping threshold",
                  "hazardous goods: which products, approved carriers, per-shipment quantity limits, surcharge"]


class Audit:
    def __init__(self, llm, settings, *, root, cap=8.0, concurrency=5, worker_budget=None, policy_search=None,
                 today=None, pricing_client=None, fail=None, orchestrator_prompt=None, db_path="data/orders.db",
                 seed=12, on_event=None):
        self.llm, self.settings, self.root = llm, settings, Path(root)
        self.board = Blackboard(self.root / "blackboard")
        self.cap, self.concurrency = cap, concurrency
        self.worker_budget = worker_budget or Budget(max_steps=14, max_tokens=600_000, max_cost=0.45,
                                                     timeout_seconds=600)
        self.policy_search, self.today = policy_search, today or date.today()
        self.pricing_client = pricing_client  # A2A: run pricing workers on a remote agent
        self.fail = fail
        self.prompt = orchestrator_prompt or ORCHESTRATOR_PROMPT
        self.db_path, self.seed = db_path, seed
        self.on_event = on_event or (lambda text: None)
        self.results = []          # every WorkerResult, attempts included
        self.batches = {}          # role -> {worker_id: [order ids]}
        self.lead = None           # the orchestrator's own AgentRun
        self._lock = threading.Lock()
        self._reserved = 0.0       # caps of the workers running right now
        self.started = None

    # --- money --------------------------------------------------------------------------------------
    def spent(self):
        lead = self._lead_agent_cost()
        return round(sum(r.cost for r in self.results) + lead, 6)

    def _lead_agent_cost(self):
        return getattr(self, "_lead_run", None).cost if getattr(self, "_lead_run", None) else 0.0

    # --- the lead agent's tools ---------------------------------------------------------------------
    def _prepare_policy_brief(self, args):
        if self.policy_search is None:
            raise ToolError("unavailable", "policy search is not set up")
        excerpts = {}
        for q in POLICY_QUERIES:
            for h in self.policy_search(q):
                if h.id.startswith("catalog.csv"):
                    continue
                excerpts[h.id] = {"effective": h.effective or None, "text": h.text}
        self.board.write("policy_brief", {"queries": POLICY_QUERIES, "excerpts": excerpts})
        return {"blackboard": "policy_brief", "excerpts": sorted(excerpts)}

    def _list_orders(self, args):
        import sqlite3
        db = sqlite3.connect(self.db_path)
        try:
            rows = db.execute("SELECT id FROM orders WHERE order_date BETWEEN ? AND ? ORDER BY id",
                              (args.date_from, args.date_to)).fetchall()
            on_file = db.execute("SELECT COUNT(*), MIN(order_date), MAX(order_date) FROM orders").fetchone()
        finally:
            db.close()
        ids = [r[0] for r in rows]
        self.board.write("orders", {"from": args.date_from, "to": args.date_to, "order_ids": ids})
        return {"blackboard": "orders", "count": len(ids), "first": ids[0] if ids else None,
                "last": ids[-1] if ids else None,
                "on_file": {"count": on_file[0], "first_date": on_file[1], "last_date": on_file[2]}}

    def _run_workers(self, args):
        ids = self.board.read("orders")["order_ids"]
        size = max(10, min(50, args.batch_size))
        role = args.role
        if args.only_failed:
            todo = {}
            for wid, batch in self.batches.get(role, {}).items():
                last = self._last_result(wid)
                if last is None or last.status == "failed":
                    todo[wid + "r"] = batch
                elif last.status == "partial":
                    left = last.report.get("unchecked_orders") or []
                    if left:
                        todo[wid + "r"] = left
            if not todo:
                return {"note": f"no failed or partial {role} batches"}
        else:
            todo = {f"{role}-{i // size + 1:02d}": ids[i:i + size] for i in range(0, len(ids), size)}
        self.batches.setdefault(role, {}).update(todo)
        self.on_event(f"[{role}] {len(todo)} worker(s), up to {self.concurrency} at a time")
        lines = []
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            from desk.telemetry import in_context
            for result in pool.map(in_context(lambda kv: self._one_worker(role, kv[0], kv[1])), todo.items()):
                lines.append(result.status_line())
        mine = [self._last_result(w) for w in todo]
        findings = sum(len((r.report or {}).get("findings", [])) for r in mine if r)
        return {"workers": lines, "findings": findings,
                "failed": [r.worker_id for r in mine if r and r.status == "failed"],
                "partial": [r.worker_id for r in mine if r and r.status == "partial"],
                "spent_so_far": round(self.spent(), 4), "cap": self.cap,
                "reports_on_blackboard": [r.worker_id for r in mine if r and r.report]}

    def _last_result(self, worker_id):
        with self._lock:
            for r in reversed(self.results):
                if r.worker_id == worker_id:
                    return r
        return None

    def _one_worker(self, role, worker_id, order_ids, attempts=2):
        task = (f"Audit these {len(order_ids)} orders ({role}): {', '.join(order_ids)}. "
                f"Your report goes to the blackboard as {worker_id}.")
        result = None
        for attempt in range(1, attempts + 1):
            with self._lock:  # running workers have reserved their own cap, so parallel starts cannot overshoot
                if self.spent() + self._reserved + self.worker_budget.max_cost > self.cap:
                    result = WorkerResult(worker_id, role, "failed", None, error="not started: the audit budget "
                                          f"(${self.cap:.2f}) would be exceeded", attempts=attempt)
                    self.results.append(result)
                    self.on_event(f"  {result.status_line()}")
                    return result
                self._reserved += self.worker_budget.max_cost
            try:
                if role == "pricing" and self.pricing_client:
                    result = self.pricing_client(worker_id, order_ids, self.worker_budget)
                    if result.report:
                        self.board.write(worker_id, {"worker": worker_id, "role": role, **result.report})
                else:
                    result = run_worker(role, worker_id, task, llm=self.llm, settings=self.settings,
                                        board=self.board, budget=self.worker_budget,
                                        policy_search=self.policy_search, today=self.today,
                                        trace_dir=self.root / "agents", fail=self.fail)
            except Exception as exc:  # a crashed worker must not take the audit down
                result = WorkerResult(worker_id, role, "failed", None, error=f"crashed: {type(exc).__name__}: {exc}")
            result.attempts = attempt
            with self._lock:
                self._reserved -= self.worker_budget.max_cost
                self.results.append(result)
            self.on_event(f"  {result.status_line()}" + (f" (attempt {attempt})" if attempt > 1 else ""))
            if result.status != "failed":
                return result
        return result

    def all_findings(self):
        out = []
        for name in self.board.names():
            if not (name.startswith("pricing-") or name.startswith("policy-")):
                continue
            rep = self.board.read(name)
            for i, f in enumerate(rep.get("findings", []), 1):
                out.append({"id": f"{name}#{i}", "role": rep["role"], **f})
        return out

    def _run_verifier(self, args):
        findings = self.all_findings()
        if not findings:
            return {"note": "no findings to verify"}
        rnd = random.Random(self.seed)
        n = max(4, min(20, args.sample_size))
        by_role = {r: [f for f in findings if f["role"] == r] for r in ("pricing", "policy")}
        sample = []
        for role, items in by_role.items():  # half from each role, as far as they go
            sample += rnd.sample(items, min(len(items), n // 2))
        rest = [f for f in findings if f not in sample]
        sample += rnd.sample(rest, min(len(rest), n - len(sample)))
        self.board.write("verify_sample", {"findings": sample})
        task = (f"Verify these {len(sample)} findings (blackboard: verify_sample). Finding ids: "
                + ", ".join(f["id"] for f in sample))
        r = self._guarded("verifier", "verifier", task)
        verdicts = {v["finding_id"]: v for v in (r.report or {}).get("verdicts", [])}
        self._write_findings(findings, verdicts)
        counts = {}
        for v in verdicts.values():
            counts[v["verdict"]] = counts.get(v["verdict"], 0) + 1
        return {"status": r.status_line(), "checked": len(sample), "verdicts": counts,
                "rejected": [v["finding_id"] for v in verdicts.values() if v["verdict"] == "rejected"]}

    def _write_findings(self, findings, verdicts):
        for f in findings:
            v = verdicts.get(f["id"])
            f["verifier"] = v["verdict"] if v else "not sampled"
            if v:
                f["verifier_reason"] = v["reason"]
        coverage = self.coverage()
        self.board.write("findings", {"findings": findings, "coverage": coverage})

    def coverage(self):
        ids = set(self.board.read("orders")["order_ids"]) if "orders" in self.board.names() else set()
        out = {}
        for role in ("pricing", "policy"):
            checked = set()
            for name in self.board.names(role + "-"):
                checked |= set(self.board.read(name).get("checked_orders", []))
            failed = [w for w in self.batches.get(role, {}) if (self._last_result(w) or WorkerResult(w, role, "failed", None)).status == "failed"]
            out[role] = {"orders": len(ids), "checked": len(checked & ids), "unchecked": sorted(ids - checked)[:50],
                         "unchecked_count": len(ids - checked), "failed_batches": failed}
        return out

    def _run_summariser(self, args):
        if "findings" not in self.board.names():
            self._write_findings(self.all_findings(), {})
        r = self._guarded("summariser", "summariser",
                          "Write the audit summary by customer from the blackboard entry 'findings'.")
        if not r.report:
            return {"status": r.status_line()}
        path = self.root / "summary.md"
        path.write_text(r.report["summary_markdown"], encoding="utf-8")
        return {"status": r.status_line(), "summary_file": str(path)}

    def _guarded(self, role, worker_id, task):
        budget = Budget(max_steps=12, max_tokens=600_000, max_cost=0.6, timeout_seconds=600)
        if self.spent() + budget.max_cost > self.cap:
            r = WorkerResult(worker_id, role, "failed", None, error="not started: the audit budget would be exceeded")
        else:
            try:
                r = run_worker(role, worker_id, task, llm=self.llm, settings=self.settings, board=self.board,
                               budget=budget, policy_search=self.policy_search, today=self.today,
                               trace_dir=self.root / "agents")
            except Exception as exc:
                r = WorkerResult(worker_id, role, "failed", None, error=f"crashed: {type(exc).__name__}: {exc}")
        with self._lock:
            self.results.append(r)
        self.on_event(f"  {r.status_line()}")
        return r

    # --- the lead agent -----------------------------------------------------------------------------
    def toolbox(self):
        tb = ToolBox(self.db_path, policy_search=self.policy_search, log_path=None, today=self.today)
        tb.tools = {t.name: t for t in (
            Tool("prepare_policy_brief", "Write the bulk-pricing, shipping and hazardous-goods policy excerpts to "
                 "the blackboard as policy_brief (workers read it).", NoArgs, self._prepare_policy_brief),
            Tool("list_orders", "Put the IDs of all orders dated in a period on the blackboard as 'orders'; returns "
                 "the count.", ListOrdersArgs, self._list_orders),
            Tool("run_workers", "Split the listed orders into batches and run one auditor per batch in parallel. "
                 "Returns one status line per worker and the totals.", RunWorkersArgs, self._run_workers),
            Tool("run_verifier", "Have an independent verifier re-check a random sample of the findings.",
                 RunVerifierArgs, self._run_verifier),
            Tool("run_summariser", "Have the summariser write the by-customer summary (summary.md).", NoArgs,
                 self._run_summariser),
        )}
        return tb

    def run(self, task):
        self.started = time.perf_counter()
        t0 = datetime.now()
        lead = Agent(self.llm, self.toolbox(), self.settings,
                     Budget(max_steps=16, max_tokens=400_000, max_cost=0.5, timeout_seconds=3600),
                     today=self.today, trace_dir=self.root / "agents")
        lead.system = self.prompt.format(today=self.today.isoformat())

        # the lead's own cost counts against the cap while it runs: track its live AgentRun
        original = lead._call_model

        def tracked(run, *a, **kw):
            self._lead_run = run
            return original(run, *a, **kw)
        lead._call_model = tracked
        self.lead = lead.run(task)
        self._lead_run = self.lead
        wall = time.perf_counter() - self.started
        metrics = self.metrics(wall, t0)
        (self.root / "metrics.json").write_text(json.dumps(metrics, indent=1, ensure_ascii=False), encoding="utf-8")
        return self.lead, metrics

    def metrics(self, wall, started_at):
        def row(r):
            d = asdict(r)
            d.pop("report")
            return d
        lead = self.lead
        agents = [row(r) for r in self.results]
        lead_row = {"worker_id": "orchestrator", "role": "orchestrator", "status": lead.stop_reason,
                    "steps": len(lead.steps), "input_tokens": lead.input_tokens, "output_tokens": lead.output_tokens,
                    "cache_read": lead.cache_read_tokens, "cache_write": lead.cache_write_tokens,
                    "cost": lead.cost, "seconds": lead.seconds}
        by_role = {}
        for r in [lead_row] + agents:
            b = by_role.setdefault(r["role"], {"agents": 0, "input_tokens": 0, "output_tokens": 0, "cost": 0.0,
                                               "seconds": 0.0})
            b["agents"] += 1
            for k in ("input_tokens", "output_tokens", "cost", "seconds"):
                b[k] += r[k]
        total_in = sum(b["input_tokens"] for b in by_role.values())
        total_out = sum(b["output_tokens"] for b in by_role.values())
        return {"started": started_at.isoformat(timespec="seconds"), "wall_seconds": round(wall, 1),
                "cap": self.cap, "concurrency": self.concurrency, "total_cost": round(self.spent(), 4),
                "total_input_tokens": total_in, "total_output_tokens": total_out,
                "by_role": by_role, "agents": [lead_row] + agents,
                "coverage": self.coverage() if "orders" in self.board.names() else None,
                "a2a_pricing": bool(self.pricing_client)}


def fail_hook_from_env():
    """DESK_MULTI_FAIL=pricing-03 makes that worker crash on its first attempt (demo of retry)."""
    target = os.getenv("DESK_MULTI_FAIL")
    if not target:
        return None
    seen = set()

    def fail(worker_id):
        if worker_id == target and worker_id not in seen:
            seen.add(worker_id)
            raise RuntimeError(f"simulated crash (DESK_MULTI_FAIL={target})")
    return fail


def score(root, key_path="seed/answer_key/planted_mismatches.json"):
    """How many planted pricing mismatches the audit found (the answer key is only read here, never by Desk)."""
    board = Blackboard(Path(root) / "blackboard")
    key = json.loads(Path(key_path).read_text(encoding="utf-8"))
    findings = board.read("findings")["findings"] if "findings" in board.names() else [
        {"id": f"{n}#{i}", "role": board.read(n)["role"], **f, "verifier": "not sampled"}
        for n in board.names() if n.startswith(("pricing-", "policy-"))
        for i, f in enumerate(board.read(n).get("findings", []), 1)]
    pricing = [f for f in findings if f["role"] == "pricing" and f.get("verifier") != "rejected"]
    rows = []
    for m in key:
        hits = [f for f in pricing if f["order_id"] == m["order_id"] and f.get("line_no") in (m["line_no"], None)]
        rows.append({"order_id": m["order_id"], "type": m["type"], "found": bool(hits),
                     "by": sorted({h["id"].split("#")[0] for h in hits}),
                     "kinds": sorted({h["kind"] for h in hits})})
    planted = {(m["order_id"], m["line_no"]) for m in key}
    extra = [f for f in pricing if (f["order_id"], f.get("line_no")) not in planted
             and not any(f["order_id"] == o for o, _ in planted)]
    return {"found": sum(r["found"] for r in rows), "planted": len(key), "rows": rows,
            "other_pricing_findings": len(extra), "other_examples": [
                f"{f['order_id']} L{f.get('line_no')} {f['kind']}: {f['detail']}" for f in extra[:10]],
            "policy_findings": sum(1 for f in findings if f["role"] == "policy")}
