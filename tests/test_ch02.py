"""Challenge 2 tests: desk chat. Fully offline - a fake Bedrock stream replaces AWS, input lines are scripted."""
import json

import pytest
from botocore.exceptions import ClientError

from desk.cli import main
from desk.conversation import Conversation, SessionError
from desk.llm import BedrockLLM
from desk.prompts import CHAT_SYSTEM_PROMPT


def chunk(data):
    return {"chunk": {"bytes": json.dumps(data).encode()}}


def reply(*parts, input_tokens=100, output_tokens=20, stop="end_turn"):
    """The event sequence Bedrock streams for one answer (with an empty thinking block, as Sonnet 5.5 sends)."""
    events = [chunk({"type": "message_start", "message": {"usage": {"input_tokens": input_tokens, "output_tokens": 1}}}),
              chunk({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
              chunk({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": ""}}),
              chunk({"type": "content_block_stop", "index": 0}),
              chunk({"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}})]
    events += [chunk({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": p}}) for p in parts]
    events += [chunk({"type": "content_block_stop", "index": 1}),
               chunk({"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": output_tokens}}),
               chunk({"type": "message_stop"})]
    return events


def throttle():
    return ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"},
                        "ResponseMetadata": {"HTTPStatusCode": 429}}, "InvokeModelWithResponseStream")


class FakeStreamingBedrock:
    """Each outcome is an exception (raised when the call is made) or a list of events; an exception inside
    the list is raised while streaming, after the events before it were delivered."""

    def __init__(self, *outcomes, realistic_usage=False):
        self.outcomes, self.bodies, self.realistic_usage = list(outcomes), [], realistic_usage

    @property
    def calls(self):
        return len(self.bodies)

    def invoke_model_with_response_stream(self, **kwargs):
        body = json.loads(kwargs["body"])
        self.bodies.append(body)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if self.realistic_usage:  # report ~4 characters per token of what was actually sent, like the real API
            chars = len(body["system"]) + sum(len(m["content"]) for m in body["messages"])
            start = {"type": "message_start", "message": {"usage": {"input_tokens": chars // 4, "output_tokens": 1}}}
            outcome = [chunk(start)] + outcome[1:]

        def events():
            for e in outcome:
                if isinstance(e, Exception):
                    raise e
                yield e
        return {"body": events()}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("desk.cli._load_env", lambda: None)  # never read the developer's real .env
    for name in ("BEDROCK_MODEL_ID", "DESK_SIMULATE", "DESK_MAX_TOKENS", "DESK_HISTORY_TOKEN_LIMIT", "DESK_PIN_FIRST",
                 "PRICE_INPUT_PER_MTOK", "PRICE_OUTPUT_PER_MTOK"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DESK_MODEL", "test-model")
    monkeypatch.setenv("DESK_SESSIONS_DIR", str(tmp_path / "sessions"))
    return tmp_path


def chat(lines, fake, *args):
    """Run `desk chat` with scripted input lines; input ends (EOF) after the last line."""
    lines, sleeps = list(lines), []

    def fake_input(prompt=""):
        if not lines:
            raise EOFError
        return lines.pop(0)

    # --no-rag: Challenge 2 behaviour; RAG in chat is tested in test_ch04.py
    code = main(["chat", *args, "--no-rag"], llm_factory=lambda settings, fault: BedrockLLM(settings, client=fake, fault=fault),
                sleep=sleeps.append, input_fn=fake_input)
    return code, sleeps


# --- memory: the whole conversation is resent every turn -----------------------------------------

def test_follow_up_sends_the_whole_conversation(env):
    fake = FakeStreamingBedrock(reply("Hi Ravi."), reply("Your name is Ravi."))
    code, _ = chat(["My name is Ravi", "What is my name?"], fake)
    assert code == 0
    assert fake.bodies[1]["messages"] == [
        {"role": "user", "content": "My name is Ravi"},
        {"role": "assistant", "content": "Hi Ravi."},
        {"role": "user", "content": "What is my name?"},
    ]


def test_chat_uses_system_prompt_with_role_tone_and_dont_know_rule(env):
    fake = FakeStreamingBedrock(reply("ok"))
    chat(["hello"], fake)
    system = fake.bodies[0]["system"]
    assert system == CHAT_SYSTEM_PROMPT
    assert "Desk" in system and "Tone:" in system and "If you don't know, say so" in system


# --- streaming --------------------------------------------------------------------------------

def test_answer_streams_piece_by_piece_and_ignores_thinking(env):
    settings_fake = FakeStreamingBedrock(reply("Valves ", "and ", "fittings."))
    pieces = []
    llm = BedrockLLM(_settings(), client=settings_fake)
    answer = llm.chat_stream([{"role": "user", "content": "hi"}], on_text=pieces.append, sleep=lambda s: None)
    assert pieces == ["Valves ", "and ", "fittings."]  # delivered as they arrive, not at the end
    assert answer.text == "Valves and fittings."
    assert answer.first_token_seconds is not None and answer.first_token_seconds <= answer.latency_seconds


def test_streamed_text_appears_in_terminal(env, capsys):
    chat(["hi"], FakeStreamingBedrock(reply("Hello ", "there.")))
    assert "desk> Hello there." in capsys.readouterr().out


# --- per-turn tokens and running total -----------------------------------------------------------

def test_tokens_per_turn_and_running_total(env, capsys):
    fake = FakeStreamingBedrock(reply("a", input_tokens=100, output_tokens=20), reply("b", input_tokens=150, output_tokens=30))
    chat(["one", "two"], fake)
    out = capsys.readouterr().out
    assert "[turn 1] in 100 | out 20" in out
    assert "[turn 2] in 150 | out 30" in out
    assert "[session] in 250 | out 50 | $0.001000" in out  # 250 x $2/1M + 50 x $10/1M
    assert "first token" in out


# --- commands ---------------------------------------------------------------------------------

def test_reset_clears_history_and_totals(env, capsys):
    fake = FakeStreamingBedrock(reply("a"), reply("b"))
    chat(["first question", "/reset", "second question"], fake)
    assert fake.bodies[1]["messages"] == [{"role": "user", "content": "second question"}]
    assert "[turn 1]" in capsys.readouterr().out.split("Conversation reset.")[1]


def test_save_then_load_continues_the_conversation(env):
    chat(["My name is Ravi", "/save ravi"], FakeStreamingBedrock(reply("Hi Ravi.")))
    saved = json.loads((env / "sessions" / "ravi.json").read_text(encoding="utf-8"))
    assert saved["messages"][1] == {"role": "assistant", "content": "Hi Ravi."}
    assert saved["totals"]["turns"] == 1

    fake = FakeStreamingBedrock(reply("Ravi."))
    chat(["/load ravi", "What is my name?"], fake)
    assert [m["content"] for m in fake.bodies[0]["messages"]] == ["My name is Ravi", "Hi Ravi.", "What is my name?"]


def test_load_option_and_running_total_continue(env, capsys):
    chat(["hello", "/save s1"], FakeStreamingBedrock(reply("hi", input_tokens=100, output_tokens=20)))
    capsys.readouterr()
    code, _ = chat(["again"], FakeStreamingBedrock(reply("yes", input_tokens=150, output_tokens=30)), "--load", "s1")
    out = capsys.readouterr().out
    assert code == 0 and "Loaded session 's1'" in out and "[turn 2]" in out and "[session] in 250" in out


@pytest.mark.parametrize("name", ["../escape", "a b", ""])
def test_unsafe_session_names_are_rejected(env, capsys, name):
    chat(["hello", f"/save {name}".rstrip()], FakeStreamingBedrock(reply("hi")))
    err = capsys.readouterr().err
    assert "Could not save session" in err or "Usage: /save NAME" in err
    assert not list(env.parent.glob("*.json"))


def test_loading_a_missing_session_is_reported_and_chat_continues(env, capsys):
    fake = FakeStreamingBedrock(reply("ok"))
    code, _ = chat(["/load nothing-here", "hello"], fake)
    assert code == 0 and fake.calls == 1
    assert "no saved session named 'nothing-here'" in capsys.readouterr().err


def test_multiline_message_is_sent_as_one_turn(env):
    fake = FakeStreamingBedrock(reply("ok"))
    chat(['"""', "Email 1: need 10 valves", "Email 2: where is MS-10422?", "List the order lines.", '"""'], fake)
    assert fake.calls == 1
    assert fake.bodies[0]["messages"] == [{"role": "user", "content":
                                           "Email 1: need 10 valves\nEmail 2: where is MS-10422?\nList the order lines."}]


def test_unknown_command_shows_help(env, capsys):
    chat(["/what"], FakeStreamingBedrock())
    assert "Unknown command /what" in capsys.readouterr().err


# --- sliding window ---------------------------------------------------------------------------

def _conversation(limit, pin_first=True, exchanges=5):
    conv = Conversation(system="", token_limit=limit, pin_first=pin_first)
    conv.tokens_per_char = 1.0  # 1 token per character keeps the arithmetic obvious
    for i in range(1, exchanges + 1):
        conv.add_user(f"u{i}" + "x" * 98)       # 100 chars + 4 overhead = 104 tokens
        conv.add_assistant(f"a{i}" + "y" * 98)
    conv.add_user("u-new" + "z" * 95)
    return conv


def test_window_drops_oldest_exchanges_but_keeps_first_exchange_pinned(env):
    conv = _conversation(limit=700)  # 11 messages x 104 = 1,144 tokens: must drop 5 messages' worth
    dropped = conv.apply_window()
    starts = [m["content"][:5] for m in conv.messages]
    assert dropped == 3
    assert starts[:2] == ["u1xxx", "a1yyy"]          # pinned first exchange
    assert starts[2:4] == ["u5xxx", "a5yyy"]          # exchanges 2-4 dropped, newest kept
    assert starts[-1] == "u-new"
    assert conv.estimate_tokens() <= 700


def test_window_without_pin_drops_from_the_very_start(env):
    conv = _conversation(limit=700, pin_first=False)
    conv.apply_window()
    assert conv.messages[0]["content"].startswith("u4")
    assert [m["role"] for m in conv.messages] == ["user", "assistant", "user", "assistant", "user"]


def test_window_never_drops_the_new_question(env):
    conv = _conversation(limit=10, exchanges=2)
    conv.apply_window()
    assert conv.messages[-1]["content"].startswith("u-new") and conv.messages[0]["content"].startswith("u1")


def test_window_is_applied_in_chat_and_reported(env, capsys):
    fake = FakeStreamingBedrock(*[reply("r" * 300) for _ in range(6)], realistic_usage=True)
    chat([f"question {i} " + "q" * 300 for i in range(6)], fake, "--history-limit", "500")
    last_sent = fake.bodies[-1]["messages"]
    assert last_sent[0]["content"].startswith("question 0")   # pinned
    assert not any(m["content"].startswith("question 2") for m in last_sent)
    assert "[window: dropped" in capsys.readouterr().err


def test_estimate_is_calibrated_from_reported_tokens(env):
    conv = Conversation(system="s" * 100, token_limit=1000)
    sent = [{"role": "user", "content": "x" * 300}]
    conv.calibrate(reported_input_tokens=204, sent_messages=sent)  # (204 - 4 overhead) / 400 chars
    assert conv.tokens_per_char == pytest.approx(0.5)


# --- retries while streaming ----------------------------------------------------------------------

def test_failure_before_first_word_is_retried(env, capsys):
    fake = FakeStreamingBedrock(throttle(), reply("Recovered."))
    code, sleeps = chat(["hi"], fake)
    captured = capsys.readouterr()
    assert fake.calls == 2 and len(sleeps) == 1
    assert captured.out.count("Recovered.") == 1 and "attempts: 2" in captured.out


def test_error_event_in_stream_before_text_is_retried(env):
    fake = FakeStreamingBedrock([{"throttlingException": {"message": "slow down"}}], reply("ok"))
    _, sleeps = chat(["hi"], fake)
    assert fake.calls == 2 and len(sleeps) == 1


def test_failure_mid_answer_is_not_retried_and_question_is_not_kept(env, capsys):
    broken = reply("Half an ans")[:7] + [{"modelStreamErrorException": {"message": "stream broke"}}]
    fake = FakeStreamingBedrock(broken, reply("fine"))
    chat(["first", "second"], fake)
    err = capsys.readouterr().err
    assert fake.calls == 2                      # one call per question: the broken one was not retried
    assert "interrupted part-way" in err and "not repeated" in err
    assert fake.bodies[1]["messages"] == [{"role": "user", "content": "second"}]


def test_simulated_429_in_chat_reports_and_continues(env, capsys):
    fake = FakeStreamingBedrock(reply("ok"))
    code, sleeps = chat(["hi"], fake, "--simulate", "429")
    assert code == 0 and fake.calls == 0 and len(sleeps) == 2
    assert "Gave up after 3 attempts" in capsys.readouterr().err


def _settings():
    from desk.config import load_settings
    return load_settings()
