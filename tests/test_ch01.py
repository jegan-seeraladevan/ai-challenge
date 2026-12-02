"""Challenge 1 tests. Fully offline: a fake Bedrock client replaces AWS, and sleep is recorded, not slept."""
import io
import json

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError

from desk.cli import main
from desk.llm import BedrockLLM
from desk.retry import backoff_delay
from desk.usage import estimate_cost

OK = {"content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": "Hello from Desk"}],
      "usage": {"input_tokens": 1000, "output_tokens": 500}, "stop_reason": "end_turn"}


def client_error(code, status):
    return ClientError({"Error": {"Code": code, "Message": "test"}, "ResponseMetadata": {"HTTPStatusCode": status}},
                       "InvokeModel")


class FakeBedrock:
    """Returns or raises the given outcomes in order, and records every request body."""

    def __init__(self, *outcomes):
        self.outcomes, self.bodies = list(outcomes), []

    @property
    def calls(self):
        return len(self.bodies)

    def invoke_model(self, **kwargs):
        self.bodies.append(json.loads(kwargs["body"]))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return {"body": io.BytesIO(json.dumps(outcome).encode())}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("desk.cli._load_env", lambda: None)  # never read the developer's real .env
    for name in ("BEDROCK_MODEL_ID", "DESK_SIMULATE", "DESK_MAX_TOKENS", "PRICE_INPUT_PER_MTOK", "PRICE_OUTPUT_PER_MTOK"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DESK_MODEL", "test-model")
    return tmp_path


def run_cli(argv, fake):
    sleeps = []
    # --no-rag: Challenge 1 behaviour (one plain call); RAG for `ask` is tested in test_ch04.py
    code = main([*argv, "--no-rag"], llm_factory=lambda settings, fault: BedrockLLM(settings, client=fake, fault=fault),
                sleep=sleeps.append)
    return code, sleeps


# --- the usage footer and cost --------------------------------------------------------------

def test_cost_estimate_uses_price_per_million_tokens():
    assert estimate_cost(1000, 500, 2.0, 10.0) == pytest.approx(0.007)
    assert estimate_cost(0, 0, 2.0, 10.0) == 0


def test_answer_is_printed_then_footer(env, capsys):
    code, _ = run_cli(["ask", "What do you sell?"], FakeBedrock(OK))
    out = capsys.readouterr().out
    assert code == 0
    assert out.index("Hello from Desk") < out.index("tokens in: 1,000")
    for part in ("tokens out: 500", "latency:", "est. cost: $0.007000", "model: test-model"):
        assert part in out


def test_footer_follows_model_override_and_env_prices(env, capsys, monkeypatch):
    monkeypatch.setenv("PRICE_INPUT_PER_MTOK", "3")
    monkeypatch.setenv("PRICE_OUTPUT_PER_MTOK", "15")
    code, _ = run_cli(["ask", "hi", "--model", "other-model"], FakeBedrock(OK))
    out = capsys.readouterr().out
    assert code == 0 and "model: other-model" in out and "est. cost: $0.010500" in out


def test_request_has_desk_system_prompt_and_no_temperature_by_default(env):
    fake = FakeBedrock(OK, OK)
    run_cli(["ask", "hi"], fake)
    run_cli(["ask", "hi", "--temperature", "0", "--max-tokens", "100"], fake)
    first, second = fake.bodies
    assert "Desk" in first["system"] and "Meridian Supply Co." in first["system"]
    assert first["messages"] == [{"role": "user", "content": "hi"}]
    assert "temperature" not in first
    assert second["temperature"] == 0 and second["max_tokens"] == 100


# --- retry with exponential backoff -----------------------------------------------------------

def test_backoff_doubles_each_retry():
    assert [backoff_delay(n, rng=lambda: 0) for n in (1, 2, 3)] == [1, 2, 4]
    assert backoff_delay(1, rng=lambda: 1) == 1.5  # jitter adds at most 50%


def test_rate_limit_then_success(env, capsys):
    fake = FakeBedrock(client_error("ThrottlingException", 429), OK)
    code, sleeps = run_cli(["ask", "hi"], fake)
    captured = capsys.readouterr()
    assert code == 0 and fake.calls == 2
    assert len(sleeps) == 1 and 1 <= sleeps[0] <= 1.5
    assert "Attempt 1/3 failed: rate limited (429)" in captured.err
    assert "attempts: 2" in captured.out


def test_gives_up_after_three_attempts_with_clear_message(env, capsys):
    fake = FakeBedrock(*[client_error("ThrottlingException", 429)] * 3)
    code, sleeps = run_cli(["ask", "hi"], fake)
    err = capsys.readouterr().err
    assert code == 1 and fake.calls == 3
    assert len(sleeps) == 2 and sleeps[1] > sleeps[0]  # backoff grows
    assert "Gave up after 3 attempts" in err
    assert "Traceback" not in err


@pytest.mark.parametrize("error", [ReadTimeoutError(endpoint_url="x"), EndpointConnectionError(endpoint_url="x"),
                                   client_error("ServiceUnavailableException", 503)])
def test_timeouts_network_and_server_errors_are_retried(env, error):
    fake = FakeBedrock(error, OK)
    code, sleeps = run_cli(["ask", "hi"], fake)
    assert code == 0 and fake.calls == 2 and len(sleeps) == 1


def test_bad_request_is_not_retried(env, capsys):
    fake = FakeBedrock(client_error("ValidationException", 400))
    code, sleeps = run_cli(["ask", "hi"], fake)
    assert code == 1 and fake.calls == 1 and sleeps == []
    assert "Not retried" in capsys.readouterr().err


# --- forced failure (--simulate) ----------------------------------------------------------------

def test_simulated_429_retries_three_times_then_fails(env, capsys):
    fake = FakeBedrock(OK)
    code, sleeps = run_cli(["ask", "hi", "--simulate", "429"], fake)
    err = capsys.readouterr().err
    assert code == 1 and fake.calls == 0  # the real service was never called
    assert len(sleeps) == 2
    assert "Attempt 1/3 failed" in err and "Attempt 2/3 failed" in err and "Gave up after 3 attempts" in err


def test_simulated_failure_can_recover(env, capsys):
    fake = FakeBedrock(OK)
    code, sleeps = run_cli(["ask", "hi", "--simulate", "timeout:2"], fake)
    assert code == 0 and fake.calls == 1 and len(sleeps) == 2
    assert "attempts: 3" in capsys.readouterr().out


def test_unknown_simulation_is_a_usage_error(env, capsys):
    code, _ = run_cli(["ask", "hi", "--simulate", "explode"], FakeBedrock(OK))
    assert code == 2 and "unknown fault" in capsys.readouterr().err


# --- configuration and evidence ---------------------------------------------------------------

def test_missing_model_gives_clear_config_error(env, capsys, monkeypatch):
    monkeypatch.delenv("DESK_MODEL")
    code, _ = run_cli(["ask", "hi"], FakeBedrock(OK))
    assert code == 2 and "No model configured" in capsys.readouterr().err


def test_transcript_records_command_answer_and_footer(env):
    path = env / "evidence" / "run.txt"
    run_cli(["ask", "hi", "--transcript", str(path)], FakeBedrock(OK))
    text = path.read_text(encoding="utf-8")
    assert "$ desk ask hi --transcript" in text and "Hello from Desk" in text and "tokens in: 1,000" in text
