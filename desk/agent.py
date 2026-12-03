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
"""
import json
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path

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

    @property
    def tool_calls(self):
        return sum(len(s.calls) for s in self.steps)


def _key(name, tool_input):
    return name, json.dumps(tool_input or {}, sort_keys=True, ensure_ascii=False)


class Agent:
    def __init__(self, llm, toolbox, settings, budget=Budget(), *, today=None, todo=False, on_step=None,
                 sleep=time.sleep, clock=time.monotonic, trace_dir="runs", on_retry=None):
        self.llm, self.toolbox, self.settings, self.budget = llm, toolbox, settings, budget
        self.today = today or date.today()
        self.system = AGENT_SYSTEM_PROMPT.format(today=self.today.isoformat(), todo=AGENT_TODO_RULE if todo else "")
        self.on_step, self.sleep, self.clock, self.on_retry = on_step, sleep, clock, on_retry
        self.trace_dir = Path(trace_dir) if trace_dir else None

    def _cost(self, run):
        return estimate_cost(run.input_tokens, run.output_tokens, self.settings.price_input_per_mtok,
                             self.settings.price_output_per_mtok)

    def _call_model(self, run, messages, tool_choice):
        data, latency, _ = self.llm.tool_turn(messages, system=self.system, tools=self.toolbox.definitions(),
                                              tool_choice={"type": tool_choice}, on_retry=self.on_retry,
                                              sleep=self.sleep)
        usage = data.get("usage", {})
        tin, tout = int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))
        run.input_tokens += tin
        run.output_tokens += tout
        run.cost = self._cost(run)
        return data.get("content", []), tin, tout, latency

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
        elapsed = self.clock() - started
        if elapsed >= b.timeout_seconds:
            return "timeout", f"{elapsed:.0f} of {b.timeout_seconds:.0f} seconds used"
        return None

    def run(self, task):
        run = AgentRun(task=task)
        started = self.clock()
        messages = [{"role": "user", "content": task}]
        seen = {}  # (tool, args) -> (times asked, first ToolResult)
        stop = None

        while True:
            stop = self._limit_reached(run, started, messages)
            if stop:
                break
            content, tin, tout, latency = self._call_model(run, messages, "auto")
            uses = [b for b in content if b.get("type") == "tool_use"]
            text = "".join(b.get("text", "") for b in content if b.get("type") == "text").strip()
            if not uses:  # no tool calls: the model is finished
                run.answer, run.stop_reason = text, "completed"
                self._record(run, Step(len(run.steps) + 1, [], tin, tout, latency, run.cost, text))
                break

            results, calls, repeated_too_often = [], [], False
            for use in uses:
                key = _key(use["name"], use.get("input"))
                times, first = seen.get(key, (0, None))
                times += 1
                if times == 1:
                    first = self.toolbox.run(use["name"], use.get("input"))
                    seen[key] = (1, first)
                    payload, ok, repeated = first.content, first.ok, False
                else:
                    seen[key] = (times, first)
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
                results.append({"type": "tool_result", "tool_use_id": use["id"], "content": body,
                                **({} if ok else {"is_error": True})})
                calls.append(Call(use["name"], use.get("input") or {}, ok, len(body),
                                  None if ok else payload.get("error", {}).get("type"), repeated))
            messages += [{"role": "assistant", "content": content}, {"role": "user", "content": results}]
            self._record(run, Step(len(run.steps) + 1, calls, tin, tout, latency, run.cost, text))
            if repeated_too_often:
                stop = ("repeated_call", "the same tool call was requested 3 times")
                break

        if stop:  # stopped early: one last call, tools off, so the agent reports what it managed
            run.stop_reason = stop[0]
            note = {"type": "text", "text": AGENT_STOP_MESSAGE.format(limit=stop[0].replace("_", " "), detail=stop[1])}
            last = messages[-1]
            if last["role"] == "user" and isinstance(last["content"], list):
                last["content"] = last["content"] + [note]
            else:
                messages.append({"role": "user", "content": [note]})
            content, tin, tout, latency = self._call_model(run, messages, "none")
            run.answer = "".join(b.get("text", "") for b in content if b.get("type") == "text").strip()
            self._record(run, Step(len(run.steps) + 1, [], tin, tout, latency, run.cost, "(final report, tools off)"))

        run.seconds = self.clock() - started
        run.messages = messages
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
        path = self.trace_dir / f"agent-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.jsonl"
        with path.open("w", encoding="utf-8") as f:
            f.write(json.dumps({"task": run.task, "model": self.settings.model, "budget": asdict(self.budget)}) + "\n")
            for s in run.steps:  # (the full message history is kept on the run object, not in the trace)
                f.write(json.dumps(asdict(s), ensure_ascii=False) + "\n")
            f.write(json.dumps({"stop_reason": run.stop_reason, "answer": run.answer, "steps": len(run.steps),
                                "tool_calls": run.tool_calls, "input_tokens": run.input_tokens,
                                "output_tokens": run.output_tokens, "cost_usd": round(run.cost, 6),
                                "seconds": round(run.seconds, 2)}, ensure_ascii=False) + "\n")
        run.trace_path = str(path)


def format_step(step):
    """One readable trace line per step (plus one indented line per tool call)."""
    head = (f"step {step.number:>2} | in {step.input_tokens:,} out {step.output_tokens:,} | "
            f"{step.seconds:.1f}s | total ${step.total_cost:.4f}")
    if not step.calls:
        return head + (f" | {step.text}" if step.text.startswith("(") else " | final answer")
    lines = [head]
    for c in step.calls:
        args = json.dumps(c.input, ensure_ascii=False)
        args = args if len(args) <= 90 else args[:87] + "..."
        status = f"ok {c.chars:,} chars" if c.ok else f"ERROR {c.error} ({c.chars:,} chars)"
        lines.append(f"         {c.tool}({args}) -> {status}{' [repeat]' if c.repeated else ''}")
    return "\n".join(lines)
