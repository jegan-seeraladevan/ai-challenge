"""The pricing auditor as an Agent2Agent (A2A) service (Challenge 12), with the official a2a-sdk.

    desk a2a-serve --port 8790      serves the agent card at /.well-known/agent-card.json and JSON-RPC at /
    desk audit --a2a http://127.0.0.1:8790     the orchestrator sends pricing batches over A2A

Request: one A2A message with a data part {"worker_id", "order_ids", "budget": {...}}.
Response: one A2A message with a data part {"report": {...}, "metrics": {...}}: the same compact report a local
worker writes to the blackboard, never the transcript. The service keeps its own blackboard (it does not share
files with the orchestrator) and builds its own policy brief.
"""
import asyncio
import json
from dataclasses import asdict
from pathlib import Path

from desk.agent import Budget
from desk.multi.workers import Blackboard, WorkerResult, run_worker

SKILL_ID = "audit-pricing"


def agent_card(url):
    from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
    from a2a.utils.constants import PROTOCOL_VERSION_CURRENT
    return AgentCard(
        name="Meridian pricing auditor",
        description="Checks Meridian Supply Co. order lines against the current catalog and the bulk-pricing "
                    "tiers, and returns a structured report of pricing mismatches.",
        version="1.0.0",
        supported_interfaces=[AgentInterface(url=url.rstrip("/") + "/", protocol_binding="JSONRPC",
                                             protocol_version=PROTOCOL_VERSION_CURRENT)],
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["application/json"], default_output_modes=["application/json"],
        skills=[AgentSkill(id=SKILL_ID, name="Audit order pricing",
                           description="Input: {worker_id, order_ids (up to 50), budget}. Output: {report: "
                                       "{findings, checked_orders, unchecked_orders, notes}, metrics}.",
                           tags=["audit", "pricing", "catalog", "bulk-discount"],
                           examples=['{"worker_id": "pricing-01", "order_ids": ["MS-10001", "MS-10002"]}'])])


def _to_plain(value):
    """protobuf Struct -> plain Python (numbers come back as floats)."""
    from google.protobuf.json_format import MessageToDict
    if hasattr(value, "DESCRIPTOR"):
        return MessageToDict(value)
    return value


def make_app(url, llm, settings, *, policy_search=None, root="runs/a2a-pricing", today=None):
    from a2a.helpers.proto_helpers import get_data_parts, new_data_message
    from a2a.server.agent_execution import AgentExecutor
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
    from a2a.server.tasks import InMemoryTaskStore
    from starlette.applications import Starlette

    root = Path(root)
    board = Blackboard(root / "blackboard")
    if policy_search is not None and "policy_brief" not in board.names():
        from desk.multi.orchestrator import POLICY_QUERIES
        excerpts = {h.id: {"effective": h.effective or None, "text": h.text}
                    for q in POLICY_QUERIES[:1] for h in policy_search(q) if not h.id.startswith("catalog.csv")}
        board.write("policy_brief", {"queries": POLICY_QUERIES[:1], "excerpts": excerpts})

    class PricingExecutor(AgentExecutor):
        async def execute(self, context, event_queue):
            parts = [_to_plain(p) for p in get_data_parts(context.message.parts)]
            req = parts[0] if parts else {}
            ids = [str(i) for i in req.get("order_ids", [])]
            wid = str(req.get("worker_id") or "pricing-a2a")
            b = req.get("budget") or {}
            budget = Budget(max_steps=int(b.get("max_steps", 14)), max_tokens=int(b.get("max_tokens", 600_000)),
                            max_cost=float(b.get("max_cost", 0.45)), timeout_seconds=float(b.get("timeout_seconds", 600)))
            if not ids or len(ids) > 50:
                out = {"error": "send 1 to 50 order_ids"}
            else:
                task = (f"Audit these {len(ids)} orders (pricing): {', '.join(ids)}. "
                        f"Your report goes to the blackboard as {wid}.")
                r = await asyncio.to_thread(run_worker, "pricing", wid, task, llm=llm, settings=settings,
                                            board=board, budget=budget, policy_search=policy_search,
                                            today=today, trace_dir=root / "agents")
                metrics = asdict(r)
                report = metrics.pop("report")
                out = {"report": report, "metrics": metrics}
            await event_queue.enqueue_event(new_data_message(json.loads(json.dumps(out, default=str)),
                                                             context_id=context.context_id))

        async def cancel(self, context, event_queue):
            raise NotImplementedError("cancel is not supported")

    card = agent_card(url)
    handler = DefaultRequestHandler(agent_executor=PricingExecutor(), task_store=InMemoryTaskStore(),
                                    agent_card=card)
    return Starlette(routes=create_agent_card_routes(card) + create_jsonrpc_routes(handler, rpc_url="/"))


class A2APricingClient:
    """What the orchestrator calls instead of run_worker for pricing: one A2A message per batch."""

    def __init__(self, url, timeout=900.0):
        self.url, self.timeout = url.rstrip("/"), timeout
        self.card = None

    async def _send(self, payload):
        import httpx
        from a2a.client import ClientConfig, create_client
        from a2a.helpers.proto_helpers import get_data_parts, new_data_message
        from a2a.types import SendMessageRequest
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            client = await create_client(self.url, client_config=ClientConfig(streaming=False, httpx_client=http))
            try:
                self.card = getattr(client, "_card", None) or self.card
                async for resp in client.send_message(SendMessageRequest(message=new_data_message(payload))):
                    if resp.HasField("message"):
                        return [_to_plain(p) for p in get_data_parts(resp.message.parts)][0]
                    if resp.HasField("task") and resp.task.status.message.parts:
                        return [_to_plain(p) for p in get_data_parts(resp.task.status.message.parts)][0]
            finally:
                await client.close()
        raise RuntimeError("the A2A agent sent no message back")

    def fetch_card(self):
        import httpx
        r = httpx.get(self.url + "/.well-known/agent-card.json", timeout=10)
        r.raise_for_status()
        return r.json()

    def __call__(self, worker_id, order_ids, budget):
        payload = {"worker_id": worker_id, "order_ids": list(order_ids),
                   "budget": {"max_steps": budget.max_steps, "max_tokens": budget.max_tokens,
                              "max_cost": budget.max_cost, "timeout_seconds": budget.timeout_seconds}}
        out = asyncio.run(self._send(payload))
        if "error" in out:
            raise RuntimeError(f"A2A agent: {out['error']}")
        m = out["metrics"]
        ints = ("steps", "input_tokens", "output_tokens", "cache_read", "cache_write", "attempts")
        kw = {k: (int(m[k]) if k in ints and m.get(k) is not None else m.get(k))
              for k in WorkerResult.__dataclass_fields__ if k not in ("report",)}
        kw["report"] = _int_lines(out.get("report"))
        kw["tool_calls"] = {k: int(v) for k, v in (m.get("tool_calls") or {}).items()}
        kw["error"] = (kw.get("error") or None)
        kw["trace"] = f"a2a:{self.url}"
        return WorkerResult(**kw)


def _int_lines(report):
    """Struct turns ints into floats: give line numbers back their type."""
    if not report:
        return report
    for f in report.get("findings", []):
        if isinstance(f.get("line_no"), float):
            f["line_no"] = int(f["line_no"])
    return report
