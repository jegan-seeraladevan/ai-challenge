"""Permissions (Challenge 10): a policy per tool - allow, ask or deny - with rules on the arguments.

permissions.json:
    {"mode": "ask-on-write",
     "writes": ["cancel_order", "issue_refund", ...],          tools with side effects
     "default": "ask",                                          tools the policy does not list
     "tools": {
        "get_order": "allow",
        "issue_refund": {"default": "ask", "rules": [
            {"when": {"arg": "amount", "op": ">", "value": 10000}, "decision": "deny", "reason": "..."},
            {"when": {"arg": "amount", "op": ">", "value": 5000}, "decision": "ask",
             "approver": "Customer Operations Manager", "reason": "..."}]}}}

The first matching rule wins; otherwise the tool's default applies. Modes change the result:
    read-only     every tool in "writes" is denied
    ask-on-write  the policy as written
    auto          a tool's *default* "ask" becomes allow; an "ask" from a rule (a business rule such as a manager's
                  approval) still asks, and deny always denies
"""
import json
import re
from dataclasses import dataclass
from pathlib import Path

MODES = ("read-only", "ask-on-write", "auto")
DECISIONS = ("allow", "ask", "deny")


class PolicyError(Exception):
    pass


@dataclass(frozen=True)
class Decision:
    decision: str            # allow | ask | deny
    reason: str = ""
    approver: str = "operator"
    source: str = "default"  # default | rule | mode


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _matches(cond, args):
    value, op, target = args.get(cond["arg"]), cond["op"], cond.get("value")
    if op in (">", ">=", "<", "<="):
        a, b = _num(value), _num(target)
        if a is None or b is None:
            return False
        return {">": a > b, ">=": a >= b, "<": a < b, "<=": a <= b}[op]
    text = "" if value is None else str(value)
    if op == "==":
        return value == target
    if op == "!=":
        return value != target
    if op == "in":
        return value in target
    if op == "contains":
        return str(target).lower() in text.lower()
    if op == "startswith":
        return text.lower().startswith(str(target).lower())
    if op == "not_startswith_any":
        return not any(text.lower().startswith(str(t).lower()) for t in target)
    if op == "matches":
        return re.search(target, text) is not None
    raise PolicyError(f"unknown operator {op!r}")


class Permissions:
    def __init__(self, policy, mode=None):
        self.policy = policy
        self.mode = mode or policy.get("mode", "ask-on-write")
        if self.mode not in MODES:
            raise PolicyError(f"mode must be one of {', '.join(MODES)}")
        self.writes = set(policy.get("writes", []))
        self.default = policy.get("default", "ask")
        for name, spec in policy.get("tools", {}).items():  # validate once, up front
            spec = spec if isinstance(spec, dict) else {"default": spec}
            if spec.get("default", self.default) not in DECISIONS:
                raise PolicyError(f"{name}: default must be allow, ask or deny")
            for rule in spec.get("rules", []):
                if rule.get("decision") not in DECISIONS or "when" not in rule:
                    raise PolicyError(f"{name}: every rule needs 'when' and a decision of allow, ask or deny")
                _matches(rule["when"], {})  # raises on an unknown operator

    @classmethod
    def load(cls, path, mode=None):
        try:
            return cls(json.loads(Path(path).read_text(encoding="utf-8")), mode)
        except (OSError, ValueError) as exc:
            raise PolicyError(f"could not read permissions {path}: {exc}") from None

    def check(self, tool, args):
        if self.mode == "read-only" and tool in self.writes:
            return Decision("deny", f"{tool} changes data and the agent is in read-only mode", source="mode")
        spec = self.policy.get("tools", {}).get(tool, self.default)
        spec = spec if isinstance(spec, dict) else {"default": spec}
        for rule in spec.get("rules", []):
            if _matches(rule["when"], args or {}):
                return Decision(rule["decision"], rule.get("reason", ""), rule.get("approver", "operator"), "rule")
        decision = spec.get("default", self.default)
        if decision == "ask" and self.mode == "auto":
            return Decision("allow", "auto mode", source="mode")
        reason = spec.get("reason") or (f"{tool} has side effects" if tool in self.writes else f"{tool} is not in the policy")
        return Decision(decision, reason if decision != "allow" else "", spec.get("approver", "operator"))


# --- approvers: who answers an "ask" -------------------------------------------------------------------
class TerminalApprover:
    """Asks on the terminal and BLOCKS until someone types an answer (the Break-it point: a person who answers
    tomorrow keeps the process waiting, and a closed stdin counts as a refusal)."""

    def __init__(self, input_fn=input, out=print):
        self.input_fn, self.out = input_fn, out

    def __call__(self, tool, args, decision):
        self.out(f"\n[permission] {tool}({json.dumps(args, ensure_ascii=False)})\n"
                 f"  needs approval from: {decision.approver}\n  why: {decision.reason}")
        try:
            answer = self.input_fn("  approve? [y/N] ").strip().lower()
        except EOFError:
            return False, "no answer (stdin closed)"
        return answer in ("y", "yes"), f"{decision.approver} answered {answer or 'nothing'!r}"


class StaticApprover:
    """A fixed answer, for non-interactive runs: --approve yes|no."""

    def __init__(self, answer):
        self.answer = answer

    def __call__(self, tool, args, decision):
        return self.answer, f"auto-{'approved' if self.answer else 'refused'} (--approve)"
