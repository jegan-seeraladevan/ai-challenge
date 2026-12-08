"""Challenge 13, part 1: OpenTelemetry tracing (offline, an in-memory exporter plus the JSONL file)."""
import json

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from desk import telemetry
from desk.cli import main
from desk.workflow.refund import REGISTRY
from test_ch06 import text, use
from test_ch07 import env, make_agent  # noqa: F401 - the fixture
from test_ch11 import FakeLLM, env as wf_env, run_once  # noqa: F401
from test_ch12 import RoleFake, make_audit


@pytest.fixture
def spans(monkeypatch, tmp_path):
    monkeypatch.setenv("DESK_TRACING", "1")
    telemetry.reset()
    mem = InMemorySpanExporter()
    path = telemetry.init(file=tmp_path / "spans.jsonl", otlp=False, simple=True, exporters=[mem])
    mem.path = path
    yield mem
    telemetry.reset()


def by_name(mem):
    out = {}
    for s in mem.get_finished_spans():
        out.setdefault(s.name.split(" ")[0], []).append(s)
    return out


def test_an_agent_run_is_one_trace_of_model_and_tool_spans(env, spans):
    agent, *_ = make_agent(env, [use("t1", "get_order", {"order_id": "MS-10374"})], [text("It shipped.")])
    run = agent.run("Where is MS-10374?")
    got = by_name(spans)
    root = got["invoke_agent"][0]
    assert {s.context.trace_id for s in spans.get_finished_spans()} == {root.context.trace_id}
    assert run.trace_id == f"{root.context.trace_id:032x}"
    assert len(got["chat"]) == 2 and len(got["execute_tool"]) == 1
    assert all(s.parent.span_id == root.context.span_id for s in got["chat"] + got["execute_tool"])
    chat = got["chat"][0].attributes
    assert chat["gen_ai.operation.name"] == "chat" and chat["gen_ai.provider.name"] == "aws.bedrock"
    assert chat["gen_ai.usage.input_tokens"] == 1000 and chat["gen_ai.usage.output_tokens"] == 100
    assert chat["openinference.span.kind"] == "LLM" and chat["desk.cost_usd"] > 0
    assert chat["desk.tool_calls_requested"] == ("get_order",)
    tool = got["execute_tool"][0].attributes
    assert tool["gen_ai.tool.name"] == "get_order" and tool["gen_ai.tool.call.id"] == "t1"
    assert json.loads(tool["gen_ai.tool.call.arguments"]) == {"order_id": "MS-10374"}
    assert tool["desk.tool_ok"] is True
    a = root.attributes
    assert a["desk.stop_reason"] == "completed" and a["desk.steps"] == 2 and a["output.value"] == "It shipped."
    assert a["desk.cost_usd"] == pytest.approx(sum(s.attributes["desk.cost_usd"] for s in got["chat"]), abs=1e-5)


def test_a_failing_tool_call_is_an_error_span(env, spans):
    agent, *_ = make_agent(env, [use("t1", "get_order", {"order_id": "MS-99999"})], [text("Not found.")])
    agent.run("Where is MS-99999?")
    tool = by_name(spans)["execute_tool"][0]
    assert tool.status.status_code.name == "ERROR"
    assert tool.attributes["desk.tool_ok"] is False and tool.attributes["desk.tool_error"]


def test_workflow_steps_including_parallel_ones_sit_under_the_workflow_span(wf_env, spans):
    run_id, status = run_once(wf_env, FakeLLM())
    assert status == "completed"
    got = by_name(spans)
    wf = got["workflow"][0]
    assert wf.attributes["desk.run_id"] == run_id and wf.attributes["desk.status"] == "completed"
    steps = {s.attributes["desk.step"]: s for s in got["step"]}
    assert {"classify", "fraud_check", "policy_check", "execute_refund"} <= set(steps)
    # the parallel checks run in their own threads but still belong to the workflow's trace
    for name in ("fraud_check", "policy_check"):
        assert steps[name].context.trace_id == wf.context.trace_id
        assert steps[name].parent.span_id == wf.context.span_id


def test_subagents_in_the_thread_pool_join_the_lead_agents_trace(tmp_path, monkeypatch, spans):
    monkeypatch.setenv("DESK_MODEL", "test-model")
    audit, _ = make_audit(tmp_path, RoleFake())
    audit.run("Audit last quarter")
    agents = by_name(spans)["invoke_agent"]
    lead = next(s for s in agents if s.attributes["gen_ai.agent.name"] == "desk")
    workers = [s for s in agents if s is not lead]
    assert workers and {s.context.trace_id for s in workers} == {lead.context.trace_id}
    names = {s.attributes["gen_ai.agent.name"].split(" ")[0] for s in workers}
    assert {"pricing", "policy", "verifier", "summariser"} <= names
    tool_ids = {s.context.span_id for s in by_name(spans)["execute_tool"]}
    assert all(s.parent.span_id in tool_ids for s in workers)  # each worker hangs off the lead's tool call


def test_the_jsonl_file_rebuilds_the_tree_and_desk_trace_prints_it(env, spans, capsys):
    agent, *_ = make_agent(env, [use("t1", "get_order", {"order_id": "MS-10374"})], [text("It shipped.")])
    run = agent.run("Where is MS-10374?")
    telemetry.flush()
    rows = telemetry.load_spans(spans.path, run.trace_id[:8])
    assert len(rows) == 4  # agent, 2 chats, 1 tool
    tree = telemetry.format_tree(rows).splitlines()
    assert "invoke_agent desk" in tree[0] and not tree[0].startswith(" ")
    assert all(line.startswith("  +") for line in tree[1:])
    assert main(["trace", "--file", spans.path]) == 0
    assert run.trace_id in capsys.readouterr().out
    assert main(["trace", run.trace_id[:10], "--file", spans.path]) == 0
    out = capsys.readouterr().out
    assert "execute_tool get_order" in out and "cost_usd=" in out


def test_tracing_off_records_nothing_and_changes_nothing(env, monkeypatch):
    telemetry.reset()
    monkeypatch.setenv("DESK_TRACING", "0")
    assert telemetry.init() is None
    agent, *_ = make_agent(env, [text("Hello.")])
    run = agent.run("hi")
    assert run.answer == "Hello." and run.trace_id is None
