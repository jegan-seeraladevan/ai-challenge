"""Subagents for the multi-agent audit (Challenge 12).

Each worker is the Challenge 7-10 agent loop with:
  - its own system prompt (one job, written for that job)
  - its own subset of tools (a pricing auditor cannot draft emails or touch policy it does not need)
  - a fresh context (a new Agent per batch: nothing from another batch or another role leaks in)
  - a budget (steps, tokens, dollars, seconds)
and it ends by calling submit_report, which writes a structured JSON report to the blackboard. The orchestrator
reads a few lines of status, never the worker's transcript.
"""
import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from desk.agent import Agent, Budget
from desk.context import ContextConfig, ContextEngine
from desk.tools import Tool, ToolBox, ToolError, safe_eval

# --- the blackboard ----------------------------------------------------------------------------------


class Blackboard:
    """Shared artefacts as files: runs/<audit>/blackboard/<name>.json. Workers and the orchestrator exchange
    file names, not the content."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, name):
        if "/" in name or "\\" in name or name.startswith("."):
            raise ToolError("invalid_arguments", f"{name!r} is not a blackboard name")
        return self.root / f"{name}.json"

    def write(self, name, data):
        tmp = self.path(name).with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path(name))
        return name

    def read(self, name):
        p = self.path(name)
        if not p.exists():
            raise ToolError("not_found", f"nothing on the blackboard called {name!r}",
                            f"available: {', '.join(self.names()) or 'none'}")
        return json.loads(p.read_text(encoding="utf-8"))

    def names(self, prefix=""):
        return sorted(p.stem for p in self.root.glob(f"{prefix}*.json"))


# --- the report every worker returns ----------------------------------------------------------------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Finding(_Args):
    order_id: str = Field(description="MS-xxxxx")
    customer: str
    line_no: int | None = Field(description="the order line, or null for an order-level finding")
    sku: str | None
    kind: Literal["unit_price", "discount_tier", "line_total", "subtotal", "order_total", "shipping_fee",
                  "hazmat", "carrier", "other_policy"]
    detail: str = Field(description="one sentence: what is wrong, with the numbers")
    expected: float | None = Field(description="the correct amount, if the finding is about an amount")
    charged: float | None = Field(description="what the order charged, if the finding is about an amount")
    evidence: str = Field(description="'catalog' and/or the policy excerpt id, e.g. bulk-pricing.md#3")


class SubmitReportArgs(_Args):
    findings: list[Finding]
    checked_orders: list[str] = Field(description="every order ID in your batch that you fully checked")
    unchecked_orders: list[str] = Field(description="order IDs in your batch you could not check, if any")
    notes: str = Field(description="at most two sentences for the orchestrator")


class VerdictItem(_Args):
    finding_id: str
    verdict: Literal["confirmed", "rejected", "unsure"]
    reason: str


class SubmitVerdictsArgs(_Args):
    verdicts: list[VerdictItem]


class SubmitSummaryArgs(_Args):
    summary_markdown: str = Field(description="the audit summary by customer, in Markdown")


class GetOrdersArgs(_Args):
    order_ids: list[str] = Field(description="up to 25 order IDs")


class ListPricesArgs(_Args):
    skus: list[str] = Field(description="up to 60 SKUs")


class CalculateManyArgs(_Args):
    expressions: list[str] = Field(description="up to 60 arithmetic expressions, e.g. '1040 * 0.92'")


class ReadBlackboardArgs(_Args):
    name: str = Field(description="a blackboard entry name, e.g. 'policy_brief'")


# --- the roles ---------------------------------------------------------------------------------------

PRICING_PROMPT = """\
You are the pricing auditor at Meridian Supply Co. You check order lines against the current catalog and the \
bulk-pricing policy, nothing else. Today's date is {today}.

Rules (from bulk-pricing.md, effective 2025-04-01) - the policy brief on the blackboard has the full text:
- In order lines, unit_price is the price CHARGED per unit after the line's discount; discount_pct is the \
discount applied.
- The discount tier is set by the quantity of that one SKU on that one line: 1-99 -> 0%, 100-249 -> 5%, \
250-499 -> 8%, 500 or more -> 12%. Any other discount needs a written quote, which these orders do not have.
- Expected unit price = catalog list price x (1 - tier/100), rounded to 2 decimals. Expected line total = \
expected unit price x qty.

How to work:
1. get_orders for your batch (25 at a time), list_prices for every SKU in it, then calculate_many with one \
expression per line for the expected unit price and one for the charged line total (qty x unit_price).
2. A line is a finding when: discount_pct is not the tier for its qty (kind discount_tier); or unit_price differs \
from the expected unit price for the discount it shows (kind unit_price); or line_total differs from qty x \
unit_price by more than 0.01 (kind line_total). Also check subtotal = sum of line totals (kind subtotal).
3. Use the tool results exactly; never do arithmetic in your head. Do not report anything you did not compute.
4. Finish by calling submit_report once, with every finding and every order you checked. Then stop."""

POLICY_PROMPT = """\
You are the policy auditor at Meridian Supply Co. You check orders against the shipping and hazardous-goods \
policies, nothing else (pricing is checked by someone else). Today's date is {today}.

Read the policy brief on the blackboard first (read_blackboard "policy_brief"): it has the shipping fee rules \
and the hazardous-goods rules with excerpt ids. Use search_policies only if the brief does not answer something.

How to work:
1. get_orders for your batch (25 at a time). Each line shows the product name and category.
2. For each order check: the shipping fee against the fee rules for its service and subtotal (kind \
shipping_fee); hazardous items (as the brief defines them) against the carrier rules (kind carrier) and the \
per-shipment quantity limits and surcharge (kind hazmat). Compute with calculate_many, never in your head.
3. Report only clear violations, with the excerpt id as evidence. Cancelled orders that never shipped: skip \
shipping checks.
4. Finish by calling submit_report once, with every finding and every order you checked. Then stop."""

VERIFIER_PROMPT = """\
You are an independent verifier at Meridian Supply Co. Other agents reported the findings listed in the task. \
Re-check each one from the source data yourself (get_orders, list_prices, calculate_many, and the policy brief \
on the blackboard). Do not trust the finding's numbers: recompute them. Today's date is {today}.
A finding is "confirmed" only if the data shows the same problem; "rejected" if the data shows it is not a \
problem; "unsure" if you cannot tell. Finish by calling submit_verdicts once, then stop."""

SUMMARY_PROMPT = """\
You write the audit summary for Meridian Supply Co. Customer Operations. Read the "findings" entry on the \
blackboard (all findings, with the verifier's verdicts where checked). Write a Markdown summary grouped by \
customer: per customer the number of orders with findings, each finding in one line (order, line, what, \
amount impact in rupees), and the total over- or under-charge. Then one section with coverage (orders checked, \
unchecked, batches that failed). Use calculate_many for every total. Do not add findings that are not in the \
entry. Rejected findings are left out; unsure ones are marked "(unverified)". Finish with submit_summary."""

ROLES = {
    "pricing": (PRICING_PROMPT, ["get_orders", "list_prices", "calculate_many", "read_blackboard", "submit_report"]),
    "policy": (POLICY_PROMPT, ["get_orders", "calculate_many", "search_policies", "read_blackboard",
                               "submit_report"]),
    "verifier": (VERIFIER_PROMPT, ["get_orders", "list_prices", "calculate_many", "read_blackboard",
                                   "submit_verdicts"]),
    "summariser": (SUMMARY_PROMPT, ["read_blackboard", "calculate_many", "submit_summary"]),
}

DESCRIPTIONS = {
    "get_orders": "Up to 25 orders at once: customer, status, service, carrier, subtotal, shipping fee, total and "
                  "every line (sku, product name, category, qty, discount_pct, unit_price charged, line_total).",
    "list_prices": "Current catalog list prices for up to 60 SKUs.",
    "calculate_many": "Evaluate up to 60 arithmetic expressions at once (+ - * / ** parentheses, round(x, 2)); "
                      "results in the same order.",
    "read_blackboard": "Read a shared artefact by name (e.g. policy_brief, findings).",
    "submit_report": "Submit your final report (findings and coverage). Call it exactly once, at the end.",
    "submit_verdicts": "Submit a verdict for every finding you were given. Call it exactly once, at the end.",
    "submit_summary": "Submit the final Markdown summary. Call it exactly once, at the end.",
}


class AuditToolBox(ToolBox):
    """The tools one role may use. Batch tools keep a batch of 25-50 orders to a handful of steps."""

    def __init__(self, role, board, *, db_path="data/orders.db", catalog_path="data/catalog.csv",
                 policy_search=None, today=None):
        super().__init__(db_path, catalog_path, policy_search=policy_search, log_path=None, today=today)
        self.role, self.board, self.submitted = role, board, None
        every = {
            "get_orders": Tool("get_orders", DESCRIPTIONS["get_orders"], GetOrdersArgs, self._get_orders),
            "list_prices": Tool("list_prices", DESCRIPTIONS["list_prices"], ListPricesArgs, self._list_prices),
            "calculate_many": Tool("calculate_many", DESCRIPTIONS["calculate_many"], CalculateManyArgs,
                                   self._calculate_many),
            "read_blackboard": Tool("read_blackboard", DESCRIPTIONS["read_blackboard"], ReadBlackboardArgs,
                                    lambda a: self.board.read(a.name)),
            "submit_report": Tool("submit_report", DESCRIPTIONS["submit_report"], SubmitReportArgs, self._submit),
            "submit_verdicts": Tool("submit_verdicts", DESCRIPTIONS["submit_verdicts"], SubmitVerdictsArgs,
                                    self._submit),
            "submit_summary": Tool("submit_summary", DESCRIPTIONS["submit_summary"], SubmitSummaryArgs,
                                   self._submit),
            "search_policies": self.tools["search_policies"],
        }
        self.tools = {name: every[name] for name in ROLES[role][1]}

    def _get_orders(self, args):
        if len(args.order_ids) > 25:
            raise ToolError("invalid_arguments", "at most 25 order IDs per call")
        catalog = self.catalog()
        out, missing = [], []
        for oid in args.order_ids:
            try:
                o = self._order_row(oid)
            except ToolError:
                missing.append(oid)
                continue
            out.append({k: o[k] for k in ("id", "customer", "status", "order_date", "service", "carrier",
                                          "subtotal", "shipping_fee", "total")}
                       | {"lines": [{"line_no": l["line_no"], "sku": l["sku"], "name": l["name"],
                                     "category": catalog.get(l["sku"], {}).get("category", "?"), "qty": l["qty"],
                                     "discount_pct": l["discount_pct"], "unit_price": l["unit_price"],
                                     "line_total": l["line_total"]} for l in o["lines"]]})
        return {"orders": out, **({"not_found": missing} if missing else {})}

    def _list_prices(self, args):
        if len(args.skus) > 60:
            raise ToolError("invalid_arguments", "at most 60 SKUs per call")
        catalog = self.catalog()
        return {"prices": {s: float(catalog[s]["unit_price"]) for s in dict.fromkeys(args.skus) if s in catalog},
                "unknown": [s for s in args.skus if s not in catalog]}

    def _calculate_many(self, args):
        if len(args.expressions) > 60:
            raise ToolError("invalid_arguments", "at most 60 expressions per call")
        results = []
        for e in args.expressions:
            try:
                results.append(round(float(safe_eval(e)), 6))
            except Exception as exc:  # report per expression, do not fail the batch
                results.append(f"error: {exc}")
        return {"results": results}

    def _submit(self, args):
        if self.submitted is not None:
            raise ToolError("not_allowed", "already submitted; stop now")
        self.submitted = args.model_dump()
        return {"received": True, "note": "Thank you. Stop now and reply with one line."}


# --- running one worker --------------------------------------------------------------------------------


@dataclass
class WorkerResult:
    worker_id: str
    role: str
    status: str                   # ok | partial | failed
    report: dict | None
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost: float = 0.0
    seconds: float = 0.0
    stop_reason: str = ""
    error: str | None = None
    attempts: int = 1
    trace: str | None = None
    tool_calls: dict = field(default_factory=dict)

    def status_line(self):
        r = self.report or {}
        n = len(r.get("findings", r.get("verdicts", [])))
        return (f"{self.worker_id}: {self.status} | {n} item(s) | checked {len(r.get('checked_orders', []))} | "
                f"{self.steps} steps ${self.cost:.3f} {self.seconds:.0f}s" + (f" | {self.error}" if self.error else ""))


def run_worker(role, worker_id, task, *, llm, settings, board, budget, policy_search=None, today=None,
               trace_dir="runs", fail=None):
    """One subagent, fresh context, own prompt and tools. Writes its report to the blackboard as <worker_id>."""
    started = time.perf_counter()
    toolbox = AuditToolBox(role, board, policy_search=policy_search, today=today)
    if fail:
        fail(worker_id)  # test/demo hook: raise to simulate a crash
    engine = ContextEngine(toolbox, llm, ContextConfig(tools_on_demand=False, compact_at=10**9, cache=True,
                                                       result_max_chars=40_000),
                           workdir=Path(trace_dir) / worker_id)
    agent = Agent(llm, toolbox, settings, budget, today=today, trace_dir=trace_dir, context=engine)
    agent.agent_name = f"{role} {worker_id}"  # the invoke_agent span name (Challenge 13)
    agent.system = ROLES[role][0].format(today=(today or datetime.now().date()).isoformat())
    run = agent.run(task)
    calls = {}
    for s in run.steps:
        for c in s.calls:
            calls[c.tool] = calls.get(c.tool, 0) + 1
    status = "ok" if toolbox.submitted is not None else "failed"
    if status == "ok" and toolbox.submitted.get("unchecked_orders"):
        status = "partial"
    result = WorkerResult(worker_id, role, status, toolbox.submitted, len(run.steps), run.input_tokens,
                          run.output_tokens, run.cache_read_tokens, run.cache_write_tokens, run.cost,
                          time.perf_counter() - started, run.stop_reason,
                          None if status != "failed" else f"no report (stopped: {run.stop_reason})",
                          trace=run.trace_path, tool_calls=calls)
    if toolbox.submitted is not None:
        board.write(worker_id, {"worker": worker_id, "role": role, **toolbox.submitted})
    return result
