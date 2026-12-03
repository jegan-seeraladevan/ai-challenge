"""Challenge 6 tests: the five tools, argument validation, structured errors, the safe calculator, the one-round
tool-calling flow (parallel calls, thinking blocks sent back, no second round) and the CLI. Offline: the tools run
on the repo's real orders.db and catalog.csv; a fake Bedrock plays the model."""
import io
import json
from datetime import date
from pathlib import Path

import pytest

from desk.cli import main
from desk.config import load_settings
from desk.llm import BedrockLLM
from desk.rag import Hit
from desk.tool_calling import run_one_round
from desk.tools import ToolBox, ToolError, safe_eval

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 1)


def toolbox(tmp_path, policy_search=None):
    return ToolBox(ROOT / "data/orders.db", ROOT / "data/catalog.csv", policy_search=policy_search,
                   log_path=tmp_path / "calls.jsonl", today=TODAY)


# --- the tools ------------------------------------------------------------------------------------

def test_five_strict_tool_definitions(tmp_path):
    defs = toolbox(tmp_path).definitions()
    assert [d["name"] for d in defs] == ["get_order", "search_catalog", "check_stock", "calculate", "search_policies"]
    for d in defs:
        schema = d["input_schema"]
        assert d["strict"] is True and len(d["description"]) > 80
        assert schema["additionalProperties"] is False and set(schema["required"]) == set(schema["properties"])


def test_get_order_reads_the_database(tmp_path):
    r = toolbox(tmp_path).run("get_order", {"order_id": "MS10422"})  # no hyphen is accepted
    assert r.ok and r.content["id"] == "MS-10422" and r.content["status"] == "delivered"
    assert r.content["delivered_date"] == "2026-11-24" and r.content["tracking_no"] == "SWI136984869"
    assert r.content["lines"] and all(l["name"] != "?" for l in r.content["lines"])


def test_delayed_order_reports_days_past_promised_date(tmp_path):
    r = toolbox(tmp_path).run("get_order", {"order_id": "MS-10249"})
    assert r.content["status"] == "delayed" and r.content["days_past_promised_date"] == 36
    assert "Backordered" in r.content["notes"]


@pytest.mark.parametrize("args, kind", [({"order_id": "MS-99999"}, "not_found"), ({"order_id": "PO-7731"}, "invalid_arguments"),
                                        ({}, "invalid_arguments"), ({"order_id": "MS-10422", "x": 1}, "invalid_arguments")])
def test_get_order_errors_are_structured(tmp_path, args, kind):
    r = toolbox(tmp_path).run("get_order", args)
    assert not r.ok and r.content["error"]["type"] == kind and r.content["error"]["message"]


def test_unknown_tool_and_crashing_tool_become_errors(tmp_path):
    tb = toolbox(tmp_path)
    assert tb.run("delete_everything", {}).content["error"]["type"] == "unknown_tool"
    tb.policy_search = lambda q: 1 / 0
    r = tb.run("search_policies", {"query": "returns"})
    assert not r.ok and r.content["error"]["type"] == "internal_error"


def test_check_stock(tmp_path):
    tb = toolbox(tmp_path)
    r = tb.run("check_stock", {"sku": "ms-vlv-0200"})
    assert r.ok and r.content["sku"] == "MS-VLV-0200" and r.content["stock"] == 40 and r.content["in_stock"]
    assert tb.run("check_stock", {"sku": "MS-VLV-9999"}).content["error"]["type"] == "not_found"


def test_search_catalog_with_filters(tmp_path):
    tb = toolbox(tmp_path)
    r = tb.run("search_catalog", {"query": "2 in brass ball valve", "category": None, "max_price": None, "in_stock_only": None})
    assert "MS-VLV-0200" in [p["sku"] for p in r.content["results"]]
    cheap = tb.run("search_catalog", {"query": "angle grinder", "category": "Power Tools", "max_price": 5000,
                                      "in_stock_only": True}).content["results"]
    assert cheap and all(p["unit_price"] <= 5000 and p["stock"] > 0 and p["category"] == "Power Tools" for p in cheap)


def test_search_policies_wraps_the_retriever(tmp_path):
    hits = [Hit("delivery-delays.md#4", "delivery-delays.md", "5% credit note", 0.9, effective="2026-03-01")]
    r = toolbox(tmp_path, policy_search=lambda q: hits).run("search_policies", {"query": "late order compensation"})
    assert r.content["excerpts"] == [{"id": "delivery-delays.md#4", "effective": "2026-03-01", "note": None,
                                      "text": "5% credit note"}]
    assert toolbox(tmp_path).run("search_policies", {"query": "x"}).content["error"]["type"] == "unavailable"


def test_every_call_is_logged(tmp_path):
    tb = toolbox(tmp_path)
    tb.run("check_stock", {"sku": "MS-VLV-0200"})
    tb.run("get_order", {"order_id": "MS-99999"})
    log = [json.loads(l) for l in (tmp_path / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(e["tool"], e["ok"], e["error"]) for e in log] == [("check_stock", True, None), ("get_order", False, "not_found")]


# --- the safe calculator --------------------------------------------------------------------------

def test_calculator_does_exact_arithmetic():
    assert safe_eval("340 * 1875 * (1 - 0.12)") == pytest.approx(561000)
    assert safe_eval("round(340 * 1875 * 0.92, 2)") == 586500.0
    assert safe_eval("max(2, 3) + abs(-4) - 10 % 3 + 2 ** 10") == 1030


@pytest.mark.parametrize("expr, kind", [
    ("__import__('os').system('dir')", "invalid_expression"), ("(1).__class__", "invalid_expression"),
    ("open('x')", "invalid_expression"), ("9 ** 9 ** 9", "invalid_expression"), ("1 / 0", "math_error"),
    ("'a' * 3", "invalid_expression"), ("6,37,500 * 0.1", "invalid_expression"), ("x + 1", "invalid_expression")])
def test_calculator_refuses_anything_but_arithmetic(expr, kind):
    with pytest.raises(ToolError) as err:
        safe_eval(expr)
    assert err.value.kind == kind


# --- the one-round flow ---------------------------------------------------------------------------

THINK = {"type": "thinking", "thinking": "", "signature": "sig-abc"}


def use(i, name, inp):
    return {"type": "tool_use", "id": i, "name": name, "input": inp}


def text(t):
    return {"type": "text", "text": t}


class FakeBedrock:
    def __init__(self, *responses):
        self.responses, self.bodies = list(responses), []

    def invoke_model(self, **kwargs):
        self.bodies.append(json.loads(kwargs["body"]))
        content = self.responses.pop(0)
        stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        body = {"content": content, "stop_reason": stop, "usage": {"input_tokens": 1000, "output_tokens": 100}}
        return {"body": io.BytesIO(json.dumps(body).encode())}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("desk.cli._load_env", lambda: None)
    for name in ("BEDROCK_MODEL_ID", "DESK_SIMULATE", "DESK_MAX_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DESK_MODEL", "test-model")
    return tmp_path


def llm_with(*responses):
    fake = FakeBedrock(*responses)
    return BedrockLLM(load_settings(), client=fake), fake


def test_round_trip_sends_tool_results_and_the_unchanged_reply(env):
    first = [THINK, use("tu1", "get_order", {"order_id": "MS10422"})]
    llm, fake = llm_with(first, [text("MS-10422 was delivered on 24 Nov 2026.")])
    run = run_one_round(llm, toolbox(env), "Where is MS10422?", today=TODAY, sleep=lambda s: None)
    req1, req2 = fake.bodies
    assert req1["tool_choice"] == {"type": "auto"} and len(req1["tools"]) == 5 and "2026-12-01" in req1["system"]
    assert req2["messages"][1] == {"role": "assistant", "content": first}  # thinking block sent back unchanged
    result = req2["messages"][2]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "tu1" and "is_error" not in result
    assert json.loads(result["content"])["status"] == "delivered"
    assert run.answer.startswith("MS-10422 was delivered") and run.model_calls == 2 and len(run.calls) == 1


def test_two_tool_calls_at_once_go_back_in_one_message(env):
    llm, fake = llm_with([use("a", "check_stock", {"sku": "MS-VLV-0200"}), use("b", "calculate", {"expression": "24 * 1820"})],
                         [text("40 in stock; 24 cost 43680.")])
    run = run_one_round(llm, toolbox(env), "q", today=TODAY, sleep=lambda s: None)
    results = fake.bodies[1]["messages"][2]["content"]
    assert [r["tool_use_id"] for r in results] == ["a", "b"] and len(run.calls) == 2
    assert json.loads(results[1]["content"])["result"] == 43680


def test_a_failing_tool_goes_back_as_an_error_result(env):
    llm, fake = llm_with([use("x", "get_order", {"order_id": "MS-99999"})], [text("I couldn't find order MS-99999.")])
    run = run_one_round(llm, toolbox(env), "Where is MS-99999?", today=TODAY, sleep=lambda s: None)
    result = fake.bodies[1]["messages"][2]["content"][0]
    assert result["is_error"] is True and json.loads(result["content"])["error"]["type"] == "not_found"
    assert "couldn't find" in run.answer


def test_only_one_round_of_tools_is_run(env):
    llm, fake = llm_with([use("1", "get_order", {"order_id": "MS-10249"})],
                         [use("2", "check_stock", {"sku": "MS-FIT-0546"})],     # wants a second round
                         [text("MS-10249 is delayed; I could not check stock.")])
    tb = toolbox(env)
    run = run_one_round(llm, tb, "q", today=TODAY, sleep=lambda s: None)
    third = fake.bodies[2]
    assert third["tool_choice"] == {"type": "none"}
    refused = third["messages"][-1]["content"][0]
    assert refused["tool_use_id"] == "2" and refused["is_error"] and "not_run" in refused["content"]
    assert run.not_run == [("check_stock", {"sku": "MS-FIT-0546"})] and [c.name for c in run.calls] == ["get_order"]
    assert run.model_calls == 3


def test_a_direct_answer_needs_one_model_call(env):
    llm, fake = llm_with([text("Hello! How can I help?")])
    run = run_one_round(llm, toolbox(env), "hi", today=TODAY, sleep=lambda s: None)
    assert run.answer == "Hello! How can I help?" and run.model_calls == 1 and not run.calls


# --- the commands --------------------------------------------------------------------------------

def test_ask_tools_prints_a_trace_and_needs_no_index(env, capsys):
    fake = FakeBedrock([use("t", "calculate", {"expression": "340 * 1875 * 0.88"})], [text("Rs 5,61,000.")])
    def no_index():
        raise AssertionError("ask --tools must not open the RAG index up front")
    code = main(["ask", "12% off 340 units at 1875?", "--tools"], sleep=lambda s: None, index_factory=no_index,
                llm_factory=lambda s, fault: BedrockLLM(s, client=fake, fault=fault),
                toolbox_factory=lambda: toolbox(env))
    captured = capsys.readouterr()
    assert code == 0 and "Rs 5,61,000." in captured.out and "model calls: 2 | tool calls: 1" in captured.out
    assert '[tool] calculate({"expression": "340 * 1875 * 0.88"}) -> ok' in captured.err


def test_tool_selection_reports_accuracy_and_can_degrade_a_description(env, capsys):
    (env / "sel.json").write_text(json.dumps({"questions": [
        {"question": "Where is MS-10249?", "expected": "get_order"},
        {"question": "Is MS-VLV-0200 in stock?", "expected": "check_stock"}]}), encoding="utf-8")
    fake = FakeBedrock([use("a", "get_order", {"order_id": "MS-10249"})], [use("b", "search_catalog", {"query": "x"})])
    code = main(["tool-selection", "--golden", "sel.json", "--degrade", "check_stock"], sleep=lambda s: None,
                llm_factory=lambda s, fault: BedrockLLM(s, client=fake, fault=fault), toolbox_factory=lambda: toolbox(env))
    out = capsys.readouterr().out
    assert code == 0 and "Correct first tool: 1/2 = 0.50" in out and "MISS expected check_stock" in out
    stock = next(t for t in fake.bodies[0]["tools"] if t["name"] == "check_stock")
    assert stock["description"] == "Gets data."
