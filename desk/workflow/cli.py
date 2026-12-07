"""`desk refund ...` (Challenge 11): submit refund requests, run the worker, decide approvals, read timelines.

    desk refund submit "message" [--request-id ID] [--run]    queue a request (once per request id)
    desk refund worker [--once] [--escalate-hours 24]        claim queued / orphaned runs and execute them
    desk refund pending                                       approvals waiting for a person
    desk refund approve RUN --by NAME [--amount X] [--note]   approve (optionally with an edited amount)
    desk refund reject RUN --by NAME [--note]
    desk refund list [--status S] | show RUN | timeline RUN
    desk refund serve [--port 8780]                           the same decisions over HTTP
    desk refund replay RUN --from STEP [--prompt NAME=FILE]   stretch: re-run from a checkpoint, changed prompt
"""
import json
import os
import sys
from pathlib import Path

from desk.ledger import Ledger
from desk.workflow.engine import DecisionError, Engine
from desk.workflow.refund import REGISTRY, Services, rupees


def add_parser(sub, add_common):
    rf = sub.add_parser("refund", help="the durable refund workflow (Challenge 11)")
    rf.add_argument("--db", default=".desk/workflows.db", help="workflow state (default .desk/workflows.db)")
    rf.add_argument("--ledger", default=".desk/ledger.db", help="where refunds are recorded")
    rf.add_argument("--outbox", default="outbox", help="folder for the customer email drafts")
    add_common(rf)
    cmd = rf.add_subparsers(dest="refund_command", required=True)
    s = cmd.add_parser("submit", help="queue a refund request")
    s.add_argument("message", nargs="?", help="the customer's message (or --file)")
    s.add_argument("--file", help="read the message from a file")
    s.add_argument("--request-id", help="the request's own id: submitting it again does not start a second run")
    s.add_argument("--run", action="store_true", help="also execute it now (until it finishes or waits)")
    w = cmd.add_parser("worker", help="execute queued runs and runs whose worker died")
    w.add_argument("--once", action="store_true", help="drain what is runnable, then exit")
    w.add_argument("--poll", type=float, default=1.0, help="seconds between polls (default 1)")
    w.add_argument("--escalate-hours", type=float, default=24.0, help="escalate unanswered approvals (default 24)")
    cmd.add_parser("pending", help="approvals waiting for a decision")
    for name in ("approve", "reject"):
        d = cmd.add_parser(name, help=f"{name} a waiting refund")
        d.add_argument("run_id")
        d.add_argument("--by", required=True, help="who decides (name and role)")
        d.add_argument("--note")
        if name == "approve":
            d.add_argument("--amount", type=float, help="approve a different (lower) amount")
    ls = cmd.add_parser("list", help="workflow runs")
    ls.add_argument("--status")
    sh = cmd.add_parser("show", help="one run: input, steps, result")
    sh.add_argument("run_id")
    t = cmd.add_parser("timeline", help="every transition of one run, in order")
    t.add_argument("run_id")
    sv = cmd.add_parser("serve", help="approval endpoint over HTTP")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8780)
    rp = cmd.add_parser("replay", help="stretch: a new run from a checkpoint, optionally with changed prompts")
    rp.add_argument("run_id")
    rp.add_argument("--from", dest="from_step", required=True, help="the first step to run again")
    rp.add_argument("--prompt", action="append", default=[], metavar="NAME=FILE",
                    help="replace a prompt (classify, policy_check, compute_amount, notify_draft, notify_critique)")
    rp.add_argument("--run", action="store_true", help="execute it now")
    return rf


def _crash_hook():
    point = os.getenv("DESK_WF_CRASH")  # demo of a crash between paying and recording that we paid

    def crash(at):
        if at == point:
            print(f"!! DESK_WF_CRASH={at}: the worker dies now", file=sys.stderr, flush=True)
            os._exit(9)
    return crash if point else None


def format_timeline(engine, run_id):
    run = engine.run_row(run_id)
    lines = [f"{run_id}  workflow={run['workflow']}  status={run['status']}  created {run['created']}"]
    t0 = None
    from datetime import datetime
    for e in engine.timeline(run_id):
        t = datetime.fromisoformat(e["time"])
        t0 = t0 or t
        d = dict(e["detail"])
        if e["kind"] == "status":
            text = f"{d.pop('frm')} -> {d.pop('to')}"
        else:
            text = e["kind"] + (f" {e['step']}" if e["step"] else "")
        d.pop("trace", None)
        extra = "  ".join(f"{k}={v if not isinstance(v, (dict, list)) else json.dumps(v, ensure_ascii=False)}"
                          for k, v in d.items() if v not in (None, "", [], {}))
        if len(extra) > 170:
            extra = extra[:167] + "..."
        lines.append(f"  +{(t - t0).total_seconds():8.2f}s  {text:<34} {extra}  [{e['worker']}]")
    if run["result"]:
        lines.append("  result: " + json.dumps(run["result"], ensure_ascii=False))
    return "\n".join(lines)


def _format_pending(p):
    r = p["request"]
    return (f"{p['run_id']}  {r['order_id']} {r['customer']}  {rupees(r['amount'])} (max {rupees(r['max_amount'])})\n"
            f"    needs: {r['approver']} - {r['why']}\n    reason: {r['reason']}\n    rule: {r['rule']}\n"
            f"    fraud: {r['fraud']['level']} {'; '.join(r['fraud']['signals'])}\n"
            f"    waiting since {p['requested']}" + (f"  ESCALATED to {r['escalate_to']} at {p['escalated']}"
                                                      if p["escalated"] else ""))


def run_refund(args, console, services_factory):
    engine = Engine(args.db)
    c = args.refund_command

    def services():
        return services_factory(args)

    def on_run(run_id, status):
        row = engine.run_row(run_id)
        console.out(f"{run_id}: {status}" + (f"  {json.dumps(row['result'], ensure_ascii=False)}"
                                             if row["result"] else ""))
        if status == "waiting":
            p = engine.approval(run_id)
            console.out(f"  waiting for {p['request']['approver']}: {p['request']['why']}")
    if c == "submit":
        message = Path(args.file).read_text(encoding="utf-8") if args.file else args.message
        if not message:
            console.err("Error: give the message or --file")
            return 2
        run_id, created = engine.submit("refund", {"message": message}, request_key=args.request_id)
        console.out(f"{run_id}: {'queued' if created else 'already submitted (same request id) - status ' + engine.run_row(run_id)['status']}")
        if args.run and engine.claim(run_id):
            on_run(run_id, engine.execute(run_id, REGISTRY, services()))
        return 0
    if c == "worker":
        console.out(f"worker {engine.worker} on {args.db}" + (" (once)" if args.once else " - Ctrl+C to stop"))
        try:
            n = engine.work(REGISTRY, services(), once=args.once, poll=args.poll, on_run=on_run,
                            escalate_after=args.escalate_hours * 3600)
        except KeyboardInterrupt:
            return 130
        console.out(f"{n} run(s) executed")
        return 0
    if c == "pending":
        for p in engine.pending_approvals():
            console.out(_format_pending(p))
        return 0
    if c in ("approve", "reject"):
        try:
            engine.decide(args.run_id, c, args.by, getattr(args, "amount", None), args.note)
        except (DecisionError, KeyError) as exc:
            console.err(f"Error: {exc}")
            return 2
        console.out(f"{args.run_id}: {c}d by {args.by} - queued for the worker")
        return 0
    if c == "list":
        for r in engine.runs(args.status):
            console.out(f"{r['id']}  {r['status']:<10} {r['updated']}")
        return 0
    if c == "show":
        run = engine.run_row(args.run_id)
        console.out(json.dumps({**run, "steps": engine.steps(args.run_id)}, ensure_ascii=False, indent=2))
        return 0
    if c == "timeline":
        try:
            console.out(format_timeline(engine, args.run_id))
        except KeyError as exc:
            console.err(f"Error: {exc}")
            return 2
        return 0
    if c == "replay":
        prompts = {}
        for p in args.prompt:
            name, _, path = p.partition("=")
            prompts[name] = Path(path).read_text(encoding="utf-8")
        new_id = engine.replay(args.run_id, args.from_step, prompts)
        console.out(f"{new_id}: replay of {args.run_id} from {args.from_step}")
        if args.run and engine.claim(new_id):
            on_run(new_id, engine.execute(new_id, REGISTRY, services()))
        return 0
    if c == "serve":
        import uvicorn
        uvicorn.run(make_app(engine), host=args.host, port=args.port)
        return 0
    return 2


def make_services(args, llm, toolbox):
    from desk.tools import ToolBox  # noqa: F401 - the toolbox comes from the CLI's factory
    return Services(llm=llm, toolbox=toolbox, ledger=Ledger(args.ledger), outbox=args.outbox, crash=_crash_hook())


def make_app(engine, token=None):
    """GET /refunds/pending, GET /refunds/{id}, GET /refunds/{id}/timeline, POST /refunds/{id}/decision
    with JSON {decision: approve|reject, approver, amount?, note?}. With DESK_APPROVER_TOKEN set, POST needs
    `Authorization: Bearer <token>`."""
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    token = token if token is not None else os.getenv("DESK_APPROVER_TOKEN")

    async def pending(request):
        return JSONResponse(engine.pending_approvals())

    async def show(request):
        try:
            run = engine.run_row(request.path_params["run_id"])
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse({**run, "approval": engine.approval(run["id"])})

    async def timeline(request):
        return JSONResponse(engine.timeline(request.path_params["run_id"]))

    async def decision(request):
        if token and request.headers.get("authorization") != f"Bearer {token}":
            return JSONResponse({"error": "unauthorised"}, status_code=401)
        try:
            body = await request.json()
            engine.decide(request.path_params["run_id"], body.get("decision"), body.get("approver"),
                          body.get("amount"), body.get("note"))
        except (DecisionError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse({"run_id": request.path_params["run_id"], "status": "queued", **body})

    return Starlette(routes=[Route("/refunds/pending", pending), Route("/refunds/{run_id}", show),
                             Route("/refunds/{run_id}/timeline", timeline),
                             Route("/refunds/{run_id}/decision", decision, methods=["POST"])])
