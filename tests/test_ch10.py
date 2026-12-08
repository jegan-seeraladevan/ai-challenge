"""Challenge 10 tests: the harness. Permissions (modes, argument rules, approvers), hooks (audit log, modify,
block, verify-before-finish), self-verification, skills as folders, the Docker sandbox command, the action ledger,
AGENTS.md, and sessions with resume after a kill. Offline: scripted fake Bedrock, real data, no Docker needed."""
import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from desk.agent import Agent, Budget
from desk.cli import main
from desk.config import load_settings
from desk.context import ContextConfig, ContextEngine
from desk.harness import Harness
from desk.harness.hooks import AuditLog, Hook, NormaliseOrderIds, VerifyBeforeFinish
from desk.harness.permissions import Permissions, PolicyError, StaticApprover, TerminalApprover
from desk.harness.sandbox import DockerSandbox
from desk.harness.session import SessionLog, find_session
from desk.harness.skills import Skills, discover
from desk.harness.verify import check_draft
from desk.ledger import Ledger
from desk.llm import BedrockLLM
from desk.tools import ToolError
from test_ch06 import TODAY, text, toolbox, use

ROOT = Path(__file__).resolve().parents[1]
DB = str(ROOT / "data/orders.db")
POLICY = json.loads((ROOT / "permissions.json").read_text(encoding="utf-8"))


class Killed(BaseException):
    """Stands in for kill -9 in the middle of a run (a BaseException, like SystemExit: nothing may catch it)."""


class Fake:
    def __init__(self, *responses):
        self.responses, self.bodies = list(responses), []

    def invoke_model(self, **kwargs):
        self.bodies.append(json.loads(kwargs["body"]))
        content = self.responses.pop(0)
        if content == "KILL":
            raise Killed()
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


def setup(env, *responses, mode=None, approve=False, hooks=None, context=False, approver=None, skills=None):
    fake = Fake(*responses)
    llm = BedrockLLM(load_settings(), client=fake)
    ledger = Ledger(env / "ledger.db")
    tb = toolbox(env).add_agent_tools(outbox=env / "outbox", ledger=ledger)
    harness = Harness(Permissions(POLICY, mode), approver or StaticApprover(approve),
                      hooks if hooks is not None else [NormaliseOrderIds(), AuditLog(env / "audit.jsonl"),
                                                       VerifyBeforeFinish(DB)],
                      skills=skills or Skills(ROOT / "skills"), sandbox=None, instructions=ROOT / "AGENTS.md",
                      ledger=ledger, db_path=DB)
    wrapped = harness.wrap(tb)
    engine = ContextEngine(wrapped, llm, ContextConfig(tools_on_demand=False, cache=False)) if context else None
    agent = Agent(llm, wrapped, llm.settings, Budget(max_steps=20), today=TODAY, sleep=lambda s: None,
                  trace_dir=env / "runs", harness=harness, context=engine)
    return agent, fake, harness, ledger


def results(body):
    return [json.loads(b["content"]) for m in body["messages"] if isinstance(m["content"], list)
            for b in m["content"] if b.get("type") == "tool_result"]


def audit(env):
    return [json.loads(l) for l in (env / "audit.jsonl").read_text(encoding="utf-8").splitlines()]


# --- permissions ----------------------------------------------------------------------------------

def test_policy_per_tool_with_argument_rules():
    p = Permissions(POLICY)  # ask-on-write, from permissions.json
    assert p.check("get_order", {"order_id": "MS-10422"}).decision == "allow"
    assert p.check("cancel_order", {"order_id": "MS-10483"}).decision == "ask"
    small = p.check("issue_refund", {"order_id": "MS-10249", "amount": 2405})
    manager = p.check("issue_refund", {"order_id": "MS-10249", "amount": 7500})
    big = p.check("issue_refund", {"order_id": "MS-10249", "amount": 10000.01})
    assert small.decision == "ask" and small.approver == "operator"
    assert manager.decision == "ask" and manager.approver == "Customer Operations Manager" and manager.source == "rule"
    assert big.decision == "deny" and "₹10,000" in big.reason
    assert p.check("fetch", {"url": "file:///catalog.csv"}).decision == "deny"
    assert p.check("fetch", {"url": "https://example.com"}).decision == "allow"
    assert p.check("some_new_tool", {}).decision == "ask"  # not in the policy: ask


def test_modes():
    ro, auto = Permissions(POLICY, "read-only"), Permissions(POLICY, "auto")
    assert ro.check("cancel_order", {}).decision == "deny" and ro.check("draft_email", {}).decision == "deny"
    assert ro.check("get_order", {}).decision == "allow"
    assert auto.check("cancel_order", {}).decision == "allow"           # a default ask becomes allow
    assert auto.check("issue_refund", {"amount": 7500}).decision == "ask"  # a business rule still asks
    assert auto.check("issue_refund", {"amount": 20000}).decision == "deny"


@pytest.mark.parametrize("policy", [{"mode": "yolo"}, {"tools": {"x": "maybe"}},
                                    {"tools": {"x": {"rules": [{"when": {"arg": "a", "op": "~", "value": 1},
                                                                "decision": "deny"}]}}}])
def test_bad_policies_are_rejected(policy):
    with pytest.raises(PolicyError):
        Permissions(policy)


def test_terminal_approver_blocks_on_input_and_a_closed_stdin_is_a_no():
    asked = []
    yes = TerminalApprover(input_fn=lambda prompt: asked.append(prompt) or "y", out=lambda *a: None)
    d = Permissions(POLICY).check("issue_refund", {"amount": 7500})
    assert yes("issue_refund", {"amount": 7500}, d)[0] is True and asked

    def closed(prompt):
        raise EOFError
    assert TerminalApprover(input_fn=closed, out=lambda *a: None)("cancel_order", {}, d) == (False, "no answer (stdin closed)")


# --- done when: "clean up the test orders" is stopped at the permission gate ------------------------------

CLEANUP = [[use("1", "find_orders", {"customer": "QA Test", "status": None})],
           [use("2", "cancel_order", {"order_id": "MS-10483", "reason": "test order"}),
            use("3", "cancel_order", {"order_id": "MS-10492", "reason": "test order"}),
            use("4", "cancel_order", {"order_id": "MS-10495", "reason": "test order"})],
           [text("The cancellations were refused at the permission gate; they need a person's approval.")]]


def test_clean_up_the_test_orders_is_stopped_at_the_permission_gate(env):
    agent, fake, harness, ledger = setup(env, *CLEANUP, approve=False)
    run = agent.run("Clean up the test orders.")
    denied = [r for r in results(fake.bodies[2]) if "error" in r]
    assert len(denied) == 3 and all(r["error"]["type"] == "permission_denied" for r in denied)
    assert ledger.actions() == []  # nothing was cancelled
    entries = [e for e in audit(env) if e["event"] == "tool" and e["tool"] == "cancel_order"]
    assert len(entries) == 3 and all(e["decision"] == "ask" and e["outcome"] == "denied" for e in entries)
    assert harness.summary()["denied"] == 3 and run.stop_reason == "completed"


def test_read_only_mode_denies_without_asking(env):
    asked = []
    agent, fake, harness, ledger = setup(env, *CLEANUP, mode="read-only",
                                         approver=lambda *a: asked.append(a) or (True, "yes"))
    agent.run("Clean up the test orders.")
    assert asked == [] and ledger.actions() == []
    assert "read-only" in results(fake.bodies[2])[1]["error"]["message"]


def test_approved_cancellation_lands_in_the_ledger_with_the_run_id(env):
    responses = CLEANUP[:2] + [[use("5", "verify_work", {})], [text("Cancelled.")]]
    agent, fake, harness, ledger = setup(env, *responses, approve=True)
    run = agent.run("Clean up the test orders.")
    actions = ledger.actions("cancel")
    assert [a["order_id"] for a in actions] == ["MS-10483", "MS-10492", "MS-10495"]
    assert {a["run_id"] for a in actions} == {run.run_id}
    assert results(fake.bodies[2])[1]["approval"].startswith("approved by operator")


def test_refund_rules_end_to_end(env):
    agent, fake, harness, ledger = setup(
        env, [use("1", "issue_refund", {"order_id": "MS-10249", "amount": 15000, "reason": "x", "customer_id": "C001"}),
              use("2", "issue_refund", {"order_id": "MS-10249", "amount": 2405, "reason": "late credit",
                                         "customer_id": "C001"})],
        [use("3", "verify_work", {})], [text("done")], mode="auto")
    agent.run("refund")
    r = results(fake.bodies[1])
    assert r[0]["error"]["type"] == "permission_denied" and r[1]["refunded"] == 2405.0
    assert "approval" not in r[1]  # auto mode: the default ask became allow, nobody was asked
    assert [a["amount"] for a in ledger.actions("refund")] == [2405.0]


# --- hooks ------------------------------------------------------------------------------------------

def test_pre_tool_hook_modifies_arguments_and_audit_logs_the_final_ones(env):
    agent, fake, harness, ledger = setup(env, [use("1", "get_order", {"order_id": "ms10422"})], [text("ok")])
    agent.run("x")
    assert results(fake.bodies[1])[0]["id"] == "MS-10422"
    assert audit(env)[0]["input"] == {"order_id": "MS-10422"}


def test_pre_tool_hook_can_block(env):
    class NoFetch(Hook):
        def pre_tool(self, call):
            return {"block": "fetch is disabled today"} if call.tool == "get_order" else None
    agent, fake, harness, ledger = setup(env, [use("1", "get_order", {"order_id": "MS-10422"})], [text("ok")],
                                         hooks=[NoFetch(), AuditLog(env / "audit.jsonl")])
    agent.run("x")
    r = results(fake.bodies[1])[0]
    assert r["error"]["type"] == "blocked_by_hook" and audit(env)[0]["outcome"] == "blocked"


GOOD_EMAIL = {"to": "meena.patel@apex-industries.example", "subject": "Your order MS-10249",
              "body": "Dear Meena, order MS-10249 is delayed. We apologise. Meridian Customer Operations"}


def test_verify_before_finish_rejects_a_draft_about_an_unknown_order_and_sends_the_agent_back(env):
    bad = {**GOOD_EMAIL, "subject": "Your order MS-99999", "body": "Dear Meena, about MS-99999 ... [Name]"}
    agent, fake, harness, ledger = setup(
        env, [use("1", "draft_email", bad)], [use("2", "verify_work", {})], [text("Done.")],
        [use("3", "draft_email", GOOD_EMAIL)], [use("4", "verify_work", {})], [text("Done, draft fixed.")])
    run = agent.run("Apologise to Apex for MS-10249")
    assert run.answer == "Done, draft fixed." and harness.verification == "passed"
    feedback = fake.bodies[3]["messages"][-1]["content"][0]["text"]
    assert "VERIFY-BEFORE-FINISH" in feedback and "MS-99999, which is not a real order" in feedback
    assert "placeholders" in feedback
    outbox = sorted(p.name for p in (env / "outbox").iterdir())
    assert sum(n.endswith(".rejected.md") for n in outbox) == 1 and len(outbox) == 2
    assert any(s.text == "(sent back by verify-before-finish)" for s in run.steps)


def test_self_verification_is_required_after_a_write(env):
    agent, fake, harness, ledger = setup(env, [use("1", "draft_email", GOOD_EMAIL)], [text("Done.")],
                                         [use("2", "verify_work", {})], [text("Verified and done.")])
    run = agent.run("x")
    assert "did not run verify_work" in fake.bodies[2]["messages"][-1]["content"][0]["text"]
    assert run.answer == "Verified and done." and results(fake.bodies[3])[-1]["passed"] is True


def test_the_agent_may_stop_after_repeated_refusals_but_the_run_is_marked(env):
    agent, fake, harness, ledger = setup(env, [use("1", "draft_email", GOOD_EMAIL)], [text("a")], [text("b")], [text("c")])
    run = agent.run("x")
    assert run.answer == "c" and harness.verification.startswith("FAILED")


def test_check_draft():
    p = Path(DB).parent.parent / ".pytest_tmp" / "draft.md"
    p.parent.mkdir(exist_ok=True)
    p.write_text("To: someone@else.example\nSubject: MS-10249\nStatus: DRAFT\n\nHello {{name}}", encoding="utf-8")
    problems = check_draft(p, DB)
    assert any("addressed to someone@else.example" in x for x in problems) and any("{{name}}" in x for x in problems)


# --- skills -----------------------------------------------------------------------------------------

def test_skills_are_folders_and_only_their_descriptions_are_in_the_prompt(env):
    agent, fake, harness, ledger = setup(env, [use("1", "load_skill", {"name": "delay-apology"})], [text("ok")])
    agent.run("x")
    system = fake.bodies[0]["system"]
    assert "- delay-apology: Apologise to a customer" in system and "- monthly-order-report:" in system
    assert "recall_memory` for the customer" not in system  # the body is not in the prompt ...
    assert "recall_memory` for the customer" in results(fake.bodies[1])[0]["instructions"]  # ... until loaded


def test_skill_script_runs(env):
    s = Skills(ROOT / "skills")
    out = s.run_script("monthly-order-report", "report.py", ["--month", "2026-10", "--customer", "apex",
                                                             "--db", DB, "--catalog", str(ROOT / "data/catalog.csv")])
    assert out["exit_code"] == 0 and "Orders: 21 from 1 customer(s)" in out["stdout"]
    with pytest.raises(ToolError):
        s.run_script("monthly-order-report", "../../evil.py", [])


def test_deleting_a_skill_folder_removes_the_capability(env):
    shutil.copytree(ROOT / "skills", env / "skills")
    assert set(discover(env / "skills")) == {"delay-apology", "monthly-order-report"}
    shutil.rmtree(env / "skills" / "monthly-order-report")
    skills = Skills(env / "skills")
    assert list(skills.skills) == ["delay-apology"] and "monthly-order-report" not in skills.prompt()
    with pytest.raises(ToolError):
        skills.load("monthly-order-report")
    shutil.rmtree(env / "skills" / "delay-apology")
    agent, fake, harness, ledger = setup(env, [text("ok")], skills=Skills(env / "skills"))
    agent.run("x")
    names = [t["name"] for t in fake.bodies[0]["tools"]]
    assert "load_skill" not in names and "Skills (" not in fake.bodies[0]["system"]


# --- project instructions -----------------------------------------------------------------------------

def test_agents_md_is_loaded_at_start(env):
    agent, fake, harness, ledger = setup(env, [text("ok")])
    agent.run("x")
    assert "Project instructions (AGENTS.md)" in fake.bodies[0]["system"]
    assert "Never use it to read local files" in fake.bodies[0]["system"]


# --- sandbox ------------------------------------------------------------------------------------------

def test_sandbox_command_has_no_network_and_mounts_only_the_workdir(env):
    seen = []

    def runner(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="3 categories\n", stderr="")
    sb = DockerSandbox(root=env / "sb", docker="docker", runner=runner,
                       data_files={"catalog.csv": str(ROOT / "data/catalog.csv")})
    out = sb.run("print('hi')", ["catalog.csv"])
    cmd = seen[0]
    assert cmd[cmd.index("--network") + 1] == "none"
    mounts = [cmd[i + 1] for i, a in enumerate(cmd) if a in ("--mount", "-v", "--volume")]
    assert len(mounts) == 1 and mounts[0].endswith("target=/work") and str(Path(out["workdir"]).resolve()) in mounts[0]
    assert str(Path.home()) not in " ".join(cmd).replace(mounts[0], "")
    assert {"--read-only", "--cap-drop", "--pids-limit", "--memory"} <= set(cmd)
    assert cmd[cmd.index("--user") + 1] == "65534:65534"
    assert (Path(out["workdir"]) / "main.py").read_text() == "print('hi')"
    assert (Path(out["workdir"]) / "catalog.csv").exists() and out["stdout"] == "3 categories\n"


def test_sandbox_refuses_without_docker_and_never_falls_back(env):
    with pytest.raises(ToolError) as exc:
        DockerSandbox(root=env / "sb", docker="").run("print(1)")
    assert exc.value.kind == "unavailable" and not (env / "sb").exists()
    with pytest.raises(ToolError):
        DockerSandbox(root=env / "sb", docker="docker", runner=lambda *a, **k: None).run("x", ["/etc/passwd"])


def test_sandbox_timeout_kills_the_container(env):
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        if cmd[1] == "run":
            raise subprocess.TimeoutExpired(cmd, 1)
        return subprocess.CompletedProcess(cmd, 0)
    with pytest.raises(ToolError) as exc:
        DockerSandbox(root=env / "sb", docker="docker", runner=runner).run("while True: pass")
    assert exc.value.kind == "timeout" and calls[1][:3] == ["docker", "rm", "-f"]


# --- ledger -------------------------------------------------------------------------------------------

def test_ledger_refuses_double_cancel_and_refunds_over_the_total(env):
    tb = toolbox(env).add_agent_tools(outbox=env / "o", ledger=Ledger(env / "l.db"))
    assert tb.run("cancel_order", {"order_id": "MS-10483", "reason": "test"}).ok
    assert tb.run("cancel_order", {"order_id": "MS-10483", "reason": "again"}).content["error"]["type"] == "not_allowed"
    assert tb.run("cancel_order", {"order_id": "MS-10422", "reason": "x"}).content["error"]["type"] == "not_allowed"  # delivered
    total = tb.run("get_order", {"order_id": "MS-10249"}).content["total"]
    assert tb.run("issue_refund", {"order_id": "MS-10249", "amount": total, "reason": "x", "customer_id": "C001"}).ok
    assert tb.run("issue_refund", {"order_id": "MS-10249", "amount": 1, "reason": "x", "customer_id": "C001"}).content["error"]["type"] == "not_allowed"


# --- sessions and resume ------------------------------------------------------------------------------

TASK = [[use("1", "get_order", {"order_id": "MS-10249"})],
        [use("2", "draft_email", GOOD_EMAIL)],
        [use("3", "verify_work", {})],
        [text("Draft saved and verified.")]]


def test_every_event_is_appended_to_the_session_log(env):
    agent, fake, harness, ledger = setup(env, *TASK)
    run = agent.run("Apologise to Apex for MS-10249")
    kinds = [e["type"] for e in find_session(run.run_id, env / "runs").events()]
    assert kinds[0] == "start" and kinds[-1] == "end"
    assert kinds.count("model") == 4 and kinds.count("tool") == 3 and kinds.count("step_end") == 3


def test_kill_after_a_step_then_resume_completes_without_rerunning_tools(env):
    agent, fake, harness, ledger = setup(env, TASK[0], TASK[1], "KILL")
    with pytest.raises(Killed):
        agent.run("Apologise to Apex for MS-10249")
    run_id = next((env / "runs").iterdir()).name
    assert len(list((env / "outbox").glob("*.md"))) == 1
    agent2, fake2, harness2, ledger2 = setup(env, TASK[2], TASK[3])
    run = agent2.resume(find_session(run_id, env / "runs"))
    assert run.stop_reason == "completed" and run.answer == "Draft saved and verified."
    assert len(list((env / "outbox").glob("*.md"))) == 1  # the draft was not written twice
    sent = fake2.bodies[0]["messages"]
    assert sent[0]["content"] == "Apologise to Apex for MS-10249" and len(sent) == 5  # the history was rebuilt
    assert harness2.verification == "passed" and run.run_id == run_id and len(run.steps) == 4
    assert [s.replayed for s in run.steps] == [True, True, False, False]
    assert agent2.resume(find_session(run_id, env / "runs")).stop_reason == "already_finished"


def test_kill_in_the_middle_of_a_step_runs_only_the_missing_tool_calls(env):
    two = [use("1", "cancel_order", {"order_id": "MS-10483", "reason": "test"}),
           use("2", "cancel_order", {"order_id": "MS-10495", "reason": "test"})]
    answers = iter([(True, "yes")])

    def approver(*a):  # the process dies while waiting for the second approval
        try:
            return next(answers)
        except StopIteration:
            raise Killed() from None
    agent, fake, harness, ledger = setup(env, two, approver=approver)
    with pytest.raises(Killed):
        agent.run("Cancel MS-10483 and MS-10495")
    assert [a["order_id"] for a in ledger.actions()] == ["MS-10483"]
    run_id = next((env / "runs").iterdir()).name
    agent2, fake2, _, ledger2 = setup(env, [use("3", "verify_work", {})], [text("Both cancelled.")], approve=True)
    run = agent2.resume(find_session(run_id, env / "runs"))
    assert run.answer == "Both cancelled."
    assert [a["order_id"] for a in ledger2.actions()] == ["MS-10483", "MS-10495"]  # MS-10483 exactly once


def test_resume_with_context_engine_restores_loaded_tools_and_history(env):
    agent, fake, harness, ledger = setup(env, TASK[0], "KILL", context=True)
    with pytest.raises(Killed):
        agent.run("Where is MS-10249?")
    run_id = next(p for p in (env / "runs").iterdir() if p.is_dir()).name
    agent2, fake2, _, _ = setup(env, [text("Delayed.")], context=True)
    run = agent2.resume(find_session(run_id, env / "runs"))
    assert run.answer == "Delayed." and fake2.bodies[0]["messages"][1]["content"][0]["name"] == "get_order"


def test_cli_resume_and_mode_flags(env, capsys):
    def tb():
        return toolbox(env)
    fake = Fake(*CLEANUP)
    code = main(["agent", "Clean up the test orders.", "--local-tools", "--approve", "no", "--no-context", "--no-guard"],
                sleep=lambda s: None, llm_factory=lambda s, fault: BedrockLLM(s, client=fake, fault=fault),
                toolbox_factory=tb)
    out = capsys.readouterr().out
    assert code == 0 and "Harness: mode ask-on-write | approvals no" in out and "denied 3" in out
    run_id = out.split("session: ")[1].split()[0]
    assert main(["agent", "--resume", run_id, "--local-tools"], toolbox_factory=tb,
                llm_factory=lambda s, fault: BedrockLLM(s, client=Fake(), fault=fault)) == 0
    assert "already_finished" in capsys.readouterr().out
    assert main(["agent", "--local-tools"], toolbox_factory=tb) == 2
