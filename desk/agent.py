"""The agent loop, written from scratch (Challenge 7). No framework.

    while True:
        check the stop conditions (steps, tokens, cost, wall clock)
        call the model with the whole history and the tools
        if it asks for no tools: that is the final answer -> done
        run every tool it asked for (repeats are detected), append its reply and the results, go again

Stop conditions (checked before every model call):
  max_steps    number of model calls
  max_tokens   input + output tokens over the whole run - also stops if the NEXT call is projected to exceed it
  max_cost     estimated USD over the whole run - also stops if the NEXT call is projected to exceed it
               (the history grows every step, so one step can cost far more than the last; checking only what
               was already spent let a $0.15 run reach $0.30)
  timeout      wall-clock seconds
  repeat       the same tool with the same arguments: the 2nd time it is not re-run (the earlier result is
               returned with a warning); the 3rd time the run stops

When a run stops early, one last model call (tools off) makes the agent report what it completed, what is left
and why it stopped - so a stopped run still tells you what it managed.

Challenge 9: with a ContextEngine (desk/context.py) the loop sends what the engine prepares instead of the raw
history and every tool: tools are loaded on demand, large results are stored outside the window, stale results
are cleared, the history is compacted past a threshold, and the stable prefix is prompt-cached. Each step records
a budget meter (system / tools / history / tool results) and its cache reads and writes. Without an engine the
loop behaves exactly as in Challenges 7-8.
"""
import json
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path

from desk.tools import ToolResult
from desk.prompts import AGENT_STOP_MESSAGE, AGENT_SYSTEM_PROMPT, AGENT_TODO_RULE
from desk.usage import estimate_cost


@dataclass(frozen=True)
class Budget:
    max_steps: int = 25
    max_tokens: int = 400_000
    max_cost: float = 1.00
    timeout_seconds: float = 300.0


@dataclass
class Call:
    tool: str
    input: dict
    ok: bool
    chars: int
    error: str | None = None
    repeated: bool = False


@dataclass
class Step:
    number: int
    calls: list
    input_tokens: int
    output_tokens: int
    seconds: float
    total_cost: float
    text: str = ""
    cache_read: int = 0          # Challenge 9: prompt tokens read from the cache (included in input_tokens)
    cache_write: int = 0         # prompt tokens written to the cache (included in input_tokens)
    meter: dict | None = None    # system / tools / history / tool_results tokens of this step's prompt
    replayed: bool = False       # Challenge 10: rebuilt from the session log on --resume (nothing re-run)


@dataclass
class AgentRun:
    task: str
    answer: str = ""
    stop_reason: str = ""       # completed | max_steps | max_tokens | max_cost | timeout | repeated_call
    steps: list = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    seconds: float = 0.0
    trace_path: str | None = None
    messages: list = field(default_factory=list, repr=False)  # the full history, for follow-up questions
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    run_id: str = ""
    trace_id: str | None = None  # Challenge 13: OpenTelemetry trace of this run

    @property
    def tool_calls(self):
        return sum(len(s.calls) for s in self.steps)


def _key(name, tool_input):
    return name, json.dumps(tool_input or {}, sort_keys=True, ensure_ascii=False)


class Agent:
    def __init__(self, llm, toolbox, settings, budget=Budget(), *, today=None, todo=False, on_step=None,
                 sleep=time.sleep, clock=time.monotonic, trace_dir="runs", on_retry=None, context=None,
                 harness=None):
        self.llm, self.toolbox, self.settings, self.budget = llm, toolbox, settings, budget
        self.today = today or date.today()
        self.system = AGENT_SYSTEM_PROMPT.format(today=self.today.isoformat(), todo=AGENT_TODO_RULE if todo else "")
        self.harness = harness  # Challenge 10: permissions, hooks, skills, AGENTS.md, verification
        if harness:
            self.system += harness.system_addendum()
        self.on_step, self.sleep, self.clock, self.on_retry = on_step, sleep, clock, on_retry
        self.trace_dir = Path(trace_dir) if trace_dir else None
        self.context = context  # Challenge 9: a ContextEngine, or None for the plain Challenge 7-8 loop
        self._last = (0, 0, None)  # cache read, cache write, meter of the latest call
        self.session = None  # Challenge 10: the run's event log (runs/<run_id>/events.jsonl)

    def _log(self, event):
        if self.session:
            self.session.append(event)

    def _cost(self, run):
        """Uncached input at the full price, cache writes at 1.25x, cache reads at 0.1x (Anthropic pricing)."""
        p = self.settings.price_input_per_mtok
        plain = run.input_tokens - run.cache_read_tokens - run.cache_write_tokens
        return (estimate_cost(plain, run.output_tokens, p, self.settings.price_output_per_mtok)
                + run.cache_write_tokens / 1_000_000 * p * 1.25 + run.cache_read_tokens / 1_000_000 * p * 0.1)

    def _call_model(self, run, messages, tool_choice):
        if self.context:
            system, tools = self.context.system(self.system), self.context.definitions()
            sent = self.context.prepare(messages)
        else:
            system, tools, sent = self.system, self.toolbox.definitions(), messages
        data, latency, _ = self.llm.tool_turn(sent, system=system, tools=tools,
                                              tool_choice={"type": tool_choice}, on_retry=self.on_retry,
                                              sleep=self.sleep)
        usage = data.get("usage", {})
        read = int(usage.get("cache_read_input_tokens") or 0)
        write = int(usage.get("cache_creation_input_tokens") or 0)
        tin, tout = int(usage.get("input_tokens", 0)) + read + write, int(usage.get("output_tokens", 0))
        run.input_tokens += tin
        run.output_tokens += tout
        run.cache_read_tokens += read
        run.cache_write_tokens += write
        run.cost = self._cost(run)
        meter = self.context.meter(system, tools, sent, tin) if self.context else None
        self._last = (read, write, meter)
        content = data.get("content", [])
        self._log({"type": "model", "step": len(run.steps) + 1, "content": content, "latency": round(latency, 3),
                   "usage": {"input": tin, "output": tout, "cache_read": read, "cache_write": write}, "meter": meter})
        return content, tin, tout, latency

    def _step(self, run, calls, tin, tout, latency, text):
        read, write, meter = self._last
        return Step(len(run.steps) + 1, calls, tin, tout, latency, run.cost, text, read, write, meter,
                    getattr(self, "_replaying", False))

    def _next_call_estimate(self, run, messages):
        """Tokens the next call will roughly use: the last call's input, plus what was appended since
        (its reply and the tool results, ~4 characters per token), plus an output like the last one."""
        if not run.steps:
            return 0, 0
        last = run.steps[-1]
        appended = len(json.dumps(messages[-2:], ensure_ascii=False)) // 4 if len(messages) >= 3 else 0
        return last.input_tokens + appended, last.output_tokens

    def _limit_reached(self, run, started, messages=()):
        b = self.budget
        if len(run.steps) >= b.max_steps:
            return "max_steps", f"{len(run.steps)} of {b.max_steps} steps used"
        next_in, next_out = self._next_call_estimate(run, messages)
        used = run.input_tokens + run.output_tokens
        if used >= b.max_tokens:
            return "max_tokens", f"{used:,} of {b.max_tokens:,} tokens used"
        if used + next_in + next_out > b.max_tokens:
            return "max_tokens", f"{used:,} of {b.max_tokens:,} tokens used; the next step (~{next_in + next_out:,}) would exceed it"
        if run.cost >= b.max_cost:
            return "max_cost", f"${run.cost:.4f} of ${b.max_cost:.2f} spent"
        next_cost = estimate_cost(next_in, next_out, self.settings.price_input_per_mtok, self.settings.price_output_per_mtok)
        if run.cost + next_cost > b.max_cost:
            return "max_cost", (f"${run.cost:.4f} of ${b.max_cost:.2f} spent; the next step (~${next_cost:.4f}) "
                                f"would exceed it")
        if self.harness:  # Challenge 14: per-user and per-session spend limits
            hit = self.harness.limit_check(run.cost)
            if hit:
                return hit
        elapsed = self.clock() - started
        if elapsed >= b.timeout_seconds:
            return "timeout", f"{elapsed:.0f} of {b.timeout_seconds:.0f} seconds used"
        return None

    def _epoch(self):
        """Changes whenever the engine removed old results from the window: a call repeated after that is a
        legitimate re-fetch, not a loop."""
        return (self.context.cleared, self.context.compactions) if self.context else None

    def _new_run(self, task, run_id=None):
        run = AgentRun(task=task, run_id=run_id or f"agent-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}")
        if self.trace_dir:
            if self.context:
                self.context.workdir = self.trace_dir / run.run_id
            from desk.harness.session import SessionLog
            self.session = SessionLog(self.trace_dir / run.run_id / "events.jsonl")
        self._refused = self.harness.start(run.run_id) if self.harness else None
        return run

    def run(self, task):
        run = self._new_run(task)
        self._log({"type": "start", "run_id": run.run_id, "task": task, "model": self.settings.model,
                   "time": datetime.now().isoformat(timespec="seconds"), "budget": asdict(self.budget),
                   "context": asdict(self.context.config) if self.context else None,
                   "mode": self.harness.permissions.mode if self.harness else None})
        state = {"messages": [{"role": "user", "content": task}], "seen": {}}
        if self._refused:  # Challenge 14: a per-user rate or spend limit refused the run before any model call
            run.answer, run.stop_reason = f"Not started: {self._refused}", "rate_limited"
            return self._finish(run, state)
        return self._traced_loop(run, state, task)

    def _traced_loop(self, run, state, task, resumed=False):
        from desk import telemetry
        name = getattr(self, "agent_name", "desk")
        with telemetry.span(f"invoke_agent {name}", "AGENT", **{
                "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": name,
                "gen_ai.provider.name": "aws.bedrock", "gen_ai.request.model": self.settings.model,
                "desk.run_id": run.run_id, "desk.resumed": resumed or None, "input.value": task,
                "desk.user": getattr(getattr(self.harness, "guard", None), "user", None)}) as s:  # Ch14: cost per user
            out = self._loop(run, state)
            telemetry.set_attrs(s, {"desk.stop_reason": out.stop_reason, "desk.steps": len(out.steps),
                                    "desk.tool_calls": out.tool_calls, "desk.cost_usd": round(out.cost, 6),
                                    "gen_ai.usage.input_tokens": out.input_tokens,
                                    "gen_ai.usage.output_tokens": out.output_tokens, "output.value": out.answer})
            out.trace_id = telemetry.current_trace_id()
            return out

    # --- Challenge 10: resume a killed run from its event log -------------------------------------------
    def resume(self, session):
        """Rebuild the conversation from the event log and continue. Logged tool results are reused, never re-run;
        a step that was interrupted between its model reply and its last tool result runs only what is missing."""
        events = session.events()
        if not events or events[0].get("type") != "start":
            raise ValueError(f"{session.path} is not a session log")
        start = events[0]
        run = self._new_run(start["task"], start["run_id"])
        if any(e["type"] == "end" for e in events):
            end = next(e for e in reversed(events) if e["type"] == "end")
            run.answer, run.stop_reason = end.get("answer", ""), "already_finished"
            return run
        self._log({"type": "resume", "time": datetime.now().isoformat(timespec="seconds"),
                   "events_replayed": len(events)})
        messages = [{"role": "user", "content": start["task"]}]
        state = {"messages": messages, "seen": {}}
        pending, maintained = None, False
        self._replaying = True
        for ev in events[1:]:
            kind = ev["type"]
            if kind == "compact":
                if self.context:
                    self.context._clear_stale(state["messages"])
                    self.context.summary, self.context.compactions = ev["summary"], self.context.compactions + 1
                state["messages"] = [ev["head"]] + state["messages"][-ev["keep"]:] if ev["keep"] else [ev["head"]]
                run.input_tokens += ev["usage"][0]
                run.output_tokens += ev["usage"][1]
                maintained = True
            elif kind == "model":
                if self.context and run.steps and not maintained:
                    self.context._clear_stale(state["messages"])
                maintained = False
                u = ev["usage"]
                run.input_tokens += u["input"]
                run.output_tokens += u["output"]
                run.cache_read_tokens += u["cache_read"]
                run.cache_write_tokens += u["cache_write"]
                run.cost = self._cost(run)
                self._last = (u["cache_read"], u["cache_write"], ev.get("meter"))
                pending = {"step": ev["step"], "content": ev["content"], "results": {}, "calls": {},
                           "tin": u["input"], "tout": u["output"], "latency": ev.get("latency", 0.0)}
            elif kind == "tool" and pending:
                pending["results"][ev["tool_use_id"]] = ev["block"]
                pending["calls"][ev["tool_use_id"]] = Call(**ev["call"])
                self._replay_tool(state, ev)
            elif kind == "step_end" and pending:
                self._close_step(run, state, pending, logged=True)
                if self.context:
                    self.context.loaded = list(ev["engine"]["loaded"])
                    self.context.handles = {h: Path(p) for h, p in ev["engine"]["handles"].items()}
                pending = None
            elif kind == "feedback" and pending:
                state["messages"] += [{"role": "assistant", "content": pending["content"]},
                                      {"role": "user", "content": [{"type": "text", "text": ev["text"]}]}]
                self._record(run, self._step(run, [], pending["tin"], pending["tout"], pending["latency"],
                                             "(sent back by verify-before-finish)"))
                if self.harness:
                    self.harness.state.attempts += 1
                pending = None
        self._replaying = False
        if pending is not None:
            uses = [b for b in pending["content"] if b.get("type") == "tool_use"]
            if uses:  # killed in the middle of a step: run only the tool calls with no logged result
                self._close_step(run, state, pending, logged=False)
            else:     # killed after the final answer arrived
                text = "".join(b.get("text", "") for b in pending["content"] if b.get("type") == "text").strip()
                self._record(run, self._step(run, [], pending["tin"], pending["tout"], pending["latency"], text))
                run.answer, run.stop_reason = text, "completed"
                return self._finish(run, state)
        return self._traced_loop(run, state, run.task, resumed=True)

    def _replay_tool(self, state, ev):
        call = ev["call"]
        if not call.get("repeated"):
            result = ToolResult(call["tool"], call["input"], call["ok"], json.loads(ev["block"]["content"]), 0.0)
            state["seen"][_key(call["tool"], call["input"])] = (1, result, self._epoch())
        if self.harness and ev.get("harness_call"):
            from desk.harness.hooks import ToolCall
            hc = ToolCall(**ev["harness_call"])
            self.harness.state.calls.append(hc)
            if hc.outcome == "ran" and hc.tool == "draft_email" and call["ok"]:
                saved = json.loads(ev["block"]["content"]).get("saved_to")
                if saved:
                    self.harness.state.drafts.append(saved)

    def _close_step(self, run, state, pending, logged):
        """Append a step's assistant message and its tool results (running any that are missing)."""
        uses = [b for b in pending["content"] if b.get("type") == "tool_use"]
        missing = [u for u in uses if u["id"] not in pending["results"]]
        if missing:
            blocks, calls, _ = self._run_tools(run, state, missing, pending["step"])
            pending["results"].update({b["tool_use_id"]: b for b in blocks})
            pending["calls"].update({u["id"]: c for u, c in zip(missing, calls)})
        results = [pending["results"][u["id"]] for u in uses]
        calls = [pending["calls"][u["id"]] for u in uses]
        text = "".join(b.get("text", "") for b in pending["content"] if b.get("type") == "text").strip()
        state["messages"] += [{"role": "assistant", "content": pending["content"]}, {"role": "user", "content": results}]
        if not logged:
            self._log_step_end(pending["step"])
        self._record(run, self._step(run, calls, pending["tin"], pending["tout"], pending["latency"], text))

    def _log_step_end(self, step):
        c = self.context
        self._log({"type": "step_end", "step": step, "engine": {
            "loaded": list(c.loaded) if c else [], "handles": {h: str(p) for h, p in c.handles.items()} if c else {}}})

    # --- the loop ------------------------------------------------------------------------------------
    def _run_tools(self, run, state, uses, step_no):
        """Run one step's tool calls (repeat detection, harness gate), log each result. Returns
        (result blocks, Calls, repeated_too_often)."""
        seen = state["seen"]
        stateful = {"read_notes", "recall_memory", "verify_work"}  # reads whose answer changes as the run goes on
        run_tool = self.context.run_tool if self.context else self.toolbox.run
        results, calls, repeated_too_often = [], [], False
        for use in uses:
            key = _key(use["name"], use.get("input"))
            times, first, epoch = seen.get(key, (0, None, None))
            if epoch != self._epoch() or use["name"] in stateful:
                times = 0
            times += 1
            hcall = None
            if times == 1:
                from desk import telemetry
                with telemetry.span(f"execute_tool {use['name']}", "TOOL", **{
                        "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": use["name"],
                        "gen_ai.tool.call.id": use["id"], "gen_ai.tool.call.arguments": use.get("input"),
                        "tool.name": use["name"], "input.value": use.get("input"), "desk.step": step_no}) as ts:
                    if self.harness:
                        first, hcall = self.harness.call(use["name"], use.get("input"), run_tool, step_no)
                    else:
                        first = run_tool(use["name"], use.get("input"))
                    err = None if first.ok else (first.content.get("error") or {}).get("type")
                    telemetry.set_attrs(ts, {"desk.tool_ok": first.ok, "desk.tool_error": err,
                                             "desk.permission": hcall.decision if hcall else None,
                                             "output.value": first.content})
                    if err:
                        ts.set_status(telemetry.Status(telemetry.StatusCode.ERROR, err))
                seen[key] = (1, first, self._epoch())
                payload, ok, repeated = first.content, first.ok, False
            else:
                seen[key] = (times, first, epoch)
                repeated = True
                if times == 2:
                    payload = {"warning": "You already called this tool with exactly these arguments; this is "
                                          "the same result and it was not run again. Do not repeat the call.",
                               "previous_result": first.content}
                    ok = first.ok
                else:
                    payload = {"error": {"type": "repeated_call", "message": "This exact call was already made "
                                                                              "twice. The run is being stopped."}}
                    ok, repeated_too_often = False, True
            body = json.dumps(payload, ensure_ascii=False)
            block = {"type": "tool_result", "tool_use_id": use["id"], "content": body, **({} if ok else {"is_error": True})}
            call = Call(use["name"], use.get("input") or {}, ok, len(body),
                        None if ok else payload.get("error", {}).get("type"), repeated)
            results.append(block)
            calls.append(call)
            self._log({"type": "tool", "step": step_no, "tool_use_id": use["id"], "block": block, "call": asdict(call),
                       "harness_call": asdict(hcall) if hcall else None})
        return results, calls, repeated_too_often

    def _loop(self, run, state):
        started = self.clock()
        stop = None
        while True:
            messages = state["messages"]
            stop = self._limit_reached(run, started, messages)
            if stop:
                break
            if self.context and run.steps:
                messages, cin, cout = self.context.maintain(messages, run.steps[-1].input_tokens)
                state["messages"] = messages
                if cin or cout:  # a compaction call: its tokens are part of the run
                    run.input_tokens += cin
                    run.output_tokens += cout
                    run.cost = self._cost(run)
                    self._log({"type": "compact", "step": len(run.steps) + 1, "head": messages[0],
                               "keep": len(messages) - 1, "summary": self.context.summary, "usage": [cin, cout]})
            content, tin, tout, latency = self._call_model(run, messages, "auto")
            uses = [b for b in content if b.get("type") == "tool_use"]
            text = "".join(b.get("text", "") for b in content if b.get("type") == "text").strip()
            if not uses:  # no tool calls: the model wants to finish
                feedback = self.harness.on_stop(text) if self.harness else None
                if feedback:  # verify-before-finish sent it back to work
                    messages += [{"role": "assistant", "content": content},
                                 {"role": "user", "content": [{"type": "text", "text": feedback}]}]
                    self._log({"type": "feedback", "step": len(run.steps) + 1, "text": feedback})
                    self._record(run, self._step(run, [], tin, tout, latency, "(sent back by verify-before-finish)"))
                    continue
                run.answer, run.stop_reason = text, "completed"
                self._record(run, self._step(run, [], tin, tout, latency, text))
                break

            step_no = len(run.steps) + 1
            results, calls, repeated_too_often = self._run_tools(run, state, uses, step_no)
            messages += [{"role": "assistant", "content": content}, {"role": "user", "content": results}]
            self._log_step_end(step_no)
            self._record(run, self._step(run, calls, tin, tout, latency, text))
            if repeated_too_often:
                stop = ("repeated_call", "the same tool call was requested 3 times")
                break

        if stop:  # stopped early: one last call, tools off, so the agent reports what it managed
            messages = state["messages"]
            run.stop_reason = stop[0]
            note = {"type": "text", "text": AGENT_STOP_MESSAGE.format(limit=stop[0].replace("_", " "), detail=stop[1])}
            last = messages[-1]
            if last["role"] == "user" and isinstance(last["content"], list):
                last["content"] = last["content"] + [note]
            else:
                messages.append({"role": "user", "content": [note]})
            content, tin, tout, latency = self._call_model(run, messages, "none")
            run.answer = "".join(b.get("text", "") for b in content if b.get("type") == "text").strip()
            self._record(run, self._step(run, [], tin, tout, latency, "(final report, tools off)"))
        run.seconds += self.clock() - started
        return self._finish(run, state)

    def _finish(self, run, state):
        run.messages = state["messages"]
        if self.harness and run.stop_reason != "already_finished":
            self.harness.finish(run.cost)
        self._log({"type": "end", "stop_reason": run.stop_reason, "answer": run.answer,
                   "time": datetime.now().isoformat(timespec="seconds")})
        self._save_trace(run)
        return run

    def _record(self, run, step):
        run.steps.append(step)
        if self.on_step:
            self.on_step(step)

    def _save_trace(self, run):
        if not self.trace_dir:
            return
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        path = self.trace_dir / f"{run.run_id}.jsonl"
        c = self.context
        with path.open("w", encoding="utf-8") as f:
            f.write(json.dumps({"task": run.task, "model": self.settings.model, "budget": asdict(self.budget),
                                "context": asdict(c.config) if c else None}) + "\n")
            for s in run.steps:  # (the full message history is kept on the run object, not in the trace)
                f.write(json.dumps(asdict(s), ensure_ascii=False) + "\n")
            f.write(json.dumps({"stop_reason": run.stop_reason, "answer": run.answer, "steps": len(run.steps),
                                "tool_calls": run.tool_calls, "input_tokens": run.input_tokens,
                                "output_tokens": run.output_tokens, "cache_read_tokens": run.cache_read_tokens,
                                "cache_write_tokens": run.cache_write_tokens, "cost_usd": round(run.cost, 6),
                                "seconds": round(run.seconds, 2),
                                **({"compactions": c.compactions, "results_cleared": c.cleared,
                                    "results_offloaded": c.offloaded, "tools_loaded": c.loaded} if c else {})},
                               ensure_ascii=False) + "\n")
        run.trace_path = str(path)


def format_step(step):
    """One readable trace line per step (plus one indented line per tool call)."""
    head = (f"step {step.number:>2} | in {step.input_tokens:,} out {step.output_tokens:,} | "
            f"{step.seconds:.1f}s | total ${step.total_cost:.4f}" + (" | replayed from the session log" if step.replayed else ""))
    if not step.calls:
        head += f" | {step.text}" if step.text.startswith("(") else " | final answer"
    if step.meter:  # Challenge 9: the budget meter
        m = step.meter
        head += (f"\n         context: system {m['system']:,} | tools {m['tools']:,} | history {m['history']:,} | "
                 f"tool results {m['tool_results']:,} | cache read {step.cache_read:,} write {step.cache_write:,}")
    if not step.calls:
        return head
    lines = [head]
    for c in step.calls:
        args = json.dumps(c.input, ensure_ascii=False)
        args = args if len(args) <= 90 else args[:87] + "..."
        status = f"ok {c.chars:,} chars" if c.ok else f"ERROR {c.error} ({c.chars:,} chars)"
        lines.append(f"         {c.tool}({args}) -> {status}{' [repeat]' if c.repeated else ''}")
    return "\n".join(lines)
