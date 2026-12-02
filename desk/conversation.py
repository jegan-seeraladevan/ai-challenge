"""Conversation memory for `desk chat`.

"Memory" at this level is simply the message list, resent in full on every turn. To stop it growing forever,
a sliding window drops the oldest exchanges once the history passes a token limit. The first exchange
(first user message and its reply) can be pinned so the window never drops it; the system prompt is sent
separately and is always kept.

Token sizes are estimated from characters, calibrated after every turn against the input-token count the
model actually reported, so the estimate tracks the real tokenizer instead of a fixed guess.
"""
import json
import re
from datetime import datetime
from pathlib import Path

SESSION_FORMAT = "desk-session/1"
SESSION_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MESSAGE_OVERHEAD_TOKENS = 4  # role markers and separators per message (rough)


class SessionError(Exception):
    """A session could not be saved or loaded."""


class Conversation:
    def __init__(self, system, token_limit, pin_first=True):
        self.system = system
        self.token_limit = token_limit
        self.pin_first = pin_first
        self.tokens_per_char = 0.25  # about 4 characters per token until calibrated
        self.reset()

    def reset(self):
        self.messages = []
        self.turns = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cost = 0.0

    # --- messages ----------------------------------------------------------------------------
    def add_user(self, text):
        self.messages.append({"role": "user", "content": text})

    def add_assistant(self, text):
        self.messages.append({"role": "assistant", "content": text})

    def discard_last_user(self):
        """Undo add_user after a failed turn, so roles keep alternating."""
        if self.messages and self.messages[-1]["role"] == "user":
            self.messages.pop()

    @property
    def exchanges(self):
        return sum(1 for m in self.messages if m["role"] == "user")

    # --- token estimate and sliding window ------------------------------------------------------
    def _chars(self, messages):
        return len(self.system) + sum(len(m["content"]) for m in messages)

    def estimate_tokens(self, messages=None):
        """Estimated input tokens for the system prompt plus these messages (default: the whole history)."""
        msgs = self.messages if messages is None else messages
        return round(self._chars(msgs) * self.tokens_per_char) + MESSAGE_OVERHEAD_TOKENS * len(msgs)

    def calibrate(self, reported_input_tokens, sent_messages):
        """Match the estimate to the input-token count the model reported for the messages just sent."""
        chars = self._chars(sent_messages)
        if reported_input_tokens > 0 and chars > 0:
            content_tokens = reported_input_tokens - MESSAGE_OVERHEAD_TOKENS * len(sent_messages)
            self.tokens_per_char = max(0.05, content_tokens / chars)

    def apply_window(self):
        """Drop the oldest exchanges until the history fits the token limit. Returns how many were dropped.

        Never drops the pinned first exchange or the newest user message. Exchanges are removed as
        user+assistant pairs, so the history always starts with a user message and roles alternate.
        """
        start = 2 if self.pin_first and len(self.messages) > 2 else 0
        dropped = 0
        while self.estimate_tokens() > self.token_limit and len(self.messages) - start >= 3:
            del self.messages[start:start + 2]
            dropped += 1
        return dropped

    # --- usage totals ------------------------------------------------------------------------
    def record(self, input_tokens, output_tokens, cost):
        self.turns += 1
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.cost += cost

    # --- save / load -------------------------------------------------------------------------
    def save(self, name, folder, model):
        path = session_path(name, folder)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "format": SESSION_FORMAT,
            "name": name,
            "saved_at": datetime.now().isoformat(timespec="seconds"),
            "model": model,
            "system": self.system,
            "messages": self.messages,
            "totals": {"turns": self.turns, "input_tokens": self.input_tokens,
                       "output_tokens": self.output_tokens, "cost_usd": round(self.cost, 6)},
            "tokens_per_char": self.tokens_per_char,
        }
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return path

    def load(self, name, folder):
        """Replace this conversation with a saved one. The current system prompt is kept."""
        path = session_path(name, folder)
        if not path.exists():
            raise SessionError(f"no saved session named {name!r} in {path.parent}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            messages = data["messages"]
            totals = data.get("totals", {})
            _check_messages(messages)
        except (ValueError, KeyError, TypeError) as exc:
            raise SessionError(f"{path} is not a valid Desk session ({exc})") from None
        self.messages = [{"role": m["role"], "content": m["content"]} for m in messages]
        self.turns = int(totals.get("turns", 0))
        self.input_tokens = int(totals.get("input_tokens", 0))
        self.output_tokens = int(totals.get("output_tokens", 0))
        self.cost = float(totals.get("cost_usd", 0.0))
        self.tokens_per_char = float(data.get("tokens_per_char", self.tokens_per_char))
        return path


def session_path(name, folder):
    if not SESSION_NAME.match(name or ""):
        raise SessionError("session names may only use letters, digits, '-' and '_' (max 64 characters)")
    return Path(folder) / f"{name}.json"


def _check_messages(messages):
    if not isinstance(messages, list):
        raise ValueError("messages must be a list")
    for i, m in enumerate(messages):
        expected = "user" if i % 2 == 0 else "assistant"
        if m.get("role") != expected or not isinstance(m.get("content"), str):
            raise ValueError(f"message {i + 1} should be a {expected} message with text content")
    if len(messages) % 2:
        raise ValueError("the last message should be an assistant reply")
