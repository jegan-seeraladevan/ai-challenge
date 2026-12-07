"""Challenge 7 tests: the agent loop (multi-step, every stop condition, the repeat detector, the final report),
the trace, and the new tools find_orders / draft_email / update_todo. Offline: scripted fake Bedrock, real data."""
import json

import pytest

from desk.agent import Agent, Budget, format_step
from desk.cli import main
from desk.config import load_settings
from desk.llm import BedrockLLM
from test_ch06 import THINK, TODAY, FakeBedrock, text, toolbox, use


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("desk.cli._load_env", lambda: None)
    for name in ("BEDROCK_MODEL_ID", "DESK_SIMULATE", "DESK_MAX_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DESK_MODEL", "test-model")
    return tmp_path


def agent_tools(tmp_path, todo=False):
    return toolbox(tmp_path).add_agent_tools(outbox=tmp_path / "outbox", todo=todo)


def make_agent(env, *responses, budget=Budget(), clock=None, todo=False):
    fake = FakeBedrock(*responses)
    llm = BedrockLLM(load_settings(), client=fake)
    tb = agent_tools(env, todo)
    steps = []
    kwargs = {"clock": clock} if clock else {}
    agent = Agent(llm, tb, llm.settings, budget, today=TODAY, todo=todo, sleep=lambda s: None,
                  on_step=steps.append, trace_dir=env / "runs", **kwargs)
    return agent, fake, tb, steps


# --- the new tools ---------------------------------------------------------------------------------

def test_find_orders_lists_a_customers_delayed_orders(tmp_path):
    r = agent_tools(tmp_path).run("find_orders", {"customer": "apex", "status": "delayed"})
    expected = json.loads((__import__("pathlib").Path(__file__).resolve().parents[1] /
                           "seed/answer_key/apex_delays.json").read_text(encoding="utf-8"))
    assert r.ok and [o["id"] for o in r.content["orders"]] == [e["order_id"] for e in expected]
    assert r.content["customers"][0]["email"].endswith(".example")
    assert r.content["orders"][0]["days_past_promised_date"] == 36


def test_find_orders_errors_and_filters(tmp_path):
    tb = agent_tools(tmp_path)
    assert tb.run("find_orders", {"customer": "Zeta Robotics", "status": None}).content["error"]["type"] == "not_found"
    assert tb.run("find_orders", {"customer": "Apex", "status": "lost"}).content["error"]["type"] == "invalid_arguments"
    everything = tb.run("find_orders", {"customer": "Apex", "status": None}).content
    assert everything["count"] > 5 and len({o["status"] for o in everything["orders"]}) > 1


def test_draft_email_saves_a_draft_and_sends_nothing(tmp_path):
    tb = agent_tools(tmp_path)
    r = tb.run("draft_email", {"to": "meena.patel@apex-industries.example", "subject": "Apology: order MS-10249",
                               "body": "Dear Meena, ..."})
    assert r.ok and r.content["sent"] is False
    saved = (tmp_path / "outbox").glob("*.md").__next__().read_text(encoding="utf-8")
    assert "Status: DRAFT - not sent" in saved and "Subject: Apology: order MS-10249" in saved
    bad = tb.run("draft_email", {"to": "not an address", "subject": "x", "body": "y"})
    assert bad.content["error"]["type"] == "invalid_arguments"


def test_agent_tools_are_added_and_todo_only_on_request(tmp_path):
    assert list(agent_tools(tmp_path).tools)[-2:] == ["find_orders", "draft_email"]
    tb = agent_tools(tmp_path, todo=True)
    r = tb.run("update_todo", {"items": [{"task": "find orders", "status": "done"}, {"task": "check stock", "status": "pending"}]})
    assert "update_todo" in tb.tools and r.content["counts"] == {"pending": 1, "in_progress": 0, "done": 1}


# --- the loop ---------------------------------------------------------------------------------------

def test_loop_runs_dependent_steps_until_the_model_stops_calling_tools(env):
    agent, fake, tb, steps = make_agent(
        env,
        [THINK, use("1", "find_orders", {"customer": "Apex", "status": "delayed"})],
        [use("2", "get_order", {"order_id": "MS-10249"}), use("3", "check_stock", {"sku": "MS-FIT-0546"})],
        [text("All checked. MS-FIT-0546 is back in stock.")])
    run = agent.run("Check Apex's delayed orders")
    assert run.stop_reason == "completed" and run.answer.startswith("All checked")
    assert len(run.steps) == 3 and run.tool_calls == 3 and len(steps) == 3
    third = fake.bodies[2]
    assert len(third["messages"]) == 5 and third["messages"][1]["content"][0] == THINK  # reply kept unchanged
    assert [r["tool_use_id"] for r in third["messages"][4]["content"]] == ["2", "3"]
    assert all(b["tool_choice"] == {"type": "auto"} for b in fake.bodies)


def _stop_report(fake):
    last = fake.bodies[-1]
    return last["tool_choice"], last["messages"][-1]["content"][-1]["text"]


def test_max_steps_stops_and_the_agent_reports_what_it_managed(env):
    agent, fake, _, _ = make_agent(env, [use("1", "check_stock", {"sku": "MS-VLV-0200"})],
                                   [use("2", "check_stock", {"sku": "MS-FIT-0215"})],
                                   [text("Checked 2 of 200 SKUs; 198 left.")], budget=Budget(max_steps=2))
    run = agent.run("check every SKU")
    choice, note = _stop_report(fake)
    assert run.stop_reason == "max_steps" and run.answer == "Checked 2 of 200 SKUs; 198 left."
    assert choice == {"type": "none"} and note.startswith("STOP: the max steps limit has been reached (2 of 2 steps used)")
    assert len(fake.bodies) == 3 and run.steps[-1].text == "(final report, tools off)"


def test_cost_and_token_budgets_stop_the_run(env):
    # each fake call reports 1,000 tokens in + 100 out = $0.003 at the default prices
    agent, _, _, _ = make_agent(env, [use("1", "check_stock", {"sku": "MS-VLV-0200"})], [text("report")],
                                budget=Budget(max_cost=0.002))
    assert agent.run("t").stop_reason == "max_cost"
    agent, _, _, _ = make_agent(env, [use("1", "check_stock", {"sku": "MS-VLV-0200"})], [text("report")],
                                budget=Budget(max_tokens=1000))
    assert agent.run("t").stop_reason == "max_tokens"


def test_budget_stops_before_a_step_that_would_overshoot_it(env):
    # step 1 costs $0.003; a 6,000-character tool result makes step 2 project to about $0.008 -> over $0.009
    big = {"expression": " + ".join(["1"] * 2900)}
    agent, fake, _, _ = make_agent(env, [use("1", "calculate", big)], [text("partial report")],
                                   budget=Budget(max_cost=0.009))
    run = agent.run("t")
    _, note = _stop_report(fake)
    assert run.stop_reason == "max_cost" and len(fake.bodies) == 2  # step 1, then straight to the report
    assert "the next step" in note and "would exceed it" in note


def test_wall_clock_timeout_stops_the_run(env):
    times = iter([0, 0, 400, 400, 400])
    agent, _, _, _ = make_agent(env, [use("1", "check_stock", {"sku": "MS-VLV-0200"})], [text("report")],
                                budget=Budget(timeout_seconds=300), clock=lambda: next(times))
    run = agent.run("t")
    assert run.stop_reason == "timeout" and run.answer == "report"


def test_repeated_identical_call_is_not_rerun_then_stops_the_run(env, monkeypatch):
    same = {"sku": "MS-VLV-0200"}
    agent, fake, tb, _ = make_agent(env, [use("1", "check_stock", same)], [use("2", "check_stock", same)],
                                    [use("3", "check_stock", same)], [text("I kept repeating myself.")])
    runs = []
    original = tb.run
    monkeypatch.setattr(tb, "run", lambda *a: runs.append(a) or original(*a))
    run = agent.run("t")
    assert len(runs) == 1  # executed once, never re-run
    second = json.loads(fake.bodies[2]["messages"][-1]["content"][0]["content"])
    assert "not run again" in second["warning"] and second["previous_result"]["sku"] == "MS-VLV-0200"
    assert run.stop_reason == "repeated_call" and [c.repeated for s in run.steps for c in s.calls] == [False, True, True]


def test_trace_file_and_readable_step_lines(env):
    agent, _, _, steps = make_agent(env, [use("1", "get_order", {"order_id": "MS-99999"})], [text("Not found.")])
    run = agent.run("Where is MS-99999?")
    lines = (env / "runs").glob("agent-*.jsonl").__next__().read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0])["task"] == "Where is MS-99999?" and json.loads(lines[-1])["stop_reason"] == "completed"
    assert run.trace_path and len(lines) == 2 + len(run.steps)
    first = format_step(steps[0])
    assert first.startswith("step  1 | in 1,000 out 100 |") and 'get_order({"order_id": "MS-99999"}) -> ERROR not_found' in first


def test_todo_mode_asks_the_agent_to_plan_first(env):
    agent, fake, _, _ = make_agent(env, [text("done")], todo=True)
    agent.run("t")
    assert "FIRST call is update_todo" in fake.bodies[0]["system"]
    assert "update_todo" in [t["name"] for t in fake.bodies[0]["tools"]]


# --- Break-it: a third-party capability (carrier tracking) -------------------------------------------

def test_track_shipment_through_the_carrier_glue(tmp_path):
    from desk.carriers import MockSwiftLineServer, SwiftLineClient
    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    server = MockSwiftLineServer(root / "data/orders.db")
    tb = toolbox(tmp_path).add_agent_tools(outbox=tmp_path / "o", carrier=SwiftLineClient(server, "test-key"))
    r = tb.run("track_shipment", {"tracking_no": "swi136984869"})
    assert r.ok and r.content["status"] == "delivered" and r.content["events"][-1]["location"] == "Consignee"
    assert tb.run("track_shipment", {"tracking_no": "NOR123"}).content["error"]["type"] == "unsupported_carrier"
    assert tb.run("track_shipment", {"tracking_no": "SWI000000000"}).content["error"]["type"] == "not_found"
    bad_key = toolbox(tmp_path).add_agent_tools(outbox=tmp_path / "o", carrier=SwiftLineClient(server, "wrong"))
    assert bad_key.run("track_shipment", {"tracking_no": "SWI136984869"}).content["error"]["type"] == "unavailable"


# --- the command -------------------------------------------------------------------------------------

def test_agent_command_prints_trace_and_summary(env, capsys):
    fake = FakeBedrock([use("1", "draft_email", {"to": "a@b.example", "subject": "Hi", "body": "Hello"})],
                       [text("Drafted one email.")])
    code = main(["agent", "Draft a hello email", "--outbox", "box", "--local-tools", "--no-harness"], sleep=lambda s: None,
                llm_factory=lambda s, fault: BedrockLLM(s, client=fake, fault=fault), toolbox_factory=lambda: toolbox(env))
    captured = capsys.readouterr()
    assert code == 0 and "Drafted one email." in captured.out
    assert "stopped: completed | steps: 2 | tool calls: 1 | drafts saved: 1" in captured.out
    assert "draft_email(" in captured.err and list((env / "box").glob("*.md"))
