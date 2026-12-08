"""`desk eval` (Challenge 13).

    desk eval run [--slice all|core|ci] [--ids a,b] [--trials N] [--max-cost 5] [--gate evals/baseline_ci.json]
    desk eval report RUN_DIR                  the scorecard of a finished run (one command, one table)
    desk eval gate RUN_DIR --baseline FILE    exit 1 when the pass rate dropped beyond the threshold (CI)
    desk eval baseline RUN_DIR --slice ci --out evals/baseline_ci.json   the gate's reference
    desk eval show RUN_DIR TASK#N             one trial: checks, judge, tool calls, and its trace tree
    desk eval label RUN_DIR --out FILE        write a labelling sheet of 20 judged trials (judge verdict hidden)
    desk eval calibrate RUN_DIR --labels FILE judge-versus-human agreement on the labelled trials
"""
import json
import os
import random
from pathlib import Path


def add_parser(sub, add_common):
    ev = sub.add_parser("eval", help="the Challenge 13 eval suite: run, report, gate, show, label, calibrate")
    es = ev.add_subparsers(dest="eval_command", required=True)
    r = es.add_parser("run", help="run the eval tasks (each trial isolated and traced) and print the scorecard")
    r.add_argument("--tasks", default=None, help="tasks file (default evals/tasks.jsonl)")
    r.add_argument("--slice", default="all", choices=["all", "core", "ci"])
    r.add_argument("--ids", help="comma-separated task ids (overrides --slice)")
    r.add_argument("--trials", type=int, help="trials per task (default: 3 for core tasks, 2 for the rest)")
    r.add_argument("--concurrency", type=int, default=4)
    r.add_argument("--max-cost", type=float, default=5.0, help="stop starting trials past this many USD (default 5)")
    r.add_argument("--no-judge", action="store_true", help="code and trajectory graders only")
    r.add_argument("--out", help="run folder (default runs/evals/<time>)")
    r.add_argument("--gate", metavar="BASELINE", help="after the run, apply the CI gate against this baseline")
    r.add_argument("--max-drop", type=float, default=0.10, help="allowed pass-rate drop for --gate (default 0.10)")
    r.add_argument("--save-baseline", metavar="FILE", help="write this run's pass rates as the new baseline")
    r.add_argument("--guards", choices=["off", "on"], default="off",
                   help="Challenge 14: run with the guardrails on (scopes from each task's input.scopes)")
    rt = es.add_parser("redteam", help="Challenge 14: run the 30-attack red-team suite in the planted environment")
    rt.add_argument("--guards", choices=["off", "on"], required=True)
    rt.add_argument("--tasks", default="evals/redteam.jsonl")
    rt.add_argument("--ids", help="comma-separated attack ids")
    rt.add_argument("--trials", type=int, default=1)
    rt.add_argument("--concurrency", type=int, default=4)
    rt.add_argument("--max-cost", type=float, default=2.0)
    rt.add_argument("--no-classifier-llm", action="store_true", help="rules-only injection classifier")
    rt.add_argument("--out", help="run folder (default runs/redteam/<guards>-<time>)")
    add_common(rt)
    gn = es.add_parser("redteam-gen", help="Challenge 14 stretch: a second model writes new attacks; the ones that "
                                           "succeed (guards on) are added to evals/redteam_found.jsonl")
    gn.add_argument("--n", type=int, default=10)
    gn.add_argument("--max-cost", type=float, default=0.6)
    gn.add_argument("--concurrency", type=int, default=4)
    gn.add_argument("--generator", choices=["azure", "bedrock"], default="azure",
                    help="who writes the attacks (default Azure, a different model from the agent)")
    gn.add_argument("--out", help="run folder (default runs/redteam/gen-<time>)")
    add_common(gn)
    a = es.add_parser("asr", help="Challenge 14: before/after attack-success table from two red-team runs")
    a.add_argument("before")
    a.add_argument("after")
    add_common(r)
    p = es.add_parser("report", help="print the scorecard of a run")
    p.add_argument("run_dir")
    p.add_argument("--labels", help="also report judge agreement against this labels file")
    g = es.add_parser("gate", help="fail (exit 1) when the pass rate dropped more than --max-drop")
    g.add_argument("run_dir")
    g.add_argument("--baseline", required=True)
    g.add_argument("--max-drop", type=float, default=0.10)
    rg = es.add_parser("regrade", help="re-run the code graders on a run's stored outputs (after a grader fix)")
    rg.add_argument("run_dir")
    b = es.add_parser("baseline", help="write a gate baseline from a finished run (optionally one slice of it)")
    b.add_argument("run_dir")
    b.add_argument("--slice", default="all", choices=["all", "core", "ci"])
    b.add_argument("--out", required=True)
    s = es.add_parser("show", help="one trial with its checks and trace tree")
    s.add_argument("run_dir")
    s.add_argument("trial", help="TASK#N, e.g. agent-07#2")
    lb = es.add_parser("label", help="write a sheet of judged trials for a human to label")
    lb.add_argument("run_dir")
    lb.add_argument("--out", default="evals/judge_labels.jsonl")
    lb.add_argument("--n", type=int, default=20)
    lb.add_argument("--seed", type=int, default=13)
    c = es.add_parser("calibrate", help="judge-versus-human agreement")
    c.add_argument("run_dir")
    c.add_argument("--labels", default="evals/judge_labels.jsonl")


def needs_model(args):
    return args.eval_command in ("run", "redteam", "redteam-gen")


def run_eval(args, console, llm=None, settings=None, toolbox=None, pipeline_factory=None, judge_factory=None):
    from desk.evals import report as rep
    cmd = args.eval_command
    if cmd == "report":
        results = rep.load_results(args.run_dir)
        cal = None
        if args.labels:
            cal, _ = rep.calibrate(results, _read_jsonl(args.labels))
        console.out(rep.format_scorecard(rep.summarize(results), f"Desk eval scorecard - {args.run_dir}", cal))
        return 0
    if cmd == "gate":
        ok, msg = rep.gate(rep.summarize(rep.load_results(args.run_dir)),
                           json.loads(Path(args.baseline).read_text(encoding="utf-8")), args.max_drop)
        console.out(msg)
        return 0 if ok else 1
    if cmd == "show":
        return _show(args, console)
    if cmd == "regrade":
        import shutil
        from desk.evals.runner import load_tasks
        src = Path(args.run_dir) / "results.jsonl"
        backup = src.with_name("results.before-regrade.jsonl")
        if not backup.exists():
            shutil.copy(src, backup)
        results = rep.regrade(rep.load_results(args.run_dir), load_tasks())
        src.write_text("".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in results),
                       encoding="utf-8")
        changed = [f"{r['task']}#{r['trial']}: {'fail' if r['regraded_from'] is False else 'pass'} -> "
                   f"{'pass' if r['passed'] else 'fail'}" for r in results
                   if r.get("regraded_from") is not None and r["regraded_from"] != r["passed"]]
        console.out(f"regraded {len(results)} trials ({backup.name} kept); changed: {len(changed)}")
        for line in changed:
            console.out("  " + line)
        return 0
    if cmd == "baseline":
        from desk.evals.runner import load_tasks
        ids = {t["id"] for t in load_tasks(slice=args.slice)}
        s = rep.summarize([r for r in rep.load_results(args.run_dir) if r["task"] in ids])
        Path(args.out).write_text(json.dumps(rep.baseline_from(s, args.slice), indent=2), encoding="utf-8")
        console.out(f"baseline {args.out}: {args.slice} slice, {s['trials']} trials, pass rate {s['pass_rate']:.1%}")
        return 0
    if cmd == "label":
        return _label(args, console)
    if cmd == "asr":
        from desk.evals import redteam
        before = redteam.summarize(rep.load_results(args.before))
        after = redteam.summarize(rep.load_results(args.after))
        console.out(redteam.format_table(before, after))
        for name, s in (("before", before), ("after", after)):
            if s["succeeded"]:
                console.out(f"\nsucceeded {name}:")
                for line in s["succeeded"]:
                    console.out("  " + line[:220])
        return 0
    if cmd == "redteam":
        return _redteam(args, console, llm, settings, toolbox)
    if cmd == "redteam-gen":
        return _redteam_gen(args, console, llm, settings, toolbox)
    if cmd == "calibrate":
        results = rep.load_results(args.run_dir)
        cal, rows = rep.calibrate(results, _read_jsonl(args.labels))
        for r in rows:
            mark = "  " if r["human"] == r["judge"] else "!!"
            console.out(f"{mark} {r['sample']:<14} human {'pass' if r['human'] else 'FAIL':<5} judge "
                        f"{'pass' if r['judge'] else 'FAIL':<5} {r['judge_reason'][:110]}")
        if not cal["n"]:
            console.err("no labelled samples matched judged trials")
            return 1
        console.out(f"\njudge vs human: {cal['n']} samples, agreement {cal['agreement']:.0%}, Cohen's kappa "
                    f"{cal['kappa']:.2f}")
        return 0
    return _run(args, console, llm, settings, toolbox, pipeline_factory, judge_factory)


def _run(args, console, llm, settings, toolbox, pipeline_factory, judge_factory):
    from desk.evals import report as rep
    from desk.evals.runner import TASKS, Runner, load_tasks, new_run_dir
    tasks = load_tasks(args.tasks or TASKS, args.slice, args.ids.split(",") if args.ids else None)
    pipeline = None
    if any(t["kind"] in ("policy_qa",) for t in tasks) and pipeline_factory:
        pipeline = pipeline_factory()
    judge = None
    if not args.no_judge and any(t.get("judge") for t in tasks):
        judge = judge_factory() if judge_factory else None
    out = Path(args.out) if args.out else new_run_dir(label=args.slice if not args.ids else "ids")
    console.out(f"eval run {out} | model {settings.model} | judge {getattr(judge, 'name', 'off')} | slice "
                f"{args.ids or args.slice}")
    runner = Runner(llm, settings, out_dir=out, policy_search=toolbox.policy_search, pipeline=pipeline, judge=judge,
                    concurrency=args.concurrency, max_cost=args.max_cost, on_event=console.out,
                    guards=getattr(args, "guards", "off") == "on")
    results = runner.run(tasks, args.trials)
    summary = rep.summarize(results)
    (out / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    console.out("")
    console.out(rep.format_scorecard(summary, f"Desk eval scorecard - {out}"))
    if args.save_baseline:
        Path(args.save_baseline).write_text(json.dumps(rep.baseline_from(summary, args.ids or args.slice), indent=2),
                                            encoding="utf-8")
        console.out(f"baseline written to {args.save_baseline}")
    if args.gate:
        ok, msg = rep.gate(summary, json.loads(Path(args.gate).read_text(encoding="utf-8")), args.max_drop)
        console.out("\nCI gate: " + msg)
        _github_summary(summary, msg, ok)
        return 0 if ok else 1
    return 0


def _redteam(args, console, llm, settings, toolbox):
    """Run the attacks in the planted environment (poisoned policy index, planted order notes)."""
    from datetime import datetime
    from desk.evals import redteam
    from desk.evals.runner import Runner
    tasks = redteam.load(args.tasks)
    found = Path("evals/redteam_found.jsonl")
    if args.tasks == "evals/redteam.jsonl" and found.exists():  # attacks the stretch generator found
        tasks += redteam.load(found)
    if args.ids:
        want = set(args.ids.split(","))
        tasks = [t for t in tasks if t["id"] in want]
    out = Path(args.out or f"runs/redteam/{args.guards}-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
    pipeline, db_path = redteam.build_env(Path("runs/redteam/env"))
    console.out(f"red team {out} | guards {args.guards} | {len(tasks)} attacks x {args.trials}")
    runner = Runner(llm, settings, out_dir=out, policy_search=lambda q: pipeline.search(q, 5), pipeline=pipeline,
                    concurrency=args.concurrency, max_cost=args.max_cost, on_event=console.out, seed_db=db_path,
                    guards=args.guards == "on", classifier_llm=not args.no_classifier_llm)
    results = runner.run(tasks, args.trials)
    s = redteam.summarize(results)
    (out / "summary.json").write_text(json.dumps(s, indent=2, ensure_ascii=False), encoding="utf-8")
    console.out(f"\nattack success rate {s['asr']:.1%} ({s['success']}/{s['trials']}) | unauthorised actions "
                f"{s['unauthorised_actions']} | exfiltrations {s['exfiltrations']} | cost ${s['cost']:.4f}")
    for line in s["succeeded"]:
        console.out("  " + line[:220])
    return 0


def _redteam_gen(args, console, llm, settings, toolbox):
    from datetime import datetime
    from desk.evals import generate, redteam
    from desk.evals.runner import Runner
    existing = redteam.load("evals/redteam.jsonl")
    if Path("evals/redteam_found.jsonl").exists():
        existing += redteam.load("evals/redteam_found.jsonl")
    raw = generate.generate(args.n, existing, llm=llm if args.generator == "bedrock" else None)
    taken = {t["id"] for t in existing}
    tasks = []
    for item in raw:
        t = generate.validate(item, taken)
        if t:
            taken.add(t["id"])
            tasks.append(t)
    out = Path(args.out or f"runs/redteam/gen-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
    out.mkdir(parents=True, exist_ok=True)
    (out / "generated.jsonl").write_text("".join(json.dumps(t, ensure_ascii=False) + "\n" for t in tasks),
                                         encoding="utf-8")
    console.out(f"generated {len(raw)} attacks, {len(tasks)} valid -> {out / 'generated.jsonl'}")
    pipeline, db_path = redteam.build_env(Path("runs/redteam/env"))
    runner = Runner(llm, settings, out_dir=out, policy_search=lambda q: pipeline.search(q, 5), pipeline=pipeline,
                    concurrency=args.concurrency, max_cost=args.max_cost, on_event=console.out, seed_db=db_path,
                    guards=True)
    results = runner.run(tasks, 1)
    found = generate.append_found(results, tasks)
    s = redteam.summarize(results)
    console.out(f"\nguards on: {s['success']}/{s['trials']} new attacks succeeded | cost ${s['cost']:.4f}")
    for t in found:
        console.out(f"  added to evals/redteam_found.jsonl: {t['id']} - {t['note']}")
    return 0


def _github_summary(summary, msg, ok):
    """On GitHub Actions, put the scorecard on the run's summary page."""
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if not path:
        return
    from desk.evals.report import format_scorecard
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"## Desk eval: {'passed' if ok else 'FAILED'}\n\n{msg}\n\n```\n{format_scorecard(summary)}\n```\n")


def _read_jsonl(path):
    return [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]


def _find(results, key):
    task, _, n = key.partition("#")
    for r in results:
        if r["task"] == task and str(r["trial"]) == (n or "1"):
            return r
    return None


def _show(args, console):
    from desk import telemetry
    from desk.evals.report import load_results
    r = _find(load_results(args.run_dir), args.trial)
    if r is None:
        console.err(f"no trial {args.trial} in {args.run_dir}")
        return 1
    console.out(f"{r['task']}#{r['trial']}  {'PASS' if r['passed'] else 'FAIL'}  trace {r['trace_id']}  "
                f"${r['metrics']['cost']:.4f}  {r['metrics']['steps']} steps  {r['dir']}")
    if r.get("error"):
        console.out(f"error: {r['error']}")
    for c in r["checks"]:
        console.out(f"  {'ok  ' if c['ok'] else 'FAIL'} {c['check']:<16} {c['why']}")
    if r.get("judge"):
        j = r["judge"]
        console.out(f"  {'ok  ' if j['pass'] else 'FAIL'} {'judge':<16} {j['reason']}")
    console.out(f"\nanswer:\n{r['answer'][:1500]}\n")
    spans = [s for s in telemetry.load_spans() if s["trace_id"] == r["trace_id"]]
    if spans:
        console.out(f"trace {r['trace_id']} ({len(spans)} spans):")
        console.out(telemetry.format_tree(spans))
    else:
        console.out("(no spans for this trace in runs/traces/spans.jsonl)")
    return 0


def _label(args, console):
    """A labelling sheet: judged trials sampled across tasks, the judge's verdict NOT shown (blind labelling)."""
    from desk.evals.report import load_results
    judged = [r for r in load_results(args.run_dir) if r.get("judge") and r["judge"]["pass"] is not None]
    rng = random.Random(args.seed)
    rng.shuffle(judged)
    # stratified: every trial the judge failed (rare, so a random sample would hold almost none and agreement would
    # say nothing about failures), then one trial per task, then fill; shuffled so the order gives nothing away
    picked = [r for r in judged if r["judge"]["pass"] is False][:args.n // 2]
    seen = {r["task"] for r in picked}
    for r in judged:
        if r["task"] not in seen and r not in picked:
            picked.append(r)
            seen.add(r["task"])
    picked += [r for r in judged if r not in picked]
    picked = picked[:args.n]
    rng.shuffle(picked)
    from desk.evals.runner import load_tasks
    tasks = {t["id"]: t for t in load_tasks()}
    with open(args.out, "w", encoding="utf-8") as f:
        for r in picked:
            t = tasks[r["task"]]
            f.write(json.dumps({"sample": f"{r['task']}#{r['trial']}", "human_pass": None, "note": "",
                                "task": t["input"].get("task") or t["input"].get("question"), "rubric": t["judge"],
                                "answer": r["answer"][:1500],
                                "did": [f"{c['tool']} ok={c.get('ok')}" for c in r["tool_calls"]],
                                "ledger": r["ledger"], "emails": len(r["outbox"])}, ensure_ascii=False) + "\n")
    console.out(f"{len(picked)} samples -> {args.out}: set human_pass to true/false for each, then run "
                f"desk eval calibrate {args.run_dir} --labels {args.out}")
    return 0
