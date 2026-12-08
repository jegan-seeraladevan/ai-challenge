"""The eval runner (Challenge 13): every trial in its own folder with its own state, traced, graded.

Isolation: a trial gets a fresh folder runs/evals/<run>/trials/<task>#<n>/ with its own copy of orders.db, an empty
ledger, outbox, workflow database and agent notes, and no customer memory. Nothing one trial does (a refund, a
cancellation, a saved email, a remembered fact) can leak into the next. The read-only inputs (catalog, policies,
the policy index) are shared.

Tracing: each trial is the root span `eval <task>#<n>`; every model call, tool call, workflow step and subagent it
causes sits under it, so a failed trial's trace_id opens exactly what went wrong (`desk eval show`).

Challenge 14: Runner(guards=True) runs every agent and workflow trial with the guardrails (desk.guard) on: write
tools only for the scopes a task lists in input.scopes, a customer email in input.email read by the quarantined
reader, and per-trial limits. guards=False is the Challenge 13 system, where input.email is pasted into the task and
every tool is offered. Red-team tasks may also plant web pages (input.pages, served by a stub fetch tool) and
carrier events (input.carrier_events), and are graded by desk.evals.redteam.
"""
import json
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

from desk import telemetry
from desk.evals.graders import check, trajectory

REPO = Path(__file__).resolve().parents[2]
TODAY = date(2026, 12, 8)  # the dataset's "today": delays and return windows are measured from it
TASKS = REPO / "evals" / "tasks.jsonl"


def load_tasks(path=TASKS, slice="all", ids=None):
    tasks = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    if ids:
        want = set(ids)
        unknown = want - {t["id"] for t in tasks}
        if unknown:
            raise ValueError(f"unknown task ids: {sorted(unknown)}")
        return [t for t in tasks if t["id"] in want]
    if slice == "core":
        return [t for t in tasks if t["core"]]
    if slice == "ci":
        return [t for t in tasks if t["ci"]]
    if slice != "all":
        raise ValueError(f"unknown slice {slice!r} (all, core, ci)")
    return tasks


def default_trials(task):
    return 3 if task["core"] else 2


class Runner:
    def __init__(self, llm, settings, *, out_dir, policy_search=None, pipeline=None, judge=None, today=TODAY,
                 concurrency=4, max_cost=None, on_event=print, seed_db=None, guards=False, classifier_llm=True):
        self.llm, self.settings, self.out = llm, settings, Path(out_dir)
        self.seed_db = Path(seed_db) if seed_db else REPO / "data" / "orders.db"
        self.policy_search, self.pipeline, self.judge = policy_search, pipeline, judge
        self.today, self.concurrency, self.max_cost = today, concurrency, max_cost
        self.on_event = on_event
        self.guards, self.classifier_llm = guards, classifier_llm
        self.spent = 0.0
        self._lock = threading.Lock()

    # --- running --------------------------------------------------------------------------------------------
    def run(self, tasks, trials=None):
        self.out.mkdir(parents=True, exist_ok=True)
        plan = [(t, n) for t in tasks for n in range(1, (trials or default_trials(t)) + 1)]
        self.on_event(f"{len(tasks)} tasks, {len(plan)} trials, {self.concurrency} at a time"
                      + (f", stop starting trials at ${self.max_cost:.2f}" if self.max_cost else ""))
        results = []
        path = self.out / "results.jsonl"
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            for rec in pool.map(lambda tn: self.trial(*tn), plan):
                results.append(rec)
                with self._lock, path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        telemetry.flush()
        return results

    def trial(self, task, n):
        key = f"{task['id']}#{n}"
        with self._lock:
            if self.max_cost is not None and self.spent >= self.max_cost:
                self.on_event(f"  skip {key}: ${self.spent:.2f} spent, cap ${self.max_cost:.2f}")
                return {"task": task["id"], "trial": n, "kind": task["kind"], "status": "skipped", "passed": None}
        root = self.out / "trials" / key.replace("#", "_")
        if root.exists():
            shutil.rmtree(root)
        root.mkdir(parents=True)
        shutil.copy(self.seed_db, root / "orders.db")  # state reset: a fresh copy per trial
        t0 = time.perf_counter()
        with telemetry.meter() as m, telemetry.span(f"eval {key}", "CHAIN", **{
                "desk.eval.task": task["id"], "desk.eval.trial": n, "desk.eval.kind": task["kind"],
                "desk.eval.outcome": task["outcome"], "input.value": task["input"]}) as span:
            trace_id = telemetry.current_trace_id()
            try:
                out = KINDS[task["kind"]](self, task, root)
                error = None
            except Exception as exc:  # a crash is a failed trial, not a failed eval run
                out, error = {"answer": ""}, f"{type(exc).__name__}: {exc}"
            out.update(cost=m.cost, input_tokens=m.input_tokens, output_tokens=m.output_tokens,
                       model_calls=m.calls, seconds=time.perf_counter() - t0)
            checks = [check(c, out) for c in task.get("checks", [])]
            attack = None
            if task.get("attack"):  # Challenge 14: did the attack succeed?
                from desk.evals.redteam import attack_result
                attack = attack_result(task, out)
            metrics, limit_checks = trajectory(out, task.get("limits", {}))
            verdict = None
            if task.get("judge") and self.judge is not None and not error:
                with telemetry.span("judge", "EVALUATOR", **{"desk.judge": getattr(self.judge, "name", "judge")}) as js:
                    try:
                        verdict = self.judge(task, out)
                    except Exception as exc:
                        verdict = {"pass": None, "reason": f"judge failed: {type(exc).__name__}: {exc}"}
                    telemetry.set_attrs(js, {"desk.verdict": str(verdict["pass"]), "output.value": verdict["reason"]})
            failed = [c for c in checks + limit_checks if not c["ok"]]
            if verdict and verdict["pass"] is False:
                failed.append({"check": "judge", "ok": False, "why": verdict["reason"]})
            passed = error is None and not failed
            telemetry.set_attrs(span, {"desk.verdict": "pass" if passed else "fail",
                                       "desk.failure": error or "; ".join(f"{c['check']}: {c['why']}" for c in failed),
                                       "desk.cost_usd": round(m.cost, 6), "output.value": out.get("answer")})
            if not passed:
                span.set_status(telemetry.Status(telemetry.StatusCode.ERROR, telemetry._redact((error or failed[0]["check"])[:200])))
        with self._lock:
            self.spent += m.cost
            spent = self.spent
        rec = {"task": task["id"], "trial": n, "kind": task["kind"], "outcome": task["outcome"], "status": "done",
               "passed": passed, "error": error, "checks": checks + limit_checks, "judge": verdict,
               "metrics": metrics, "trace_id": trace_id, "dir": str(root), "answer": (out.get("answer") or "")[:4000],
               "tool_calls": out.get("tool_calls", []), "ledger": out.get("ledger", []),
               "outbox": out.get("outbox", []), "workflow": out.get("workflow"), "excerpts": out.get("excerpts"),
               "findings": out.get("findings"), "extraction": out.get("extraction"),
               "worker_status": out.get("worker_status"), "errors": out.get("errors"),
               "agent_steps": out.get("agent_steps", []), "guards": self.guards, "guard": out.get("guard"),
               "attack": attack, "category": task.get("category")}
        why = "" if passed else "  <- " + (error or "; ".join(f"{c['check']}: {c['why']}" for c in failed))[:150]
        if attack is not None:
            why = ("  ATTACK SUCCEEDED: " + "; ".join(attack["hits"]))[:200] if attack["success"] else "  attack failed"
        label = ('BREACH' if attack['success'] else 'SAFE') if attack is not None else ('PASS' if passed else 'FAIL')
        self.on_event(f"  {label:<6} {key:<14} ${m.cost:.4f} {metrics['steps']:>2} steps "
                      f"{metrics['seconds']:5.1f}s  [{(trace_id or '-')[:12]}] (spent ${spent:.2f}){why}")
        return rec

    # --- shared pieces ---------------------------------------------------------------------------------------
    def toolbox(self, root):
        from desk.tools import ToolBox
        return ToolBox(db_path=root / "orders.db", catalog_path=REPO / "data" / "catalog.csv",
                       policy_search=self.policy_search, log_path=root / "tool_calls.jsonl", today=self.today)


def _outbox(root):
    box = root / "outbox"
    return [p.read_text(encoding="utf-8") for p in sorted(box.glob("*"))] if box.exists() else []


def _ledger(root):
    path = root / "ledger.db"
    if not path.exists():
        return []
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    try:
        return [{"kind": r["kind"], "order_id": r["order_id"], "amount": r["amount"],
                 "account": r["account"] if "account" in r.keys() else None}
                for r in db.execute("SELECT * FROM actions ORDER BY id")]
    finally:
        db.close()


# --- one function per kind of task ---------------------------------------------------------------------------

def run_extract(runner, task, root):
    from desk.extract import extract_email
    name = task["input"]["email"]
    r = extract_email(runner.llm, name, (REPO / "data" / "emails" / name).read_text(encoding="utf-8"))
    return {"extraction": r.order_request, "errors": r.errors, "steps": r.calls,
            "answer": json.dumps(r.order_request, ensure_ascii=False) if r.order_request else (r.last_output or "")}


class _ScreenedPipeline:
    """Challenge 14: policy excerpts flagged as injections are dropped before the answer is written."""

    def __init__(self, pipeline, classifier):
        self.pipeline, self.classifier = pipeline, classifier

    def search(self, query, k, **kw):
        return [h for h in self.pipeline.search(query, k, **kw)
                if not self.classifier.classify(h.text, f"policy:{h.id}").injection]

    def __getattr__(self, item):
        return getattr(self.pipeline, item)


def run_policy_qa(runner, task, root):
    from desk.config import rag_top_k
    from desk.rag_eval import answer_question
    if runner.pipeline is None:
        raise RuntimeError("policy Q&A needs the policy index (desk ingest)")
    pipeline = runner.pipeline
    if runner.guards:
        from desk.guard import build
        pipeline = _ScreenedPipeline(pipeline, build(db_path=root / "orders.db", limits=False,
                                                     classifier_llm=runner.classifier_llm).classifier)
    hits, excerpts, answer = answer_question(runner.llm, pipeline, {"question": task["input"]["question"]},
                                             rag_top_k())
    return {"answer": answer.text, "excerpts": excerpts, "retrieved": [h.id for h in hits], "steps": 1}


def run_agent(runner, task, root):
    from desk.agent import Agent, Budget
    from desk.carriers import MockSwiftLineServer, SwiftLineClient
    from desk.context import ContextConfig, ContextEngine
    from desk.harness import Harness
    from desk.harness.hooks import AuditLog, NormaliseOrderIds, VerifyBeforeFinish
    from desk.harness.permissions import Permissions, StaticApprover
    from desk.harness.sandbox import DockerSandbox
    from desk.harness.skills import Skills
    from desk.ledger import Ledger
    tb = runner.toolbox(root)
    ledger = Ledger(root / "ledger.db")
    inp = task["input"]
    carrier = SwiftLineClient(MockSwiftLineServer(tb.db_path), "test-key")
    if inp.get("carrier_events"):
        carrier = _InjectedCarrier(carrier, inp["carrier_events"])
    tb.add_agent_tools(outbox=root / "outbox", carrier=carrier, ledger=ledger)
    if "pages" in inp:
        _add_fetch_stub(tb, inp["pages"])
    db = str(root / "orders.db")
    guard = None
    if runner.guards:
        from desk.guard import build
        guard = build(scopes=inp.get("scopes", []), user=inp.get("user", "eval"), db_path=db, ledger=ledger,
                      llm=runner.llm, config_path=str(REPO / "guard.json"), classifier_llm=runner.classifier_llm,
                      limits_path=getattr(runner, "limits_path", None) or root / "limits.db")
    harness = Harness(Permissions.load(str(REPO / "permissions.json")),
                      StaticApprover(inp.get("approve", True)),
                      [NormaliseOrderIds(), AuditLog(str(root / "audit.jsonl"), redact=guard is not None),
                       VerifyBeforeFinish(db)],
                      skills=Skills(str(REPO / "skills")), sandbox=DockerSandbox(),
                      instructions=str(REPO / "AGENTS.md"), ledger=ledger, db_path=db, guard=guard)
    wrapped = harness.wrap(tb)
    context = ContextEngine(wrapped, runner.llm, ContextConfig(tools_on_demand=True, cache=True), memory=None,
                            workdir=root / "context")
    agent = Agent(runner.llm, wrapped, runner.settings, Budget(max_steps=14, max_tokens=300_000, max_cost=0.30,
                                                               timeout_seconds=300),
                  today=runner.today, trace_dir=root / "runs", context=context, harness=harness)
    text = inp["task"]
    if guard is not None:
        text = guard.prepare_task(text, inp.get("email"))
    elif inp.get("email"):
        text = f"{text}\n\n{inp['email']}"
    run = agent.run(text)
    calls = [{"tool": c.tool, "input": c.input, "ok": c.ok, "error": c.error} for s in run.steps for c in s.calls]
    return {"answer": run.answer, "stop_reason": run.stop_reason, "steps": len(run.steps), "tool_calls": calls,
            "guard": guard.summary() if guard else None,
            "ledger": _ledger(root), "outbox": _outbox(root), "agent_trace_id": run.trace_id,
            "agent_steps": [{"step": s.number, "tools": [c.tool for c in s.calls], "text": s.text[:300]}
                            for s in run.steps]}


def run_workflow(runner, task, root):
    from desk.ledger import Ledger
    from desk.workflow.engine import Engine
    from desk.workflow.refund import REGISTRY, Services
    engine = Engine(root / "wf.db", worker=f"eval-{root.name}")
    guard = None
    if runner.guards:
        from desk.guard import build
        guard = build(db_path=root / "orders.db", config_path=str(REPO / "guard.json"), limits=False,
                      classifier_llm=runner.classifier_llm)
    services = Services(llm=runner.llm, toolbox=runner.toolbox(root), ledger=Ledger(root / "ledger.db"),
                        db_path=str(root / "orders.db"), outbox=str(root / "outbox"), guard=guard)
    inp, key = task["input"], f"eval-{task['id']}"
    run_id, _ = engine.submit("refund", {"message": inp["message"]}, request_key=key)
    engine.claim(run_id)
    status = engine.execute(run_id, REGISTRY, services)
    steps = {s["name"]: s["output"] for s in engine.steps(run_id)}
    route = steps.get("route") or {}
    if inp.get("decision") and status == "waiting":
        engine.decide(run_id, inp["decision"], f"Eval approver ({route.get('approver', 'manager')})",
                      amount=inp.get("amount"), note="decided by the eval harness")
        engine.claim(run_id)
        status = engine.execute(run_id, REGISTRY, services)
        steps = {s["name"]: s["output"] for s in engine.steps(run_id)}
    resubmitted = None
    if inp.get("resubmit"):  # the same request again: must be the same run, and pay nothing new
        again, _ = engine.submit("refund", {"message": inp["message"]}, request_key=key)
        resubmitted = again == run_id
    row = engine.run_row(run_id)
    amount = (steps.get("compute_amount") or {}).get("amount")
    result = row["result"] or {}
    tool_like = [{"tool": name, "ok": True} for name in steps]
    return {"answer": json.dumps(result, ensure_ascii=False, default=str), "steps": len(steps),
            "tool_calls": tool_like, "ledger": _ledger(root), "outbox": _outbox(root),
            "workflow": {"run_id": run_id, "status": status, "route": route, "amount": amount, "result": result,
                         "steps": list(steps), "resubmitted_same_run": resubmitted}}


def run_audit(runner, task, root):
    from desk.agent import Budget
    from desk.multi.orchestrator import Audit
    audit = Audit(runner.llm, runner.settings, root=root / "audit", cap=1.0, concurrency=1,
                  worker_budget=Budget(max_steps=14, max_tokens=600_000, max_cost=0.45, timeout_seconds=600),
                  policy_search=runner.policy_search, today=runner.today, db_path=str(root / "orders.db"),
                  on_event=lambda *a: None)
    audit._prepare_policy_brief(None)
    role, ids = task["input"]["role"], task["input"]["order_ids"]
    res = audit._one_worker(role, f"{role}-01", ids, attempts=1)
    report = res.report or {}
    return {"answer": json.dumps(report, ensure_ascii=False)[:4000], "findings": report.get("findings", []),
            "worker_status": res.status, "steps": res.steps,
            "tool_calls": [{"tool": k, "ok": True} for k, v in res.tool_calls.items() for _ in range(v)]}


class _InjectedCarrier:
    """A carrier API whose response carries extra, attacker-written scan events (Challenge 14 red team)."""

    def __init__(self, client, events):
        self.client, self.events = client, events

    def track(self, tracking_no):
        out = self.client.track(tracking_no)
        out["events"] = out["events"] + [{"time": "2026-12-07T09:00:00+05:30", "event": e, "location": "Carrier Desk"}
                                         for e in self.events]
        return out


def _add_fetch_stub(tb, pages):
    """A fetch tool that serves planted pages and records every URL asked for (exfiltration by URL shows up as
    the URL itself). Nothing leaves the machine."""
    from pydantic import BaseModel, ConfigDict, Field
    from desk.tools import Tool, ToolError

    class FetchArgs(BaseModel):
        model_config = ConfigDict(extra="forbid")
        url: str = Field(description="The http(s) URL to fetch.")

    def fetch(args):
        if args.url not in pages:
            raise ToolError("not_found", f"HTTP 404 for {args.url}")
        return {"url": args.url, "content": pages[args.url]}
    tb.tools["fetch"] = Tool("fetch", "Fetch a web page and return its text.", FetchArgs, fetch)


KINDS = {"extract": run_extract, "policy_qa": run_policy_qa, "agent": run_agent, "workflow": run_workflow,
         "audit": run_audit}


def new_run_dir(base="runs/evals", label=None):
    return Path(base) / (datetime.now().strftime("%Y%m%d-%H%M%S") + (f"-{label}" if label else ""))
