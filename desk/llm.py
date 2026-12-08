"""Requests to Claude on Amazon Bedrock, using the raw provider SDK (boto3) - no agent framework.

ask()         Challenge 1: one question, one complete answer (invoke_model).
chat_stream() Challenge 2: the whole conversation is sent, and the answer is streamed as it is generated
              (invoke_model_with_response_stream).
"""
import json
import time
from dataclasses import dataclass, replace

from botocore.exceptions import ClientError

from desk.prompts import CHAT_SYSTEM_PROMPT, SYSTEM_PROMPT
from desk.retry import MAX_ATTEMPTS, StreamInterrupted, call_with_retry

ANTHROPIC_VERSION = "bedrock-2023-05-31"


@dataclass(frozen=True)
class Answer:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_seconds: float  # duration of the successful request
    attempts: int
    stop_reason: str
    first_token_seconds: float | None = None  # streaming only: wait before the first word appeared


def make_bedrock_client(settings):
    import boto3
    from botocore.config import Config

    # botocore's own retries are switched off so that desk/retry.py is the single retry policy.
    config = Config(connect_timeout=10, read_timeout=settings.timeout_seconds,
                    retries={"total_max_attempts": 1, "mode": "standard"})
    return boto3.client("bedrock-runtime", region_name=settings.region, config=config)


# Error events that can arrive inside a Bedrock response stream, and the HTTP status they stand for.
_STREAM_ERROR_STATUS = {"throttlingException": 429, "internalServerException": 500,
                        "serviceUnavailableException": 503, "modelTimeoutException": 408,
                        "modelStreamErrorException": 424, "validationException": 400}


def _stream_error(event):
    """Turn an error event from the stream into the same ClientError a normal call would raise."""
    key = next(iter(event), "unknownException")
    info = event.get(key) or {}
    return ClientError({"Error": {"Code": key[:1].upper() + key[1:], "Message": info.get("message", "")},
                        "ResponseMetadata": {"HTTPStatusCode": _STREAM_ERROR_STATUS.get(key, 500)}},
                       "InvokeModelWithResponseStream")


class BedrockLLM:
    def __init__(self, settings, client=None, fault=None):
        self.settings = settings
        from desk.telemetry import TracedClient  # Challenge 13: every invoke_model is a `chat` span
        self.client = TracedClient(client if client is not None else make_bedrock_client(settings), settings)
        self.fault = fault

    def _body(self, system, messages, temperature=None):
        body = {"anthropic_version": ANTHROPIC_VERSION, "max_tokens": self.settings.max_tokens,
                "system": system, "messages": messages}
        if temperature is not None:
            body["temperature"] = temperature
        return json.dumps(body)

    # --- Challenge 1 ------------------------------------------------------------------------------
    def ask(self, question, *, system=SYSTEM_PROMPT, temperature=None, on_retry=None, sleep=time.sleep):
        payload = self._body(system, [{"role": "user", "content": question}], temperature)

        def one_attempt():
            if self.fault:
                self.fault.maybe_fail()
            start = time.perf_counter()
            response = self.client.invoke_model(modelId=self.settings.model, contentType="application/json",
                                                accept="application/json", body=payload)
            data = json.loads(response["body"].read())
            return data, time.perf_counter() - start

        (data, latency), attempts = call_with_retry(one_attempt, max_attempts=MAX_ATTEMPTS,
                                                    sleep=sleep, on_retry=on_retry)
        # Sonnet 5.5 may also return (empty) thinking blocks; only text blocks are the answer.
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        usage = data.get("usage", {})
        return Answer(text=text.strip(), model=self.settings.model,
                      input_tokens=int(usage.get("input_tokens", 0)),
                      output_tokens=int(usage.get("output_tokens", 0)),
                      latency_seconds=latency, attempts=attempts,
                      stop_reason=data.get("stop_reason") or "unknown")

    # --- Challenge 6 ------------------------------------------------------------------------------
    def tool_turn(self, messages, *, system, tools, tool_choice, on_retry=None, sleep=time.sleep):
        """One request with tool definitions. Returns (response dict, latency seconds, attempts).

        The response's `content` is returned as-is (thinking, text and tool_use blocks), because it must be sent
        back unchanged together with the tool results."""
        body = json.loads(self._body(system, messages))
        body.update(tools=tools, tool_choice=tool_choice)
        payload = json.dumps(body)

        def one_attempt():
            if self.fault:
                self.fault.maybe_fail()
            start = time.perf_counter()
            response = self.client.invoke_model(modelId=self.settings.model, contentType="application/json",
                                                accept="application/json", body=payload)
            return json.loads(response["body"].read()), time.perf_counter() - start

        (data, latency), attempts = call_with_retry(one_attempt, max_attempts=MAX_ATTEMPTS,
                                                    sleep=sleep, on_retry=on_retry)
        return data, latency, attempts

    # --- Challenge 5 ------------------------------------------------------------------------------
    def complete(self, messages, *, system, on_retry=None, sleep=time.sleep):
        """One non-streamed request with a full message list (used for answer evaluation)."""
        payload = self._body(system, messages)

        def one_attempt():
            if self.fault:
                self.fault.maybe_fail()
            start = time.perf_counter()
            response = self.client.invoke_model(modelId=self.settings.model, contentType="application/json",
                                                accept="application/json", body=payload)
            return json.loads(response["body"].read()), time.perf_counter() - start

        (data, latency), attempts = call_with_retry(one_attempt, max_attempts=MAX_ATTEMPTS,
                                                    sleep=sleep, on_retry=on_retry)
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        usage = data.get("usage", {})
        return Answer(text=text.strip(), model=self.settings.model,
                      input_tokens=int(usage.get("input_tokens", 0)),
                      output_tokens=int(usage.get("output_tokens", 0)),
                      latency_seconds=latency, attempts=attempts,
                      stop_reason=data.get("stop_reason") or "unknown")

    # --- Challenge 3 ------------------------------------------------------------------------------
    def structured(self, messages, *, system, schema, on_retry=None, sleep=time.sleep):
        """One request in structured-output mode: the reply is constrained to `schema` (a JSON schema)."""
        body = json.loads(self._body(system, messages))
        body["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
        payload = json.dumps(body)

        def one_attempt():
            if self.fault:
                self.fault.maybe_fail()
            start = time.perf_counter()
            response = self.client.invoke_model(modelId=self.settings.model, contentType="application/json",
                                                accept="application/json", body=payload)
            data = json.loads(response["body"].read())
            return data, time.perf_counter() - start

        (data, latency), attempts = call_with_retry(one_attempt, max_attempts=MAX_ATTEMPTS,
                                                    sleep=sleep, on_retry=on_retry)
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        usage = data.get("usage", {})
        return Answer(text=text.strip(), model=self.settings.model,
                      input_tokens=int(usage.get("input_tokens", 0)),
                      output_tokens=int(usage.get("output_tokens", 0)),
                      latency_seconds=latency, attempts=attempts,
                      stop_reason=data.get("stop_reason") or "unknown")

    # --- Challenge 2 ------------------------------------------------------------------------------
    def chat_stream(self, messages, *, system=CHAT_SYSTEM_PROMPT, on_text=None, on_retry=None, sleep=time.sleep):
        """Send the whole conversation and stream the reply. on_text(chunk) is called for each piece of text."""
        payload = self._body(system, messages)

        def one_attempt():
            if self.fault:
                self.fault.maybe_fail()
            start = time.perf_counter()
            response = self.client.invoke_model_with_response_stream(
                modelId=self.settings.model, contentType="application/json", accept="application/json", body=payload)
            parts, first_token, stop_reason = [], None, None
            input_tokens = output_tokens = 0
            try:
                for event in response["body"]:
                    if "chunk" not in event:
                        raise _stream_error(event)
                    data = json.loads(event["chunk"]["bytes"])
                    kind = data.get("type")
                    if kind == "message_start":
                        usage = data.get("message", {}).get("usage", {})
                        input_tokens = int(usage.get("input_tokens", 0))
                        output_tokens = int(usage.get("output_tokens", 0))
                    elif kind == "content_block_delta" and data.get("delta", {}).get("type") == "text_delta":
                        text = data["delta"].get("text", "")
                        if text:
                            if first_token is None:
                                first_token = time.perf_counter() - start
                            parts.append(text)
                            if on_text:
                                on_text(text)
                    elif kind == "message_delta":
                        stop_reason = data.get("delta", {}).get("stop_reason") or stop_reason
                        output_tokens = int(data.get("usage", {}).get("output_tokens", output_tokens))
                    elif kind == "message_stop":
                        metrics = data.get("amazon-bedrock-invocationMetrics", {})
                        input_tokens = input_tokens or int(metrics.get("inputTokenCount", 0))
                        output_tokens = output_tokens or int(metrics.get("outputTokenCount", 0))
            except Exception as exc:
                if parts:  # text is already on screen: do not retry, report instead
                    raise StreamInterrupted(exc) from exc
                raise
            return Answer(text="".join(parts).strip(), model=self.settings.model, input_tokens=input_tokens,
                          output_tokens=output_tokens, latency_seconds=time.perf_counter() - start, attempts=0,
                          stop_reason=stop_reason or "unknown", first_token_seconds=first_token)

        answer, attempts = call_with_retry(one_attempt, max_attempts=MAX_ATTEMPTS, sleep=sleep, on_retry=on_retry)
        return replace(answer, attempts=attempts)
