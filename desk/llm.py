"""One request to Claude on Amazon Bedrock, using the raw provider SDK (boto3) - no agent framework."""
import json
import time
from dataclasses import dataclass

from desk.prompts import SYSTEM_PROMPT
from desk.retry import MAX_ATTEMPTS, call_with_retry


@dataclass(frozen=True)
class Answer:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_seconds: float  # duration of the successful request
    attempts: int
    stop_reason: str


def make_bedrock_client(settings):
    import boto3
    from botocore.config import Config

    # botocore's own retries are switched off so that desk/retry.py is the single retry policy.
    config = Config(connect_timeout=10, read_timeout=settings.timeout_seconds,
                    retries={"total_max_attempts": 1, "mode": "standard"})
    return boto3.client("bedrock-runtime", region_name=settings.region, config=config)


class BedrockLLM:
    def __init__(self, settings, client=None, fault=None):
        self.settings = settings
        self.client = client if client is not None else make_bedrock_client(settings)
        self.fault = fault

    def ask(self, question, *, system=SYSTEM_PROMPT, temperature=None, on_retry=None, sleep=time.sleep):
        body = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": self.settings.max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": question}],
        }
        if temperature is not None:
            body["temperature"] = temperature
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
        # Sonnet 5.5 may also return (empty) thinking blocks; only text blocks are the answer.
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        usage = data.get("usage", {})
        return Answer(text=text.strip(), model=self.settings.model,
                      input_tokens=int(usage.get("input_tokens", 0)),
                      output_tokens=int(usage.get("output_tokens", 0)),
                      latency_seconds=latency, attempts=attempts,
                      stop_reason=data.get("stop_reason") or "unknown")
