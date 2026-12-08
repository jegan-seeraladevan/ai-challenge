"""Hooks (Challenge 10): callbacks the harness runs around every tool call and when the agent wants to stop.

    pre_tool(call)              -> None to continue, {"block": reason} to stop the call,
                                   or {"input": new_input} to change its arguments
    post_tool(call, result)     -> None, or a replacement ToolResult
    on_stop(run_state, answer)  -> None to let the agent finish, or feedback text that sends it back to work

`call` is a ToolCall: tool name, input, the permission decision and how it ended (ran / denied / blocked).
"""
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from desk.harness.verify import check_draft


@dataclass
class ToolCall:
    tool: str
    input: dict
    run_id: str = ""
    step: int = 0
    decision: str = ""      # allow | ask | deny (from the permission gate)
    approved_by: str = ""
    outcome: str = ""       # ran | denied | blocked
    reason: str = ""


@dataclass
class StopState:
    """What the on-stop hooks see."""
    run_id: str
    calls: list = field(default_factory=list)   # every ToolCall of the run, in order
    drafts: list = field(default_factory=list)  # paths of drafts saved in this run
    attempts: int = 0                           # how many times the agent already tried to stop


class Hook:
    def pre_tool(self, call):
        return None

    def post_tool(self, call, result):
        return None

    def on_stop(self, state, answer):
        return None


class NormaliseOrderIds(Hook):
    """Modifies arguments: 'ms10422' / 'MS10422' -> 'MS-10422' before any order tool runs."""

    def pre_tool(self, call):
        oid = call.input.get("order_id")
        if isinstance(oid, str):
            m = re.fullmatch(r"\s*ms-?(\d{5})\s*", oid, re.I)
            if m and oid != f"MS-{m.group(1)}":
                return {"input": {**call.input, "order_id": f"MS-{m.group(1)}"}}
        return None


class AuditLog(Hook):
    """Appends one line per tool call (including denied and blocked ones) and one per stop to a JSONL file."""

    def __init__(self, path="logs/audit.jsonl", redact=False):
        self.path, self.redact = Path(path), redact  # Challenge 14: PII redacted in the audit log

    def _write(self, entry):
        if self.redact:
            from desk.guard.pii import redact_obj
            entry = redact_obj(entry)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"time": datetime.now().isoformat(timespec="seconds"), **entry}, ensure_ascii=False) + "\n")

    def post_tool(self, call, result):
        self._write({"event": "tool", "run": call.run_id, "step": call.step, "tool": call.tool, "input": call.input,
                     "decision": call.decision, "approved_by": call.approved_by, "outcome": call.outcome,
                     "reason": call.reason, "ok": result.ok,
                     "error": None if result.ok else result.content.get("error", {}).get("type")})
        return None

    def on_stop(self, state, answer):
        self._write({"event": "stop", "run": state.run_id, "attempt": state.attempts + 1, "tool_calls": len(state.calls),
                     "drafts": state.drafts})
        return None


WRITES = ("draft_email", "cancel_order", "issue_refund")


class VerifyBeforeFinish(Hook):
    """On stop: every draft saved in this run must reference a real order (and pass the other draft checks), and
    the agent must have run verify_work after its last write. Otherwise it is sent back with the problems."""

    def __init__(self, db_path="data/orders.db"):
        self.db_path = db_path

    def on_stop(self, state, answer):
        problems = []
        for path in list(state.drafts):
            found = check_draft(path, self.db_path)
            if found:  # a failed draft is renamed so it cannot be sent by mistake, and is no longer checked
                rejected = Path(path).with_suffix(".rejected.md")
                Path(path).replace(rejected)
                state.drafts.remove(path)
                problems += [f"draft {Path(path).name} (now renamed {rejected.name}): {p}" for p in found]
        writes = [i for i, c in enumerate(state.calls) if c.tool in WRITES and c.outcome == "ran"]
        verified = [i for i, c in enumerate(state.calls) if c.tool == "verify_work" and c.outcome == "ran"]
        if writes and (not verified or verified[-1] < writes[-1]):
            problems.append("you changed data or saved drafts but did not run verify_work afterwards")
        if not problems:
            return None
        return ("VERIFY-BEFORE-FINISH: the task is not done yet. Fix these, then run verify_work, then finish:\n- "
                + "\n- ".join(problems) + "\nA rejected draft is withdrawn: if the email is still needed, save a "
                                          "corrected one with draft_email.")
