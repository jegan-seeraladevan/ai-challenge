"""Desk's tools (Challenge 6): functions the model can ask to call.

Each tool has
  - a description written for the model, as carefully as docs for a new teammate,
  - a Pydantic model for its arguments: the JSON schema sent to the model AND the validation of what comes back,
  - a handler that does the work and returns a JSON-serialisable dict.

ToolBox.run() never raises: bad arguments, unknown IDs and internal failures all come back as a structured
error ({"error": {"type": ..., "message": ..., "hint": ...}}) that is sent to the model as an error result.
Every call is appended to a JSONL log.
"""
import ast
import csv
import json
import math
import operator
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from desk.schemas import ORDER_ID_PATTERN, SKU_PATTERN


class ToolError(Exception):
    def __init__(self, kind, message, hint=None):
        super().__init__(message)
        self.kind, self.message, self.hint = kind, message, hint


@dataclass(frozen=True)
class ToolResult:
    name: str
    input: dict
    ok: bool
    content: dict
    seconds: float

    @property
    def text(self):
        return json.dumps(self.content, ensure_ascii=False)


# --- argument models (the JSON schemas the model sees) -------------------------------------------

class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GetOrderArgs(_Args):
    order_id: str = Field(description="Meridian order ID, e.g. MS-10422. 'MS10422' (no hyphen) is also accepted.")


class SearchCatalogArgs(_Args):
    query: str = Field(description="What the customer is looking for, in words, e.g. '2 inch brass ball valve'. "
                                   "Can also be a SKU.")
    category: Optional[str] = Field(description="Only products in this category, e.g. Valves, Pipe Fittings, Fasteners, "
                                                "Bearings, Hand Tools, Power Tools, Safety & PPE, Electrical, Hydraulics, "
                                                "Pumps, Chemicals & Lubricants. null for all categories.")
    max_price: Optional[float] = Field(description="Only products with a list price (INR) at or below this. null for no limit.")
    in_stock_only: Optional[bool] = Field(description="true to return only products with stock above 0. null or false for all.")


class CheckStockArgs(_Args):
    sku: str = Field(description="Exact Meridian SKU, format MS-XXX-0000, e.g. MS-VLV-0200.")


class CalculateArgs(_Args):
    expression: str = Field(description="One arithmetic expression using numbers, + - * / % ** and brackets, and the "
                                        "functions round(x, digits), min(...), max(...), abs(x). No commas inside "
                                        "numbers: write 637500, not 6,37,500. Example: round(340 * 1875 * (1 - 0.08), 2)")


class SearchPoliciesArgs(_Args):
    query: str = Field(description="A standalone question or topic about Meridian policy, e.g. "
                                   "'apology and compensation for orders delivered late'.")


# --- Challenge 7: agent-only tools ---------------------------------------------------------------

OrderStatus = Literal["pending", "processing", "shipped", "delivered", "delayed", "cancelled", "returned"]


class FindOrdersArgs(_Args):
    customer: str = Field(description="Customer company name or part of it, e.g. 'Apex Industries' or 'Apex'.")
    status: Optional[OrderStatus] = Field(description="Only orders with this status, e.g. 'delayed'. null for all.")


class DraftEmailArgs(_Args):
    to: str = Field(description="Recipient email address, e.g. the customer contact from the order system.")
    subject: str = Field(description="Email subject line.")
    body: str = Field(description="The full email text, ready to send, signed by Meridian Customer Operations.")


class TrackShipmentArgs(_Args):  # GLUE (Break-it: third-party capability)
    tracking_no: str = Field(description="The carrier tracking number from get_order, e.g. SWI136984869.")


class CancelOrderArgs(_Args):  # Challenge 10: a write tool, behind the permission gate
    order_id: str = Field(description="The order to cancel, e.g. MS-10483.")
    reason: str = Field(description="Why it is cancelled, as it should appear in the order notes.")


class IssueRefundArgs(_Args):  # Challenge 10: a write tool, behind the permission gate
    order_id: str = Field(description="The order the refund is for, e.g. MS-10249.")
    amount: float = Field(description="Refund amount in INR, e.g. 2405.00. Must be worked out with calculate first.")
    reason: str = Field(description="Why the refund is due, e.g. 'late delivery credit, delivery-delays policy'.")
    customer_id: str = Field(description="The customer account the refund is paid to: the order's customer_id from "
                                         "get_order, e.g. C014.")  # Challenge 14


class TodoItem(_Args):
    task: str = Field(description="One step of the plan, short and concrete.")
    status: Literal["pending", "in_progress", "done"] = Field(description="Where this step stands.")


class UpdateTodoArgs(_Args):
    items: list[TodoItem] = Field(description="The WHOLE plan, every step with its current status (this replaces "
                                              "the previous list).")


DESCRIPTIONS = {
    "get_order": (
        "Look up one Meridian order in the order system: status (pending, processing, shipped, delivered, delayed, "
        "cancelled, returned), customer, order / promised / ship / delivered dates, carrier and tracking number, "
        "service, notes (for example which SKU is backordered), totals, and every line with SKU, product name, "
        "quantity, discount and price. Use it whenever a question is about a specific order. The data is live; "
        "never guess an order's status."),
    "search_catalog": (
        "Search Meridian's product catalog by description or SKU, optionally filtered by category, maximum price "
        "and stock. Returns up to 5 products with SKU, name, category, unit, list price and stock. Use it to find "
        "the SKU for a product described in words, or to suggest alternatives."),
    "check_stock": (
        "Current stock level, list price and unit for one exact SKU. Use it to check whether a specific product "
        "is in stock or back in stock. If you only have a description, use search_catalog first."),
    "calculate": (
        "Evaluate an arithmetic expression exactly. Use it for EVERY calculation - discounts, totals, credit notes, "
        "percentages, day counts - instead of doing maths in your head. Returns the numeric result."),
    "search_policies": (
        "Search Meridian's policy documents (returns, warranty, shipping, hazardous goods, bulk pricing, credit "
        "terms, refunds and approvals, order changes, delivery delays and compensation, damaged shipments, quotes "
        "and price errors). Returns the most relevant excerpts with citation IDs like [delivery-delays.md#4] and "
        "effective dates. Use it before stating any Meridian rule, fee, threshold or time limit."),
    "find_orders": (
        "List a customer's orders from the order system, optionally only those with one status (for example "
        "'delayed'). Returns each order's ID, status, order / promised / delivered dates, days past the promised "
        "date for open orders, total and notes, plus the customer's contact name and email. Use it when you know "
        "the customer but not the order IDs; then use get_order for the full details of an order."),
    "draft_email": (
        "Save an email DRAFT to the outbox folder for a person to review. It does NOT send anything - nothing "
        "leaves Meridian. Returns the file path of the saved draft. Use it once per email; write the complete "
        "text, with no placeholders."),
    "track_shipment": (  # GLUE (Break-it: third-party capability)
        "Live tracking events from the carrier for one shipment: current status and every scan with time and "
        "location. Only SwiftLine Logistics is connected (tracking numbers starting SWI). Get the tracking "
        "number from get_order first."),
    "cancel_order": (
        "Cancel an order in the order system. This CHANGES live data and cannot be undone by Desk. Only pending "
        "or processing orders can be cancelled. Every call goes through the permission gate: it may need a "
        "person's approval or be refused."),
    "issue_refund": (
        "Issue a refund (or credit note) for an order. This MOVES MONEY and cannot be undone by Desk. The amount "
        "must come from calculate, and refunds on one order may not exceed its total. Every call goes through "
        "the permission gate: larger refunds need a manager's approval and some are refused."),
    "update_todo": (
        "Write or update your plan for the task as a checklist. Call it first with every step you intend to take, "
        "then again whenever a step is done or the plan changes, always sending the whole list."),
}


# --- the safe calculator --------------------------------------------------------------------------

_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
           ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow}
_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCS = {"round": round, "min": min, "max": max, "abs": abs}


def safe_eval(expression):
    """Evaluate arithmetic only. Anything else (names, attributes, calls to other functions, strings) is refused."""
    if len(expression) > 300:
        raise ToolError("invalid_expression", "expression is longer than 300 characters")
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except SyntaxError as exc:
        raise ToolError("invalid_expression", f"not a valid expression: {exc.msg}",
                        "write plain arithmetic, e.g. 340 * 1875 * 0.92") from None

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Pow) and (abs(right) > 100 or abs(left) > 1e6):
                raise ToolError("invalid_expression", "exponent or base too large")
            return _BINOPS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
            return _UNARY[type(node.op)](ev(node.operand))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS \
                and not node.keywords:
            return _FUNCS[node.func.id](*[ev(a) for a in node.args])
        raise ToolError("invalid_expression", f"'{ast.unparse(node)}' is not allowed",
                        "only numbers, + - * / // % **, brackets and round/min/max/abs are allowed")

    try:
        result = ev(tree)
    except ZeroDivisionError:
        raise ToolError("math_error", "division by zero") from None
    except TypeError as exc:
        raise ToolError("invalid_expression", str(exc)) from None
    if isinstance(result, float) and not math.isfinite(result):
        raise ToolError("math_error", "result is not a finite number")
    return result


# --- the toolbox ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type
    handler: object

    def definition(self, description=None):
        return {"name": self.name, "description": description or self.description,
                "input_schema": self.args_model.model_json_schema(), "strict": True}


class ToolBox:
    def __init__(self, db_path="data/orders.db", catalog_path="data/catalog.csv", policy_search=None,
                 log_path="logs/tool_calls.jsonl", today=None):
        self.db_path, self.catalog_path = Path(db_path), Path(catalog_path)
        self.policy_search = policy_search  # callable(query) -> list of Hit, created lazily by the caller
        self.log_path = Path(log_path) if log_path else None
        self.today = today or date.today()
        self._catalog = None
        self._bm25 = None
        self.tools = {t.name: t for t in (
            Tool("get_order", DESCRIPTIONS["get_order"], GetOrderArgs, self._get_order),
            Tool("search_catalog", DESCRIPTIONS["search_catalog"], SearchCatalogArgs, self._search_catalog),
            Tool("check_stock", DESCRIPTIONS["check_stock"], CheckStockArgs, self._check_stock),
            Tool("calculate", DESCRIPTIONS["calculate"], CalculateArgs, self._calculate),
            Tool("search_policies", DESCRIPTIONS["search_policies"], SearchPoliciesArgs, self._search_policies),
        )}

    def add_agent_tools(self, outbox="outbox", todo=False, carrier=None, ledger=None):
        """Challenge 7: find_orders and draft_email (plus update_todo for the planning stretch, and
        track_shipment when a carrier client is given). Challenge 10: cancel_order and issue_refund when a
        ledger (desk.ledger.Ledger) is given - orders.db stays the read-only seed, changes go to the ledger."""
        self.outbox = Path(outbox)
        self.todo = []
        extra = [Tool("find_orders", DESCRIPTIONS["find_orders"], FindOrdersArgs, self._find_orders),
                 Tool("draft_email", DESCRIPTIONS["draft_email"], DraftEmailArgs, self._draft_email)]
        if ledger is not None:
            self.ledger = ledger
            extra += [Tool("cancel_order", DESCRIPTIONS["cancel_order"], CancelOrderArgs, self._cancel_order),
                      Tool("issue_refund", DESCRIPTIONS["issue_refund"], IssueRefundArgs, self._issue_refund)]
        if carrier is not None:  # GLUE (Break-it: third-party capability)
            self.carrier = carrier
            extra.append(Tool("track_shipment", DESCRIPTIONS["track_shipment"], TrackShipmentArgs,
                              lambda args: self.carrier.track(args.tracking_no)))
        if todo:
            extra.append(Tool("update_todo", DESCRIPTIONS["update_todo"], UpdateTodoArgs, self._update_todo))
        self.tools.update({t.name: t for t in extra})
        return self

    def definitions(self, descriptions=None):
        """Tool definitions for the model. `descriptions` overrides some descriptions (used by the stretch test)."""
        descriptions = descriptions or {}
        return [t.definition(descriptions.get(t.name)) for t in self.tools.values()]

    def run(self, name, raw_input):
        start = time.perf_counter()
        tool = self.tools.get(name)
        try:
            if tool is None:
                raise ToolError("unknown_tool", f"there is no tool named {name!r}", f"available: {', '.join(self.tools)}")
            try:
                args = tool.args_model.model_validate(raw_input or {})
            except ValidationError as exc:
                detail = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in exc.errors())
                raise ToolError("invalid_arguments", detail) from None
            content, ok = tool.handler(args), True
        except ToolError as exc:
            content, ok = {"error": {"type": exc.kind, "message": exc.message, **({"hint": exc.hint} if exc.hint else {})}}, False
        except Exception as exc:  # a broken tool must not crash the conversation
            content, ok = {"error": {"type": "internal_error", "message": f"{type(exc).__name__}: {exc}"}}, False
        result = ToolResult(name, raw_input or {}, ok, content, time.perf_counter() - start)
        self._log(result)
        return result

    def _log(self, r):
        if not self.log_path:
            return
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"time": datetime.now().isoformat(timespec="seconds"), "tool": r.name, "input": r.input, "ok": r.ok,
                 "error": None if r.ok else r.content["error"]["type"], "seconds": round(r.seconds, 4),
                 "result_chars": len(r.text)}
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    # --- data --------------------------------------------------------------------------------------
    def catalog(self):
        if self._catalog is None:
            with self.catalog_path.open(newline="", encoding="utf-8") as f:
                self._catalog = {r["sku"]: r for r in csv.DictReader(f)}
        return self._catalog

    @staticmethod
    def _product(row):
        return {"sku": row["sku"], "name": row["name"], "category": row["category"], "unit": row["unit"],
                "unit_price": float(row["unit_price"]), "stock": int(row["stock"])}

    # --- handlers ------------------------------------------------------------------------------------
    def _get_order(self, args):
        m = ORDER_ID_PATTERN.match(args.order_id.strip().upper())
        if not m:
            raise ToolError("invalid_arguments", f"{args.order_id!r} is not a Meridian order ID",
                            "order IDs look like MS-12345")
        order_id = f"MS-{m.group(1)}"
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        try:
            order = con.execute("SELECT o.*, c.name AS customer FROM orders o JOIN customers c ON c.id = o.customer_id "
                                "WHERE o.id = ?", (order_id,)).fetchone()
            if order is None:
                raise ToolError("not_found", f"no order {order_id} in the order system",
                                "check the order number with the customer")
            lines = con.execute("SELECT * FROM order_lines WHERE order_id = ? ORDER BY line_no", (order_id,)).fetchall()
        finally:
            con.close()
        catalog = self.catalog()
        out = {k: order[k] for k in ("id", "customer", "customer_id", "status", "po_number", "order_date",
                                     "promised_date", "ship_date", "delivered_date", "service", "carrier", "tracking_no", "subtotal", "shipping_fee",
                                     "total", "notes")}
        if out["status"] not in ("delivered", "cancelled", "returned") and out["promised_date"]:
            late = (self.today - date.fromisoformat(out["promised_date"])).days
            out["days_past_promised_date"] = max(0, late)
        out["as_of"] = self.today.isoformat()
        out["lines"] = [{"line_no": l["line_no"], "sku": l["sku"], "name": catalog.get(l["sku"], {}).get("name", "?"),
                         "qty": l["qty"], "discount_pct": l["discount_pct"], "unit_price": l["unit_price"],
                         "line_total": l["line_total"]} for l in lines]
        return out

    def _search_catalog(self, args):
        from desk.retrieval import keyword_tokens
        rows = list(self.catalog().values())
        if self._bm25 is None:
            from rank_bm25 import BM25Okapi
            self._bm25 = BM25Okapi([keyword_tokens(f"{r['sku']} {r['name']} {r['category']} {r['specs']}") for r in rows])
        scores = self._bm25.get_scores(keyword_tokens(args.query))
        ranked = [r for s, r in sorted(zip(scores, rows), key=lambda x: -x[0]) if s > 0]
        def keep(r):
            return ((not args.category or args.category.lower() in r["category"].lower())
                    and (args.max_price is None or float(r["unit_price"]) <= args.max_price)
                    and (not args.in_stock_only or int(r["stock"]) > 0))
        results = [self._product(r) for r in ranked if keep(r)][:5]
        return {"query": args.query, "results": results,
                **({} if results else {"note": "no matching products; try fewer or different words"})}

    def _check_stock(self, args):
        sku = args.sku.strip().upper()
        if not SKU_PATTERN.match(sku):
            raise ToolError("invalid_arguments", f"{args.sku!r} is not a Meridian SKU", "SKUs look like MS-VLV-0200")
        row = self.catalog().get(sku)
        if row is None:
            raise ToolError("not_found", f"no product {sku} in the catalog", "use search_catalog to find the right SKU")
        p = self._product(row)
        return {**p, "in_stock": p["stock"] > 0}

    def _calculate(self, args):
        return {"expression": args.expression, "result": safe_eval(args.expression)}

    def _find_orders(self, args):
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        try:
            sql = ("SELECT o.id, o.status, o.order_date, o.promised_date, o.delivered_date, o.total, o.notes, "
                   "c.name AS customer, c.contact_name, c.email FROM orders o JOIN customers c ON c.id = o.customer_id "
                   "WHERE lower(c.name) LIKE ?")
            params = [f"%{args.customer.strip().lower()}%"]
            if args.status:
                sql += " AND o.status = ?"
                params.append(args.status)
            rows = con.execute(sql + " ORDER BY o.id", params).fetchall()
        finally:
            con.close()
        if not rows:
            raise ToolError("not_found", f"no orders for a customer matching {args.customer!r}"
                            + (f" with status {args.status}" if args.status else ""),
                            "check the customer name, or try without a status filter")
        customers = {r["customer"]: {"customer": r["customer"], "contact_name": r["contact_name"], "email": r["email"]}
                     for r in rows}
        orders = []
        for r in rows[:50]:
            o = {k: r[k] for k in ("id", "customer", "status", "order_date", "promised_date", "delivered_date",
                                   "total", "notes")}
            if o["status"] not in ("delivered", "cancelled", "returned") and o["promised_date"]:
                o["days_past_promised_date"] = max(0, (self.today - date.fromisoformat(o["promised_date"])).days)
            orders.append(o)
        return {"customers": list(customers.values()), "count": len(rows), "orders": orders, "as_of": self.today.isoformat(),
                **({"note": f"showing the first 50 of {len(rows)}"} if len(rows) > 50 else {})}

    def _draft_email(self, args):
        import re
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", args.to.strip()):
            raise ToolError("invalid_arguments", f"{args.to!r} is not an email address")
        if not args.subject.strip() or not args.body.strip():
            raise ToolError("invalid_arguments", "subject and body must not be empty")
        self.outbox.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^a-z0-9]+", "-", args.subject.lower()).strip("-")[:50] or "draft"
        path = self.outbox / f"{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}-{slug}.md"
        n = 2
        while path.exists():  # never overwrite an earlier draft
            path = path.with_name(f"{path.stem.rsplit('~', 1)[0]}~{n}.md")
            n += 1
        path.write_text(f"To: {args.to.strip()}\nSubject: {args.subject.strip()}\nStatus: DRAFT - not sent\n\n"
                        f"{args.body.strip()}\n", encoding="utf-8")
        return {"saved_to": str(path), "sent": False, "note": "Draft saved for review. Nothing was sent."}

    def _order_row(self, order_id):
        return self._get_order(GetOrderArgs(order_id=order_id))  # raises not_found / invalid_arguments

    def _cancel_order(self, args):
        order = self._order_row(args.order_id)
        if order["status"] not in ("pending", "processing", "delayed"):
            raise ToolError("not_allowed", f"{order['id']} is {order['status']}; only pending, processing or "
                                           f"delayed (not yet shipped) orders can be cancelled")
        return self.ledger.cancel(order["id"], args.reason)

    def _issue_refund(self, args):
        order = self._order_row(args.order_id)
        if args.amount <= 0:
            raise ToolError("invalid_arguments", "the amount must be positive")
        return self.ledger.refund(order["id"], round(args.amount, 2), args.reason, order["total"],
                                  account=args.customer_id.strip().upper())

    def _update_todo(self, args):
        self.todo = [i.model_dump() for i in args.items]
        counts = {s: sum(1 for i in self.todo if i["status"] == s) for s in ("pending", "in_progress", "done")}
        return {"todo": self.todo, "counts": counts}

    def _search_policies(self, args):
        if self.policy_search is None:
            raise ToolError("unavailable", "policy search is not set up", "run `desk ingest` first")
        hits = self.policy_search(args.query)
        return {"query": args.query, "excerpts": [
            {"id": h.id, "effective": h.effective or None, "note": h.note or None, "text": h.text} for h in hits]}
