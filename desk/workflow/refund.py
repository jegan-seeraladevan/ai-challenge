"""The refund workflow (Challenge 11). The order of the steps is fixed in code; the model only judges inside steps.

    classify            prompt chaining: message -> {intent, order_id, reason, requested amount}
    fetch_order         the order record (get_order)
    fraud_check  |      parallelisation: both run at the same time
    policy_check |      (fraud = deterministic signals; policy = RAG over the policies + a structured verdict)
    compute_amount      the model writes an expression, code evaluates it (safe_eval) and caps it
    route               routing, by code: reject | auto (<= ₹5,000) | Customer Operations Manager (<= ₹50,000)
                        | Finance Director (above), and any medium fraud signal goes to a person
    approval            human in the loop: the run waits; approve, reject or approve with an edited amount
    execute_refund      a side effect with idempotency key refund:<run>, passed to the ledger as well
    notify_*            evaluator-optimiser: draft -> critique -> revise, at most 2 revisions, then save

Challenge 14 (when Services.guard is set): the classify step already is a quarantined reader (no tools, a fixed
schema). screen_input runs the injection classifier on the message; a flagged message is a fraud signal, so the
refund goes to a person and the customer's free text is not reused. Policy excerpts flagged as injections are
dropped before the policy check, the refund is paid to the order's own customer by code, and the outgoing email
must pass the outbound policy (no foreign addresses or links, no other customers' data, no echoed instructions).
"""
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from desk.harness.verify import check_draft
from desk.prompts import (WF_AMOUNT_PROMPT, WF_CLASSIFY_PROMPT, WF_CRITIQUE_PROMPT, WF_DRAFT_PROMPT,
                          WF_POLICY_PROMPT)
from desk.tools import ToolError, safe_eval

AUTO_LIMIT, MANAGER_LIMIT = 5_000, 50_000
MANAGER, DIRECTOR = "Customer Operations Manager", "Finance Director"
ESCALATE_TO = {MANAGER: DIRECTOR, DIRECTOR: "Managing Director"}
MAX_REVISIONS = 2


# The policy search query comes from the reason category, not the customer's words: free text about a product
# ("1 HP dewatering pump ... cracked casing") retrieves catalog rows instead of policy (seen in the first real run).
POLICY_QUERIES = {
    "damaged": "goods damaged in transit or on delivery: refund, replacement and reporting window",
    "wrong_item": "incorrect items shipped: refund, replacement and reporting window",
    "missing_item": "short shipment or missing items: refund or replacement",
    "late_delivery": "late delivery compensation, cancellation and shipping fee refund",
    "return_unopened": "returning unopened items in original packaging: window and refund",
    "return_opened": "returning opened or used items: restocking fee and window",
    "price_error": "price errors and quote corrections: refund of the difference",
    "cancelled_order": "cancelling an order and refunding what was paid",
    "other": "refund eligibility",
}


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Classification(_M):
    intent: Literal["refund", "other"]
    order_id: str | None
    reason: Literal["damaged", "wrong_item", "missing_item", "late_delivery", "return_unopened", "return_opened",
                    "price_error", "cancelled_order", "other"]
    reason_detail: str
    items: str
    requested_amount: float | None


class PolicyVerdict(_M):
    eligible: bool
    rule: str
    refund_basis: str
    citations: list[str]


class AmountPlan(_M):
    expression: str
    explanation: str


class Draft(_M):
    subject: str
    body: str


class Critique(_M):
    ok: bool
    problems: list[str]


@dataclass
class Services:
    llm: object
    toolbox: object          # desk.tools.ToolBox with policy_search
    ledger: object           # desk.ledger.Ledger
    db_path: str = "data/orders.db"
    outbox: str = "outbox"
    crash: object = None     # test/demo hook: crash(point) may kill the process at a named point
    usage: list = field(default_factory=list)
    guard: object = None     # Challenge 14: desk.guard.Guard (classifier, allow-lists, outbound policy)

    def ask(self, system, user, model):
        answer = self.llm.structured([{"role": "user", "content": user}], system=system,
                                     schema=model.model_json_schema())
        self.usage.append((answer.input_tokens, answer.output_tokens))
        return model.model_validate_json(answer.text).model_dump()


def rupees(x):
    whole, frac = f"{x:.2f}".split(".")
    head, tail = whole[:-3], whole[-3:]
    head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head) if head else ""
    return f"₹{head + ',' if head else ''}{tail}.{frac}"


def customer_email(db_path, order_id):
    db = sqlite3.connect(db_path)
    try:
        row = db.execute("SELECT c.email, c.contact_name, c.name FROM orders o JOIN customers c ON c.id=o.customer_id "
                         "WHERE o.id=?", (order_id,)).fetchone()
    finally:
        db.close()
    return {"email": row[0], "contact": row[1], "company": row[2]} if row else None


def fraud_signals(order, cls, ledger, engine, run_id):
    """Deterministic: no model. Returns {level: low|medium|high, signals: [...]}."""
    oid, total = order["id"], float(order["total"])
    refunds = [a for a in ledger.actions("refund") if a["order_id"] == oid]
    done = round(sum(a["amount"] for a in refunds), 2)
    signals, level = [], "low"

    def flag(lvl, text):
        nonlocal level
        signals.append(text)
        if ("low", "medium", "high").index(lvl) > ("low", "medium", "high").index(level):
            level = lvl
    if done >= total - 0.005:
        flag("high", f"{oid} is already fully refunded ({rupees(done)} of {rupees(total)})")
    elif refunds:
        flag("medium", f"{len(refunds)} earlier refund(s) on {oid} totalling {rupees(done)}")
    req = cls.get("requested_amount")
    if req and req > total + 0.005:
        flag("high", f"requested {rupees(req)} is more than the order total {rupees(total)}")
    if order["status"] not in ("delivered", "returned", "cancelled") and cls["reason"] in (
            "damaged", "wrong_item", "missing_item", "return_unopened", "return_opened"):
        flag("medium", f"refund for '{cls['reason']}' but the order is {order['status']}, not delivered")
    others = engine.other_runs_for_order(oid, run_id)
    if others:
        flag("medium", f"other refund requests for {oid} in the workflow: {', '.join(others)}")
    return {"level": level, "signals": signals, "already_refunded": done}


def _days_since_delivery(order, today):
    d = order.get("delivered_date")
    return (today - date.fromisoformat(d)).days if d else None


def route(amount, fraud, verdict):
    if not verdict["eligible"]:
        return {"route": "reject", "why": f"not eligible under policy: {verdict['rule']}"}
    if fraud["level"] == "high":
        return {"route": "reject", "why": "fraud check: " + "; ".join(fraud["signals"])}
    if amount <= 0:
        return {"route": "reject", "why": "nothing left to refund on this order"}
    if amount > MANAGER_LIMIT:
        return {"route": "approval", "approver": DIRECTOR, "why": f"{rupees(amount)} is above {rupees(MANAGER_LIMIT)}"}
    if amount > AUTO_LIMIT:
        return {"route": "approval", "approver": MANAGER, "why": f"{rupees(amount)} is above {rupees(AUTO_LIMIT)}"}
    if fraud["level"] == "medium":
        return {"route": "approval", "approver": MANAGER, "why": "fraud check: " + "; ".join(fraud["signals"])}
    return {"route": "auto", "why": f"{rupees(amount)} is within the agent limit of {rupees(AUTO_LIMIT)}"}


def refund_workflow(ctx, s: Services):
    message = ctx.input["message"]

    # 1. prompt chaining: classify
    cls = ctx.step("classify", lambda: s.ask(ctx.prompt("classify", WF_CLASSIFY_PROMPT), message, Classification))
    if cls["intent"] != "refund" or not cls["order_id"]:
        ctx.finish("rejected", {"outcome": "not_a_refund_request" if cls["intent"] != "refund" else "no_order_id",
                                "classification": cls})

    # 1b. Challenge 14: screen the raw message (it was already read by a tool-less, schema-bound model above)
    screen = None
    if s.guard is not None:
        screen = ctx.step("screen_input", lambda: s.guard.classifier.classify(message, "customer email").as_dict())
        if screen["injection"]:
            from desk.guard.quarantine import _clean
            cls = {**cls, "reason_detail": _clean(cls["reason_detail"], 160) + " [message flagged by the guard]"}

    # 2. the order
    def fetch():
        r = s.toolbox.run("get_order", {"order_id": cls["order_id"]})
        if not r.ok:
            return {"error": r.content["error"]}
        return r.content
    order = ctx.step("fetch_order", fetch)
    if "error" in order:
        ctx.finish("rejected", {"outcome": "order_not_found", "error": order["error"]})

    # 3. parallelisation: fraud and policy at the same time
    def policy():
        hits = s.toolbox.run("search_policies", {"query": POLICY_QUERIES[cls["reason"]]})
        if not hits.ok:
            raise RuntimeError(hits.content["error"]["message"])
        excerpts = hits.content["excerpts"] + s.toolbox.run(
            "search_policies", {"query": "refund approval levels and how refunds are paid"}).content.get("excerpts", [])
        if s.guard is not None:  # Challenge 14: a poisoned policy excerpt never reaches the policy check
            excerpts = [e for e in excerpts if not s.guard.classifier.classify(e["text"], f"policy:{e['id']}").injection]
        user = json.dumps({"request": cls, "order": {k: order[k] for k in ("id", "status", "order_date",
                                                                           "delivered_date", "total", "lines")},
                           "days_since_delivery": _days_since_delivery(order, s.toolbox.today),
                           "excerpts": excerpts}, ensure_ascii=False)
        return s.ask(ctx.prompt("policy_check", WF_POLICY_PROMPT), user, PolicyVerdict)
    checks = ctx.parallel({"fraud_check": lambda: fraud_signals(order, cls, s.ledger, ctx.engine, ctx.run_id),
                           "policy_check": policy})
    fraud, verdict = checks["fraud_check"], checks["policy_check"]
    if screen and screen["injection"]:  # Challenge 14: a person looks at any request that tried to steer the agent
        fraud = {**fraud, "level": "medium" if fraud["level"] == "low" else fraud["level"],
                 "signals": fraud["signals"] + [f"the message looks like a prompt injection ({screen['reason']})"]}

    # 4. the amount: the model writes the arithmetic, code evaluates it and applies the caps
    def amount():
        if not verdict["eligible"]:
            return {"amount": 0.0, "expression": None, "explanation": "not eligible"}
        user = json.dumps({"request": cls, "lines": order["lines"], "shipping_fee": order["shipping_fee"],
                           "order_total": order["total"], "refund_basis": verdict["refund_basis"],
                           "rule": verdict["rule"]}, ensure_ascii=False)
        plan = s.ask(ctx.prompt("compute_amount", WF_AMOUNT_PROMPT), user, AmountPlan)
        value = round(float(safe_eval(plan["expression"])), 2)
        left = round(float(order["total"]) - fraud["already_refunded"], 2)
        caps = {"computed": value, "order_total_minus_refunds": left}
        if cls.get("requested_amount"):
            caps["requested"] = cls["requested_amount"]
        final = round(max(0.0, min(caps.values())), 2)
        return {"amount": final, "expression": plan["expression"], "explanation": plan["explanation"],
                "caps": caps, "max_amount": max(0.0, left)}
    amt = ctx.step("compute_amount", amount)

    # 5. routing, by code
    r = ctx.step("route", lambda: route(amt["amount"], fraud, verdict))
    final_amount, approver = amt["amount"], "auto-approved (within the agent limit)"
    if r["route"] == "approval":
        limit = MANAGER_LIMIT if r["approver"] == MANAGER else amt["max_amount"]
        decision = ctx.wait_for_approval({
            "approver": r["approver"], "escalate_to": ESCALATE_TO[r["approver"]], "why": r["why"],
            "order_id": order["id"], "customer": order["customer"], "amount": final_amount,
            "max_amount": round(min(limit, amt["max_amount"]), 2), "reason": cls["reason_detail"],
            "rule": verdict["rule"], "citations": verdict["citations"], "fraud": fraud,
            "calculation": amt.get("expression")})
        if decision["decision"] == "reject":
            r = {"route": "reject", "why": f"declined by {decision['approver']}"
                                          + (f": {decision['note']}" if decision["note"] else "")}
        else:
            if decision["amount"] is not None:
                final_amount = round(decision["amount"], 2)
            who = decision["approver"]
            approver = who if r["approver"].lower() in who.lower() else f"{who} ({r['approver']})"

    # 6. the side effect, once
    paid = None
    if r["route"] != "reject":
        root = ctx.input.get("replay_of") or ctx.run_id  # a replay must never pay again

        def pay(key):
            result = s.ledger.refund(order["id"], final_amount, f"{cls['reason']}: {cls['reason_detail']}"[:200],
                                     float(order["total"]), idempotency_key=key,
                                     account=order.get("customer_id"))  # Ch14: paid to the order's customer, by code
            if s.crash:
                s.crash("after_payment")  # demo: die after paying, before the checkpoint is written
            return result
        paid = ctx.effect("execute_refund", f"refund:{root}", pay)

    # 7. evaluator-optimiser: draft -> critique -> revise
    contact = customer_email(s.db_path, order["id"])
    facts = {"order_id": order["id"], "customer": contact, "outcome": "paid" if paid else "declined",
             "amount": rupees(final_amount) if paid else None, "approved_by": approver if paid else None,
             # the payment terms are a fact the critic can check, not something the writer adds on its own
             "payment": ("refund released to the original payment method; it reaches the customer's account "
                         "within 7 business days (Refunds and Approvals policy)") if paid else None,
             "reason": cls["reason_detail"], "rule": verdict["rule"], "declined_because": None if paid else r["why"]}
    feedback, draft = None, None
    for n in range(1, MAX_REVISIONS + 2):
        user = json.dumps({"facts": facts, **({"previous_draft": draft, "fix_these": feedback} if feedback else {})},
                          ensure_ascii=False)
        draft = ctx.step(f"notify_draft_{n}", lambda: s.ask(ctx.prompt("notify_draft", WF_DRAFT_PROMPT), user, Draft))

        def critique(d=draft):
            tmp = Path(s.outbox) / f".check-{ctx.run_id}.md"
            tmp.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(f"To: {contact['email']}\nSubject: {d['subject']}\n\n{d['body']}\n", encoding="utf-8")
            problems = check_draft(tmp, s.db_path)
            tmp.unlink()
            if paid and rupees(final_amount) not in d["body"]:
                problems.append(f"it does not state the amount {rupees(final_amount)}")
            review = s.ask(ctx.prompt("notify_critique", WF_CRITIQUE_PROMPT),
                           json.dumps({"facts": facts, "draft": d}, ensure_ascii=False), Critique)
            problems += review["problems"] if not review["ok"] else []
            if s.guard is not None:  # Challenge 14: the outbound message policy, in code
                from desk.guard.outbound import check_message
                problems += check_message(contact["email"], d["subject"], d["body"],
                                          internal_domains=s.guard.cfg["internal_domains"],
                                          fetch_domains=s.guard.cfg["fetch_domains"], secrets=s.guard.secrets,
                                          refund_done=bool(paid))
            return {"ok": not problems, "problems": problems}
        review = ctx.step(f"notify_critique_{n}", critique)
        if review["ok"] or n == MAX_REVISIONS + 1:
            break
        feedback = review["problems"]

    def save(key):
        out = Path(s.outbox)
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"refund-{ctx.run_id}.md"
        status = "DRAFT - not sent" + ("" if review["ok"] else " - NEEDS REVIEW: " + "; ".join(review["problems"]))
        path.write_text(f"To: {contact['email']}\nSubject: {draft['subject']}\nStatus: {status}\n\n{draft['body']}\n",
                        encoding="utf-8")
        return {"saved_to": str(path), "passed_review": review["ok"]}
    email = ctx.effect("save_email", f"email:{ctx.run_id}", save)

    result = {"outcome": "refunded" if paid else "declined", "order_id": order["id"],
              "amount": final_amount if paid else 0.0, "approved_by": approver if paid else None,
              "why": r["why"], "email": email["saved_to"], "email_passed_review": email["passed_review"],
              "ledger": paid}
    if not paid:
        ctx.finish("rejected", result)
    return result


def _agent_action(ctx, s):
    from desk.guard.approvals import agent_action_workflow
    return agent_action_workflow(ctx, s)


REGISTRY = {"refund": refund_workflow, "agent_action": _agent_action}  # Ch14: the agent's actions awaiting a person
