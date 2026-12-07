"""Context engineering (Challenge 9): the context window treated as a budget.

Everything the agent loop sends to the model goes through a ContextEngine, which decides what goes in, what is
summarised and what lives outside the window and is fetched on demand:

  budget meter      every step's prompt split into system prompt / tool definitions / history / tool results
                    (estimated from characters, scaled to the token count the API reported)
  result hygiene    a tool result over `result_max_chars` is written to runs/<run>/results/<handle>.json; the
                    agent gets a short summary plus a handle, and read_result(handle, page) pages through it
  stale results     tool results older than the last `keep_results` steps are replaced by a one-line stub
                    (done in batches, so the cached history prefix stays valid between clean-ups)
  compaction        past `compact_at` tokens the older turns are summarised by the model (goal, standing
                    instructions, decisions, done, open items, IDs); the original task is always kept verbatim
  tools on demand   only the meta tools are loaded up front; search_tools(query) loads matching definitions
  scratchpad        runs/<run>/notes.md, written with write_notes and re-injected after every compaction
  long-term memory  recall_memory / remember / update_memory over the per-customer MemoryStore
  prompt caching    cache_control breakpoints on the tool definitions, the system prompt and the latest message
"""
import json
import re
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from desk.memory import KINDS, MemoryError_
from desk.prompts import COMPACT_SYSTEM_PROMPT, CONTEXT_RULES
from desk.tools import ToolResult

CHARS_PER_TOKEN = 4
CACHE = {"type": "ephemeral"}


def est_tokens(obj):
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    return len(text) // CHARS_PER_TOKEN


@dataclass(frozen=True)
class ContextConfig:
    # Larger tool results are written to a file and replaced by summary + handle. 6000, not lower: policy search
    # returns ~4000 chars the agent always needs, and storing it only cost an extra read_result step.
    result_max_chars: int = 6000
    page_chars: int = 3000           # read_result page size
    keep_results: int = 6            # tool results of the last N steps stay in full ...
    clear_batch: int = 6             # ... older ones are cleared once N + batch steps have results
    compact_at: int = 12_000         # estimated prompt tokens that trigger compaction (24k was never reached in a
                                     # 60-step run, so the prompt kept climbing; 12k keeps it in a 5-12k band)
    keep_recent_steps: int = 3       # steps kept verbatim after a compaction
    tools_on_demand: bool = True
    cache: bool = True


# --- the meta tools ---------------------------------------------------------------------------------
class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchToolsArgs(_Args):
    query: str = Field(description="What you need to do, in a few words, e.g. 'look up an order' or 'draft email'.")


class ReadResultArgs(_Args):
    handle: str = Field(description="The handle of a stored tool result, e.g. 'r3'.")
    page: int = Field(description="Page number, starting at 1.")


class WriteNotesArgs(_Args):
    content: str = Field(description="The whole new content of notes.md (it replaces the old content). "
                                     "Markdown, at most 4000 characters.")


class NoArgs(_Args):
    pass


class RecallArgs(_Args):
    customer: str = Field(description="Customer company name, e.g. 'Apex Industries' or 'Apex'.")
    query: str | None = Field(description="Optional: what you are about to do, to rank the facts (or null).")


class RememberArgs(_Args):
    customer: str = Field(description="Customer company name.")
    fact: str = Field(description="One short, durable fact in your own words, e.g. 'Ship all deliveries by "
                                  "Meridian Fleet (requested by Meena Patel, 2026-12-02)'.")
    kind: str = Field(description=f"One of: {', '.join(KINDS)}.")


class UpdateMemoryArgs(_Args):
    memory_id: int = Field(description="The id returned by recall_memory.")
    fact: str | None = Field(description="The corrected fact, or null when forgetting.")
    forget: bool = Field(description="true to forget the fact instead of replacing it.")


META_DESCRIPTIONS = {
    "search_tools": "Find and load the tools you need. Only a few tools are loaded at the start; describe the "
                    "action you want (e.g. 'get order details', 'check stock', 'search policies', 'draft email') "
                    "and the matching tools are loaded for your next step. Call it again for other actions.",
    "read_result": "Read one page of a large tool result that was stored outside the conversation. Large results "
                   "come back as a summary plus a handle (e.g. 'r3') and a page count; use this to see the rest.",
    "read_notes": "Read your scratchpad notes.md (your own progress notes for this task).",
    "write_notes": "Replace your scratchpad notes.md. Keep the goal, standing instructions from the user, progress "
                   "so far (with IDs) and what is left. Update it every few steps so you can continue after the "
                   "conversation is compacted.",
    "recall_memory": "Long-term memory: read what Meridian has recorded about a customer in earlier sessions "
                     "(preferences such as courier or delivery days, contacts, standing instructions). Call it "
                     "before acting for a customer.",
    "remember": "Long-term memory: store one durable fact about a customer for future sessions (a preference, "
                "contact or standing instruction the customer gave). Do not store order-specific details, "
                "secrets, passwords, or payment / bank / identity numbers.",
    "update_memory": "Long-term memory: correct a stored fact (give the new fact) or forget it (forget=true).",
}

_META = {"search_tools": SearchToolsArgs, "read_result": ReadResultArgs, "read_notes": NoArgs,
         "write_notes": WriteNotesArgs, "recall_memory": RecallArgs, "remember": RememberArgs,
         "update_memory": UpdateMemoryArgs}


def _meta_definition(name):
    return {"name": name, "description": META_DESCRIPTIONS[name], "input_schema": _META[name].model_json_schema()}


# --- result summaries -------------------------------------------------------------------------------
def summarise(payload, max_chars=900):
    """A short structural summary of a large JSON result: scalars kept, lists shown as a count + first item."""
    if not isinstance(payload, dict):
        payload = {"result": payload}
    out = {}
    for k, v in payload.items():
        if isinstance(v, list):
            first = json.dumps(v[0], ensure_ascii=False) if v else ""
            out[k] = f"list of {len(v)} item(s)" + (f"; first: {first[:300]}{'...' if len(first) > 300 else ''}" if v else "")
        elif isinstance(v, dict):
            text = json.dumps(v, ensure_ascii=False)
            out[k] = text if len(text) <= 200 else text[:197] + "..."
        elif isinstance(v, str) and len(v) > 200:
            out[k] = v[:197] + "..."
        else:
            out[k] = v
    text = json.dumps(out, ensure_ascii=False)
    return out if len(text) <= max_chars else {"summary": text[:max_chars] + "..."}


def _blocks(content):
    return [{"type": "text", "text": content}] if isinstance(content, str) else list(content)


class ContextEngine:
    def __init__(self, toolbox, llm, config=ContextConfig(), *, memory=None, workdir="runs/run", on_event=None,
                 sleep=None, on_retry=None):
        self.toolbox, self.llm, self.config, self.memory = toolbox, llm, config, memory
        self.workdir = Path(workdir)
        self.on_event = on_event or (lambda kind, detail: None)
        self.sleep, self.on_retry = sleep, on_retry
        self.handles = {}          # handle -> file path
        self.loaded = []           # domain tools loaded on demand (in load order, so the tools prefix is stable)
        self.summary = ""          # running summary of compacted turns
        self.compactions = 0
        self.cleared = 0
        self.offloaded = 0
        self.compaction_usage = []  # (input, output) tokens per compaction call
        self._domain = {d["name"]: d for d in toolbox.definitions()}
        self._results_with_content = []  # tool_use ids whose results are still in full, oldest first

    # --- files ------------------------------------------------------------------------------------
    @property
    def notes_path(self):
        return self.workdir / "notes.md"

    def notes(self):
        return self.notes_path.read_text(encoding="utf-8") if self.notes_path.exists() else ""

    # --- what is sent -----------------------------------------------------------------------------
    def meta_names(self):
        names = ["search_tools"] if self.config.tools_on_demand else []
        names += ["read_result", "read_notes", "write_notes"]
        if self.memory is not None:
            names += ["recall_memory", "remember", "update_memory"]
        return names

    def definitions(self):
        meta = [_meta_definition(n) for n in self.meta_names()]
        domain = [self._domain[n] for n in self.loaded] if self.config.tools_on_demand else list(self._domain.values())
        defs = [dict(d) for d in meta + domain]
        if self.config.cache and defs:
            # One breakpoint after the meta tools (never change) and one after the last tool (changes only when a
            # tool is loaded), so loading a tool re-caches only the part after the meta tools.
            defs[len(meta) - 1]["cache_control"] = CACHE
            defs[-1]["cache_control"] = CACHE
        return defs

    def system(self, base):
        text = base + CONTEXT_RULES.format(
            on_demand="Only a few tools are loaded at the start: call search_tools to load the ones you need. "
            if self.config.tools_on_demand else "",
            memory="When a task concerns a specific customer, call recall_memory for that customer first and follow "
                   "what it returns. When a customer gives a lasting preference or instruction, store it with "
                   "remember. " if self.memory is not None else "")
        block = {"type": "text", "text": text}
        if self.config.cache:
            block["cache_control"] = CACHE
        return [block]

    def prepare(self, messages):
        """A copy of the history for the request, with a cache breakpoint on the latest block."""
        # (only role and content are copied: the engine's own markers - 'cleared', 'original_task' - are dropped)
        sent = [{"role": m["role"], "content": [{k: v for k, v in b.items() if k != "cleared"}
                                                for b in _blocks(m["content"])]} for m in messages]
        if self.config.cache and sent:
            last = sent[-1]["content"]
            last[-1] = {**last[-1], "cache_control": CACHE}
        return sent

    # --- the budget meter -------------------------------------------------------------------------
    def meter(self, system, tools, messages, reported_total):
        parts = {"system": est_tokens(system), "tools": est_tokens(tools), "history": 0, "tool_results": 0}
        for m in messages:
            for b in _blocks(m["content"]):
                parts["tool_results" if b.get("type") == "tool_result" else "history"] += est_tokens(b)
        estimated = sum(parts.values()) or 1
        scale = reported_total / estimated if reported_total else 1.0
        return {k: round(v * scale) for k, v in parts.items()}

    # --- tool calls -------------------------------------------------------------------------------
    def run_tool(self, name, raw_input):
        if name in _META:
            result = self._run_meta(name, raw_input)
        else:
            if name not in self._domain:
                return self.toolbox.run(name, raw_input)  # unknown: the toolbox reports it
            if self.config.tools_on_demand and name not in self.loaded:
                self.loaded.append(name)  # called without search_tools: run it and keep it loaded
                self.on_event("load", name)
            result = self.toolbox.run(name, raw_input)
        return self._hygiene(result)

    def _hygiene(self, result):
        text = json.dumps(result.content, ensure_ascii=False)
        if result.name == "read_result" or len(text) <= self.config.result_max_chars:
            return result
        handle = f"r{len(self.handles) + 1}"
        path = self.workdir / "results" / f"{handle}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        pretty = json.dumps(result.content, ensure_ascii=False, indent=1)
        path.write_text(pretty, encoding="utf-8")
        self.handles[handle] = path
        self.offloaded += 1
        pages = -(-len(pretty) // self.config.page_chars)
        self.on_event("offload", f"{result.name} -> {handle} ({len(text):,} chars, {pages} page(s))")
        stub = {"stored_result": {"handle": handle, "chars": len(text), "pages": pages,
                                  "how_to_read": f"call read_result with handle '{handle}' and page 1..{pages}"},
                "summary": summarise(result.content)}
        return ToolResult(result.name, result.input, result.ok, stub, result.seconds)

    def _run_meta(self, name, raw_input):
        def err(kind, message):
            return ToolResult(name, raw_input or {}, False, {"error": {"type": kind, "message": message}}, 0.0)
        try:
            args = _META[name].model_validate(raw_input or {})
        except ValidationError as exc:
            return err("invalid_arguments", "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}"
                                                      for e in exc.errors()))
        try:
            content = getattr(self, f"_{name}")(args)
        except MemoryError_ as exc:
            return err(exc.kind, exc.message)
        except KeyError as exc:
            return err("not_found", str(exc).strip("'\""))
        return ToolResult(name, raw_input or {}, True, content, 0.0)

    def _search_tools(self, args):
        q = set(re.findall(r"[a-z0-9]+", args.query.lower()))
        q |= {w[:-1] for w in q if w.endswith("s")}
        scored = []
        for name, d in self._domain.items():
            words = re.findall(r"[a-z0-9]+", (name.replace("_", " ") + " " + d["description"]).lower())
            name_words = set(name.lower().split("_"))
            score = len(q & set(words)) + 3 * len(q & name_words)
            if score:
                scored.append((score, name))
        scored.sort(key=lambda s: (-s[0], s[1]))
        found = [n for _, n in scored[:4]]
        new = [n for n in found if n not in self.loaded]
        self.loaded += new
        if new:
            self.on_event("load", ", ".join(new))
        return {"loaded": [{"name": n, "description": self._domain[n]["description"][:160]} for n in found],
                "note": "these tools are available from your next step" if found else
                        "no tool matched; try other words", "all_loaded": list(self.loaded)}

    def _read_result(self, args):
        if args.handle not in self.handles:
            raise KeyError(f"no stored result with handle {args.handle!r}")
        text = self.handles[args.handle].read_text(encoding="utf-8")
        pages = -(-len(text) // self.config.page_chars)
        if not 1 <= args.page <= pages:
            raise KeyError(f"page must be between 1 and {pages}")
        size = self.config.page_chars
        return {"handle": args.handle, "page": args.page, "pages": pages,
                "text": text[(args.page - 1) * size: args.page * size]}

    def _read_notes(self, args):
        return {"notes": self.notes() or "(empty)"}

    def _write_notes(self, args):
        if len(args.content) > 4000:
            raise MemoryError_("invalid_arguments", "notes.md is limited to 4000 characters; keep it short")
        self.notes_path.parent.mkdir(parents=True, exist_ok=True)
        self.notes_path.write_text(args.content, encoding="utf-8")
        return {"saved": str(self.notes_path), "chars": len(args.content)}

    def _recall_memory(self, args):
        facts = self.memory.recall(args.customer, args.query)
        return {"customer": args.customer, "facts": facts,
                "note": "no stored facts for this customer" if not facts else "follow these unless the user says otherwise"}

    def _remember(self, args):
        return self.memory.remember(args.customer, args.fact, args.kind, source=str(self.workdir))

    def _update_memory(self, args):
        if not args.forget and not args.fact:
            raise MemoryError_("invalid_arguments", "give the corrected fact, or forget=true")
        return self.memory.update(args.memory_id, args.fact, args.forget, source=str(self.workdir))

    # --- keeping the window small -----------------------------------------------------------------
    def maintain(self, messages, last_prompt_tokens):
        """Called before every model call. Returns the (possibly compacted) history and the usage of any
        compaction call, as (messages, input_tokens, output_tokens)."""
        self._clear_stale(messages)
        appended = est_tokens(messages[-2:]) if len(messages) >= 3 else 0
        if last_prompt_tokens + appended > self.config.compact_at:
            return self._compact(messages)
        return messages, 0, 0

    def _clear_stale(self, messages):
        names = {}
        for m in messages:
            if m["role"] == "assistant":
                for b in _blocks(m["content"]):
                    if b.get("type") == "tool_use":
                        names[b["id"]] = (b["name"], b.get("input") or {})
        steps = [m for m in messages if m["role"] == "user" and isinstance(m["content"], list)
                 and any(b.get("type") == "tool_result" for b in m["content"])]
        def clearable(b):
            return b.get("type") == "tool_result" and not b.get("cleared") and len(str(b.get("content", ""))) >= 300
        # Batched: wait until keep + batch steps hold full results, then clear down to `keep`. Clearing one result
        # every step would change the history prefix every step and the prompt cache would never be read.
        if sum(any(clearable(b) for b in m["content"]) for m in steps) < self.config.keep_results + self.config.clear_batch:
            return
        for m in steps[:-self.config.keep_results]:
            for i, b in enumerate(m["content"]):
                if b.get("type") != "tool_result" or b.get("cleared") or len(str(b.get("content", ""))) < 300:
                    continue
                tool, args = names.get(b["tool_use_id"], ("?", {}))
                handle = re.search(r'"handle": "(r\d+)"', str(b.get("content", "")))
                stub = {"cleared": f"old result of {tool}({json.dumps(args, ensure_ascii=False)[:120]}) removed to "
                                   f"save context" + (f"; read_result('{handle.group(1)}') still has it" if handle
                                                      else "; call the tool again if you need it")}
                m["content"][i] = {"type": "tool_result", "tool_use_id": b["tool_use_id"],
                                   "content": json.dumps(stub, ensure_ascii=False), "cleared": True}
                self.cleared += 1  # ('cleared' is our own marker; prepare() drops it from what is sent)

    def _render(self, messages):
        lines = []
        for m in messages:
            for b in _blocks(m["content"]):
                t = b.get("type")
                if t == "text" and b["text"].strip():
                    lines.append(f"[{m['role']}] {b['text'].strip()}")
                elif t == "tool_use":
                    lines.append(f"[call] {b['name']}({json.dumps(b.get('input') or {}, ensure_ascii=False)})")
                elif t == "tool_result":
                    c = str(b.get("content", ""))
                    lines.append(f"[result] {c[:700]}{'...' if len(c) > 700 else ''}")
        return "\n".join(lines)

    def _compact(self, messages):
        k = 2 * self.config.keep_recent_steps
        if len(messages) < k + 3:
            return messages, 0, 0
        task, middle, tail = messages[0], messages[1:-k], messages[-k:]
        if len(middle) < 4:  # fewer than two new steps since the last compaction: nothing worth summarising yet
            return messages, 0, 0
        original = task.get("original_task") or task["content"]
        prompt = (f"ORIGINAL TASK (verbatim):\n{original}\n\n"
                  + (f"SUMMARY OF EARLIER WORK (from the previous compaction):\n{self.summary}\n\n" if self.summary else "")
                  + f"TURNS TO SUMMARISE:\n{self._render(middle)}")
        answer = self.llm.complete([{"role": "user", "content": prompt}], system=COMPACT_SYSTEM_PROMPT,
                                   **({"sleep": self.sleep} if self.sleep else {}), on_retry=self.on_retry)
        self.summary = answer.text
        self.compactions += 1
        self.compaction_usage.append((answer.input_tokens, answer.output_tokens))
        notes = self.notes()
        head = {"role": "user", "original_task": original, "content": [
            {"type": "text", "text": original},
            {"type": "text", "text": f"[CONTEXT COMPACTED - {self.compactions} time(s) so far. Older turns were "
                                     f"replaced by this summary; the task above is the original, verbatim. Keep "
                                     f"obeying every instruction in it.]\n\n{self.summary}"
                                     + (f"\n\nYour notes.md (re-read after compaction):\n{notes}" if notes else
                                        "\n\nYour notes.md is empty - write it now with write_notes.")}]}
        self.on_event("compact", f"{len(middle)} messages summarised ({answer.input_tokens:,} in / "
                                 f"{answer.output_tokens:,} out)")
        return [head] + tail, answer.input_tokens, answer.output_tokens
