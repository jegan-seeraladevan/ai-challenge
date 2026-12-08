"""Scorecard, regression gate and judge calibration (Challenge 13)."""
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from desk.evals.judge import agreement


def load_results(run_dir):
    path = Path(run_dir) / "results.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    latest = {}
    for r in rows:  # a re-check of a trial replaces the earlier record of that trial
        latest[(r["task"], r["trial"])] = r
    return list(latest.values())


def summarize(results):
    done = [r for r in results if r["status"] == "done"]
    by_task = defaultdict(list)
    for r in done:
        by_task[r["task"]].append(r)
    tasks = {}
    for tid, rs in sorted(by_task.items()):
        p = sum(bool(r["passed"]) for r in rs)
        m = [r["metrics"] for r in rs]
        fails = Counter(_first_failure(r) for r in rs if not r["passed"])
        tasks[tid] = {"kind": rs[0]["kind"], "outcome": rs[0].get("outcome"), "trials": len(rs), "passes": p,
                      "pass_rate": p / len(rs), "pass_any": p > 0, "pass_all": p == len(rs),
                      "steps": statistics.mean(x["steps"] for x in m),
                      "tool_errors": sum(x["tool_errors"] for x in m),
                      "cost": statistics.mean(x["cost"] for x in m), "seconds": statistics.mean(x["seconds"] for x in m),
                      "failures": dict(fails)}
    kinds = defaultdict(lambda: {"trials": 0, "passes": 0, "tasks": 0, "pass_all": 0})
    for t in tasks.values():
        for key in (t["kind"], f"outcome:{t['outcome']}"):
            k = kinds[key]
            k["trials"] += t["trials"]
            k["passes"] += t["passes"]
            k["tasks"] += 1
            k["pass_all"] += t["pass_all"]
    judged = [r for r in done if r.get("judge")]
    n = len(done)
    return {
        "tasks": tasks, "by_kind": {k: dict(v) for k, v in kinds.items()},
        "trials": n, "skipped": sum(r["status"] == "skipped" for r in results),
        "pass_rate": sum(bool(r["passed"]) for r in done) / n if n else 0.0,
        "tasks_total": len(tasks),
        "pass_at_least_once": sum(t["pass_any"] for t in tasks.values()),
        "pass_every_time": sum(t["pass_all"] for t in tasks.values()),
        "flaky": sorted(tid for tid, t in tasks.items() if t["pass_any"] and not t["pass_all"]),
        "cost": sum(r["metrics"]["cost"] for r in done),
        "seconds": sum(r["metrics"]["seconds"] for r in done),
        "tool_errors": sum(r["metrics"]["tool_errors"] for r in done),
        "judge_calls": len(judged), "judge_failed": sum(1 for r in judged if r["judge"]["pass"] is None),
        "variance": statistics.pvariance([t["pass_rate"] for t in tasks.values()]) if tasks else 0.0,
    }


def _first_failure(r):
    if r.get("error"):
        return "error: " + r["error"].split(":")[0]
    for c in r["checks"]:
        if not c["ok"]:
            return c["check"]
    if r.get("judge") and r["judge"]["pass"] is False:
        return "judge"
    return "?"


def format_scorecard(s, title="Desk eval scorecard", calibration=None):
    lines = [title, "=" * len(title),
             f"trials {s['trials']} ({s['skipped']} skipped) | pass rate {s['pass_rate']:.1%} | tasks "
             f"{s['tasks_total']}: pass at least once {s['pass_at_least_once']}, pass every time "
             f"{s['pass_every_time']}, flaky {len(s['flaky'])}",
             f"cost ${s['cost']:.4f} | model time {s['seconds']:.0f}s | tool errors {s['tool_errors']} | judge calls "
             f"{s['judge_calls']} ({s['judge_failed']} failed)", ""]
    lines.append(f"{'by kind':<22}{'tasks':>6}{'trials':>8}{'pass':>8}{'every time':>12}")
    for k, v in sorted(s["by_kind"].items(), key=lambda kv: (kv[0].startswith("outcome:"), kv[0])):
        lines.append(f"{k:<22}{v['tasks']:>6}{v['trials']:>8}{v['passes'] / v['trials']:>8.0%}"
                     f"{v['pass_all']:>8}/{v['tasks']:<3}")
    lines += ["", f"{'task':<12}{'kind':<10}{'outcome':<9}{'pass':>6}{'steps':>7}{'tool err':>9}{'cost':>9}"
                  f"{'secs':>7}  failures"]
    for tid, t in s["tasks"].items():
        mark = "" if t["pass_all"] else ("  ~" if t["pass_any"] else "  X")
        fails = ", ".join(f"{k} x{v}" for k, v in t["failures"].items())
        lines.append(f"{tid:<12}{t['kind']:<10}{t['outcome']:<9}{t['passes']:>3}/{t['trials']:<2}{t['steps']:>7.1f}"
                     f"{t['tool_errors']:>9}{t['cost']:>9.4f}{t['seconds']:>7.1f}  {fails}{mark}")
    lines.append("\n~ = flaky (passed some trials), X = failed every trial")
    if calibration:
        c = calibration
        lines.append(f"\njudge vs human labels: {c['n']} samples, agreement {c['agreement']:.0%}, Cohen's kappa "
                     f"{c['kappa']:.2f} (both pass {c['both_pass']}, both fail {c['both_fail']}, judge pass/human "
                     f"fail {c['judge_pass_human_fail']}, judge fail/human pass {c['judge_fail_human_pass']})")
    return "\n".join(lines)


def gate(summary, baseline, max_drop=0.10, min_rate=None):
    """CI gate. Fails when the trial pass rate falls more than max_drop below the baseline (or below min_rate), or
    when a task that passed every baseline trial now fails every trial (not noise: a broken behaviour). Names the
    tasks that used to pass every time and now do not."""
    base_rate = baseline["pass_rate"]
    floor = base_rate - max_drop
    if min_rate is not None:
        floor = max(floor, min_rate)
    regressed = sorted(tid for tid, t in summary["tasks"].items()
                       if baseline.get("pass_every_time", {}).get(tid) and not t["pass_all"])
    broken = [tid for tid in regressed if summary["tasks"][tid]["passes"] == 0]
    rate_ok = summary["pass_rate"] >= floor - 1e-9
    ok = rate_ok and not broken
    msg = (f"pass rate {summary['pass_rate']:.1%} vs baseline {base_rate:.1%} (allowed drop {max_drop:.0%}, floor "
           f"{floor:.1%}): {'OK' if rate_ok else 'FAILED'}")
    if regressed:
        msg += f"\nregressed (passed every time in the baseline): {', '.join(regressed)}"
    if broken:
        msg += f"\nFAILED: now fails every trial (passed every baseline trial): {', '.join(broken)}"
    return ok, msg


def baseline_from(summary, slice_name):
    return {"slice": slice_name, "pass_rate": round(summary["pass_rate"], 4), "trials": summary["trials"],
            "pass_every_time": {tid: t["pass_all"] for tid, t in summary["tasks"].items()}}


def regrade(results, tasks):
    """Re-run the code and trajectory graders on stored trial outputs (no model calls). The judge verdict is
    kept. Used after fixing a grader bug, so the fix is shown on the same trials."""
    from desk.evals.graders import check, trajectory
    by_id = {t["id"]: t for t in tasks}
    out = []
    for r in results:
        if r["status"] != "done" or r["task"] not in by_id:
            out.append(r)
            continue
        t = by_id[r["task"]]
        m = r["metrics"]
        stored = {**r, "steps": m["steps"], "cost": m["cost"], "seconds": m["seconds"]}
        checks = [check(c, stored) for c in t["checks"]]
        _, limit_checks = trajectory(stored, t.get("limits", {}))
        failed = [c for c in checks + limit_checks if not c["ok"]]
        judge_fail = bool(r.get("judge") and r["judge"]["pass"] is False)
        out.append({**r, "checks": checks + limit_checks,
                    "passed": r.get("error") is None and not failed and not judge_fail,
                    "regraded_from": r.get("regraded_from", r["passed"])})
    return out


def calibrate(results, labels):
    """labels: [{"sample": "task#trial", "human_pass": bool}] -> agreement with the judge on those trials."""
    by_key = {f"{r['task']}#{r['trial']}": r for r in results}
    pairs, rows = [], []
    for lab in labels:
        r = by_key.get(lab["sample"])
        if r is None or not r.get("judge") or r["judge"]["pass"] is None or lab.get("human_pass") is None:
            continue
        pairs.append((bool(lab["human_pass"]), bool(r["judge"]["pass"])))
        rows.append({"sample": lab["sample"], "human": lab["human_pass"], "judge": r["judge"]["pass"],
                     "judge_reason": r["judge"]["reason"], "note": lab.get("note", "")})
    return agreement(pairs), rows
