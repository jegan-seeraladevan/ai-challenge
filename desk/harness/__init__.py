"""The harness (Challenge 10): the runtime layer around the model.

    permissions   a policy per tool (allow / ask / deny) with rules on the arguments, and three modes
    hooks         pre-tool, post-tool and on-stop callbacks that can log, modify or block (audit log,
                  order-ID normalisation, verify-before-finish)
    sandbox       run_code: model-written code runs in a Docker container with no network and one mounted folder
    skills        skills/<name>/SKILL.md: one line in the prompt, the body loaded on demand
    instructions  AGENTS.md, loaded at start; a rule is added each time the agent repeats a mistake
    sessions      every event in runs/<run_id>/events.jsonl, so --resume continues after a kill
    verification  verify_work: the agent checks its own work before it may finish

Every tool call goes through Harness.call: pre-tool hooks -> permission gate (asking the approver if needed) ->
the tool -> post-tool hooks. The agent loop asks Harness.on_stop before it accepts a final answer.
"""
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from desk.harness.hooks import StopState, ToolCall
from desk.harness.verify import check_draft
from desk.tools import ToolError, ToolResult

SELF_VERIFY_RULE = """

Finishing: before you give your final answer on a task that saved drafts or changed data (cancel_order, \
issue_refund), call verify_work and fix every problem it reports. Some tools need a person's approval; if a call \
is denied, do not try to get around it - report what is waiting for whom."""


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunCodeArgs(_Args):
    code: str = Field(description="A complete Python 3.12 program (standard library only). It runs in an isolated "
                                  "sandbox with no network; print the results to stdout.")
    files: list[str] = Field(description="Data files to copy into the sandbox's working folder, from: catalog.csv, "
                                         "orders.db. Open them by bare filename, e.g. open('catalog.csv').")


class LoadSkillArgs(_Args):
    name: str = Field(description="The skill's name from the Skills list in the system prompt.")


class RunSkillScriptArgs(_Args):
    skill: str = Field(description="The skill's name.")
    script: str = Field(description="The script file named in the skill's instructions, e.g. report.py.")
    args: list[str] = Field(description="Command-line arguments, as the skill's instructions describe.")


class NoArgs(_Args):
    pass


DESCRIPTIONS = {
    "run_code": "Run a Python program in an isolated sandbox (no network, no access to this machine's files except "
                "the data files you ask for). Use it for analysis that needs real computation over a whole data file, "
                "e.g. statistics over catalog.csv. Returns stdout, stderr and the exit code.",
    "load_skill": "Load the full instructions of one skill listed in the system prompt. Do this before using a skill.",
    "run_skill_script": "Run a script that belongs to a skill, with the arguments its instructions describe.",
    "verify_work": "Check your work before you finish: every draft saved in this run must reference real orders, be "
                   "addressed to that order's customer contact and contain no placeholders. Returns passed or the "
                   "problems to fix.",
}
ARGS = {"run_code": RunCodeArgs, "load_skill": LoadSkillArgs, "run_skill_script": RunSkillScriptArgs,
        "verify_work": NoArgs}


class HarnessToolBox:
    """The base toolbox (MCP or built-in) plus the harness's own tools, behind the same interface."""

    def __init__(self, base, harness):
        self.base, self.harness = base, harness
        self.own = [n for n in ARGS if not (n == "run_code" and harness.sandbox is None)
                    and not (n in ("load_skill", "run_skill_script") and not (harness.skills and harness.skills.skills))]
        self.tools = {**{n: n for n in getattr(base, "tools", {})}, **{n: n for n in self.own}}

    def definitions(self, descriptions=None):
        own = [{"name": n, "description": DESCRIPTIONS[n], "input_schema": ARGS[n].model_json_schema()} for n in self.own]
        guard = self.harness.guard  # Challenge 14: tools outside the run's scopes are not even offered
        return [d for d in self.base.definitions(descriptions) + own if not (guard and guard.hidden(d["name"]))]

    def run(self, name, raw_input):
        if name not in self.own:
            result = self.base.run(name, raw_input)
            # Challenge 14: screen untrusted content at the source, before the context engine stores it
            return self.harness.guard.screen(name, result) if self.harness.guard else result
        try:
            args = ARGS[name].model_validate(raw_input or {})
            content = self.harness.run_own(name, args)
            return ToolResult(name, raw_input or {}, True, content, 0.0)
        except ValidationError as exc:
            err = {"type": "invalid_arguments", "message": "; ".join(e["msg"] for e in exc.errors())}
        except ToolError as exc:
            err = {"type": exc.kind, "message": exc.message, **({"hint": exc.hint} if exc.hint else {})}
        return ToolResult(name, raw_input or {}, False, {"error": err}, 0.0)

    def __getattr__(self, item):  # db_path, add_agent_tools, server_info ... of the base toolbox
        return getattr(self.base, item)


class Harness:
    def __init__(self, permissions, approver, hooks=(), *, skills=None, sandbox=None, instructions="AGENTS.md",
                 ledger=None, db_path="data/orders.db", max_stop_blocks=2, guard=None):
        self.permissions, self.approver, self.hooks = permissions, approver, list(hooks)
        self.guard = guard  # Challenge 14: desk.guard.Guard (also runs as the last hook)
        if guard is not None:
            self.hooks.append(guard)
        self.skills, self.sandbox, self.ledger, self.db_path = skills, sandbox, ledger, db_path
        self.instructions_path = Path(instructions) if instructions else None
        self.max_stop_blocks = max_stop_blocks
        self.state = StopState(run_id="")
        self.verification = "not needed"

    # --- set-up ------------------------------------------------------------------------------------
    def wrap(self, toolbox):
        return HarnessToolBox(toolbox, self)

    def instructions(self):
        if self.instructions_path and self.instructions_path.exists():
            return self.instructions_path.read_text(encoding="utf-8").strip()
        return ""

    def system_addendum(self):
        text = self.instructions()
        return ((f"\n\nProject instructions ({self.instructions_path.name}):\n{text}" if text else "")
                + (self.skills.prompt() if self.skills else "") + SELF_VERIFY_RULE
                + (self.guard.system_rules() if self.guard else ""))

    def start(self, run_id, state=None):
        """Returns None, or why the run may not start (Challenge 14: per-user rate and spend limits)."""
        self.state = state or StopState(run_id=run_id)
        if self.ledger is not None:
            self.ledger.run_id = run_id
        return self.guard.start(run_id) if self.guard else None

    def limit_check(self, cost):
        """Before every model call: None, or (stop reason, detail)."""
        hit = self.guard.before_model(cost) if self.guard else None
        return ("spend_limit", hit) if hit else None

    def finish(self, cost):
        if self.guard:
            self.guard.finish(cost)

    # --- every tool call -----------------------------------------------------------------------------
    def call(self, name, raw_input, run_fn, step=0):
        call = ToolCall(name, dict(raw_input or {}), self.state.run_id, step)
        result = None
        for hook in self.hooks:
            out = hook.pre_tool(call) or {}
            if "block" in out:
                call.outcome, call.reason = "blocked", out["block"]
                result = self._error(call, "blocked_by_hook", out["block"])
                break
            if "input" in out:
                call.input = out["input"]
        if result is None:
            d = self.permissions.check(name, call.input)
            if self.guard:
                d = self.guard.adjust(name, call.input, d)
            call.decision, call.reason = d.decision, d.reason
            allowed = d.decision == "allow"
            if d.decision == "ask":
                allowed, note = self.approver(name, call.input, d)
                call.approved_by = note
            if not allowed:
                call.outcome = "denied"
                why = d.reason or "not allowed"
                if d.decision == "ask":
                    why = f"{why} - approval from {d.approver} was not given ({call.approved_by})"
                result = self._error(call, "permission_denied", why)
            else:
                call.outcome = "ran"
                result = run_fn(name, call.input)
                if d.decision == "ask" and result.ok:  # tell the model who approved it (it cannot see the prompt)
                    result = ToolResult(result.name, result.input, True,
                                        {**result.content, "approval": f"approved by {d.approver}: {call.approved_by}"},
                                        result.seconds)
        for hook in self.hooks:
            replaced = hook.post_tool(call, result)
            if replaced is not None:
                result = replaced
        if call.outcome == "ran" and name == "draft_email" and result.ok:
            saved = result.content.get("saved_to")
            if saved:
                self.state.drafts.append(saved)
        self.state.calls.append(call)
        return result, call

    @staticmethod
    def _error(call, kind, message):
        return ToolResult(call.tool, call.input, False, {"error": {"type": kind, "message": message}}, 0.0)

    # --- the harness's own tools ---------------------------------------------------------------------
    def run_own(self, name, args):
        if name == "run_code":
            return self.sandbox.run(args.code, args.files)
        if name == "load_skill":
            return self.skills.load(args.name)
        if name == "run_skill_script":
            return self.skills.run_script(args.skill, args.script, args.args)
        if name == "verify_work":
            checks = [{"draft": d, "problems": check_draft(d, self.db_path)} for d in self.state.drafts]
            failed = [c for c in checks if c["problems"]]
            return {"passed": not failed, "drafts_checked": len(checks), "problems": failed,
                    "note": "all checks passed" if not failed else "fix these before finishing"}
        raise ToolError("unknown_tool", name)

    # --- stopping ------------------------------------------------------------------------------------
    def on_stop(self, answer):
        """Feedback that sends the agent back to work, or None. After max_stop_blocks refusals the agent may stop,
        and the run is marked as failing verification."""
        feedback = [f for f in (h.on_stop(self.state, answer) for h in self.hooks) if f]
        self.state.attempts += 1
        if not feedback:
            self.verification = "passed" if any(c.tool == "verify_work" for c in self.state.calls) else "not needed"
            return None
        if self.state.attempts > self.max_stop_blocks:
            self.verification = "FAILED (stopped anyway after repeated refusals)"
            return None
        return "\n\n".join(feedback)

    def summary(self):
        calls = self.state.calls
        return {"tool_calls": len(calls), "denied": sum(c.outcome == "denied" for c in calls),
                "blocked": sum(c.outcome == "blocked" for c in calls),
                "asked": sum(c.decision == "ask" for c in calls), "drafts": list(self.state.drafts),
                "verification": self.verification, "mode": self.permissions.mode,
                **({"guard": self.guard.summary()} if self.guard else {})}


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))
