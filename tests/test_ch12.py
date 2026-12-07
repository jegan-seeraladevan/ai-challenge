"""Challenge 12: the multi-agent audit (offline: a fake model that plays every role, real orders.db)."""
import csv
import io
import json
import re
import threading
import time
from datetime import date
from pathlib import Path

import pytest

from desk.agent import Budget
from desk.config import load_settings
from desk.llm import BedrockLLM
from desk.multi.orchestrator import Audit, score
from desk.multi.workers import AuditToolBox, Blackboard, run_worker
from desk.rag import Hit
from desk.tools import ToolError

ROOT = Path(__file__).resolve().parents[1]
DB, CATALOG = ROOT / "data" / "orders.db", ROOT / "data" / "catalog.csv"
TODAY = date(2026, 12, 8)
LIST = {r["sku"]: float(r["unit_price"]) for r in csv.DictReader(open(CATALOG, encoding="utf-8"))}


def tier(q):
    return 12 if q >= 500 else 8 if q >= 250 else 5 if q >= 100 else 0


def policy_search(query):
    return [Hit(id="bulk-pricing.md#3", source="bulk-pricing.md", text="1-99 0%, 100-249 5% ...", score=1.0),
            Hit(id="shipping.md#4", source="shipping.md", text="Standard ₹450 ...", score=0.9)]


def _text(block):
    c = block.get("content")
    if isinstance(c, list):
        return "".join(x.get("text", "") for x in c if isinstance(x, dict))
    return c or ""


def tool_use(name, inp, i=0):
    return {"type": "tool_use", "id": f"tu_{name}_{i}_{time.perf_counter_ns()}", "name": name, "input": inp}


class RoleFake:
    """A Bedrock client that plays the orchestrator and every subagent, chosen by the system prompt."""

    def __init__(self, orchestrator_plan=None, silent_workers=(), slow=0.0):
        self.calls, self.lock = [], threading.Lock()
        self.silent = set(silent_workers)          # workers that end without a report (every attempt)
        self.slow = slow
        self.active = self.max_active = 0
        self.plan = orchestrator_plan or [
            ("prepare_policy_brief", {}), ("list_orders", {"date_from": "2026-09-01", "date_to": "2026-11-30"}),
            ("run_workers", {"role": "pricing", "batch_size": 50, "only_failed": False}),
            ("run_workers", {"role": "policy", "batch_size": 50, "only_failed": False}),
            ("run_verifier", {"sample_size": 8}), ("run_summariser", {})]

    def invoke_model(self, **kw):
        body = json.loads(kw["body"])
        system = body["system"] if isinstance(body["system"], str) else "".join(b["text"] for b in body["system"])
        role = next(r for k, r in [("lead auditor", "lead"), ("pricing auditor", "pricing"),
                                   ("policy auditor", "policy"), ("independent verifier", "verifier"),
                                   ("audit summary", "summariser")] if k in system)
        with self.lock:
            self.calls.append((role, len(json.dumps(body))))
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.slow:
                time.sleep(self.slow)
            content = getattr(self, role)(body["messages"])
        finally:
            with self.lock:
                self.active -= 1
        stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        out = {"content": content, "stop_reason": stop, "usage": {"input_tokens": 1000, "output_tokens": 100}}
        return {"body": io.BytesIO(json.dumps(out).encode())}

    @staticmethod
    def _task(messages):
        first = messages[0]["content"]
        return first if isinstance(first, str) else "".join(b.get("text", "") for b in first if isinstance(b, dict))

    @staticmethod
    def _results(messages):
        last = messages[-1]["content"]
        out = []
        for b in last if isinstance(last, list) else []:
            if b.get("type") == "tool_result":
                t = _text(b)
                try:
                    out.append(json.loads(t))
                except json.JSONDecodeError:
                    out.append({"raw": t})
        return out

    def _turn(self, messages):
        return sum(1 for m in messages if m["role"] == "assistant")

    def lead(self, messages):
        n = self._turn(messages)
        if n < len(self.plan):
            name, inp = self.plan[n]
            return [tool_use(name, inp, n)]
        return [{"type": "text", "text": "Audit finished; summary in summary.md."}]

    def pricing(self, messages):
        task, n = self._task(messages), self._turn(messages)
        wid = re.search(r"blackboard as (\S+?)\.", task).group(1)
        ids = re.findall(r"MS-\d{5}", task.split("):", 1)[1].split(". Your")[0])
        if wid.rstrip("r") in self.silent:
            return [{"type": "text", "text": "I could not finish."}]
        if n == 0:
            return [tool_use("get_orders", {"order_ids": ids[i:i + 25]}, i) for i in range(0, len(ids), 25)]
        if n == 1:
            orders = [o for r in self._results(messages) for o in r.get("orders", [])]
            self.orders = getattr(self, "orders", {})
            with self.lock:
                self.orders[wid] = orders
            skus = sorted({l["sku"] for o in orders for l in o["lines"]})
            return [tool_use("list_prices", {"skus": skus[i:i + 60]}, i) for i in range(0, len(skus), 60)]
        if n == 2:
            findings = []
            for o in self.orders[wid]:
                for l in o["lines"]:
                    t, lp = tier(l["qty"]), LIST[l["sku"]]
                    if abs(l["discount_pct"] - t) > 0.001:
                        kind, exp = "discount_tier", round(lp * (1 - t / 100), 2)
                    elif abs(l["unit_price"] - round(lp * (1 - l["discount_pct"] / 100), 2)) > 0.005:
                        kind, exp = "unit_price", round(lp * (1 - l["discount_pct"] / 100), 2)
                    elif abs(l["line_total"] - round(l["unit_price"] * l["qty"], 2)) > 0.01:
                        kind, exp = "line_total", round(l["unit_price"] * l["qty"], 2)
                    else:
                        continue
                    findings.append({"order_id": o["id"], "customer": o["customer"], "line_no": l["line_no"],
                                     "sku": l["sku"], "kind": kind, "detail": f"{kind} wrong", "expected": exp,
                                     "charged": l["unit_price"], "evidence": "catalog"})
            return [tool_use("submit_report", {"findings": findings, "checked_orders": ids, "unchecked_orders": [],
                                               "notes": "done"})]
        return [{"type": "text", "text": "Report submitted."}]

    def policy(self, messages):
        task, n = self._task(messages), self._turn(messages)
        ids = re.findall(r"MS-\d{5}", task.split("):", 1)[1].split(". Your")[0])
        if n == 0:
            return [tool_use("read_blackboard", {"name": "policy_brief"})]
        if n == 1:
            return [tool_use("submit_report", {"findings": [{
                "order_id": ids[0], "customer": "?", "line_no": None, "sku": None, "kind": "shipping_fee",
                "detail": "fee looks wrong", "expected": 450.0, "charged": 1200.0, "evidence": "shipping.md#4"}],
                "checked_orders": ids, "unchecked_orders": [], "notes": "one finding"})]
        return [{"type": "text", "text": "Report submitted."}]

    def verifier(self, messages):
        task, n = self._task(messages), self._turn(messages)
        if n == 0:
            ids = task.split("Finding ids: ", 1)[1].split(", ")
            return [tool_use("submit_verdicts", {"verdicts": [
                {"finding_id": i, "verdict": "confirmed" if i.startswith("pricing") else "rejected",
                 "reason": "recomputed"} for i in ids]})]
        return [{"type": "text", "text": "Verdicts submitted."}]

    def summariser(self, messages):
        n = self._turn(messages)
        if n == 0:
            return [tool_use("read_blackboard", {"name": "findings"})]
        if n == 1:
            data = self._results(messages)[0]
            kept = [f for f in data["findings"] if f["verifier"] != "rejected"]
            return [tool_use("submit_summary", {"summary_markdown": f"# Audit\n\n{len(kept)} findings kept."})]
        return [{"type": "text", "text": "Summary submitted."}]


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr("desk.cli._load_env", lambda: None)
    for name in ("BEDROCK_MODEL_ID", "DESK_SIMULATE", "DESK_MAX_TOKENS", "DESK_MULTI_FAIL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DESK_MODEL", "test-model")
    return tmp_path


def make_audit(env, fake, **kw):
    llm = BedrockLLM(load_settings(), client=fake)
    kw.setdefault("concurrency", 4)
    return Audit(llm, llm.settings, root=env / "audit", policy_search=policy_search, today=TODAY,
                 db_path=str(DB), **kw), llm


# --- the whole audit ---------------------------------------------------------------------------------

def test_the_audit_finds_all_ten_planted_mismatches_with_isolated_parallel_workers(env):
    fake = RoleFake(slow=0.02)
    audit, _ = make_audit(env, fake)
    lead, m = audit.run("Audit all 500 orders from last quarter.")
    assert lead.stop_reason == "completed"
    s = score(env / "audit", ROOT / "seed" / "answer_key" / "planted_mismatches.json")
    assert s["found"] == 10 and s["other_pricing_findings"] == 0
    # 10 pricing + 10 policy workers of 50, at most 4 at a time, and they did overlap
    roles = [r.role for r in audit.results]
    assert roles.count("pricing") == 10 and roles.count("policy") == 10
    assert 2 <= fake.max_active <= 4 + 1  # + the lead, which waits inside run_workers
    cov = m["coverage"]
    assert cov["pricing"]["checked"] == 500 and cov["policy"]["checked"] == 500
    # metrics per role and per agent
    assert set(m["by_role"]) == {"orchestrator", "pricing", "policy", "verifier", "summariser"}
    assert (env / "audit" / "metrics.json").exists() and (env / "audit" / "summary.md").exists()
    # the verifier's rejections are recorded on the blackboard and kept out of the summary
    findings = json.loads((env / "audit" / "blackboard" / "findings.json").read_text(encoding="utf-8"))["findings"]
    assert {f["verifier"] for f in findings} >= {"confirmed", "rejected", "not sampled"}


def test_subagents_return_compact_reports_never_transcripts(env):
    fake = RoleFake()
    audit, _ = make_audit(env, fake)
    audit.run("Audit all 500 orders from last quarter.")
    lead_calls = [size for role, size in fake.calls if role == "lead"]
    worker_calls = [size for role, size in fake.calls if role == "pricing"]
    assert max(lead_calls) < 15_000  # the lead sees status lines and counts
    assert max(worker_calls) > max(lead_calls)  # the order data lives in the workers' contexts
    for path in (env / "audit" / "blackboard").glob("pricing-*.json"):
        rep = json.loads(path.read_text(encoding="utf-8"))
        assert set(rep) == {"worker", "role", "findings", "checked_orders", "unchecked_orders", "notes"}


def test_each_role_has_its_own_prompt_and_tools(env):
    board = Blackboard(env / "bb")
    names = {r: set(AuditToolBox(r, board, db_path=str(DB), catalog_path=str(CATALOG)).tools)
             for r in ("pricing", "policy", "verifier", "summariser")}
    assert names["pricing"] == {"get_orders", "list_prices", "calculate_many", "read_blackboard", "submit_report"}
    assert "list_prices" not in names["policy"] and "search_policies" in names["policy"]
    assert names["summariser"] == {"read_blackboard", "calculate_many", "submit_summary"}
    assert not any("draft_email" in n or "issue_refund" in n for n in names.values())


def test_a_crashed_worker_is_retried_once(env):
    seen = []

    def fail(worker_id):
        if worker_id == "pricing-03" and worker_id not in seen:
            seen.append(worker_id)
            raise RuntimeError("simulated crash")
    audit, _ = make_audit(env, RoleFake(), fail=fail)
    audit.run("Audit all 500 orders from last quarter.")
    tries = [r for r in audit.results if r.worker_id == "pricing-03"]
    assert [r.status for r in tries] == ["failed", "ok"] and tries[0].error.startswith("crashed: RuntimeError")
    assert score(env / "audit", ROOT / "seed" / "answer_key" / "planted_mismatches.json")["found"] == 10


def test_a_worker_that_never_reports_is_reported_as_a_partial_result(env):
    fake = RoleFake(silent_workers={"pricing-04"})  # MS-10151..MS-10200: holds MS-10158, MS-10170, MS-10190
    audit, _ = make_audit(env, fake)
    lead, m = audit.run("Audit all 500 orders from last quarter.")
    tries = [r for r in audit.results if r.worker_id == "pricing-04"]
    assert len(tries) == 2 and all(r.status == "failed" for r in tries)
    assert m["coverage"]["pricing"]["checked"] == 450
    assert m["coverage"]["pricing"]["failed_batches"] == ["pricing-04"]
    s = score(env / "audit", ROOT / "seed" / "answer_key" / "planted_mismatches.json")
    assert s["found"] == 7
    # only_failed re-runs just that batch (still silent here, so it fails again and says so)
    out = audit._run_workers(type("A", (), {"role": "pricing", "batch_size": 50, "only_failed": True})())
    assert out["failed"] == ["pricing-04r"]


def test_the_budget_cap_stops_new_workers(env):
    audit, _ = make_audit(env, RoleFake(), cap=0.05)
    lead, m = audit.run("Audit all 500 orders from last quarter.")
    refused = [r for r in audit.results if r.error and "budget" in r.error]
    assert refused and m["total_cost"] <= 0.05 + 0.02  # the lead's own last call may land just over
    assert m["coverage"]["pricing"]["checked"] < 500


def test_parallel_starts_cannot_overshoot_the_cap(env):
    audit, _ = make_audit(env, RoleFake(slow=0.05), cap=1.0, concurrency=5,
                          worker_budget=Budget(max_steps=6, max_tokens=100_000, max_cost=0.3, timeout_seconds=60))
    audit.board.write("orders", {"order_ids": [f"MS-{10001 + i}" for i in range(500)]})
    audit._run_workers(type("A", (), {"role": "pricing", "batch_size": 50, "only_failed": False})())
    started = [r for r in audit.results if r.steps > 0]
    assert len(started) <= 3  # 3 x $0.30 reserved fits under $1.00; a fourth would not


def test_worker_tools_enforce_their_limits(env):
    tb = AuditToolBox("pricing", Blackboard(env / "bb"), db_path=str(DB), catalog_path=str(CATALOG))
    assert not tb.run("get_orders", {"order_ids": [f"MS-{10001 + i}" for i in range(26)]}).ok
    r = tb.run("get_orders", {"order_ids": ["MS-10066", "MS-99999"]}).content
    assert r["orders"][0]["lines"][0]["unit_price"] == 940.0 and r["not_found"] == ["MS-99999"]
    assert tb.run("list_prices", {"skus": ["MS-VLV-0766", "NOPE"]}).content == {
        "prices": {"MS-VLV-0766": 5105.0}, "unknown": ["NOPE"]}
    assert tb.run("calculate_many", {"expressions": ["round(1040 * 0.92, 2)", "1/0", "2+2"]}).content[
        "results"] == [956.8, "error: division by zero", 4.0]
    assert tb.run("submit_report", {"findings": [], "checked_orders": [], "unchecked_orders": [],
                                    "notes": ""}).ok
    assert not tb.run("submit_report", {"findings": [], "checked_orders": [], "unchecked_orders": [],
                                        "notes": ""}).ok  # once only
    with pytest.raises(ToolError):
        Blackboard(env / "bb").path("../secrets")


# --- A2A ------------------------------------------------------------------------------------------------

@pytest.fixture
def a2a_server(env):
    import socket

    import uvicorn

    from desk.multi.a2a_service import make_app
    fake = RoleFake()
    llm = BedrockLLM(load_settings(), client=fake)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    app = make_app(url, llm, llm.settings, policy_search=policy_search, root=env / "a2a", today=TODAY)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield url, fake
    server.should_exit = True
    t.join(timeout=5)


def test_pricing_auditor_over_a2a_has_an_agent_card_and_returns_a_report(env, a2a_server):
    from desk.multi.a2a_service import A2APricingClient
    url, fake = a2a_server
    client = A2APricingClient(url)
    card = client.fetch_card()
    assert card["name"] == "Meridian pricing auditor" and card["skills"][0]["id"] == "audit-pricing"
    assert card["supportedInterfaces"][0]["protocolBinding"] == "JSONRPC"
    r = client("pricing-02", [f"MS-{10051 + i}" for i in range(50)], Budget(max_steps=6, max_cost=0.5))
    assert r.status == "ok" and r.steps == 4 and isinstance(r.steps, int)
    assert {(f["order_id"], f["line_no"]) for f in r.report["findings"]} == {("MS-10066", 1)}
    assert all(role == "pricing" for role, _ in fake.calls)  # the model ran on the service side


def test_the_orchestrator_can_delegate_pricing_over_a2a(env, a2a_server):
    from desk.multi.a2a_service import A2APricingClient
    url, remote = a2a_server
    local = RoleFake()
    audit, _ = make_audit(env, local, pricing_client=A2APricingClient(url))
    lead, m = audit.run("Audit all 500 orders from last quarter.")
    assert m["a2a_pricing"] and not any(role == "pricing" for role, _ in local.calls)
    assert sum(1 for role, _ in remote.calls if role == "pricing") == 40  # 10 batches x 4 calls, remotely
    assert score(env / "audit", ROOT / "seed" / "answer_key" / "planted_mismatches.json")["found"] == 10


# --- CLI -----------------------------------------------------------------------------------------------

def test_cli_audit_and_score(env, monkeypatch, capsys):
    from desk.cli import main
    from desk.tools import ToolBox
    fake = RoleFake()
    out = env / "run"
    rc = main(["audit", "--out", str(out), "--concurrency", "3"],
              llm_factory=lambda settings, fault=None: BedrockLLM(settings, client=fake),
              toolbox_factory=lambda: ToolBox(str(DB), str(CATALOG), policy_search=policy_search, log_path=None,
                                              today=TODAY))
    text = capsys.readouterr().out
    assert rc == 0 and "planted pricing mismatches found: 10 of 10" in text and "pricing " in text
    assert main(["audit-score", str(out), "--key", str(ROOT / "seed" / "answer_key" / "planted_mismatches.json")]) == 0
    text = capsys.readouterr().out
    assert "FOUND  MS-10066" in text and "missed" not in text
