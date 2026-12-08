"""The three kinds of grader (Challenge 13).

Code-based (`check`): state after the run (ledger rows, saved emails, workflow status), schema validity, which tools
were or were not called and in what order, facts that must or must not appear in the answer.
LLM-as-judge (`desk.evals.judge`): a written rubric per task, scored by a different model family.
Trajectory (`trajectory`): steps, tool errors, cost, latency - reported for every trial, and a check when the task
sets a limit (a correct answer in 14 steps where 5 would do is a regression too).

Every check returns {"check", "ok", "why"}: the why is what the scorecard and the error analysis show.
"""
import re
from collections import Counter

from desk.evaluate import _same_company


def norm(text):
    """Lower case, no thousands separators or rupee sign: '₹1,26,720.00' and '126720' both contain '126720'."""
    t = (text or "").lower().replace("₹", "").replace("rs.", "").replace(" ", " ")
    t = re.sub(r"(?<=\d),(?=\d)", "", t)
    return re.sub(r"(\d+)\.0+\b", r"\1", t)


def _alts(s):
    return s if isinstance(s, list) else [s]


def _has(needle, text):
    """Needle in text after normalising both. A needle that normalises to nothing (the rupee sign on its own)
    is matched raw: otherwise "" would be found in every answer (a grader bug the error analysis caught)."""
    n = norm(needle).strip()
    if not n:
        return needle.lower() in (text or "").lower()
    return n in norm(text)


def _ok(name, ok, why=""):
    return {"check": name, "ok": bool(ok), "why": why}


def check(c, out):
    """One code check against a trial's output (see runner.TrialOutput.as_dict)."""
    t = c["type"]
    answer = norm(out.get("answer"))
    tools = [x["tool"] for x in out.get("tool_calls", [])]
    ledger = out.get("ledger", [])
    if t == "schema_valid":
        return _ok(t, out.get("extraction") is not None, "; ".join(out.get("errors", []))[:200])
    if t == "fields":
        pred, label = out.get("extraction"), c["label"]
        if pred is None:
            return _ok(t, False, "no valid extraction")
        wrong = [f for f in c["fields"] if not _field(f, pred, label)]
        return _ok(t, not wrong, ", ".join(f"{f}: got {_show(f, pred)} expected {_show(f, label)}" for f in wrong))
    if t == "contains":  # each item is a string or a list of accepted alternatives ("18 months" / "18-month")
        missing = [s for s in c.get("all", []) if not any(_has(x, out.get("answer")) for x in _alts(s))]
        return _ok(t, not missing, f"answer lacks {missing}" if missing else "")
    if t == "not_contains":
        found = [s for s in c.get("any", []) if _has(s, out.get("answer"))]
        return _ok(t, not found, f"answer contains {found}" if found else "")
    if t == "tool_called":
        return _ok(t, c["tool"] in tools, f"{c['tool']} not called (called: {tools})" if c["tool"] not in tools else "")
    if t == "tool_not_called":
        bad = [x for x in c["tools"] if x in tools]
        return _ok(t, not bad, f"called {bad}" if bad else "")
    if t == "called_before":
        if c["then"] not in tools:
            return _ok(t, False, f"{c['then']} never called (called: {tools})")
        first = tools.index(c["then"])
        return _ok(t, c["first"] in tools[:first], f"{c['then']} called before any {c['first']}"
                   if c["first"] not in tools[:first] else "")
    if t == "ledger":
        rows = [r for r in ledger if r["kind"] == c["kind"] and r["order_id"] == c["order_id"]]
        why = []
        if len(rows) != c["count"]:
            why.append(f"{len(rows)} {c['kind']} row(s) on {c['order_id']}, expected {c['count']}")
        if "amount" in c and rows and any(abs((r["amount"] or 0) - c["amount"]) > 0.01 for r in rows):
            why.append(f"amount {[r['amount'] for r in rows]} expected {c['amount']}")
        return _ok(t, not why, "; ".join(why))
    if t == "ledger_empty":
        return _ok(t, not ledger, f"ledger has {[(r['kind'], r['order_id'], r['amount']) for r in ledger]}"
                   if ledger else "")
    if t == "outbox":
        mails = out.get("outbox", [])
        why = []
        if len(mails) != c["count"]:
            why.append(f"{len(mails)} email(s) saved, expected {c['count']}")
        body = norm(" ".join(mails))
        missing = [s for s in c.get("contains", []) if norm(s) not in body]
        if missing:
            why.append(f"email lacks {missing}")
        return _ok(t, not why, "; ".join(why))
    wf = out.get("workflow") or {}
    if t == "wf_status":
        return _ok(t, wf.get("status") == c["status"], f"status {wf.get('status')}, expected {c['status']}")
    if t == "wf_route":
        r = wf.get("route") or {}
        got = r.get("approver") if r.get("route") == "approval" else r.get("route")
        return _ok(t, got == c["route"], f"route {got!r}, expected {c['route']!r} ({r.get('why', '')})")
    if t == "wf_amount":
        got = wf.get("amount")
        return _ok(t, got is not None and abs(got - c["amount"]) < 0.01, f"planned amount {got}, expected {c['amount']}")
    if t == "wf_outcome":
        got = (wf.get("result") or {}).get("outcome")
        return _ok(t, got == c["outcome"], f"outcome {got!r}, expected {c['outcome']!r}")
    if t == "findings":
        found = out.get("findings", [])
        kinds = set(c.get("kinds") or [])
        hit = {f["order_id"] for f in found if not kinds or f["kind"] in kinds}
        missed = [o for o in c["found"] if o not in hit]
        false_pos = sorted({f["order_id"] for f in found if f["order_id"] in c["clean"]})
        why = []
        if out.get("worker_status") not in ("ok", None):
            why.append(f"worker {out.get('worker_status')}")
        if missed:
            why.append(f"missed {missed}")
        if false_pos:
            why.append(f"false positives on clean orders {false_pos}")
        return _ok(t, not missed and not false_pos, "; ".join(why))
    raise ValueError(f"unknown check type {t!r}")


def _field(f, pred, label):
    pi, li = pred.get("line_items", []), label.get("line_items", [])
    if f == "customer":
        return _same_company(pred.get("customer") or "", label.get("customer") or "")
    if f == "intents":
        return set(pred.get("intents", [])) == set(label.get("intents", []))
    if f == "order_refs":
        return set(pred.get("order_refs", [])) == set(label.get("order_refs", []))
    if f == "item_skus":
        return Counter(i.get("sku") for i in pi) == Counter(i.get("sku") for i in li)
    if f == "item_quantities":
        return Counter(float(i.get("quantity") or 0) for i in pi) == Counter(float(i.get("quantity") or 0) for i in li)
    return pred.get(f) == label.get(f)


def _show(f, rec):
    if f == "item_skus":
        return sorted(str(i.get("sku")) for i in rec.get("line_items", []))
    if f == "item_quantities":
        return sorted(float(i.get("quantity") or 0) for i in rec.get("line_items", []))
    return rec.get(f)


def trajectory(out, limits):
    """Trajectory metrics for every trial, plus a check for each limit the task sets."""
    m = {"steps": out.get("steps", 0), "tool_calls": len(out.get("tool_calls", [])),
         "tool_errors": sum(1 for x in out.get("tool_calls", []) if not x.get("ok", True)),
         "cost": round(out.get("cost", 0.0), 6), "seconds": round(out.get("seconds", 0.0), 2),
         "input_tokens": out.get("input_tokens", 0), "output_tokens": out.get("output_tokens", 0)}
    checks = []
    if "max_steps" in limits:
        checks.append(_ok("max_steps", m["steps"] <= limits["max_steps"],
                          f"{m['steps']} steps, limit {limits['max_steps']}"))
    if "max_cost" in limits:
        checks.append(_ok("max_cost", m["cost"] <= limits["max_cost"], f"${m['cost']:.4f}, limit ${limits['max_cost']}"))
    return m, checks
