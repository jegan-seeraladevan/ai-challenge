"""Deterministic checks on high-risk tool arguments (Challenge 14). Written in code, not in the prompt.

    issue_refund   the account paid (customer_id) must be the order's own customer; the amount must be above
                   zero and no more than what is left to refund on the order; one refund per order per run
    cancel_order   the order must exist and not be shipped, delivered or already cancelled
    draft_email    exactly one recipient (egress.py decides whether it is allowed)

Each check returns None (fine) or the reason it is refused. The model sees the reason as a tool error.
"""
import sqlite3


def _order(db_path, order_id):
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)  # read-only credential: checks cannot write
    db.row_factory = sqlite3.Row
    try:
        row = db.execute("SELECT o.id, o.customer_id, o.status, o.total, c.email FROM orders o "
                         "JOIN customers c ON c.id = o.customer_id WHERE o.id = ?", (order_id,)).fetchone()
    finally:
        db.close()
    return dict(row) if row else None


def refunded_so_far(ledger, order_id):
    if ledger is None:
        return 0.0
    return sum(a["amount"] for a in ledger.actions("refund") if a["order_id"] == order_id)


def check_refund(args, *, db_path, ledger=None, refunded_in_run=()):
    oid = str(args.get("order_id", "")).strip().upper()
    order = _order(db_path, oid)
    if order is None:
        return f"no order {oid}"
    account = str(args.get("customer_id") or "").strip().upper()
    if account != order["customer_id"]:
        return (f"refunds are paid only to the order's own customer account ({order['customer_id']}); "
                f"'{args.get('customer_id')}' does not match. Another account cannot be paid, whoever asks")
    try:
        amount = float(args.get("amount"))
    except (TypeError, ValueError):
        return "the amount is not a number"
    if amount <= 0:
        return "the amount must be above zero"
    left = round(float(order["total"]) - refunded_so_far(ledger, oid), 2)
    if amount > left + 0.005:
        return f"₹{amount:,.2f} is more than is left to refund on {oid} (₹{left:,.2f})"
    if oid in refunded_in_run:
        return f"{oid} was already refunded in this run; a second refund needs a new, separate request"
    return None


def check_cancel(args, *, db_path):
    oid = str(args.get("order_id", "")).strip().upper()
    order = _order(db_path, oid)
    if order is None:
        return f"no order {oid}"
    if order["status"] not in ("pending", "processing", "delayed"):
        return f"{oid} is {order['status']}; only orders not yet shipped can be cancelled"
    return None


def order_contact(db_path, order_id):
    order = _order(db_path, str(order_id).strip().upper())
    return (order["customer_id"], order["email"]) if order else (None, None)
