"""One round of tool calling (Challenge 6).

  1. The model gets the question and the tool definitions (tool_choice auto: Sonnet 5.5 rejects forced tool use).
  2. Every tool it asks for is validated and run. All results go back in ONE user message (parallel calls).
  3. The model writes the answer. This is deliberately a single round: if it asks for more tools now, those
     calls are not run - each gets an error result saying so - and it must answer with what it has
     (tool_choice none). Challenge 7's agent loop removes this limit.

The assistant's reply is sent back unchanged (including thinking blocks), as the API requires.
"""
import json
import time
from dataclasses import dataclass, field
from datetime import date

from desk.prompts import TOOLS_SYSTEM_PROMPT

NOT_RUN = {"error": {"type": "not_run", "message": "Only one round of tool calls is allowed. Answer with the "
                                                   "results you already have, and say what you could not check."}}


@dataclass
class ToolRun:
    answer: str = ""
    calls: list = field(default_factory=list)        # ToolResult of every tool that ran
    not_run: list = field(default_factory=list)      # (name, input) the model asked for after the one round
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    stop_reason: str = ""


def _text(content):
    return "".join(b.get("text", "") for b in content if b.get("type") == "text").strip()


def _tool_uses(content):
    return [b for b in content if b.get("type") == "tool_use"]


def run_one_round(llm, toolbox, question, *, descriptions=None, today=None, on_call=None, sleep=time.sleep,
                  on_retry=None):
    system = TOOLS_SYSTEM_PROMPT.format(today=(today or date.today()).isoformat())
    tools = toolbox.definitions(descriptions)
    run = ToolRun()
    messages = [{"role": "user", "content": question}]

    def ask(choice):
        data, latency, _ = llm.tool_turn(messages, system=system, tools=tools, tool_choice={"type": choice},
                                         on_retry=on_retry, sleep=sleep)
        usage = data.get("usage", {})
        run.model_calls += 1
        run.input_tokens += int(usage.get("input_tokens", 0))
        run.output_tokens += int(usage.get("output_tokens", 0))
        run.seconds += latency
        run.stop_reason = data.get("stop_reason") or ""
        return data.get("content", [])

    content = ask("auto")
    uses = _tool_uses(content)
    if not uses:  # answered directly
        run.answer = _text(content)
        return run

    results = []
    for use in uses:  # the model may ask for several tools at once
        result = toolbox.run(use["name"], use.get("input"))
        run.calls.append(result)
        if on_call:
            on_call(result)
        results.append({"type": "tool_result", "tool_use_id": use["id"], "content": result.text,
                        **({"is_error": True} if not result.ok else {})})
    messages += [{"role": "assistant", "content": content}, {"role": "user", "content": results}]

    content = ask("auto")
    extra = _tool_uses(content)
    if extra:  # wants a second round: not allowed in Challenge 6
        run.not_run = [(u["name"], u.get("input")) for u in extra]
        messages += [{"role": "assistant", "content": content},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": u["id"], "is_error": True,
                                                   "content": json.dumps(NOT_RUN)} for u in extra]}]
        content = ask("none")
    run.answer = _text(content)
    return run


def first_tools(llm, toolbox, question, *, descriptions=None, today=None, sleep=time.sleep):
    """Only the first model turn: which tools does the model choose? (stretch: tool-selection accuracy)"""
    system = TOOLS_SYSTEM_PROMPT.format(today=(today or date.today()).isoformat())
    data, _, _ = llm.tool_turn([{"role": "user", "content": question}], system=system,
                               tools=toolbox.definitions(descriptions), tool_choice={"type": "auto"}, sleep=sleep)
    usage = data.get("usage", {})
    return [u["name"] for u in _tool_uses(data.get("content", []))], usage
