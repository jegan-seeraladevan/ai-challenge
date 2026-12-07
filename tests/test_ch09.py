"""Challenge 9 tests: context engineering and memory. Offline: a scripted fake Bedrock plays the model (with
controllable usage, so compaction and caching can be exercised), the tools run on the repo's real data."""
import io
import json

import pytest

from desk.agent import Agent, Budget, Step, format_step
from desk.cli import main
from desk.config import load_settings
from desk.context import ContextConfig, ContextEngine, summarise
from desk.llm import BedrockLLM
from desk.memory import MemoryError_, MemoryStore, customer_key, never_store_reason
from test_ch06 import TODAY, text, use
from test_ch07 import agent_tools


class Fake:
    """Responses are content lists, or (content, usage) pairs."""

    def __init__(self, *responses):
        self.responses, self.bodies = list(responses), []

    def invoke_model(self, **kwargs):
        self.bodies.append(json.loads(kwargs["body"]))
        r = self.responses.pop(0)
        content, usage = r if isinstance(r, tuple) else (r, {"input_tokens": 1000, "output_tokens": 100})
        stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        return {"body": io.BytesIO(json.dumps({"content": content, "stop_reason": stop, "usage": usage}).encode())}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("desk.cli._load_env", lambda: None)
    for name in ("BEDROCK_MODEL_ID", "DESK_SIMULATE", "DESK_MAX_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DESK_MODEL", "test-model")
    return tmp_path


def make(env, *responses, config=ContextConfig(), memory=True, budget=Budget(max_steps=80), store=None):
    fake = Fake(*responses)
    llm = BedrockLLM(load_settings(), client=fake)
    tb = agent_tools(env)
    events = []
    store = store or (MemoryStore(env / "memory.db") if memory else None)
    engine = ContextEngine(tb, llm, config, memory=store, sleep=lambda s: None,
                           on_event=lambda k, d: events.append((k, d)))
    agent = Agent(llm, tb, llm.settings, budget, today=TODAY, sleep=lambda s: None, trace_dir=env / "runs",
                  context=engine)
    return agent, fake, engine, events


def tool_names(body):
    return [t["name"] for t in body["tools"]]


def results_in(body):
    return [b for m in body["messages"] if isinstance(m["content"], list) for b in m["content"]
            if b.get("type") == "tool_result"]


# --- tools on demand + prompt caching --------------------------------------------------------------

def test_only_meta_tools_are_loaded_until_search_tools_loads_more(env):
    agent, fake, engine, events = make(
        env, [use("1", "search_tools", {"query": "get order details"})],
        [use("2", "get_order", {"order_id": "MS-10422"})], [text("Delivered.")])
    run = agent.run("Where is MS-10422?")
    first, second = tool_names(fake.bodies[0]), tool_names(fake.bodies[1])
    assert first == ["search_tools", "read_result", "read_notes", "write_notes", "recall_memory", "remember",
                     "update_memory"]
    assert "get_order" not in first and "get_order" in second and "draft_email" not in second
    assert run.stop_reason == "completed" and ("load", "get_order") in [(k, d.split(",")[0]) for k, d in events]


def test_all_49_style_definitions_are_not_sent_up_front(env):
    agent, fake, engine, _ = make(env, [text("Hi")], memory=False)
    agent.run("Hi")
    all_defs = json.dumps(agent.toolbox.definitions())
    sent = json.dumps(fake.bodies[0]["tools"])
    assert len(sent) < len(all_defs) / 2


def test_stable_prefix_is_marked_for_prompt_caching(env):
    agent, fake, _, _ = make(env, [use("1", "search_tools", {"query": "order"})], [text("ok")])
    agent.run("x")
    body = fake.bodies[1]
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    marked = [t["name"] for t in body["tools"] if "cache_control" in t]
    assert marked == ["update_memory", body["tools"][-1]["name"]]  # end of meta tools + end of all tools
    last_block = body["messages"][-1]["content"][-1]
    assert last_block["cache_control"] == {"type": "ephemeral"}
    breakpoints = len(marked) + 1 + sum("cache_control" in b for m in body["messages"] for b in m["content"])
    assert breakpoints <= 4  # the API allows at most four


def test_no_cache_flag_sends_no_breakpoints(env):
    agent, fake, _, _ = make(env, [text("ok")], config=ContextConfig(cache=False))
    agent.run("x")
    assert "cache_control" not in json.dumps(fake.bodies[0])


def test_cache_reads_are_priced_at_a_tenth_and_writes_at_one_and_a_quarter(env):
    usage = {"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 9000,
             "cache_creation_input_tokens": 2000}
    agent, fake, _, _ = make(env, ([text("ok")], usage))
    run = agent.run("x")
    assert run.input_tokens == 12_000 and run.cache_read_tokens == 9000 and run.cache_write_tokens == 2000
    expected = (1000 * 2 + 2000 * 2 * 1.25 + 9000 * 2 * 0.1 + 100 * 10) / 1_000_000
    assert run.cost == pytest.approx(expected)
    assert run.cost < (12_000 * 2 + 100 * 10) / 1_000_000  # cheaper than the same tokens uncached


# --- budget meter ----------------------------------------------------------------------------------

def test_every_step_has_a_budget_meter_that_adds_up_to_the_prompt(env):
    agent, fake, _, _ = make(env, [use("1", "search_tools", {"query": "order"})], [text("ok")])
    run = agent.run("x")
    for s in run.steps:
        assert set(s.meter) == {"system", "tools", "history", "tool_results"}
        assert abs(sum(s.meter.values()) - s.input_tokens) <= 4
    assert run.steps[1].meter["tool_results"] > 0
    line = format_step(run.steps[0])
    assert "context: system" in line and "cache read" in line


def test_format_step_without_meter_is_unchanged():
    assert "context:" not in format_step(Step(1, [], 10, 5, 0.1, 0.0, "done"))


# --- tool-result hygiene ---------------------------------------------------------------------------

def test_large_result_is_stored_and_replaced_by_summary_and_handle(env):
    agent, fake, engine, _ = make(
        env, [use("1", "find_orders", {"customer": "Apex", "status": None})],
        [use("2", "read_result", {"handle": "r1", "page": 2})], [text("done")])
    run = agent.run("List Apex orders")
    stub = json.loads(results_in(fake.bodies[1])[0]["content"])
    assert stub["stored_result"]["handle"] == "r1" and stub["stored_result"]["pages"] >= 2
    assert "list of" in stub["summary"]["orders"]
    assert len(results_in(fake.bodies[1])[0]["content"]) < 2500
    stored = engine.workdir / "results" / "r1.json"
    assert stored.exists() and json.loads(stored.read_text(encoding="utf-8"))["count"] > 5
    page = json.loads(results_in(fake.bodies[2])[1]["content"])
    assert page["page"] == 2 and page["text"] and engine.offloaded == 1


def test_read_result_errors_are_structured(env):
    agent, fake, engine, _ = make(env, [use("1", "read_result", {"handle": "r9", "page": 1})], [text("x")])
    agent.run("x")
    r = json.loads(results_in(fake.bodies[1])[0]["content"])
    assert r["error"]["type"] == "not_found"


def test_summarise_keeps_scalars_and_counts_lists():
    s = summarise({"customer": "Apex", "count": 3, "orders": [{"id": "MS-1"}, {"id": "MS-2"}, {"id": "MS-3"}]})
    assert s["customer"] == "Apex" and s["orders"].startswith("list of 3 item(s); first:")


def test_stale_tool_results_are_cleared_in_batches_and_can_be_fetched_again(env):
    ids = [f"MS-{10001 + i}" for i in range(13)]
    steps = [[use(str(i), "get_order", {"order_id": o})] for i, o in enumerate(ids)]
    agent, fake, engine, _ = make(env, *steps, [use("x", "get_order", {"order_id": ids[0]})], [text("done")],
                                  config=ContextConfig(keep_results=4, clear_batch=4, compact_at=10**9))
    run = agent.run("check orders")
    assert engine.cleared > 0
    last = results_in(fake.bodies[-1])
    cleared = [r for r in last if "cleared" in r["content"]]
    assert cleared and "get_order" in cleared[0]["content"]
    assert all("cleared" not in r for r in last)  # the private marker is never sent
    assert not any(c.repeated for s in run.steps for c in s.calls)  # re-fetching a cleared result is allowed


def test_clearing_happens_in_batches_so_the_cached_prefix_survives_between_clean_ups(env):
    steps = [[use(str(i), "get_order", {"order_id": f"MS-{10001 + i}"})] for i in range(12)]
    agent, fake, engine, _ = make(env, *steps, [text("done")],
                                  config=ContextConfig(keep_results=2, clear_batch=3, compact_at=10**9))
    agent.run("check orders")
    stubs = [sum("cleared" in r["content"] for r in results_in(b)) for b in fake.bodies]
    jumps = [b - a for a, b in zip(stubs, stubs[1:]) if b != a]
    assert jumps and all(j >= 3 for j in jumps)  # never one result per step
    unchanged = sum(1 for a, b in zip(stubs, stubs[1:]) if a == b)
    assert unchanged >= len(stubs) // 2  # most steps leave the history prefix as it was


# --- compaction + scratchpad -----------------------------------------------------------------------

SUMMARY = ("## Goal and standing instructions\nWrite the final summary in CAPITAL LETTERS.\n## Done so far\n"
           "MS-10001 to MS-10004 checked.\n## Open items / next step\nMS-10005")


def test_compaction_keeps_the_original_task_verbatim_with_summary_and_notes(env):
    task = "Check MS-10001 to MS-10006 one per step. IMPORTANT: write the final summary in CAPITAL LETTERS."
    big = {"input_tokens": 30_000, "output_tokens": 100}
    responses = [[use("n", "write_notes", {"content": "Goal: CAPITALS at the end. Done: none."})]]
    get = [[use(str(i), "get_order", {"order_id": f"MS-{10001 + i}"})] for i in range(5)]
    responses += [(g, big) for g in get[:3]]
    responses += [[text(SUMMARY)]]  # before step 5: the compaction call
    responses += [(get[3], big), get[4]]  # step 6 is small again: no second compaction
    responses += [[text("ALL DONE.")]]
    agent, fake, engine, events = make(env, *responses, config=ContextConfig(compact_at=20_000, keep_recent_steps=2))
    run = agent.run(task)
    assert engine.compactions == 1 and run.answer == "ALL DONE."
    compact_req = next(b for b in fake.bodies if "tools" not in b)
    assert "compact" in compact_req["system"].lower() and task in compact_req["messages"][0]["content"]
    after = fake.bodies[-1]
    head = after["messages"][0]["content"]
    assert head[0]["text"] == task  # verbatim
    assert "CONTEXT COMPACTED" in head[1]["text"] and SUMMARY in head[1]["text"]
    assert "Goal: CAPITALS at the end." in head[1]["text"]  # notes.md re-injected
    assert len(after["messages"]) == 1 + 8 and after["messages"][1]["role"] == "assistant"  # 2 kept + 2 new steps
    assert "MS-10001" not in json.dumps(after["messages"][1:])  # the summarised turns are gone
    assert run.input_tokens == 4 * 30_000 + 4 * 1000  # the compaction call (1000) is counted in the run
    assert any(k == "compact" for k, _ in events)


def test_scratchpad_is_a_file_in_the_run_folder(env):
    agent, fake, engine, _ = make(env, [use("1", "write_notes", {"content": "# notes\n- step 1"})],
                                  [use("2", "read_notes", {})], [use("3", "read_notes", {})], [text("ok")])
    run = agent.run("x")
    assert engine.notes_path.read_text(encoding="utf-8") == "# notes\n- step 1"
    assert engine.notes_path.parent.name == run.run_id
    assert not any(c.repeated for s in run.steps for c in s.calls)  # reading notes twice is not a loop


# --- long-term memory ------------------------------------------------------------------------------

def test_a_fact_from_yesterdays_session_is_used_today(env):
    store = env / "memory.db"
    fact = "Ship all Apex deliveries by Meridian Fleet (Meena Patel, by phone)"
    day1, _, _, _ = make(env, [use("1", "remember", {"customer": "Apex Industries", "fact": fact, "kind": "preference"})],
                         [text("Noted.")], store=MemoryStore(store))
    day1.run("Meena from Apex says: always Meridian Fleet.")
    # a new process tomorrow: new store object, new engine, new agent
    day2, fake, _, _ = make(env, [use("1", "recall_memory", {"customer": "Apex", "query": "courier for dispatch"})],
                            [text("Booked on Meridian Fleet.")], store=MemoryStore(store))
    run = day2.run("Arrange dispatch for Apex's next order")
    recalled = json.loads(results_in(fake.bodies[1])[0]["content"])
    assert recalled["facts"][0]["fact"] == fact and run.answer == "Booked on Meridian Fleet."
    assert fact not in json.dumps(fake.bodies[0])  # not dumped into the prompt: only fetched when asked


def test_memory_is_per_customer_and_updates_keep_history(tmp_path):
    m = MemoryStore(tmp_path / "m.db")
    a = m.remember("Apex Industries Pvt Ltd", "Prefers Meridian Fleet", "preference")["id"]
    m.remember("Bharat Pumps", "Invoices to accounts@bharat.example", "contact")
    assert [f["fact"] for f in m.recall("apex")] == ["Prefers Meridian Fleet"]
    new = m.update(a, "Prefers SwiftLine Express since Dec 2026")["id"]
    assert [f["fact"] for f in m.recall("Apex Industries")] == ["Prefers SwiftLine Express since Dec 2026"]
    old = next(r for r in m.all(include_inactive=True) if r["id"] == a)
    assert old["active"] == 0 and old["replaced_by"] == new
    m.update(new, forget=True)
    assert m.recall("Apex") == []
    assert m.remember("Apex", "Prefers SwiftLine Express since Dec 2026", "preference")["stored"] is True


@pytest.mark.parametrize("fact", ["Card number 4111 1111 1111 1111 for payments", "Their portal password: hunter2",
                                  "Bank IFSC HDFC0001234, account 50100234567890", "PAN ABCDE1234F",
                                  "OTP is 482913"])
def test_never_store_rule(tmp_path, fact):
    assert never_store_reason(fact)
    with pytest.raises(MemoryError_) as exc:
        MemoryStore(tmp_path / "m.db").remember("Apex", fact, "fact")
    assert exc.value.kind == "never_store"


def test_ordinary_facts_are_allowed():
    for fact in ["Prefers Meridian Fleet", "No Saturday deliveries", "Contact: meena.patel@apex-industries.example",
                 "Usually orders MS-VLV-0200 in lots of 50"]:
        assert never_store_reason(fact) is None
    assert customer_key("Apex Industries Pvt. Ltd.") == "apex industries"


# --- CLI ------------------------------------------------------------------------------------------

def test_cli_agent_uses_context_by_default_and_meter_prints_the_trace(env, capsys):
    fake = Fake([use("1", "search_tools", {"query": "order"})], [text("Done.")])
    code = main(["agent", "Where is MS-10422?", "--local-tools"], sleep=lambda s: None,
                llm_factory=lambda s, fault: BedrockLLM(s, client=fake, fault=fault),
                toolbox_factory=lambda: agent_tools(env))
    out = capsys.readouterr().out
    assert code == 0 and "Context: tools on demand" in out and "compactions: 0" in out
    trace = next((env / "runs").glob("agent-*.jsonl"))
    assert main(["meter", str(trace)]) == 0
    table = capsys.readouterr().out
    assert "system" in table and "search_tools" in table and "2 steps" in table


def test_cli_memory_lists_and_forgets(env, capsys):
    MemoryStore(env / ".desk/memory.db").remember("Apex", "Prefers Meridian Fleet", "preference")
    assert main(["memory"]) == 0 and "Prefers Meridian Fleet" in capsys.readouterr().out
    assert main(["memory", "--forget", "1"]) == 0
    assert main(["memory", "--all"]) == 0 and "(forgotten)" in capsys.readouterr().out
