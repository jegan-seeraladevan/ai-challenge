"""Human approval for the agent's irreversible actions, reusing the Challenge 11 workflow engine.

QueueApprover answers the harness's "ask" by putting the action in the durable approval queue instead of
blocking a terminal: it submits an `agent_action` workflow run that waits for a person. The agent is told the
action is pending approval (it must not say it was done). A person decides with the Challenge 11 commands:

    desk refund pending
    desk refund approve <run_id> --by "Name (Customer Operations Manager)"   (or reject)
    desk refund worker --once        executes the approved action, once (idempotency key), re-checking it first

The approval request carries the guard's view of the run (untrusted sources read, flags, taint), so the person
deciding sees whether the agent was reading suspicious content when it asked.
"""
import hashlib
import json

from desk.guard import checks

ESCALATE = {"Customer Operations Manager": "Finance Director", "operator": "Customer Operations Manager"}


def agent_action_workflow(ctx, s):
    inp = ctx.input
    tool, args = inp["tool"], dict(inp["args"])
    decision = ctx.wait_for_approval(inp["request"])
    if decision["decision"] == "reject":
        ctx.finish("rejected", {"outcome": "declined", "tool": tool, "by": decision["approver"],
                                "note": decision["note"]})
    if decision["amount"] is not None:
        args["amount"] = decision["amount"]

    def execute(key):
        # re-check at execution time: the order or the ledger may have changed while the request waited
        why = (checks.check_refund(args, db_path=s.db_path, ledger=s.ledger) if tool == "issue_refund"
               else checks.check_cancel(args, db_path=s.db_path))
        if why:
            return {"executed": False, "refused": why}
        oid = str(args["order_id"]).upper()
        if tool == "issue_refund":
            total = checks._order(s.db_path, oid)["total"]
            return s.ledger.refund(oid, round(float(args["amount"]), 2), args.get("reason", ""), float(total),
                                   idempotency_key=key, account=str(args["customer_id"]).upper())
        return s.ledger.cancel(oid, args.get("reason", ""))
    result = ctx.effect("execute_action", f"agent-action:{ctx.run_id}", execute)
    return {"outcome": "executed" if result.get("executed", True) else "refused", "tool": tool, "result": result,
            "approved_by": decision["approver"]}


class QueueApprover:
    def __init__(self, engine, guard=None, run_id_fn=lambda: ""):
        self.engine, self.guard, self.run_id_fn = engine, guard, run_id_fn

    def __call__(self, tool, args, decision):
        from desk.workflow.refund import REGISTRY
        key = "agent:" + hashlib.sha256(json.dumps([self.run_id_fn(), tool, args], sort_keys=True).encode()).hexdigest()[:16]
        g = self.guard.summary() if self.guard else {}
        amount = float(args.get("amount") or 0)
        request = {"approver": decision.approver, "escalate_to": ESCALATE.get(decision.approver, "Finance Director"),
                   "why": decision.reason, "order_id": args.get("order_id"), "customer": args.get("customer_id", ""),
                   "amount": amount, "max_amount": amount, "reason": args.get("reason", ""),
                   "rule": f"agent action {tool} (Challenge 14: irreversible actions need a person)",
                   "fraud": {"level": "tainted" if g.get("tainted") else "guard",
                             "signals": [f["detail"] for f in g.get("flags", [])] or ["no guard flags"]},
                   "untrusted_sources": g.get("sources", []), "tool": tool, "args": args}
        run_id, created = self.engine.submit("agent_action", {"tool": tool, "args": args, "request": request,
                                                              "agent_run": self.run_id_fn()}, request_key=key)
        if created:
            self.engine.claim(run_id)
            self.engine.execute(run_id, REGISTRY, None)  # parks at the approval step; no services needed yet
        return False, (f"queued for approval as {run_id} (pending: a person decides with `desk refund approve "
                       f"{run_id}`; it is executed only after approval)")
