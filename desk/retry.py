"""Retry with exponential backoff, and the rules for which errors are worth retrying.

Retryable  : rate limits (429), server errors (5xx), timeouts, network failures.
Not retried: bad requests (400), auth/permission errors, missing credentials - retrying can't fix these.
Streaming  : a failure is only retried before the first word of the answer has been shown. Once text is on
             screen, a retry would print a second answer after the partial one, so it is reported instead.
"""
import random
import time

from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
    ReadTimeoutError,
)

MAX_ATTEMPTS = 3

RETRYABLE_CODES = {
    "ThrottlingException": "rate limited (429)",
    "TooManyRequestsException": "rate limited (429)",
    "ServiceUnavailableException": "service unavailable (503)",
    "InternalServerException": "server error (500)",
    "ModelNotReadyException": "model not ready",
    "ModelTimeoutException": "model timed out (408)",
}


class DeskError(Exception):
    """A model call that failed for good. `retryable` says whether retries were attempted."""

    def __init__(self, reason, attempts, retryable):
        super().__init__(reason)
        self.reason = reason
        self.attempts = attempts
        self.retryable = retryable


class StreamInterrupted(Exception):
    """A streamed answer failed after part of it was already shown to the user."""

    def __init__(self, original):
        super().__init__(str(original))
        self.original = original


def classify(exc):
    """Return (retryable, short human-readable reason) for an exception from a model call."""
    if isinstance(exc, StreamInterrupted):
        return False, f"the answer was interrupted part-way ({classify(exc.original)[1]})"
    if isinstance(exc, ClientError):
        err = exc.response.get("Error", {})
        code = err.get("Code", "UnknownError")
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in RETRYABLE_CODES:
            return True, f"{RETRYABLE_CODES[code]}: {code}"
        if status == 429:
            return True, f"rate limited (429): {code}"
        if status and status >= 500:
            return True, f"server error ({status}): {code}"
        return False, f"{code} ({status}): {err.get('Message', '')}".strip()
    if isinstance(exc, (ReadTimeoutError, ConnectTimeoutError)):
        return True, "request timed out"
    if isinstance(exc, (EndpointConnectionError, ConnectionClosedError)):
        return True, "network error: could not reach Bedrock"
    if isinstance(exc, NoCredentialsError):
        return False, "AWS credentials not found (set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY in .env)"
    return False, f"{type(exc).__name__}: {exc}"


def backoff_delay(retry_number, base=1.0, cap=8.0, rng=random.random):
    """Seconds to wait before retry N (1-based): 1s, 2s, 4s ... capped, plus up to 50% random jitter."""
    delay = min(cap, base * 2 ** (retry_number - 1))
    return delay + delay * 0.5 * rng()


def call_with_retry(fn, *, max_attempts=MAX_ATTEMPTS, sleep=time.sleep, on_retry=None, rng=random.random):
    """Call fn() up to max_attempts times. Returns (result, attempts_used) or raises DeskError.

    on_retry(attempt, max_attempts, reason, delay) is called before each wait, so the caller can report it.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            return fn(), attempt
        except Exception as exc:  # every failure is classified below, nothing is swallowed
            retryable, reason = classify(exc)
            if not retryable or attempt == max_attempts:
                raise DeskError(reason, attempts=attempt, retryable=retryable) from exc
            delay = backoff_delay(attempt, rng=rng)
            if on_retry:
                on_retry(attempt, max_attempts, reason, delay)
            sleep(delay)
