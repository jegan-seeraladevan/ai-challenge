"""Settings read from environment variables (loaded from .env by the CLI)."""
import os
from dataclasses import dataclass

# Sonnet 5.5 list price (USD per 1M tokens). Bedrock pricing can differ: override in .env.
DEFAULT_PRICE_INPUT_PER_MTOK = 2.0
DEFAULT_PRICE_OUTPUT_PER_MTOK = 10.0
DEFAULT_HISTORY_TOKEN_LIMIT = 8000


class ConfigError(Exception):
    """A required setting is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    model: str
    region: str
    max_tokens: int
    timeout_seconds: float
    price_input_per_mtok: float
    price_output_per_mtok: float
    # Challenge 2 (desk chat)
    history_token_limit: int = DEFAULT_HISTORY_TOKEN_LIMIT
    sessions_dir: str = "sessions"
    pin_first: bool = True


def _number(name, default, cast):
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return cast(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None


def _flag(name, default):
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def rag_dir():
    """Folder of the local vector index (Challenge 4). Needs no model settings."""
    return os.getenv("DESK_RAG_DIR") or ".rag"


def rag_top_k():
    k = _number("DESK_RAG_TOP_K", 5, int)
    if k < 1:
        raise ConfigError("DESK_RAG_TOP_K must be at least 1")
    return k


def load_settings(model_override=None, max_tokens_override=None, history_limit_override=None):
    """Build Settings from env vars. The model comes from --model, DESK_MODEL or BEDROCK_MODEL_ID."""
    model = model_override or os.getenv("DESK_MODEL") or os.getenv("BEDROCK_MODEL_ID")
    if not model:
        raise ConfigError("No model configured. Set DESK_MODEL (or BEDROCK_MODEL_ID) in .env, or pass --model.")
    max_tokens = max_tokens_override or _number("DESK_MAX_TOKENS", 4096, int)
    if max_tokens < 1:
        raise ConfigError("max tokens must be at least 1")
    history_limit = history_limit_override or _number("DESK_HISTORY_TOKEN_LIMIT", DEFAULT_HISTORY_TOKEN_LIMIT, int)
    if history_limit < 100:
        raise ConfigError("history token limit must be at least 100")
    return Settings(
        model=model,
        region=os.getenv("AWS_DEFAULT_REGION") or "us-east-1",
        max_tokens=max_tokens,
        timeout_seconds=_number("DESK_TIMEOUT_SECONDS", 60.0, float),
        price_input_per_mtok=_number("PRICE_INPUT_PER_MTOK", DEFAULT_PRICE_INPUT_PER_MTOK, float),
        price_output_per_mtok=_number("PRICE_OUTPUT_PER_MTOK", DEFAULT_PRICE_OUTPUT_PER_MTOK, float),
        history_token_limit=history_limit,
        sessions_dir=os.getenv("DESK_SESSIONS_DIR") or "sessions",
        pin_first=_flag("DESK_PIN_FIRST", True),
    )
