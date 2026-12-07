"""CLI for Challenge 12.

    desk audit "Audit all 500 orders from last quarter ..." [--cap 8] [--concurrency 5] [--a2a URL]
               [--orchestrator-prompt FILE] [--out runs/audit-...]
    desk audit-score runs/audit-...     how many of the 10 planted pricing mismatches were found
    desk a2a-serve [--port 8790]        the pricing auditor as an A2A agent
"""
import json
from datetime import datetime
from pathlib import Path

from desk.agent import Budget

DEFAULT_TASK = ("Audit all 500 orders from last quarter. Find pricing mismatches against the catalog and policy "
                "violations, and summarise by customer.")


def add_parsers(sub, add_common):
    a = sub.add_parser("audit", help="multi-agent audit: orchestrator + parallel subagents (Challenge 12)")
    a.add_argument("task", nargs="?", default=DEFAULT_TASK)
    a.add_argument("--cap", type=float, default=8.0, help="USD for the whole audit, all agents (default 8)")
    a.add_argument("--concurrency", type=int, default=5, help="subagents at the same time (default 5)")
    a.add_argument("--worker-cost", type=float, default=0.45, help="USD cap per subagent (default 0.45)")
    a.add_argument("--worker-steps", type=int, default=14, help="step cap per subagent (default 14)")
    a.add_argument("--a2a", metavar="URL", help="run pricing batches on this A2A agent")
    a.add_argument("--orchestrator-prompt", metavar="FILE", help="replace the orchestrator's system prompt")
    a.add_argument("--out", help="run folder (default runs/audit-<time>)")
    add_common(a)
    s = sub.add_parser("audit-score", help="score an audit against the planted pricing mismatches")
    s.add_argument("run_dir")
    s.add_argument("--key", default="seed/answer_key/planted_mismatches.json")
    v = sub.add_parser("a2a-serve", help="serve the pricing auditor as an A2A agent")
    v.add_argument("--host", default="127.0.0.1")
    v.add_argument("--port", type=int, default=8790)
    add_common(v)


def run_score(args, console):
    from desk.multi.orchestrator import score
    s = score(args.run_dir, args.key)
    console.out(f"planted pricing mismatches found: {s['found']} of {s['planted']}")
    for r in s["rows"]:
        console.out(f"  {'FOUND ' if r['found'] else 'missed'} {r['order_id']} {r['type']:<24} "
                    f"{', '.join(r['by']) or '-'} {', '.join(r['kinds'])}")
    console.out(f"other pricing findings (orders without a planted mismatch): {s['other_pricing_findings']}")
    for e in s["other_examples"]:
        console.out(f"  {e}")
    console.out(f"policy findings: {s['policy_findings']}")
    return 0


def run_audit(args, llm, settings, console, toolbox):
    from desk.multi.orchestrator import Audit, fail_hook_from_env, score
    out = Path(args.out or f"runs/audit-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
    client = None
    if args.a2a:
        from desk.multi.a2a_service import A2APricingClient
        client = A2APricingClient(args.a2a)
        card = client.fetch_card()
        console.out(f"A2A: {card['name']} v{card['version']} at {args.a2a} | skills: "
                    + ", ".join(s["id"] for s in card.get("skills", [])))
    prompt = Path(args.orchestrator_prompt).read_text(encoding="utf-8") if args.orchestrator_prompt else None
    audit = Audit(llm, settings, root=out, cap=args.cap, concurrency=args.concurrency,
                  worker_budget=Budget(max_steps=args.worker_steps, max_tokens=600_000, max_cost=args.worker_cost,
                                       timeout_seconds=600),
                  policy_search=toolbox.policy_search, today=toolbox.today, pricing_client=client,
                  fail=fail_hook_from_env(), orchestrator_prompt=prompt, on_event=console.out)
    console.out(f"audit {out} | cap ${args.cap:.2f} | {args.concurrency} at a time | per worker "
                f"${args.worker_cost:.2f} / {args.worker_steps} steps" + (" | pricing over A2A" if client else ""))
    lead, m = audit.run(args.task)
    console.out("\n" + lead.answer.strip())
    console.out("-" * 72)
    console.out(f"wall clock {m['wall_seconds']:.0f}s | cost ${m['total_cost']:.4f} | tokens in "
                f"{m['total_input_tokens']:,} out {m['total_output_tokens']:,} | lead stopped: {lead.stop_reason}")
    for role, b in m["by_role"].items():
        console.out(f"  {role:<12} {b['agents']:>3} agent(s)  in {b['input_tokens']:>10,}  out {b['output_tokens']:>8,}"
                    f"  ${b['cost']:.4f}  {b['seconds']:.0f}s agent time")
    if (out / "blackboard" / "findings.json").exists() or any((out / "blackboard").glob("pricing-*.json")):
        s = score(out)
        console.out(f"planted pricing mismatches found: {s['found']} of {s['planted']} (see desk audit-score {out})")
    console.out(f"metrics: {out / 'metrics.json'}")
    return 0


def run_serve(args, llm, settings, toolbox):
    import uvicorn
    from desk.multi.a2a_service import make_app
    url = f"http://{args.host}:{args.port}"
    app = make_app(url, llm, settings, policy_search=toolbox.policy_search, today=toolbox.today)
    print(f"pricing auditor (A2A) at {url} - agent card {url}/.well-known/agent-card.json", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0
