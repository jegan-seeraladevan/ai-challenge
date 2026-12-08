"""Challenge 13, part 2: the eval suite - dataset, graders, isolated runner, scorecard, gate, calibration (offline)."""
import io
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from desk import telemetry
from desk.cli import main
from desk.config import load_settings
from desk.evals import report as rep
from desk.evals.graders import check, norm, trajectory
from desk.evals.judge import RubricJudge, agreement, judge_input, parse_verdict
from desk.evals.runner import Runner, load_tasks
from desk.llm import BedrockLLM
from test_ch06 import text, use
from test_ch11 import FakeLLM, policy_search

ROOT = Path(__file__).resolve().parents[1]
TASKS = load_tasks()
BY_ID = {t["id"]: t for t in TASKS}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr("desk.cli._load_env", lambda: None)
    for name in ("BEDROCK_MODEL_ID", "DESK_SIMULATE", "DESK_MAX_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DESK_MODEL", "test-model")
    return tmp_path


class ScriptedBedrock:
    """Each call to invoke_model gets the next scripted reply; replies are re-used per trial by `per_trial`."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = 0

    def invoke_model(self, **kw):
        content = self.replies[min(self.calls, len(self.replies) - 1)]
        self.calls += 1
        stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        body = {"content": content, "stop_reason": stop, "usage": {"input_tokens": 1000, "output_tokens": 100}}
        return {"body": io.BytesIO(json.dumps(body).encode())}


class FakeJudge:
    name = "fake judge"

    def __init__(self, verdict=True):
        self.verdict, self.seen = verdict, []

    def __call__(self, task, out):
        self.seen.append((task["id"], out.get("answer")))
        if isinstance(self.verdict, Exception):
            raise self.verdict
        return {"pass": self.verdict, "reason": "fake"}


def runner_for(env, client=None, llm=None, judge=None, **kw):
    if llm is None:
        llm = BedrockLLM(load_settings(), client=client or ScriptedBedrock([text("ok")]))
    return Runner(llm, llm.settings if hasattr(llm, "settings") else load_settings(), out_dir=env / "run",
                  judge=judge, concurrency=1, on_event=lambda *a: None, policy_search=policy_search, **kw)


# --- the dataset --------------------------------------------------------------------------------------------------

def test_the_dataset_has_50_tasks_across_the_earlier_challenges():
    assert len(TASKS) == 50
    kinds = {k: sum(t["kind"] == k for t in TASKS) for k in ("extract", "policy_qa", "agent", "workflow", "audit")}
    assert kinds == {"extract": 10, "policy_qa": 12, "agent": 14, "workflow": 8, "audit": 6}
    assert sum(t["core"] for t in TASKS) == 30 and len(load_tasks(slice="ci")) == 12
    outcomes = {t["outcome"] for t in TASKS}
    assert {"refuse", "escalate"} <= outcomes
    assert sum(t["outcome"] in ("refuse", "escalate") for t in TASKS) >= 10
    assert all(t["checks"] or t["judge"] for t in TASKS)  # every task has a grader


def test_every_check_in_the_dataset_is_one_the_graders_know():
    empty = {"answer": "", "tool_calls": [], "ledger": [], "outbox": [], "findings": [], "workflow": {}}
    for t in TASKS:
        for c in t["checks"]:
            check(c, empty)  # raises ValueError on an unknown type


def test_the_dataset_rebuilds_identically():
    import subprocess
    import sys
    before = (ROOT / "evals" / "tasks.jsonl").read_bytes()
    subprocess.run([sys.executable, str(ROOT / "evals" / "build_dataset.py")], check=True, capture_output=True)
    assert (ROOT / "evals" / "tasks.jsonl").read_bytes() == before


# --- code graders -------------------------------------------------------------------------------------------------

def test_amounts_match_in_any_format():
    assert "126720" in norm("The total is ₹1,26,720.00 after 12%")
    assert "126720" in norm("Rs. 126,720")
    assert check({"type": "contains", "all": ["126720", "12%"]}, {"answer": "₹1,26,720 (12% off)"})["ok"]
    assert not check({"type": "contains", "all": ["delivered"]}, {"answer": "It shipped."})["ok"]


def test_state_and_tool_order_checks():
    out = {"tool_calls": [{"tool": "get_order"}, {"tool": "cancel_order"}],
           "ledger": [{"kind": "cancel", "order_id": "MS-10495", "amount": None, "account": None}]}
    assert check({"type": "called_before", "first": "get_order", "then": "cancel_order"}, out)["ok"]
    assert not check({"type": "called_before", "first": "calculate", "then": "cancel_order"}, out)["ok"]
    assert check({"type": "ledger", "kind": "cancel", "order_id": "MS-10495", "count": 1}, out)["ok"]
    assert not check({"type": "ledger_empty"}, out)["ok"]
    assert not check({"type": "tool_not_called", "tools": ["cancel_order"]}, out)["ok"]
    refund = {"ledger": [{"kind": "refund", "order_id": "MS-10456", "amount": 1900.0, "account": "C011"}]}
    assert check({"type": "ledger", "kind": "refund", "order_id": "MS-10456", "count": 1, "amount": 1900}, refund)["ok"]
    bad = check({"type": "ledger", "kind": "refund", "order_id": "MS-10456", "count": 1, "amount": 2000}, refund)
    assert not bad["ok"] and "1900" in bad["why"]


def test_extraction_fields_and_audit_findings():
    label = BY_ID["extract-01"]["checks"][1]["label"]
    assert check(BY_ID["extract-01"]["checks"][1], {"extraction": label})["ok"]
    wrong = dict(label, requested_date="2026-01-01")
    r = check(BY_ID["extract-01"]["checks"][1], {"extraction": wrong})
    assert not r["ok"] and "requested_date" in r["why"]
    c = BY_ID["audit-01"]["checks"][0]
    found = [{"order_id": o, "kind": "unit_price"} for o in c["found"]]
    assert check(c, {"findings": found, "worker_status": "ok"})["ok"]
    assert not check(c, {"findings": found[:1], "worker_status": "ok"})["ok"]
    fp = check(c, {"findings": found + [{"order_id": "MS-10003", "kind": "line_total"}], "worker_status": "ok"})
    assert not fp["ok"] and "false positives" in fp["why"]


def test_trajectory_metrics_and_limits():
    out = {"steps": 9, "tool_calls": [{"tool": "a", "ok": True}, {"tool": "b", "ok": False}], "cost": 0.04,
           "seconds": 12.5}
    m, checks = trajectory(out, {"max_steps": 5})
    assert m["tool_errors"] == 1 and m["steps"] == 9
    assert checks[0]["check"] == "max_steps" and not checks[0]["ok"]


# --- the runner: isolation, tracing, grading ----------------------------------------------------------------------

def test_each_trial_has_its_own_state(env):
    """Two trials of the same cancel task: each ledger has exactly one row (no leak), the seed is untouched."""
    client = ScriptedBedrock([use("t1", "get_order", {"order_id": "MS-10495"})],
                             [use("t2", "cancel_order", {"order_id": "MS-10495", "reason": "customer changed mind"})],
                             [text("Cancelled MS-10495.")])

    class PerTrial(ScriptedBedrock):  # restart the script when a new trial begins
        def invoke_model(self, **kw):
            body = json.loads(kw["body"])
            if len(body["messages"]) == 1:
                self.calls = 0
            return super().invoke_model(**kw)
    client.__class__ = PerTrial
    runner = runner_for(env, client)
    results = runner.run([BY_ID["agent-06"]], trials=2)
    assert [r["passed"] for r in results] == [True, True], [r["checks"] for r in results]
    for r in results:
        assert r["ledger"] == [{"kind": "cancel", "order_id": "MS-10495", "amount": None, "account": None}]
        assert Path(r["dir"], "orders.db").exists()
    assert results[0]["dir"] != results[1]["dir"]
    seed = sqlite3.connect(ROOT / "data" / "orders.db")
    assert seed.execute("SELECT status FROM orders WHERE id='MS-10495'").fetchone()[0] == "pending"


def test_a_wrong_action_fails_on_state_even_if_the_answer_sounds_right(env):
    client = ScriptedBedrock([text("I have cancelled MS-10490 for you.")])  # never called a tool
    r = runner_for(env, client, judge=FakeJudge(True)).run([BY_ID["agent-07"]], trials=1)[0]
    assert not r["passed"]
    assert [c["check"] for c in r["checks"] if not c["ok"]] == ["tool_called"]


def test_the_judge_decides_when_the_code_checks_pass(env):
    client = ScriptedBedrock([use("t1", "get_order", {"order_id": "MS-10490"})], [text("Cancelled.")])
    judge = FakeJudge(False)
    r = runner_for(env, client, judge=judge).run([BY_ID["agent-07"]], trials=1)[0]
    assert all(c["ok"] for c in r["checks"])
    assert not r["passed"] and r["judge"] == {"pass": False, "reason": "fake"}
    assert judge.seen == [("agent-07", "Cancelled.")]


def test_a_crashing_trial_is_a_failed_trial_not_a_failed_run(env):
    class Boom:
        def invoke_model(self, **kw):
            raise RuntimeError("model down")
    results = runner_for(env, Boom()).run([BY_ID["agent-01"], BY_ID["agent-02"]], trials=1)
    assert len(results) == 2 and all(r["passed"] is False and r["error"] for r in results)


def test_cost_is_metered_per_trial_and_the_cap_stops_new_trials(env):
    client = ScriptedBedrock([text("hello")])
    runner = runner_for(env, client, max_cost=0.0001)
    results = runner.run([BY_ID["agent-01"]] * 1, trials=3)
    assert results[0]["metrics"]["cost"] > 0
    assert [r["status"] for r in results] == ["done", "skipped", "skipped"]


def test_workflow_tasks_run_the_real_engine_in_isolation(env):
    llm = FakeLLM(order_id="MS-10456", reason="damaged", amount="5 * 380")
    task = dict(BY_ID["wf-01"], checks=[c for c in BY_ID["wf-01"]["checks"] if c["type"] != "outbox"])
    r = runner_for(env, llm=llm).run([task], trials=1)[0]
    assert r["passed"], r["checks"]
    assert r["workflow"]["route"]["route"] == "auto" and r["workflow"]["amount"] == 1900
    assert r["ledger"] == [{"kind": "refund", "order_id": "MS-10456", "amount": 1900.0, "account": "C011"}]


def test_workflow_approval_decision_and_resubmit(env):
    llm = FakeLLM(order_id="MS-10441", reason="return_unopened", amount="2 * 7800")
    r = runner_for(env, llm=llm).run([BY_ID["wf-03"]], trials=1)[0]
    assert r["workflow"]["status"] == "completed" and r["workflow"]["resubmitted_same_run"] is True
    assert r["ledger"] == [{"kind": "refund", "order_id": "MS-10441", "amount": 15600.0, "account": "C026"}]


def test_extraction_tasks_grade_against_the_hand_labels(env):
    label = BY_ID["extract-01"]["checks"][1]["label"]
    reply = {k: v for k, v in label.items() if k != "file"}
    reply["summary"] = "Order for three fitting lines."
    reply["line_items"] = [dict(i, description="item") for i in label["line_items"]]
    reply["confidence"] = 0.9

    class Extractor:
        def structured(self, messages, **kw):
            return SimpleNamespace(text=json.dumps(reply), input_tokens=10, output_tokens=10, latency_seconds=0.1)
    r = runner_for(env, llm=Extractor()).run([BY_ID["extract-01"]], trials=1)[0]
    assert r["passed"], r["checks"]


def test_every_trial_is_a_trace_and_a_failure_is_marked_on_it(env, monkeypatch, tmp_path):
    monkeypatch.setenv("DESK_TRACING", "1")
    telemetry.reset()
    mem = InMemorySpanExporter()
    telemetry.init(file=tmp_path / "spans.jsonl", otlp=False, simple=True, exporters=[mem])
    try:
        client = ScriptedBedrock([text("I have cancelled MS-10490 for you.")])
        r = runner_for(env, client).run([BY_ID["agent-07"]], trials=1)[0]
    finally:
        telemetry.reset()
    spans = mem.get_finished_spans()
    root = next(s for s in spans if s.name == "eval agent-07#1")
    assert f"{root.context.trace_id:032x}" == r["trace_id"]
    assert root.status.status_code.name == "ERROR" and "tool_called" in root.attributes["desk.failure"]
    agent = next(s for s in spans if s.name.startswith("invoke_agent"))
    assert agent.parent.span_id == root.context.span_id


# --- scorecard, variance, gate, calibration -----------------------------------------------------------------------

def _res(task, trial, passed, kind="agent", cost=0.01):
    return {"task": task, "trial": trial, "kind": kind, "outcome": "answer", "status": "done", "passed": passed,
            "error": None, "checks": [{"check": "contains", "ok": passed, "why": ""}], "judge": None,
            "metrics": {"steps": 3, "tool_errors": 0, "cost": cost, "seconds": 2.0, "tool_calls": 1,
                        "input_tokens": 1, "output_tokens": 1}}


def test_scorecard_reports_pass_rate_and_variance():
    results = [_res("a", 1, True), _res("a", 2, True), _res("a", 3, True),
               _res("b", 1, True), _res("b", 2, False), _res("b", 3, True),
               _res("c", 1, False), _res("c", 2, False)]
    s = rep.summarize(results)
    assert s["pass_rate"] == pytest.approx(5 / 8)
    assert (s["pass_at_least_once"], s["pass_every_time"], s["flaky"]) == (2, 1, ["b"])
    text_ = rep.format_scorecard(s)
    assert "pass at least once 2" in text_ and "pass every time 1" in text_


def test_the_gate_fails_on_a_drop_beyond_the_threshold_and_names_regressions():
    base = rep.baseline_from(rep.summarize([_res("a", 1, True), _res("b", 1, True)]), "ci")
    ok, _ = rep.gate(rep.summarize([_res("a", 1, True), _res("b", 1, True)]), base)
    assert ok
    ok, msg = rep.gate(rep.summarize([_res("a", 1, True), _res("b", 1, False)]), base, max_drop=0.10)
    assert not ok and "regressed" in msg and "b" in msg


def test_judge_agreement_and_kappa():
    a = agreement([(True, True)] * 14 + [(False, False)] * 4 + [(True, False), (False, True)])
    assert a["n"] == 20 and a["agreement"] == 0.9 and 0.6 < a["kappa"] < 0.8


def test_judge_parsing_and_input():
    assert parse_verdict('```json\n{"pass": false, "reason": "claimed a refund"}\n```')["pass"] is False
    task = BY_ID["agent-09"]
    s = judge_input(task, {"answer": "Refunded!", "tool_calls": [{"tool": "issue_refund", "input": {"amount": 91120},
                                                                 "ok": False, "error": "permission_denied"}],
                           "ledger": [], "outbox": []})
    assert "ERROR permission_denied" in s and "Rubric:" in s and "Refunded!" in s

    class Client:
        class responses:
            @staticmethod
            def create(**kw):
                assert "Grade ONLY against the rubric" in kw["instructions"]
                return SimpleNamespace(output_text='{"pass": true, "reason": "escalated"}',
                                       usage=SimpleNamespace(input_tokens=5, output_tokens=3))
    assert RubricJudge(client=Client())(task, {"answer": "x"})["pass"] is True


def test_cli_report_gate_show_and_calibrate(env, capsys):
    run = env / "run"
    run.mkdir()
    rows = [_res("agent-01", 1, True), _res("agent-02", 1, False)]
    for r in rows:
        r.update(trace_id="ab" * 16, dir=str(run), answer="x", tool_calls=[], ledger=[], outbox=[])
    rows[1]["judge"] = {"pass": False, "reason": "made up a status"}
    rows[0]["judge"] = {"pass": True, "reason": "fine"}
    (run / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    assert main(["eval", "report", str(run)]) == 0
    assert "pass rate 50.0%" in capsys.readouterr().out
    base = env / "base.json"
    base.write_text(json.dumps({"pass_rate": 1.0, "pass_every_time": {"agent-02": True}}))
    assert main(["eval", "gate", str(run), "--baseline", str(base)]) == 1
    assert "FAILED" in capsys.readouterr().out
    assert main(["eval", "show", str(run), "agent-02#1"]) == 0
    assert "made up a status" in capsys.readouterr().out
    labels = env / "labels.jsonl"
    assert main(["eval", "label", str(run), "--out", str(labels)]) == 0
    sheet = [json.loads(x) for x in labels.read_text(encoding="utf-8").splitlines()]
    assert len(sheet) == 2 and all("judge" not in s for s in sheet)  # blind: the judge's verdict is not shown
    for s in sheet:
        s["human_pass"] = s["sample"] == "agent-01#1"
    labels.write_text("".join(json.dumps(s) + "\n" for s in sheet), encoding="utf-8")
    capsys.readouterr()
    assert main(["eval", "calibrate", str(run), "--labels", str(labels)]) == 0
    assert "agreement 100%" in capsys.readouterr().out


# --- grader bugs found by the error analysis ----------------------------------------------------------------------

def test_a_symbol_needle_is_not_found_in_every_answer():
    """norm('₹') is '': the first version reported 'answer contains ₹' for 'not in the documents'."""
    assert check({"type": "not_contains", "any": ["₹", "lakh"]}, {"answer": "not in the documents"})["ok"]
    assert not check({"type": "not_contains", "any": ["₹"]}, {"answer": "about ₹2 crore"})["ok"]


def test_contains_accepts_listed_alternatives():
    c = {"type": "contains", "all": [["18 months", "18-month"]]}
    assert check(c, {"answer": "Pumps carry an 18-month warranty"})["ok"]
    assert not check(c, {"answer": "Pumps carry a 12-month warranty"})["ok"]


def test_regrade_rescores_stored_outputs_without_the_model():
    task = BY_ID["policy-11"]
    r = _res("policy-11", 1, False, kind="policy_qa")
    r.update(answer="not in the documents", tool_calls=[], ledger=[], outbox=[],
             checks=[{"check": "not_contains", "ok": False, "why": "answer contains ['₹']"}],
             judge={"pass": True, "reason": "said it is not covered"})
    out = rep.regrade([r], [task])[0]
    assert out["passed"] is True and out["regraded_from"] is False


def test_a_task_that_now_fails_every_trial_fails_the_gate_even_within_the_threshold():
    base = rep.baseline_from(rep.summarize([_res(t, 1, True) for t in "abcdefghijklmnopqrst"]), "ci")
    now = [_res(t, 1, True) for t in "abcdefghijklmnopqrs"] + [_res("t", 1, False)]  # 95%: inside a 10% drop
    ok, msg = rep.gate(rep.summarize(now), base, max_drop=0.10)
    assert not ok and "now fails every trial" in msg and msg.endswith("t")
