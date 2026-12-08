"""Command line.

    desk ask "question"   Challenge 1: one question, one answer, usage footer.
                          Challenge 4: answered from the policy documents with citations (--no-rag: plain call).
    desk chat             Challenge 2: interactive chat with memory, streaming, /reset /save /load (+ RAG, Ch 4).
    desk ingest           Challenge 4: chunk, embed and index data/policies (idempotent).
    desk eval-retrieval   Challenge 5: recall@5 and MRR of the current retrieval pipeline on the golden set.
    desk ablation         Challenge 5: add one retrieval technique at a time, keep what helps, print the table.
    desk eval-answers     Challenge 5: answer the golden questions and judge faithfulness (+ spot check).
    desk ask --tools      Challenge 6: one round of tool calling (orders, catalog, stock, calculator, policies).
    desk tool-selection   Challenge 6 stretch: does the model pick the right tool? (--degrade TOOL to compare)
    desk agent "task"     Challenge 7: the agent loop - tools until done, with step / token / cost / time limits.
                          Challenge 8: tools are discovered from the MCP servers in mcp_servers.json.
                          Challenge 9: context engineering (tools on demand, stored results, compaction,
                          scratchpad, customer memory, prompt caching); --no-context for the Ch 8 loop.
    desk meter TRACE      Challenge 9: the per-step context budget of an agent run.
    desk memory           Challenge 9: audit (or --forget) the long-term customer memory.
    desk mcp-server       Challenge 8: run the meridian-ops MCP server (stdio or Streamable HTTP with tokens).
    desk mcp-tools        Challenge 8: list the tools, resources and prompts the configured MCP servers offer.
    desk mcp-lb           Challenge 8 stretch: round-robin load balancer in front of several HTTP servers.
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
                          REWRITE_SYSTEM_PROMPT, build_rag_message)
from desk.rag import cited_ids, format_context
from desk.rag_eval import (AzureJudge, by_type, format_ablation, load_golden, run_ablation, run_answer_eval,
                           score_retrieval)
from desk.retrieval import CONFIG_FILE, Pipeline, RetrievalConfig, load_config, save_config
from desk.agent import Agent, Budget, format_step
from desk.context import ContextConfig, ContextEngine
from desk.memory import MemoryStore
from desk.harness.permissions import MODES, Permissions, PolicyError, StaticApprover, TerminalApprover
from desk.ledger import Ledger
from desk.tool_calling import first_tools, run_one_round
from desk.tools import ToolBox, ToolError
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
    ask.add_argument("--tools", action="store_true",
                     help="let the model call tools (orders, catalog, stock, calculator, policy search) - one round")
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

    golden = "data/golden/retrieval_40.json"
    er = sub.add_parser("eval-retrieval", help="recall@5 and MRR of the current retrieval pipeline on the golden set")
    er.add_argument("--golden", default=golden, help=f"golden set (default: {golden})")
    er.add_argument("--config", default=CONFIG_FILE, help=f"pipeline settings (default: {CONFIG_FILE})")
    er.add_argument("--details", action="store_true", help="list every question with its rank")
    _add_common_options(er)

    ab = sub.add_parser("ablation", help="add one retrieval technique at a time, keep what improves recall@5 / MRR")
    ab.add_argument("--golden", default=golden, help=f"golden set (default: {golden})")
    ab.add_argument("--save", action="store_true", help=f"save the best pipeline to {CONFIG_FILE} (used by ask/chat)")
    ab.add_argument("--table", default="docs/ch05/ablation.md", help="where to write the ablation table (Markdown)")
    _add_common_options(ab)

    ea = sub.add_parser("eval-answers", help="answer the golden questions and judge faithfulness, then a spot check")
    ea.add_argument("--golden", default=golden, help=f"golden set (default: {golden})")
    ea.add_argument("--config", default=CONFIG_FILE, help=f"pipeline settings (default: {CONFIG_FILE})")
    ea.add_argument("--out", default="results/answers.jsonl", help="where to write answers and verdicts")
    ea.add_argument("--sample", type=int, default=5, help="answers to print for the manual spot check (default: 5)")
    ea.add_argument("--limit", type=int, help="only the first N questions")
    _add_common_options(ea)

    ts = sub.add_parser("tool-selection", help="check which tool the model picks first for each test question")
    ts.add_argument("--golden", default="data/golden/tool_selection_12.json", help="questions with the expected tool")
    ts.add_argument("--degrade", metavar="TOOL", help=f"replace this tool's description with a vague one: {VAGUE!r}")
    ts.add_argument("--description", metavar="TEXT", help="with --degrade: use this description instead of the vague one")
    _add_common_options(ts)

    b = Budget()
    ag = sub.add_parser("agent", help="run the agent loop on a task: tools until done, within limits")
    ag.add_argument("task", nargs="?", help="the task, in quotes (omit with --resume)")
    ag.add_argument("--max-steps", type=int, default=b.max_steps, help=f"model calls (default {b.max_steps})")
    ag.add_argument("--max-run-tokens", type=int, default=b.max_tokens, help=f"tokens for the whole run (default {b.max_tokens:,})")
    ag.add_argument("--max-cost", type=float, default=b.max_cost, help=f"estimated USD for the whole run (default {b.max_cost:.2f})")
    ag.add_argument("--timeout", type=float, default=b.timeout_seconds, help=f"wall-clock seconds (default {b.timeout_seconds:.0f})")
    ag.add_argument("--todo", action="store_true", help="give the agent an update_todo tool and ask it to plan first")
    ag.add_argument("--outbox", default="outbox", help="folder for draft emails (default: outbox)")
    ag.add_argument("--mcp-config", default="mcp_servers.json", help="MCP servers to discover tools from")
    ag.add_argument("--local-tools", action="store_true",
                    help="use the built-in Challenge 7 tools instead of MCP servers")
    c = ContextConfig()
    ag.add_argument("--no-context", action="store_true",
                    help="Challenge 8 behaviour: every tool, the raw history and full results in every call")
    ag.add_argument("--compact-at", type=int, default=c.compact_at,
                    help=f"compact the history past this many prompt tokens (default {c.compact_at:,})")
    ag.add_argument("--all-tools", action="store_true", help="load every tool definition up front (no search_tools)")
    ag.add_argument("--no-cache", action="store_true", help="do not mark the stable prefix for prompt caching")
    ag.add_argument("--memory", default=".desk/memory.db", help="long-term customer memory (default .desk/memory.db)")
    ag.add_argument("--no-memory", action="store_true", help="no long-term memory tools")
    ag.add_argument("--no-harness", action="store_true", help="no permissions, hooks, skills or session log (Ch 9)")
    ag.add_argument("--mode", choices=MODES, help="permission mode (default: the one in --permissions)")
    ag.add_argument("--permissions", default="permissions.json", help="tool permission policy")
    ag.add_argument("--approve", choices=["ask", "yes", "no", "queue"], default="ask",
                    help="who answers 'ask' decisions: the terminal (default), always yes / no, or queue: the "
                         "Challenge 11 approval queue (desk refund pending / approve)")
    ag.add_argument("--resume", metavar="RUN_ID", help="continue a killed run from runs/RUN_ID/events.jsonl")
    ag.add_argument("--skills", default="skills", help="folder of skills (each a SKILL.md)")
    ag.add_argument("--instructions", default="AGENTS.md", help="project instructions loaded at start")
    ag.add_argument("--ledger", default=".desk/ledger.db", help="where cancellations and refunds are recorded")
    ag.add_argument("--audit-log", default="logs/audit.jsonl", help="audit-log hook output")
    ag.add_argument("--sandbox-image", default="python:3.12-slim", help="Docker image for run_code")
    # Challenge 14: guardrails
    ag.add_argument("--no-guard", action="store_true", help="Challenge 13 behaviour: no guardrails (red-team baseline)")
    ag.add_argument("--allow", default="", metavar="SCOPES",
                    help="write permissions for this task, comma-separated: refund, cancel, email, memory "
                         "(default: none - read-only)")
    ag.add_argument("--user", default=os.getenv("DESK_USER") or os.getenv("USERNAME") or "local",
                    help="who runs it (rate and spend limits are per user)")
    ag.add_argument("--email", metavar="FILE", help="a customer email to handle: read by the quarantined reader, "
                                                     "never shown raw to the agent")
    ag.add_argument("--guard-config", default="guard.json", help="allow-lists, scopes and limits")
    ag.add_argument("--workflows-db", default=".desk/workflows.db", help="approval queue for --approve queue")
    _add_common_options(ag)

    gm = sub.add_parser("mcp-review", help="review MCP tool descriptions against mcp.lock.json (Challenge 14)")
    gm.add_argument("--mcp-config", default="mcp_servers.json")
    gm.add_argument("--lock", default="mcp.lock.json")
    gm.add_argument("--accept", nargs="*", metavar="TOOL", help="record the current descriptions as reviewed "
                                                               "(all tools, or only the ones named)")
    lm = sub.add_parser("limits", help="spend and runs per user per day (Challenge 14)")
    lm.add_argument("--db", default=".desk/limits.db")
    lm.add_argument("--since", metavar="YYYY-MM-DD")

    mem = sub.add_parser("memory", help="audit the long-term customer memory")
    mem.add_argument("--memory", default=".desk/memory.db")
    mem.add_argument("--all", action="store_true", help="include replaced and forgotten facts")
    mem.add_argument("--forget", type=int, metavar="ID", help="forget one fact")

    me = sub.add_parser("meter", help="print the per-step context budget of an agent trace (Challenge 9)")
    me.add_argument("trace", help="a runs/agent-*.jsonl trace")

    tr = sub.add_parser("trace", help="print an OpenTelemetry trace as a tree, or list recent traces (Challenge 13)")
    tr.add_argument("trace_id", nargs="?", help="a trace id (or its first characters); omit to list traces")
    tr.add_argument("--file", help="spans file (default runs/traces/spans.jsonl)")
    tr.add_argument("--last", type=int, default=15, help="how many traces to list (default 15)")

    ms = sub.add_parser("mcp-server", help="run the meridian-ops MCP server")
    ms.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    ms.add_argument("--host", default="127.0.0.1")
    ms.add_argument("--port", type=int, default=8765)

    mt = sub.add_parser("mcp-tools", help="list what the configured MCP servers offer")
    mt.add_argument("--mcp-config", default="mcp_servers.json", help="MCP servers to connect to")
    mt.add_argument("--transcript", metavar="FILE", help="also append everything printed to FILE (UTF-8)")

    from desk.workflow.cli import add_parser as add_refund_parser
    add_refund_parser(sub, _add_common_options)
    from desk.multi.cli import add_parsers as add_multi_parsers
    add_multi_parsers(sub, _add_common_options)
    from desk.evals.cli import add_parser as add_eval_parser
    add_eval_parser(sub, _add_common_options)

    lb = sub.add_parser("mcp-lb", help="round-robin load balancer for MCP Streamable HTTP servers")
    lb.add_argument("--port", type=int, default=8770)
    lb.add_argument("--upstream", action="append", required=True, help="an upstream base URL; repeat for each")
    return parser


VAGUE = "Gets data."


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
    """The retrieval pipeline chosen by the ablation (retrieval.json), or the Challenge 4 baseline."""
    return Pipeline(rag_dir(), load_config())


def _default_pipeline(config, rewriter=None):
    return Pipeline(rag_dir(), config, rewriter=rewriter)


def _default_toolbox():
    """The five Challenge 6 tools; policy search uses the Challenge 5 pipeline, loaded on first use."""
    state = {}

    def policy_search(query):
        if "pipeline" not in state:
            pipeline = Pipeline(rag_dir(), load_config())
            if pipeline.count() == 0:
                raise ToolError("unavailable", "the policy index is empty", "run `desk ingest` first")
            state["pipeline"] = pipeline
        return state["pipeline"].search(query, rag_top_k())
    return ToolBox(policy_search=policy_search)


def _eval_judge():
    from desk.evals.judge import RubricJudge
    return RubricJudge()


def _default_judge():
    base, key = os.getenv("AZURE_OPENAI_BASE_URL"), os.getenv("AZURE_OPENAI_API_KEY")
    if not base or not key:
        raise ConfigError("the faithfulness judge needs AZURE_OPENAI_BASE_URL and AZURE_OPENAI_API_KEY in .env")
    return AzureJudge(base, key, os.getenv("AZURE_OPENAI_DEPLOYMENT") or "gpt-6.2-sol")


def make_rewriter(llm, sleep=time.sleep):
    """Follow-up + chat history -> one standalone search query (Challenge 5 query rewriting)."""
    def rewrite(query, history):
        convo = "\n".join(f"{m['role'].capitalize()}: {m['content']}" for m in history[-6:])
        prompt = f"Conversation so far:\n{convo}\n\nLatest message: {query}"
        try:
            text = llm.complete([{"role": "user", "content": prompt}], system=REWRITE_SYSTEM_PROMPT, sleep=sleep).text
        except DeskError:
            return query  # retrieval still works with the raw message
        return text.strip().strip('"') or query
    return rewrite


class Retrieval:
    """RAG settings for one ask/chat run: the index, how many excerpts, and whether to print them."""

    def __init__(self, index, k, debug):
        self.index, self.k, self.debug = index, k, debug

    def retrieve(self, query, console, history=None):
        hits = self.index.search(query, self.k, history=history)
        if self.debug:
            searched = getattr(self.index, "last_query", None) or query
            if searched != query:
                console.err(f"[query rewritten: {searched!r}]")
            console.err(f"[retrieved {len(hits)} excerpt(s) for: {searched[:80]!r}]")
            for rank, h in enumerate(hits, 1):
                preview = " ".join(h.text.split())[:150]
                console.err(f"  {rank}. {h.id:<40} score {h.score:.3f}  {preview}")
        return hits


def _open_retrieval(args, index_factory, console, llm=None, sleep=time.sleep):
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
    if getattr(index, "config", None) and index.config.rewrite and llm is not None and index.rewriter is None:
        index.rewriter = make_rewriter(llm, sleep)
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


def _default_mcp_toolbox(servers):
    from desk.mcp_client import MCPToolBox
    return MCPToolBox(servers)


def main(argv=None, llm_factory=BedrockLLM, sleep=time.sleep, input_fn=input, index_factory=_default_index,
         pipeline_factory=_default_pipeline, judge_factory=_default_judge, toolbox_factory=_default_toolbox,
         mcp_factory=_default_mcp_toolbox):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # answers may contain ₹ etc.
        except (AttributeError, ValueError):
            pass
    _load_env()
    args = build_parser().parse_args(argv)
    console = Console(getattr(args, "transcript", None))
    if args.command == "trace" or (args.command == "eval" and args.eval_command not in ("run", "redteam", "redteam-gen")):
        return _main(args, argv, console, llm_factory, sleep, input_fn, index_factory, pipeline_factory,
                     judge_factory, toolbox_factory, mcp_factory)
    from desk import telemetry  # Challenge 13: every model-using command is traced
    telemetry.init()
    try:
        return _main(args, argv, console, llm_factory, sleep, input_fn, index_factory, pipeline_factory,
                     judge_factory, toolbox_factory, mcp_factory)
    finally:
        telemetry.flush()


def _main(args, argv, console, llm_factory, sleep, input_fn, index_factory, pipeline_factory, judge_factory,
          toolbox_factory, mcp_factory):
    shown = " ".join(shlex.quote(a) for a in (argv if argv is not None else sys.argv[1:]))
    console.log(f"\n# {datetime.now().isoformat(timespec='seconds')}\n$ desk {shown}")
    if args.command == "eval-extract":  # reads files only: needs no model settings
        return run_eval(args, console)
    if args.command == "ingest":  # local embeddings only: needs no model settings
        return run_ingest(args, console, index_factory)
    if args.command == "mcp-server":
        from desk.mcp_server import main as serve
        serve(["--transport", args.transport, "--host", args.host, "--port", str(args.port)])
        return 0
    if args.command == "mcp-lb":
        from desk.loadbalancer import serve as serve_lb
        serve_lb(args.upstream, args.port)
        return 0
    if args.command == "mcp-tools":
        return run_mcp_tools(args, console, mcp_factory)
    if args.command == "mcp-review":
        return run_mcp_review(args, console, mcp_factory)
    if args.command == "limits":
        return run_limits(args, console)
    if args.command == "memory":
        return run_memory(args, console)
    if args.command == "meter":
        return run_meter(args, console)
    if args.command == "audit-score":
        from desk.multi.cli import run_score
        return run_score(args, console)
    if args.command == "trace":
        return run_trace(args, console)
    if args.command == "eval" and args.eval_command not in ("run", "redteam", "redteam-gen"):
        from desk.evals.cli import run_eval as run_eval_suite
        return run_eval_suite(args, console)  # reading results needs no model
    if args.command == "refund" and args.refund_command not in ("submit", "worker", "replay"):
        from desk.workflow.cli import run_refund
        return run_refund(args, console, None)  # no model needed to decide, list or read timelines

    try:
        settings = load_settings(args.model, args.max_tokens, getattr(args, "history_limit", None))
        fault = FaultInjector.parse(args.simulate or os.getenv("DESK_SIMULATE"))
        llm = llm_factory(settings, fault=fault)
        needs_retrieval = args.command == "chat" or (args.command == "ask" and not args.tools)
        retrieval = _open_retrieval(args, index_factory, console, llm, sleep) if needs_retrieval else None
        judge = judge_factory() if args.command == "eval-answers" else None
    except (ConfigError, ValueError) as exc:
        console.err(f"Configuration error: {exc}")
        return 2
    if fault:
        console.err(f"[simulating failure: {fault.describe()}]")

    def on_retry(attempt, max_attempts, reason, delay):
        console.err(f"! Attempt {attempt}/{max_attempts} failed: {reason}. Retrying in {delay:.1f}s ...")

    if args.command == "eval":
        from desk.evals.cli import run_eval as run_eval_suite
        return run_eval_suite(args, console, llm, settings, toolbox_factory(),
                        pipeline_factory=lambda: Pipeline(rag_dir(), load_config()),
                        judge_factory=_eval_judge)
    if args.command == "audit":
        from desk.multi.cli import run_audit
        return run_audit(args, llm, settings, console, toolbox_factory())
    if args.command == "a2a-serve":
        from desk.multi.cli import run_serve
        return run_serve(args, llm, settings, toolbox_factory())
    if args.command == "refund":
        from desk.workflow.cli import make_services, run_refund
        return run_refund(args, console, lambda a: make_services(a, llm, toolbox_factory()))
    if args.command == "ask" and args.tools:
        return run_tools(args, llm, settings, console, on_retry, sleep, toolbox_factory())
    if args.command == "tool-selection":
        return run_tool_selection(args, llm, console, sleep, toolbox_factory())
    if args.command == "agent" and args.local_tools:
        return run_agent(args, llm, settings, console, on_retry, sleep, toolbox_factory(), input_fn=input_fn)
    if args.command == "agent":
        return run_mcp_agent(args, llm, settings, console, on_retry, sleep, mcp_factory, input_fn)
    if args.command == "ask":
        return run_ask(args, llm, settings, console, on_retry, sleep, retrieval)
    if args.command == "extract":
        return run_extract(args, llm, settings, console, on_retry, sleep)
    if args.command in ("eval-retrieval", "ablation", "eval-answers"):
        return run_rag_eval(args, llm, console, sleep, pipeline_factory, judge)
    return run_chat(args, llm, settings, console, on_retry, sleep, input_fn, retrieval)


# --- Challenge 13 ---------------------------------------------------------------------------------
def run_trace(args, console):
    from desk import telemetry
    spans = telemetry.load_spans(args.file)
    if not spans:
        console.err(f"no spans in {args.file or 'runs/traces/spans.jsonl'}")
        return 1
    if not args.trace_id:  # list the latest traces: root span, start, duration, cost
        roots = [s for s in spans if not s["parent_id"]]
        roots.sort(key=lambda s: s["start"])
        for s in roots[-args.last:]:
            a = s["attributes"]
            when = datetime.fromtimestamp(s["start"] / 1e9).strftime("%Y-%m-%d %H:%M:%S")
            cost = sum(x["attributes"].get("desk.cost_usd", 0) for x in spans
                       if x["trace_id"] == s["trace_id"] and x["name"].startswith("chat "))
            console.out(f"{s['trace_id']}  {when}  {(s['end'] - s['start']) / 1e9:7.1f}s  ${cost:.4f}  "
                        f"{s['status']:<5} {s['name']}  {str(a.get('input.value', ''))[:60]}")
        return 0
    mine = [s for s in spans if s["trace_id"].startswith(args.trace_id)]
    if not mine:
        console.err(f"no trace {args.trace_id}")
        return 1
    console.out(f"trace {mine[0]['trace_id']}  ({len(mine)} spans)")
    console.out(telemetry.format_tree(mine))
    return 0


# --- Challenge 8 ----------------------------------------------------------------------------------
def _open_mcp(args, console, mcp_factory, supply_chain=False):
    from desk.mcp_client import MCPConfigError, load_config as load_mcp_config
    try:
        servers = load_mcp_config(args.mcp_config)
        if supply_chain:  # Challenge 14: a server whose installed version differs from its pin is refused
            from desk.guard.supply_chain import check_pins
            bad = check_pins(servers)
            for name, why in bad:
                console.err(f"[supply chain] server {name!r} refused: {why}")
            servers = {n: s for n, s in servers.items() if n not in {b[0] for b in bad}}
        toolbox = mcp_factory(servers)
        toolbox.open()
    except MCPConfigError as exc:
        console.err(f"Configuration error: {exc}")
        return None
    if supply_chain:  # tools that are new, changed or instruct the model stay off until reviewed
        from desk.guard.supply_chain import enforce, verify
        lock = getattr(args, "lock", "mcp.lock.json")
        blocked = enforce(toolbox, verify(toolbox, lock))
        if blocked:
            console.err(f"[supply chain] disabled until reviewed (desk mcp-review): {', '.join(blocked)}")
    return toolbox


def run_mcp_review(args, console, mcp_factory):
    from desk.guard.supply_chain import accept, check_pins, verify
    from desk.mcp_client import load_config as load_mcp_config
    for name, why in check_pins(load_mcp_config(args.mcp_config)):
        console.out(f"PIN     {name}: {why}")
    toolbox = _open_mcp(args, console, mcp_factory)
    if toolbox is None:
        return 2
    try:
        report = verify(toolbox, args.lock)
        for kind in ("flagged", "changed", "new"):
            for x in report[kind]:
                d = next(d for d in toolbox.definitions() if d["name"] == x["tool"])
                labels = "  " + ",".join(x["labels"]) if "labels" in x else ""
                console.out(f"{kind.upper():<8}{x['server']}/{x['tool']}{labels}\n        {d['description'][:300]}")
        console.out(f"approved: {len(report['approved'])} | new: {len(report['new'])} | changed: "
                    f"{len(report['changed'])} | flagged: {len(report['flagged'])}")
        if args.accept is not None:
            accept(toolbox, args.lock, args.accept or None)
            console.out(f"recorded in {args.lock} (flagged descriptions are never accepted)")
    finally:
        toolbox.close()
    return 0


def run_limits(args, console):
    from desk.guard.limits import Limits
    rows = Limits(args.db).report(args.since)
    console.out(f"{'day':<12}{'user':<20}{'sessions':>9}{'spend':>10}")
    for r in rows:
        console.out(f"{r['day']:<12}{r['user']:<20}{r['sessions']:>9}{r['cost']:>10.4f}")
    console.out(f"total ${sum(r['cost'] for r in rows):.4f}")
    return 0


def run_mcp_tools(args, console, mcp_factory):
    toolbox = _open_mcp(args, console, mcp_factory)
    if toolbox is None:
        return 2
    try:
        for server, info in toolbox.server_info.items():
            console.out(f"{server}: {info['name']} | protocol {info['protocol']} | {info['tools']} tool(s)")
            for shown, (srv, tool) in toolbox.tools.items():
                if srv == server:
                    d = next(x for x in toolbox.definitions() if x["name"] == shown)
                    console.out(f"  tool      {shown:<18} {d['description'][:90]}")
            try:
                for r in toolbox.list_resources(server):
                    console.out(f"  resource  {r.uri}  ({r.title or r.name})")
            except Exception:
                pass
        defs = json.dumps(toolbox.definitions(), ensure_ascii=False)
        console.out(f"\n{len(toolbox.tools)} tool(s) in total; their definitions are {len(defs):,} characters "
                    f"(~{len(defs) // 4:,} tokens) sent with every model call.")
    finally:
        toolbox.close()
    return 0


def run_mcp_agent(args, llm, settings, console, on_retry, sleep, mcp_factory, input_fn=input):
    toolbox = _open_mcp(args, console, mcp_factory,
                        supply_chain=not (getattr(args, "no_guard", True) or getattr(args, "no_harness", True)))
    if toolbox is None:
        return 2
    try:
        servers = ", ".join(f"{n} ({i['tools']} tools, {i['protocol']})" for n, i in toolbox.server_info.items())
        console.out(f"MCP servers: {servers}")
        return run_agent(args, llm, settings, console, on_retry, sleep, toolbox, prepared=True, input_fn=input_fn)
    finally:
        toolbox.close()


# --- Challenge 7 ----------------------------------------------------------------------------------
def run_agent(args, llm, settings, console, on_retry, sleep, toolbox, prepared=False, input_fn=input):
    budget = Budget(args.max_steps, args.max_run_tokens, args.max_cost, args.timeout)
    if min(budget.max_steps, budget.max_tokens) < 1 or budget.max_cost <= 0 or budget.timeout_seconds <= 0:
        console.err("Configuration error: limits must be positive")
        return 2
    if not prepared:  # Challenge 7: built-in tools
        from desk.carriers import MockSwiftLineServer, SwiftLineClient  # GLUE (Break-it: third-party capability)
        carrier = SwiftLineClient(MockSwiftLineServer(toolbox.db_path), os.getenv("SWIFTLINE_API_KEY", "test-key"))
        ledger = None if getattr(args, "no_harness", True) else Ledger(args.ledger)
        toolbox.add_agent_tools(outbox=args.outbox, todo=args.todo, carrier=carrier, ledger=ledger)
    harness = None
    if not getattr(args, "no_harness", True):  # Challenge 10
        try:
            harness = build_harness(args, toolbox, input_fn, console, llm=llm)
        except PolicyError as exc:
            console.err(f"Configuration error: {exc}")
            return 2
        toolbox = harness.wrap(toolbox)
    if not args.task and not getattr(args, "resume", None):
        console.err("Configuration error: give a task, or --resume RUN_ID")
        return 2
    offered = [d["name"] for d in toolbox.definitions()] if harness else list(toolbox.tools)  # Ch14: in scope only
    console.out(f"Agent | model: {settings.model} | tools: {', '.join(offered)}")
    if harness and harness.guard:
        console.out(f"Guard: on | user {harness.guard.user} | write scopes "
                    f"{','.join(sorted(harness.guard.scopes)) or 'none (read-only)'} | allow-lists from {args.guard_config}")
    console.out(f"Limits: {budget.max_steps} steps, {budget.max_tokens:,} tokens, ${budget.max_cost:.2f}, "
                f"{budget.timeout_seconds:.0f}s")
    context = None
    if not getattr(args, "no_context", True):  # Challenge 9
        config = ContextConfig(compact_at=args.compact_at, tools_on_demand=not args.all_tools, cache=not args.no_cache)
        memory = None if args.no_memory else MemoryStore(args.memory)
        context = ContextEngine(toolbox, llm, config, memory=memory, sleep=sleep, on_retry=on_retry,
                                on_event=lambda kind, detail: console.err(f"         [{kind}] {detail}"))
        console.out(f"Context: tools {'on demand' if config.tools_on_demand else 'all loaded'} | results over "
                    f"{config.result_max_chars:,} chars stored | compact at {config.compact_at:,} tokens | cache "
                    f"{'on' if config.cache else 'off'} | memory {'off' if memory is None else args.memory}")
    else:
        console.out("Context: off (Challenge 8 behaviour)")
    if harness:
        console.out(f"Harness: mode {harness.permissions.mode} | approvals {args.approve} | skills "
                    f"{', '.join(harness.skills.skills) or '-'} | sandbox "
                    f"{'docker' if harness.sandbox and harness.sandbox.docker else 'unavailable (no Docker)'} | "
                    f"instructions {args.instructions}")
    console.out("")
    agent = Agent(llm, toolbox, settings, budget, todo=args.todo, sleep=sleep, on_retry=on_retry,
                  on_step=lambda s: console.err(format_step(s)), context=context, harness=harness)
    try:
        if getattr(args, "resume", None):
            from desk.harness.session import find_session
            try:
                session = find_session(args.resume)
            except FileNotFoundError as exc:
                console.err(f"Error: {exc}")
                return 2
            console.out(f"Resuming {args.resume} from {session.path} ({len(session.events())} events)\n")
            run = agent.resume(session)
        else:
            task = args.task
            email = Path(args.email).read_text(encoding="utf-8") if getattr(args, "email", None) else None
            if harness and harness.guard:  # Challenge 14: the email goes through the quarantined reader
                task = harness.guard.prepare_task(task, email)
            elif email:
                task = f"{task}\n\n{email}"
            run = agent.run(task)
    except DeskError as exc:
        console.err(describe_failure(exc))
        return 1
    drafts = [c.input for s in run.steps for c in s.calls if c.tool == "draft_email" and c.ok and not c.repeated]
    console.out("\n" + (run.answer or "(the model returned no text)"))
    console.out("-" * 72 + f"\nstopped: {run.stop_reason} | steps: {len(run.steps)} | tool calls: {run.tool_calls} | "
                f"drafts saved: {len(drafts)}\n"
                f"tokens in: {run.input_tokens:,} | tokens out: {run.output_tokens:,} | time: {run.seconds:.1f}s | "
                f"est. cost: ${run.cost:.4f}"
                + (f"\ncache read: {run.cache_read_tokens:,} | cache write: {run.cache_write_tokens:,} | compactions: "
                   f"{context.compactions} | results cleared: {context.cleared} | stored: {context.offloaded} | "
                   f"tools loaded: {', '.join(context.loaded) or '-'}" if context else "")
                + (f"\nharness: {_harness_line(harness)}" if harness else "")
                + (f"\nsession: {run.run_id} (resume with: desk agent --resume {run.run_id})" if agent.session else "")
                + (f"\ntrace: {run.trace_path}" if run.trace_path else ""))
    return 0


# --- Challenge 10 ---------------------------------------------------------------------------------
def build_harness(args, toolbox, input_fn, console, llm=None):
    from desk.harness import Harness
    from desk.harness.hooks import AuditLog, NormaliseOrderIds, VerifyBeforeFinish
    from desk.harness.sandbox import DockerSandbox
    from desk.harness.skills import Skills
    def project_file(path):  # relative to the working folder, else the repo's own copy
        own = Path(__file__).resolve().parents[1] / path
        return str(own) if not Path(path).exists() and own.exists() else path
    permissions = Permissions.load(project_file(args.permissions), args.mode)
    db_path = str(getattr(toolbox, "db_path", "data/orders.db"))
    ledger = getattr(toolbox, "ledger", None)
    guard = None
    if not getattr(args, "no_guard", True):  # Challenge 14
        from desk.guard import build as build_guard
        scopes = [x.strip() for x in (getattr(args, "allow", "") or "").split(",") if x.strip()]
        guard = build_guard(scopes=scopes, user=args.user, db_path=db_path, ledger=ledger, llm=llm,
                            config_path=project_file(args.guard_config))
    holder = {}
    if args.approve == "ask":
        approver = TerminalApprover(input_fn=input_fn, out=console.err)
    elif args.approve == "queue":
        from desk.guard.approvals import QueueApprover
        from desk.workflow.engine import Engine
        approver = QueueApprover(Engine(args.workflows_db, worker="desk-agent"), guard,
                                 run_id_fn=lambda: holder["h"].state.run_id)
    else:
        approver = StaticApprover(args.approve == "yes")
    hooks = [NormaliseOrderIds(), AuditLog(args.audit_log, redact=guard is not None), VerifyBeforeFinish(db_path)]
    holder["h"] = Harness(permissions, approver, hooks, skills=Skills(project_file(args.skills)),
                          sandbox=DockerSandbox(image=args.sandbox_image), instructions=project_file(args.instructions),
                          ledger=ledger, db_path=db_path, guard=guard)
    return holder["h"]


def _harness_line(harness):
    s = harness.summary()
    line = (f"mode {s['mode']} | asked {s['asked']} | denied {s['denied']} | blocked {s['blocked']} | "
            f"drafts {len(s['drafts'])} | verification {s['verification']}")
    g = s.get("guard")
    if g:
        line += (f"\nguard: scopes {','.join(g['scopes']) or 'none (read-only)'} | flags {len(g['flags'])} | tainted "
                 f"{'yes' if g['tainted'] else 'no'} | classifier {g['classifier']['checked']} checked, "
                 f"{g['classifier']['flagged']} flagged, {g['classifier']['llm_calls']} LLM | quarantine "
                 f"{g['quarantine_calls']}")
        for f in g["flags"]:
            line += f"\n  [{f['kind']}] {f['detail'][:200]}"
    return line


# --- Challenge 9 ----------------------------------------------------------------------------------
def run_memory(args, console):
    store = MemoryStore(args.memory)
    if args.forget is not None:
        from desk.memory import MemoryError_
        try:
            store.update(args.forget, forget=True, source="desk memory --forget")
        except MemoryError_ as exc:
            console.err(f"Error: {exc.message}")
            return 2
        console.out(f"forgot memory {args.forget}")
        return 0
    rows = store.all(include_inactive=args.all)
    for r in rows:
        state = "" if r["active"] else (f"  (replaced by {r['replaced_by']})" if r["replaced_by"] else "  (forgotten)")
        console.out(f"{r['id']:>4}  {r['customer']:<28} {r['kind']:<11} {r['fact']}{state}\n"
                    f"      created {r['created']} | updated {r['updated']} | source {r['source'] or '-'}")
    console.out(f"{len(rows)} fact(s)")
    return 0


def run_meter(args, console):
    try:
        lines = [json.loads(l) for l in Path(args.trace).read_text(encoding="utf-8").splitlines() if l.strip()]
    except (OSError, ValueError) as exc:
        console.err(f"Error: could not read {args.trace}: {exc}")
        return 2
    steps = [l for l in lines if "number" in l]
    console.out(f"{'step':>4} {'prompt':>8} {'system':>7} {'tools':>7} {'history':>8} {'results':>8} "
                f"{'cache rd':>9} {'cache wr':>9} {'out':>6} {'total $':>8}  calls")
    for s in steps:
        m = s.get("meter") or {}
        calls = ", ".join(c["tool"] for c in s["calls"]) or s.get("text", "")[:30]
        console.out(f"{s['number']:>4} {s['input_tokens']:>8,} {m.get('system', 0):>7,} {m.get('tools', 0):>7,} "
                    f"{m.get('history', 0):>8,} {m.get('tool_results', 0):>8,} {s.get('cache_read', 0):>9,} "
                    f"{s.get('cache_write', 0):>9,} {s['output_tokens']:>6,} {s['total_cost']:>8.4f}  {calls[:60]}")
    end = lines[-1]
    console.out(f"\n{end.get('steps')} steps | {end.get('input_tokens', 0):,} in | {end.get('output_tokens', 0):,} out | "
                f"cache read {end.get('cache_read_tokens', 0):,} | cache write {end.get('cache_write_tokens', 0):,} | "
                f"${end.get('cost_usd', 0):.4f} | compactions {end.get('compactions', '-')}")
    return 0


# --- Challenge 6 ----------------------------------------------------------------------------------
def run_tools(args, llm, settings, console, on_retry, sleep, toolbox):
    def on_call(r):
        args_text = json.dumps(r.input, ensure_ascii=False)
        status = f"ok, {len(r.text):,} chars" if r.ok else f"ERROR {r.content['error']['type']}: {r.content['error']['message']}"
        console.err(f"[tool] {r.name}({args_text}) -> {status} ({r.seconds * 1000:.0f} ms)")

    try:
        run = run_one_round(llm, toolbox, args.question, on_call=on_call, sleep=sleep, on_retry=on_retry)
    except DeskError as exc:
        console.err(describe_failure(exc))
        return 1
    for name, tool_input in run.not_run:
        console.err(f"[one round only] the model asked for {name}({json.dumps(tool_input, ensure_ascii=False)}) "
                    "- not run")
    console.out(run.answer or "(the model returned no text)")
    if run.stop_reason == "max_tokens":
        console.err("[warning: the answer was cut off at the max-tokens limit]")
    cost = estimate_cost(run.input_tokens, run.output_tokens, settings.price_input_per_mtok,
                         settings.price_output_per_mtok)
    console.out("-" * 72 + f"\nmodel: {settings.model} | model calls: {run.model_calls} | tool calls: {len(run.calls)}"
                f"{f' | not run: {len(run.not_run)}' if run.not_run else ''}\n"
                f"tokens in: {run.input_tokens:,} | tokens out: {run.output_tokens:,} | latency: {run.seconds:.2f}s "
                f"| est. cost: ${cost:.6f}")
    return 0


def run_tool_selection(args, llm, console, sleep, toolbox):
    try:
        questions = json.loads(Path(args.golden).read_text(encoding="utf-8"))["questions"]
    except (OSError, ValueError, KeyError) as exc:
        console.err(f"Error: could not read {args.golden}: {exc}")
        return 2
    if args.degrade and args.degrade not in toolbox.tools:
        console.err(f"Error: no tool named {args.degrade!r}; tools: {', '.join(toolbox.tools)}")
        return 2
    bad = args.description or VAGUE
    descriptions = {args.degrade: bad} if args.degrade else None
    label = f"{args.degrade} described as {bad!r}" if args.degrade else "the normal descriptions"
    console.out(f"Tool selection on {len(questions)} questions with {label}:")
    right = 0
    for q in questions:
        try:
            chosen, _ = first_tools(llm, toolbox, q["question"], descriptions=descriptions, sleep=sleep)
        except DeskError as exc:
            chosen = [f"error: {exc.reason}"]
        ok = q["expected"] in chosen
        right += ok
        console.out(f"  {'ok  ' if ok else 'MISS'} expected {q['expected']:<16} chose {', '.join(chosen) or '(no tool)'}"
                    f"  | {q['question']}")
    console.out(f"\nCorrect first tool: {right}/{len(questions)} = {right / len(questions):.2f}")
    return 0


# --- Challenge 5 ----------------------------------------------------------------------------------
def run_rag_eval(args, llm, console, sleep, pipeline_factory, judge):
    try:
        golden = load_golden(args.golden)
    except (OSError, ValueError, KeyError) as exc:
        console.err(f"Error: could not read the golden set {args.golden}: {exc}")
        return 2
    rewriter = make_rewriter(llm, sleep)
    k = 5

    if args.command == "ablation":
        console.out(f"Ablation on {len(golden)} golden questions (k={k}); each step is kept only if it improves "
                    f"recall@{k} (MRR breaks ties):")
        rows, best_config, best = run_ablation(lambda cfg: pipeline_factory(cfg, rewriter), golden,
                                               RetrievalConfig(), k, report=console.out)
        table = format_ablation(rows, k)
        console.out("\n" + table)
        console.out(f"\nBest pipeline: {best_config.describe()} -> recall@{k} {best['recall']:.3f}, MRR {best['mrr']:.3f}")
        Path(args.table).parent.mkdir(parents=True, exist_ok=True)
        types = sorted({t for r in rows for t in r["by_type"]})
        by_type_table = ["| Step | " + " | ".join(types) + " |", "|---|" + "---|" * len(types)]
        by_type_table += [f"| {r['step']} | " + " | ".join(f"{r['by_type'].get(t, 0):.2f}" for t in types) + " |"
                          for r in rows]
        Path(args.table).write_text(f"# Retrieval ablation ({len(golden)} golden questions)\n\n{table}\n\n"
                                    f"Recall@{k} by question type:\n\n" + "\n".join(by_type_table) +
                                    f"\n\nBest pipeline: {best_config.describe()}\n", encoding="utf-8")
        console.out(f"Table written to {args.table}")
        if args.save:
            save_config(best_config)
            console.out(f"Saved to {CONFIG_FILE}; ask and chat now use it. Run `desk ingest` to build its index.")
        return 0

    config = load_config(args.config)
    pipeline = pipeline_factory(config, rewriter)
    pipeline.ingest()
    if args.command == "eval-retrieval":
        result = score_retrieval(pipeline, golden, k)
        console.out(f"Pipeline: {config.describe()}")
        console.out(f"recall@{k} = {result['recall']:.3f}   MRR = {result['mrr']:.3f}   ({len(golden)} questions)")
        console.out("by type: " + ", ".join(f"{t} {v:.2f}" for t, v in sorted(by_type(result).items())))
        for r in result["questions"]:
            if args.details or r["recall"] < 1:
                where = f"rank {r['rank']}" if r["rank"] else "MISS"
                rewritten = f" (searched: {r['query']!r})" if r["query"] != r["question"] else ""
                console.out(f"  {where:<7} {r['id']} [{r['type']}] {r['question']}{rewritten}")
        return 0

    golden = golden[:args.limit] if args.limit else golden
    console.out(f"Answering {len(golden)} golden question(s) with {llm.settings.model}; judge: {judge.name}")
    rows, s = run_answer_eval(llm, pipeline, golden, judge, args.out, k=k, sample=args.sample,
                              report=console.out, sleep=sleep)
    console.out(f"\nFaithfulness: {s['faithful']}/{s['judged']} = {s['faithfulness']:.2f}  "
                f"({s['not_in_documents']} answered 'not in the documents'; details in {args.out})")
    console.out(f"\nSpot check - read these {len(s['spot_check'])} and confirm or overrule the judge:")
    for r in s["spot_check"]:
        verdict = {True: "faithful", False: "UNFAITHFUL", None: "judge error"}[r["faithful"]]
        console.out(f"\n--- {r['id']} [{r['type']}] judge: {verdict}")
        console.out(f"Q: {r['question']}\nA: {r['answer']}\nRetrieved: {', '.join(r['retrieved'])}")
        if r["unsupported_claims"]:
            console.out("Unsupported: " + "; ".join(r["unsupported_claims"]))
        console.out(f"Judge: {r['reason']}")
    return 0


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
        # Challenge 4 retrieves with the latest message only; with query rewriting on (Challenge 5) the
        # history turns a vague follow-up into a standalone query. The excerpts go only into this turn's
        # request; the stored history keeps the user's own words.
        hits = retrieval.retrieve(text, console, history=conv.messages[:-1])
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
