"""Challenge 11: the durable workflow engine and the refund workflow (offline: a fake model, real orders.db)."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from desk import prompts as P
from desk.ledger import Ledger
from desk.rag import Hit
from desk.tools import ToolBox
from desk.workflow.cli import format_timeline, make_app
from desk.workflow.engine import DecisionError, Engine
from desk.workflow.refund import REGISTRY, Services, rupees


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 7, 10, 0, 0)

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


class Died(BaseException):
    """Stands in for the process being killed (not caught by the engine)."""


class FakeLLM:
    """Answers by system prompt. `amount` is the expression the amount step returns; drafts can be made bad."""

    def __init__(self, order_id="MS-10374", reason="damaged", requested=None, amount="2 * 550",
                 eligible=True, bad_drafts=0, intent="refund"):
        self.order_id, self.reason, self.requested, self.amount = order_id, reason, requested, amount
        self.eligible, self.bad_drafts, self.intent = eligible, bad_drafts, intent
        self.calls = []

    def structured(self, messages, *, system, schema, **kw):
        user = messages[0]["content"]
        name = {P.WF_CLASSIFY_PROMPT: "classify", P.WF_POLICY_PROMPT: "policy", P.WF_AMOUNT_PROMPT: "amount",
                P.WF_DRAFT_PROMPT: "draft", P.WF_CRITIQUE_PROMPT: "critique"}.get(system, "custom")
        self.calls.append(name)
        if name == "classify" or (name == "custom" and "classify" in system.lower()):
            out = {"intent": self.intent, "order_id": self.order_id, "reason": self.reason,
                   "reason_detail": "two units arrived cracked", "items": "2 units", "requested_amount": self.requested}
        elif name == "policy":
            out = {"eligible": self.eligible, "rule": "Damaged goods reported within 7 days are refunded in full.",
                   "refund_basis": "the damaged units at their line price", "citations": ["damaged#1"]}
        elif name == "amount":
            out = {"expression": self.amount, "explanation": "damaged units at unit price"}
        elif name in ("draft", "custom"):
            facts = json.loads(user)["facts"]
            n = sum(1 for c in self.calls if c in ("draft", "custom"))
            amount = facts["amount"] or ""
            if n <= self.bad_drafts:
                amount = "[Amount]"
            body = (f"Dear customer, about order {facts['order_id']}: "
                    + (f"we refunded {amount} to your original payment method within 7 business days."
                       if facts["outcome"] == "paid" else f"we cannot refund this request. {facts['declined_because']}")
                    + "\nCustomer Operations, Meridian Supply Co.")
            out = {"subject": f"Your refund request for {facts['order_id']}", "body": body}
        else:  # critique: the model reviewer agrees with the deterministic checks here
            out = {"ok": True, "problems": []}
        return SimpleNamespace(text=json.dumps(out), input_tokens=100, output_tokens=20)


def policy_search(query):
    return [Hit(id="damaged#1", source="damaged.md", text="Damaged goods are refunded in full.", score=1.0)]


@pytest.fixture
def env(tmp_path):
    clock = Clock()
    sleeps = []
    engine = Engine(tmp_path / "wf.db", clock=clock, sleep=sleeps.append, worker="w1")
    ledger = Ledger(tmp_path / "ledger.db")
    toolbox = ToolBox(policy_search=policy_search, log_path=None, today=datetime(2026, 12, 7).date())

    def services(llm, crash=None):
        return Services(llm=llm, toolbox=toolbox, ledger=ledger, outbox=str(tmp_path / "outbox"), crash=crash)
    return SimpleNamespace(engine=engine, ledger=ledger, services=services, clock=clock, sleeps=sleeps,
                           tmp=tmp_path, toolbox=toolbox)


def run_once(env, llm, message="refund please", key=None, engine=None, crash=None):
    engine = engine or env.engine
    run_id, _ = engine.submit("refund", {"message": message}, request_key=key)
    engine.claim(run_id)
    return run_id, engine.execute(run_id, REGISTRY, env.services(llm, crash))


def step_names(engine, run_id):
    return [e["step"] for e in engine.timeline(run_id) if e["kind"] == "step_completed"]


# --- the engine ----------------------------------------------------------------------------------------

def test_steps_are_checkpointed_and_not_rerun(env):
    calls = []

    def wf(ctx, s):
        a = ctx.step("a", lambda: calls.append("a") or 1)
        d = ctx.wait_for_approval({"approver": "x"})
        b = ctx.step("b", lambda: calls.append("b") or a + 1)
        return {"b": b, "decision": d["decision"]}
    e = env.engine
    run_id, _ = e.submit("wf", {})
    e.claim()
    assert e.execute(run_id, {"wf": wf}, None) == "waiting"
    e.decide(run_id, "approve", "Asha (manager)")
    assert e.claim() == run_id
    assert e.execute(run_id, {"wf": wf}, None) == "completed"
    assert calls == ["a", "b"]  # "a" ran once although the function ran twice
    assert e.run_row(run_id)["result"] == {"b": 2, "decision": "approve"}


def test_retries_with_exponential_backoff_then_failure(env):
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) < 3:
            raise TimeoutError("model timed out")
        return "ok"

    def wf(ctx, s):
        return {"x": ctx.step("flaky", flaky, retries=3, backoff=1.0),
                "y": ctx.step("broken", lambda: 1 / 0, retries=2, backoff=1.0)}
    e = env.engine
    run_id, _ = e.submit("wf", {})
    e.claim()
    assert e.execute(run_id, {"wf": wf}, None) == "failed"
    assert env.sleeps == [1.0, 2.0, 1.0]
    kinds = [(x["kind"], x["step"]) for x in e.timeline(run_id)]
    assert ("step_retry", "flaky") in kinds and ("step_completed", "flaky") in kinds
    assert ("step_failed", "broken") in kinds
    assert "step broken failed after 2 attempt(s): division by zero" in e.run_row(run_id)["result"]["error"]


def test_same_request_id_gives_the_same_run(env):
    a, created_a = env.engine.submit("refund", {"message": "x"}, request_key="ticket-1")
    b, created_b = env.engine.submit("refund", {"message": "x again"}, request_key="ticket-1")
    assert a == b and created_a and not created_b
    assert len(env.engine.runs()) == 1


def test_an_expired_lease_is_taken_over_by_another_worker(env):
    e = env.engine
    run_id, _ = e.submit("wf", {})
    assert e.claim() == run_id
    other = Engine(env.tmp / "wf.db", clock=env.clock, worker="w2")
    assert other.claim() is None  # the lease is still valid: nobody else may take it
    env.clock.advance(seconds=e.lease_seconds + 1)
    assert other.claim() == run_id
    expired = [x for x in e.timeline(run_id) if x["kind"] == "lease_expired"]
    assert expired and expired[0]["detail"]["previous_worker"] == "w1"


def test_decisions_are_validated_and_final(env):
    def wf(ctx, s):
        return ctx.wait_for_approval({"approver": "Customer Operations Manager", "max_amount": 1000})
    e = env.engine
    run_id, _ = e.submit("wf", {})
    with pytest.raises(DecisionError):
        e.decide(run_id, "approve", "Asha")  # not waiting yet
    e.claim()
    e.execute(run_id, {"wf": wf}, None)
    for bad in [dict(decision="maybe", approver="Asha"), dict(decision="approve", approver=""),
                dict(decision="approve", approver="Asha", amount=1500), dict(decision="reject", approver="Asha", amount=5)]:
        with pytest.raises(DecisionError):
            e.decide(run_id, **bad)
    e.decide(run_id, "approve", "Asha", amount=800)
    with pytest.raises(DecisionError, match="already decided"):
        e.decide(run_id, "reject", "Ravi")
    assert e.run_row(run_id)["status"] == "queued"


def test_unanswered_approvals_escalate_once_after_24_hours(env):
    def wf(ctx, s):
        return ctx.wait_for_approval({"approver": "Customer Operations Manager", "escalate_to": "Finance Director"})
    e = env.engine
    run_id, _ = e.submit("wf", {})
    e.claim()
    e.execute(run_id, {"wf": wf}, None)
    assert e.escalate_overdue(24 * 3600) == []
    env.clock.advance(hours=25)
    assert e.escalate_overdue(24 * 3600) == [run_id]
    assert e.escalate_overdue(24 * 3600) == []
    esc = [x for x in e.timeline(run_id) if x["kind"] == "escalated"][0]
    assert esc["detail"]["to"] == "Finance Director"
    assert e.pending_approvals()[0]["escalated"]


def test_ledger_idempotency_key_never_pays_twice(tmp_path):
    ledger = Ledger(tmp_path / "l.db")
    first = ledger.refund("MS-10374", 1100, "damaged", 3300, idempotency_key="refund:wf-1")
    again = ledger.refund("MS-10374", 1100, "damaged", 3300, idempotency_key="refund:wf-1")
    assert again["duplicate"] and again["ledger_id"] == first["ledger_id"]
    assert len(ledger.actions("refund")) == 1


# --- the refund workflow ---------------------------------------------------------------------------------

AUTO_ORDER = ["classify", "fetch_order", "fraud_check", "policy_check", "compute_amount", "route",
              "execute_refund", "notify_draft_1", "notify_critique_1", "save_email"]


def test_small_refund_is_auto_approved_and_paid_once(env):
    run_id, status = run_once(env, FakeLLM(amount="2 * 550"))
    assert status == "completed"
    names = step_names(env.engine, run_id)
    assert sorted(names[2:4]) == ["fraud_check", "policy_check"]
    assert [n for n in names if n not in ("fraud_check", "policy_check")] == \
        [n for n in AUTO_ORDER if n not in ("fraud_check", "policy_check")]
    result = env.engine.run_row(run_id)["result"]
    assert result["outcome"] == "refunded" and result["amount"] == 1100.0
    assert result["approved_by"].startswith("auto-approved")
    refunds = env.ledger.actions("refund")
    assert len(refunds) == 1 and refunds[0]["idempotency_key"] == f"refund:{run_id}"
    email = (env.tmp / "outbox" / f"refund-{run_id}.md").read_text(encoding="utf-8")
    assert "₹1,100.00" in email and "MS-10374" in email and "NEEDS REVIEW" not in email


def test_fraud_and_policy_checks_run_in_parallel(env):
    run_id, _ = run_once(env, FakeLLM())
    kinds = [(x["kind"], x["step"]) for x in env.engine.timeline(run_id)]
    i = kinds.index(("parallel_started", "fraud_check,policy_check"))
    j = kinds.index(("parallel_completed", "fraud_check,policy_check"))
    inside = {s for k, s in kinds[i:j] if k == "step_started"}
    assert inside == {"fraud_check", "policy_check"}


def test_kill_while_waiting_then_approve_pays_exactly_once(env):
    """Done-when: kill the worker while the run waits, start a new one, approve: one refund."""
    llm = FakeLLM(order_id="MS-10461", amount="22200 * 0.5")  # ₹11,100: needs the manager
    run_id, status = run_once(env, llm, key="ticket-7")
    assert status == "waiting"
    pending = env.engine.pending_approvals()[0]
    assert pending["request"]["approver"] == "Customer Operations Manager"
    assert pending["request"]["amount"] == 11100.0
    del env.engine  # the worker process is gone; only the database is left
    fresh = Engine(env.tmp / "wf.db", clock=env.clock, worker="w2")
    assert fresh.claim() is None  # nothing to do while waiting
    fresh.decide(run_id, "approve", "Asha Rao (Customer Operations Manager)", note="photos checked")
    calls_before = list(llm.calls)
    assert fresh.claim() == run_id
    assert fresh.execute(run_id, REGISTRY, env.services(llm)) == "completed"
    new_calls = llm.calls[len(calls_before):]
    assert "classify" not in new_calls and "policy" not in new_calls and "amount" not in new_calls
    assert [a["amount"] for a in env.ledger.actions("refund")] == [11100.0]
    assert fresh.run_row(run_id)["result"]["approved_by"].startswith("Asha Rao")
    # the same request again does not start a second run, so it cannot pay again
    again, created = fresh.submit("refund", {"message": "refund please"}, request_key="ticket-7")
    assert again == run_id and not created


def test_crash_after_paying_before_the_checkpoint_does_not_pay_twice(env):
    llm = FakeLLM(amount="2 * 550")

    def crash(point):
        if point == "after_payment":
            raise Died()
    run_id, _ = env.engine.submit("refund", {"message": "x"})
    env.engine.claim(run_id)
    with pytest.raises(Died):
        env.engine.execute(run_id, REGISTRY, env.services(llm, crash))
    assert env.engine.run_row(run_id)["status"] == "running"  # nobody recorded the crash
    assert len(env.ledger.actions("refund")) == 1
    env.clock.advance(seconds=env.engine.lease_seconds + 1)
    other = Engine(env.tmp / "wf.db", clock=env.clock, worker="w2")
    assert other.claim() == run_id
    assert other.execute(run_id, REGISTRY, env.services(llm)) == "completed"
    assert len(env.ledger.actions("refund")) == 1  # the ledger saw the same key and returned the first refund
    assert other.run_row(run_id)["result"]["ledger"]["duplicate"] is True


def test_approver_can_edit_the_amount(env):
    run_id, _ = run_once(env, FakeLLM(order_id="MS-10461", amount="22200 * 0.5"))
    with pytest.raises(DecisionError):
        env.engine.decide(run_id, "approve", "Asha", amount=60000)  # above the cap
    env.engine.decide(run_id, "approve", "Asha (Customer Operations Manager)", amount=8000, note="one unit was fine")
    env.engine.claim(run_id)
    env.engine.execute(run_id, REGISTRY, env.services(FakeLLM(order_id="MS-10461")))
    assert [a["amount"] for a in env.ledger.actions("refund")] == [8000.0]
    email = (env.tmp / "outbox" / f"refund-{run_id}.md").read_text(encoding="utf-8")
    assert "₹8,000.00" in email
    decided = [x for x in env.engine.timeline(run_id) if x["kind"] == "decision_received"][0]
    assert decided["detail"]["amount"] == 8000


def test_rejected_by_the_approver_pays_nothing_and_says_so(env):
    run_id, _ = run_once(env, FakeLLM(order_id="MS-10461", amount="22200"))
    env.engine.decide(run_id, "reject", "Asha", note="goods were used")
    env.engine.claim(run_id)
    assert env.engine.execute(run_id, REGISTRY, env.services(FakeLLM(order_id="MS-10461"))) == "rejected"
    assert env.ledger.actions("refund") == []
    email = (env.tmp / "outbox" / f"refund-{run_id}.md").read_text(encoding="utf-8")
    assert "cannot refund" in email and "goods were used" in email


def test_large_refund_goes_to_the_finance_director(env):
    run_id, status = run_once(env, FakeLLM(order_id="MS-10426", amount="99538.5"))
    assert status == "waiting"
    req = env.engine.approval(run_id)["request"]
    assert req["approver"] == "Finance Director" and req["escalate_to"] == "Managing Director"


def test_ineligible_or_not_a_refund_is_rejected(env):
    run_id, status = run_once(env, FakeLLM(eligible=False))
    assert status == "rejected" and env.ledger.actions("refund") == []
    assert "not eligible" in env.engine.run_row(run_id)["result"]["why"]
    run_id, status = run_once(env, FakeLLM(intent="other"), message="where is my order?")
    assert status == "rejected"
    assert env.engine.run_row(run_id)["result"]["outcome"] == "not_a_refund_request"
    run_id, status = run_once(env, FakeLLM(order_id="MS-99999"))
    assert env.engine.run_row(run_id)["result"]["outcome"] == "order_not_found"


def test_fraud_signals_route_or_reject(env):
    env.ledger.refund("MS-10374", 3300, "earlier", 3300)  # already fully refunded
    run_id, status = run_once(env, FakeLLM())
    assert status == "rejected" and "fully refunded" in env.engine.run_row(run_id)["result"]["why"]
    # a second, separate request for the same small order goes to a person instead of auto-approval
    run_a, _ = run_once(env, FakeLLM(order_id="MS-10267", amount="100"), key="a")
    run_b, status = run_once(env, FakeLLM(order_id="MS-10267", amount="100"), key="b")
    assert status == "waiting"
    assert "other refund requests" in env.engine.approval(run_b)["request"]["why"]


def test_amount_is_capped_by_code_not_by_the_model(env):
    run_id, _ = run_once(env, FakeLLM(amount="3300 * 10"))  # the model over-computes
    assert env.engine.steps(run_id)[4]["output"]["amount"] == 3300.0  # capped at the order total
    run_id2, _ = run_once(env, FakeLLM(order_id="MS-10276", amount="3090", requested=500.0))
    assert env.engine.run_row(run_id2)["result"]["amount"] == 500.0  # never more than the customer asked


def test_evaluator_optimiser_revises_then_stops_after_two_revisions(env):
    run_id, _ = run_once(env, FakeLLM(bad_drafts=1))
    names = step_names(env.engine, run_id)
    assert names[-5:] == ["notify_draft_1", "notify_critique_1", "notify_draft_2", "notify_critique_2", "save_email"]
    crit = env.engine.steps(run_id)
    first = next(s for s in crit if s["name"] == "notify_critique_1")["output"]
    assert not first["ok"] and any("placeholder" in p for p in first["problems"])
    assert env.engine.run_row(run_id)["result"]["email_passed_review"]

    run_id, _ = run_once(env, FakeLLM(order_id="MS-10276", bad_drafts=9))
    names = step_names(env.engine, run_id)
    assert names.count("save_email") == 1 and "notify_draft_3" in names and "notify_draft_4" not in names
    email = (env.tmp / "outbox" / f"refund-{run_id}.md").read_text(encoding="utf-8")
    assert "NEEDS REVIEW" in email


def test_ten_runs_take_the_same_step_order(env):
    orders = {tuple(x for x in step_names(env.engine, run_once(env, FakeLLM(order_id=o, amount="100"))[0])
                    if x not in ("fraud_check", "policy_check"))
              for o in ["MS-10374", "MS-10267", "MS-10276", "MS-10461", "MS-10430", "MS-10441", "MS-10426",
                        "MS-10427", "MS-10433", "MS-10409"]}
    assert len(orders) == 1


def test_timeline_prints_every_transition(env):
    run_id, _ = run_once(env, FakeLLM(order_id="MS-10461", amount="11100"))
    env.engine.decide(run_id, "approve", "Asha")
    env.engine.claim(run_id)
    env.engine.execute(run_id, REGISTRY, env.services(FakeLLM(order_id="MS-10461")))
    text = format_timeline(env.engine, run_id)
    for needle in ["queued -> running", "waiting_for_approval approval", "running -> waiting",
                   "decision_received approval", "waiting -> queued", "effect_executed execute_refund",
                   "running -> completed"]:
        assert needle in text, needle


def test_replay_from_a_checkpoint_with_a_changed_prompt_never_pays_again(env, tmp_path):
    llm = FakeLLM()
    run_id, _ = run_once(env, llm)
    n_classify = llm.calls.count("classify")
    new_id = env.engine.replay(run_id, "notify_draft_1", {"notify_draft": "Write it as a haiku."})
    env.engine.claim(new_id)
    assert env.engine.execute(new_id, REGISTRY, env.services(llm)) == "completed"
    assert llm.calls.count("classify") == n_classify  # kept from the checkpoint
    assert "custom" in llm.calls  # the changed prompt was used
    assert len(env.ledger.actions("refund")) == 1
    kinds = [(x["kind"], x["step"]) for x in env.engine.timeline(new_id)]
    assert ("effect_skipped", "execute_refund") in kinds
    assert (env.tmp / "outbox" / f"refund-{new_id}.md").exists()


def test_web_endpoint_records_decisions(env):
    from starlette.testclient import TestClient
    run_id, _ = run_once(env, FakeLLM(order_id="MS-10461", amount="11100"))
    client = TestClient(make_app(env.engine, token="s3cret"))
    assert client.get("/refunds/pending").json()[0]["run_id"] == run_id
    assert client.post(f"/refunds/{run_id}/decision", json={"decision": "approve", "approver": "A"}).status_code == 401
    auth = {"Authorization": "Bearer s3cret"}
    r = client.post(f"/refunds/{run_id}/decision", json={"decision": "approve", "approver": "A", "amount": 99999},
                    headers=auth)
    assert r.status_code == 409
    r = client.post(f"/refunds/{run_id}/decision",
                    json={"decision": "approve", "approver": "Asha", "amount": 9000}, headers=auth)
    assert r.status_code == 200 and r.json()["status"] == "queued"
    assert client.get(f"/refunds/{run_id}").json()["approval"]["amount"] == 9000
    assert client.get("/refunds/wf-nope").status_code == 404


def test_cli_submit_approve_timeline(env, monkeypatch, capsys):
    from desk.cli import main
    monkeypatch.chdir(env.tmp)
    import shutil
    from pathlib import Path
    repo = Path(__file__).resolve().parents[1]
    (env.tmp / "data").mkdir()
    shutil.copy(repo / "data" / "orders.db", env.tmp / "data" / "orders.db")
    shutil.copy(repo / "data" / "catalog.csv", env.tmp / "data" / "catalog.csv")
    llm = FakeLLM(order_id="MS-10461", amount="11100")
    kw = dict(llm_factory=lambda settings, fault=None: llm,
              toolbox_factory=lambda: ToolBox(policy_search=policy_search, log_path=None))
    assert main(["refund", "submit", "two units cracked on MS-10461", "--request-id", "t1", "--run"], **kw) == 0
    out = capsys.readouterr().out
    run_id = out.split(":")[0].strip()
    assert "waiting for Customer Operations Manager" in out
    assert main(["refund", "submit", "again", "--request-id", "t1"], **kw) == 0
    assert "already submitted" in capsys.readouterr().out
    assert main(["refund", "pending"]) == 0
    assert "₹11,100.00" in capsys.readouterr().out
    assert main(["refund", "approve", run_id, "--by", "Asha", "--amount", "70000"]) == 2
    assert main(["refund", "approve", run_id, "--by", "Asha", "--amount", "10000"]) == 0
    assert main(["refund", "worker", "--once"], **kw) == 0
    assert "completed" in capsys.readouterr().out
    assert main(["refund", "timeline", run_id]) == 0
    assert "running -> completed" in capsys.readouterr().out
    assert [a["amount"] for a in Ledger(".desk/ledger.db").actions("refund")] == [10000.0]


def test_rupee_format():
    assert rupees(6900) == "₹6,900.00" and rupees(1234567.5) == "₹12,34,567.50" and rupees(12) == "₹12.00"


def test_replay_after_an_approval_keeps_the_decision(env):
    llm = FakeLLM(order_id="MS-10461", amount="11100")
    run_id, _ = run_once(env, llm)
    env.engine.decide(run_id, "approve", "Asha (Customer Operations Manager)", amount=9000)
    env.engine.claim(run_id)
    env.engine.execute(run_id, REGISTRY, env.services(llm))
    new_id = env.engine.replay(run_id, "notify_draft_1")
    env.engine.claim(new_id)
    assert env.engine.execute(new_id, REGISTRY, env.services(llm)) == "completed"  # no second wait
    assert env.engine.run_row(new_id)["result"]["amount"] == 9000.0
    assert [a["amount"] for a in env.ledger.actions("refund")] == [9000.0]
    with pytest.raises(KeyError):
        env.engine.replay(run_id, "no_such_step")
