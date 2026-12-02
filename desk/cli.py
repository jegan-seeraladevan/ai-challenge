"""Command line: `desk ask "your question"`.

Exit codes: 0 = answered, 1 = the model call failed, 2 = configuration / usage error.
"""
import argparse
import os
import shlex
import sys
import time
from datetime import datetime
from pathlib import Path

from desk.config import ConfigError, load_settings
from desk.faults import FaultInjector
from desk.llm import BedrockLLM
from desk.retry import DeskError
from desk.usage import format_footer


class Console:
    """Prints to the terminal and, with --transcript, appends the same lines to a UTF-8 file (evidence)."""

    def __init__(self, transcript=None):
        self.transcript = Path(transcript) if transcript else None
        if self.transcript:
            self.transcript.parent.mkdir(parents=True, exist_ok=True)

    def out(self, text=""):
        print(text, flush=True)
        self.log(text)

    def err(self, text):
        print(text, file=sys.stderr, flush=True)
        self.log(text)

    def log(self, text):
        if self.transcript:
            with self.transcript.open("a", encoding="utf-8") as f:
                f.write(text + "\n")


def _temperature(value):
    t = float(value)
    if not 0.0 <= t <= 1.0:
        raise argparse.ArgumentTypeError("temperature must be between 0 and 1")
    return t


def build_parser():
    parser = argparse.ArgumentParser(prog="desk", description="Desk - customer-operations assistant for Meridian Supply Co.")
    sub = parser.add_subparsers(dest="command", required=True)
    ask = sub.add_parser("ask", help="ask Desk one question (a single LLM call)")
    ask.add_argument("question", help="the question, in quotes")
    ask.add_argument("--model", help="model ID (default: DESK_MODEL or BEDROCK_MODEL_ID from .env)")
    ask.add_argument("--temperature", type=_temperature, help="sampling temperature 0-1 (some models reject non-default values)")
    ask.add_argument("--max-tokens", type=int, help="maximum output tokens (default: DESK_MAX_TOKENS or 4096)")
    ask.add_argument("--simulate", metavar="FAULT",
                     help="force a failure to test retries: 429, 500, timeout or network; add :N to fail only the first N attempts (e.g. 429:2)")
    ask.add_argument("--transcript", metavar="FILE", help="also append everything printed to FILE (UTF-8)")
    return parser


def _load_env():
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return
    load_dotenv(find_dotenv(usecwd=True), override=False)


def main(argv=None, llm_factory=BedrockLLM, sleep=time.sleep):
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

    try:
        settings = load_settings(args.model, args.max_tokens)
        fault = FaultInjector.parse(args.simulate or os.getenv("DESK_SIMULATE"))
        llm = llm_factory(settings, fault=fault)
    except (ConfigError, ValueError) as exc:
        console.err(f"Configuration error: {exc}")
        return 2
    if fault:
        console.err(f"[simulating failure: {fault.describe()}]")

    def on_retry(attempt, max_attempts, reason, delay):
        console.err(f"! Attempt {attempt}/{max_attempts} failed: {reason}. Retrying in {delay:.1f}s ...")

    try:
        answer = llm.ask(args.question, temperature=args.temperature, on_retry=on_retry, sleep=sleep)
    except DeskError as exc:
        reason = exc.reason.rstrip(". ")
        if exc.retryable:
            console.err(f"Error: {reason}. Gave up after {exc.attempts} attempts. "
                        "The service may be busy or unreachable; please try again in a minute.")
        else:
            console.err(f"Error: {reason}. Not retried, because retrying cannot fix this kind of error.")
        return 1

    console.out(answer.text or "(the model returned no text)")
    if answer.stop_reason == "max_tokens":
        console.err("[warning: the answer was cut off at the max-tokens limit]")
    elif answer.stop_reason == "refusal":
        console.err("[note: the model declined this request]")
    console.out(format_footer(answer, settings))
    return 0


def run():
    sys.exit(main())


if __name__ == "__main__":
    run()
