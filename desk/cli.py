"""Command line.

    desk ask "question"   Challenge 1: one question, one answer, usage footer.
                          Challenge 4: answered from the policy documents with citations (--no-rag: plain call).
    desk chat             Challenge 2: interactive chat with memory, streaming, /reset /save /load (+ RAG, Ch 4).
    desk ingest           Challenge 4: chunk, embed and index data/policies (idempotent).
    desk extract          Challenge 3: structured OrderRequest from every email -> results.jsonl / needs_review.jsonl.
    desk eval-extract     Challenge 3: field-level accuracy against the hand labels, plus the SKU check.

Exit codes: 0 = ok, 1 = the model call failed (ask), 2 = configuration / usage error.
"""
import argparse
import json
import os
import shlex
import sys
import time
from datetime import datetime
from pathlib import Path

from desk.config import ConfigError, load_settings, rag_dir, rag_top_k
from desk.conversation import Conversation, SessionError
from desk.evaluate import evaluate, format_report, load_jsonl, sku_check
from desk.extract import run_batch
from desk.faults import FaultInjector
from desk.llm import BedrockLLM
from desk.prompts import (CHAT_RAG_SYSTEM_PROMPT, CHAT_SYSTEM_PROMPT, NOT_IN_DOCUMENTS, RAG_SYSTEM_PROMPT,
                          build_rag_message)
from desk.rag import cited_ids, format_context
from desk.retry import DeskError, StreamInterrupted
from desk.usage import estimate_cost, format_footer, format_turn_footer

MULTILINE = '"""'
CHAT_HELP = """Commands:
  \"\"\"           start a multi-line message (paste or type lines, then a line with \"\"\" to send)
  /reset        start a new conversation (clears the history and the running totals)
  /save NAME    save this conversation to the sessions folder as NAME.json
  /load NAME    load a saved conversation and continue it
  /history      show the size of the history the model receives each turn
  /help         show this help
  /exit         quit (Ctrl+C also works)"""


class Console:
    """Prints to the terminal and, with --transcript, appends the same output to a UTF-8 file."""

    def __init__(self, transcript=None):
        self.transcript = Path(transcript) if transcript else None
        if self.transcript:
            self.transcript.parent.mkdir(parents=True, exist_ok=True)
        self._streamed = []

    def out(self, text=""):
        print(text, flush=True)
        self.log(text)

    def err(self, text):
        print(text, file=sys.stderr, flush=True)
        self.log(text)

    def stream(self, text):
        """Print a piece of a streamed answer immediately, without a newline."""
        print(text, end="", flush=True)
        self._streamed.append(text)

    def end_stream(self):
        if self._streamed:
            print(flush=True)
            self.log("".join(self._streamed))
            self._streamed = []

    def log(self, text):
        if self.transcript:
            with self.transcript.open("a", encoding="utf-8") as f:
                f.write(text + "\n")


def _temperature(value):
    t = float(value)
    if not 0.0 <= t <= 1.0:
        raise argparse.ArgumentTypeError("temperature must be between 0 and 1")
    return t


def _add_common_options(p):
    p.add_argument("--model", help="model ID (default: DESK_MODEL or BEDROCK_MODEL_ID from .env)")
    p.add_argument("--max-tokens", type=int, help="maximum output tokens per answer (default: DESK_MAX_TOKENS or 4096)")
    p.add_argument("--simulate", metavar="FAULT",
                   help="force a failure to test retries: 429, 500, timeout or network; add :N to fail only the first N attempts (e.g. 429:2)")
    p.add_argument("--transcript", metavar="FILE", help="also append everything printed to FILE (UTF-8)")


def _add_rag_options(p):
    p.add_argument("--no-rag", action="store_true", help="do not retrieve policy excerpts (the Challenge 1/2 behaviour)")
    p.add_argument("--top-k", type=int, help="number of excerpts to retrieve (default: DESK_RAG_TOP_K or 4)")
    p.add_argument("--debug", action="store_true", help="print the retrieved excerpts and their similarity scores")


def build_parser():
    parser = argparse.ArgumentParser(prog="desk", description="Desk - customer-operations assistant for Meridian Supply Co.")
    sub = parser.add_subparsers(dest="command", required=True)

    ask = sub.add_parser("ask", help="ask Desk one question (answered from the policy documents)")
    ask.add_argument("question", help="the question, in quotes")
    ask.add_argument("--temperature", type=_temperature, help="sampling temperature 0-1 (some models reject non-default values)")
    _add_rag_options(ask)
    _add_common_options(ask)

    ingest = sub.add_parser("ingest", help="chunk, embed and index the policy documents (safe to re-run)")
    ingest.add_argument("folder", nargs="?", default="data/policies", help="folder of .md policies (default: data/policies)")
    ingest.add_argument("--transcript", metavar="FILE", help="also append everything printed to FILE (UTF-8)")

    chat = sub.add_parser("chat", help="interactive chat that remembers the conversation and streams answers")
    chat.add_argument("--load", metavar="NAME", help="start from a saved session")
    chat.add_argument("--history-limit", type=int, metavar="TOKENS",
                      help="drop the oldest exchanges when the history passes this many tokens (default: DESK_HISTORY_TOKEN_LIMIT or 8000)")
    chat.add_argument("--no-pin", action="store_true", help="let the sliding window drop the first exchange too")
    _add_rag_options(chat)
    _add_common_options(chat)

    extract = sub.add_parser("extract", help="extract a structured OrderRequest from every customer email")
    extract.add_argument("emails", nargs="?", default="data/emails", help="folder of .txt emails (default: data/emails)")
    extract.add_argument("--out-dir", default="results", help="where to write results.jsonl and needs_review.jsonl (default: results)")
    extract.add_argument("--limit", type=int, help="only the first N emails")
    _add_common_options(extract)

    ev = sub.add_parser("eval-extract", help="field-level accuracy of extracted results against the hand labels")
    ev.add_argument("--out-dir", default="results", help="folder with results.jsonl and needs_review.jsonl (default: results)")
    ev.add_argument("--labels", default="data/labels/extraction_15.json", help="hand labels (default: data/labels/extraction_15.json)")
    ev.add_argument("--catalog", default="data/catalog.csv", help="catalog for the SKU check (default: data/catalog.csv)")
    ev.add_argument("--emails", default="data/emails", help="email folder for the SKU check (default: data/emails)")
    ev.add_argument("--details", action="store_true", help="also list every wrong field per email")
    ev.add_argument("--transcript", metavar="FILE", help="also append everything printed to FILE (UTF-8)")
    return parser


def _load_env():
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return
    load_dotenv(find_dotenv(usecwd=True), override=False)


def describe_failure(exc):
    reason = exc.reason.rstrip(". ")
    if exc.retryable:
        return (f"Error: {reason}. Gave up after {exc.attempts} attempts. "
                "The service may be busy or unreachable; please try again in a minute.")
    if isinstance(exc.__cause__, StreamInterrupted):
        return f"Error: {reason}. Not retried, so the partial answer is not repeated; ask again for a complete answer."
    return f"Error: {reason}. Not retried, because retrying cannot fix this kind of error."


def _default_index():
    from desk.rag import PolicyIndex
    return PolicyIndex(rag_dir())


class Retrieval:
    """RAG settings for one ask/chat run: the index, how many excerpts, and whether to print them."""

    def __init__(self, index, k, debug):
        self.index, self.k, self.debug = index, k, debug

    def retrieve(self, query, console):
        hits = self.index.search(query, self.k)
        if self.debug:
            console.err(f"[retrieved {len(hits)} excerpt(s) for: {query[:80]!r}]")
            for rank, h in enumerate(hits, 1):
                preview = " ".join(h.text.split())[:150]
                console.err(f"  {rank}. {h.id:<40} score {h.score:.3f}  {preview}")
        return hits


def _open_retrieval(args, index_factory, console):
    """Retrieval for ask/chat, or None with --no-rag. Raises ConfigError if the index is missing or empty."""
    if args.no_rag:
        return None
    k = args.top_k or rag_top_k()
    if k < 1:
        raise ConfigError("--top-k must be at least 1")
    try:
        index = index_factory()
    except ImportError as exc:
        raise ConfigError(f"the vector index needs chromadb ({exc}); run: pip install -e .") from None
    if index.count() == 0:
        raise ConfigError("the policy index is empty. Run `desk ingest` first, or use --no-rag.")
    return Retrieval(index, k, args.debug)


def _print_sources(text, hits, console):
    if text.strip().lower().rstrip(".") == NOT_IN_DOCUMENTS:
        console.out("Sources: none (not in the documents)")
        return
    retrieved = {h.id for h in hits}
    cited = cited_ids(text)
    console.out("Sources: " + (", ".join(cited) if cited else "none cited"))
    for c in cited:
        if c not in retrieved:
            console.err(f"[warning: {c} is cited but was not among the retrieved excerpts]")


def main(argv=None, llm_factory=BedrockLLM, sleep=time.sleep, input_fn=input, index_factory=_default_index):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # answers may contain ₹ etc.
        except (AttributeError, ValueError):
            pass
    _load_env()
    args = build_parser().parse_args(argv)
    console = Console(args.transcript)
    shown = " ".join(shlex.quote(a) for a in (argv if argv is not None else sys.argv[1:]))
    console.log(f"\n# {datetime.now().isoformat(timespec='seconds')}\n$ desk {shown}")
    if args.command == "eval-extract":  # reads files only: needs no model settings
        return run_eval(args, console)
    if args.command == "ingest":  # local embeddings only: needs no model settings
        return run_ingest(args, console, index_factory)

    try:
        settings = load_settings(args.model, args.max_tokens, getattr(args, "history_limit", None))
        fault = FaultInjector.parse(args.simulate or os.getenv("DESK_SIMULATE"))
        llm = llm_factory(settings, fault=fault)
        retrieval = _open_retrieval(args, index_factory, console) if args.command in ("ask", "chat") else None
    except (ConfigError, ValueError) as exc:
        console.err(f"Configuration error: {exc}")
        return 2
    if fault:
        console.err(f"[simulating failure: {fault.describe()}]")

    def on_retry(attempt, max_attempts, reason, delay):
        console.err(f"! Attempt {attempt}/{max_attempts} failed: {reason}. Retrying in {delay:.1f}s ...")

    if args.command == "ask":
        return run_ask(args, llm, settings, console, on_retry, sleep, retrieval)
    if args.command == "extract":
        return run_extract(args, llm, settings, console, on_retry, sleep)
    return run_chat(args, llm, settings, console, on_retry, sleep, input_fn, retrieval)


# --- Challenge 4 ----------------------------------------------------------------------------------
def run_ingest(args, console, index_factory):
    try:
        index = index_factory()
        stats = index.ingest(args.folder)
    except FileNotFoundError as exc:
        console.err(f"Error: {exc}")
        return 2
    except ImportError as exc:
        console.err(f"Error: the vector index needs chromadb ({exc}); run: pip install -e .")
        return 2
    s = stats
    console.out(f"Ingested {s['files']} file(s) from {args.folder} into {s['chunks']} chunk(s): "
                f"{s['added']} added, {s['updated']} updated, {s['unchanged']} unchanged, {s['removed']} removed.")
    console.out(f"Index {rag_dir()} now holds {s['total']} chunk(s). "
                f"Embedding model: {getattr(index.embedder, 'name', type(index.embedder).__name__)}.")
    return 0


# --- Challenge 3 ----------------------------------------------------------------------------------
def run_extract(args, llm, settings, console, on_retry, sleep):
    console.out(f"Extracting OrderRequests from {args.emails} with {settings.model} ...")
    try:
        run_batch(llm, args.emails, args.out_dir, settings, limit=args.limit, on_retry=on_retry,
                  sleep=sleep, report=console.out)
    except FileNotFoundError as exc:
        console.err(f"Error: {exc}")
        return 2
    return 0


def run_eval(args, console):
    out = Path(args.out_dir)
    results, reviews = load_jsonl(out / "results.jsonl"), load_jsonl(out / "needs_review.jsonl")
    if not results and not reviews:
        console.err(f"Error: no results in {out}. Run `desk extract` first.")
        return 2
    try:
        labels = json.loads(Path(args.labels).read_text(encoding="utf-8"))["emails"]
    except (OSError, ValueError, KeyError) as exc:
        console.err(f"Error: could not read labels from {args.labels}: {exc}")
        return 2
    scores, per_email = evaluate(results, labels)
    skus = sku_check(results, args.catalog, args.emails)
    console.out(format_report(scores, per_email, skus, results, reviews, show_details=args.details))
    return 0


# --- Challenge 1 ----------------------------------------------------------------------------------
def run_ask(args, llm, settings, console, on_retry, sleep, retrieval=None):
    question, extra = args.question, {}
    if retrieval:
        hits = retrieval.retrieve(args.question, console)
        question = build_rag_message(args.question, format_context(hits))
        extra = {"system": RAG_SYSTEM_PROMPT}
    try:
        answer = llm.ask(question, temperature=args.temperature, on_retry=on_retry, sleep=sleep, **extra)
    except DeskError as exc:
        console.err(describe_failure(exc))
        return 1
    console.out(answer.text or "(the model returned no text)")
    if answer.stop_reason == "max_tokens":
        console.err("[warning: the answer was cut off at the max-tokens limit]")
    elif answer.stop_reason == "refusal":
        console.err("[note: the model declined this request]")
    if retrieval:
        _print_sources(answer.text, hits, console)
    console.out(format_footer(answer, settings))
    return 0


# --- Challenge 2 ----------------------------------------------------------------------------------
def run_chat(args, llm, settings, console, on_retry, sleep, input_fn, retrieval=None):
    conv = Conversation(CHAT_RAG_SYSTEM_PROMPT if retrieval else CHAT_SYSTEM_PROMPT, settings.history_token_limit,
                        pin_first=settings.pin_first and not args.no_pin)
    pinned = "first exchange pinned" if conv.pin_first else "nothing pinned"
    rag = f"policy retrieval on (top {retrieval.k})" if retrieval else "policy retrieval off"
    console.out(f"Desk chat | model: {settings.model} | history limit: {conv.token_limit:,} tokens ({pinned}) | {rag}")
    console.out("Type /help for commands, /exit to quit.")
    if args.load and not _load_session(conv, args.load, settings, console):
        return 2

    while True:
        try:
            line = input_fn("\nyou> ")
        except (EOFError, KeyboardInterrupt):
            console.out("")
            break
        console.log(f"\nyou> {line}")
        text = line.strip()
        if not text:
            continue
        if text == MULTILINE:
            text = _read_multiline(input_fn, console)
            if not text:
                continue
            _chat_turn(text, conv, llm, settings, console, on_retry, sleep, retrieval)
            continue
        if text.startswith("/"):
            if _run_command(text, conv, settings, console) == "exit":
                break
            continue
        _chat_turn(text, conv, llm, settings, console, on_retry, sleep, retrieval)
    console.out(f"Session ended: {conv.turns} turn(s), {conv.input_tokens:,} tokens in, "
                f"{conv.output_tokens:,} tokens out, ${conv.cost:.6f}.")
    return 0


def _chat_turn(text, conv, llm, settings, console, on_retry, sleep, retrieval=None):
    conv.add_user(text)
    dropped = conv.apply_window()
    if dropped:
        kept = "; the first exchange is kept" if conv.pin_first else ""
        console.err(f"[window: dropped the {dropped} oldest exchange(s) to stay under {conv.token_limit:,} tokens{kept}]")
    sent = list(conv.messages)
    hits = []
    if retrieval:
        # Naive on purpose: retrieve with the latest message only (a vague follow-up gives a vague query).
        # The excerpts go only into this turn's request; the stored history keeps the user's own words.
        hits = retrieval.retrieve(text, console)
        sent[-1] = {"role": "user", "content": build_rag_message(text, format_context(hits))}

    started = []

    def on_text(chunk):
        if not started:
            started.append(True)
            console.stream("desk> ")
        console.stream(chunk)

    try:
        answer = llm.chat_stream(sent, system=conv.system, on_text=on_text, on_retry=on_retry, sleep=sleep)
    except DeskError as exc:
        console.end_stream()
        conv.discard_last_user()
        console.err(describe_failure(exc))
        console.err("(this question was not added to the conversation)")
        return
    except KeyboardInterrupt:
        console.end_stream()
        conv.discard_last_user()
        console.err("[stopped - this question was not added to the conversation]")
        return
    console.end_stream()

    if not answer.text:
        conv.discard_last_user()
        console.err("(the model returned no text - this question was not added to the conversation)")
        return
    conv.add_assistant(answer.text)
    conv.calibrate(answer.input_tokens, sent)
    cost = estimate_cost(answer.input_tokens, answer.output_tokens,
                         settings.price_input_per_mtok, settings.price_output_per_mtok)
    conv.record(answer.input_tokens, answer.output_tokens, cost)
    if answer.stop_reason == "max_tokens":
        console.err("[warning: the answer was cut off at the max-tokens limit]")
    elif answer.stop_reason == "refusal":
        console.err("[note: the model declined this request]")
    if retrieval:
        _print_sources(answer.text, hits, console)
    console.out(format_turn_footer(answer, cost, conv))


def _read_multiline(input_fn, console):
    """Collect lines until a line containing only \"\"\" (or end of input) and return them as one message."""
    lines = []
    while True:
        try:
            line = input_fn("... ")
        except (EOFError, KeyboardInterrupt):
            break
        console.log(f"... {line}")
        if line.strip() == MULTILINE:
            break
        lines.append(line)
    return "\n".join(lines).strip()


def _load_session(conv, name, settings, console):
    try:
        path = conv.load(name, settings.sessions_dir)
    except SessionError as exc:
        console.err(f"Could not load session: {exc}")
        return False
    console.out(f"Loaded session '{name}' from {path}: {conv.exchanges} exchange(s), {conv.turns} turn(s), "
                f"${conv.cost:.6f} so far. Continue the conversation below.")
    if conv.messages:
        last = conv.messages[-1]["content"]
        console.out(f"Last answer: {last[:200]}{'...' if len(last) > 200 else ''}")
    return True


def _run_command(text, conv, settings, console):
    command, _, arg = text.partition(" ")
    command, arg = command.lower(), arg.strip()
    if command in ("/exit", "/quit"):
        return "exit"
    if command == "/reset":
        conv.reset()
        console.out("Conversation reset. History and totals cleared.")
    elif command == "/save":
        if not arg:
            console.err("Usage: /save NAME")
            return None
        try:
            path = conv.save(arg, settings.sessions_dir, settings.model)
        except SessionError as exc:
            console.err(f"Could not save session: {exc}")
            return None
        console.out(f"Saved {conv.exchanges} exchange(s) to {path}")
    elif command == "/load":
        if not arg:
            console.err("Usage: /load NAME")
            return None
        _load_session(conv, arg, settings, console)
    elif command == "/history":
        console.out(f"History: {conv.exchanges} exchange(s), ~{conv.estimate_tokens():,}/{conv.token_limit:,} tokens "
                    f"(system prompt included). First exchange pinned: {'yes' if conv.pin_first else 'no'}.")
    elif command == "/help":
        console.out(CHAT_HELP)
    else:
        console.err(f"Unknown command {command}.\n{CHAT_HELP}")
    return None


def run():
    sys.exit(main())


if __name__ == "__main__":
    run()
