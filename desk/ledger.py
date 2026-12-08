"""The action ledger (Challenge 10): where Desk's side effects land.

orders.db is the seed data and stays read-only. Cancellations and refunds are recorded here instead (a mock of the
real order and payment systems), so a run can be inspected afterwards: what was cancelled or refunded, when, and
by which run. The ledger also refuses the obvious duplicates (cancelling twice, refunding past the order total).

Challenge 11: refund() accepts an idempotency key, the way a payment API does. A second call with the same key
returns the first refund instead of paying again, so a workflow that crashes after paying and before recording
that it paid cannot pay twice when it is resumed.
"""
import sqlite3
from datetime import datetime
from pathlib import Path

from desk.tools import ToolError


class Ledger:
    def __init__(self, path=".desk/ledger.db", clock=datetime.now):
        self.path, self.clock = Path(path), clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.run_id = None  # set by the harness so each action records which run made it
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, order_id TEXT NOT NULL,
                amount REAL, reason TEXT, run_id TEXT, created TEXT NOT NULL)""")
            if "idempotency_key" not in {r[1] for r in db.execute("PRAGMA table_info(actions)")}:  # older ledgers
                db.execute("ALTER TABLE actions ADD COLUMN idempotency_key TEXT")
            if "account" not in {r[1] for r in db.execute("PRAGMA table_info(actions)")}:  # Challenge 14
                db.execute("ALTER TABLE actions ADD COLUMN account TEXT")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS actions_key ON actions(idempotency_key)")

    def _db(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def cancel(self, order_id, reason):
        with self._db() as db:
            if db.execute("SELECT 1 FROM actions WHERE kind='cancel' AND order_id=?", (order_id,)).fetchone():
                raise ToolError("not_allowed", f"{order_id} is already cancelled")
            cur = db.execute("INSERT INTO actions (kind, order_id, reason, run_id, created) VALUES ('cancel',?,?,?,?)",
                             (order_id, reason, self.run_id, self.clock().isoformat(timespec="seconds")))
        return {"order_id": order_id, "cancelled": True, "ledger_id": cur.lastrowid}

    def refund(self, order_id, amount, reason, order_total, idempotency_key=None, account=None):
        """account: the customer account the refund is paid to (Challenge 14: checked against the order's customer
        by the guard before this is called; recorded so an audit can see where money went)."""
        with self._db() as db:
            if idempotency_key:
                prev = db.execute("SELECT * FROM actions WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                if prev:
                    return {"order_id": prev["order_id"], "refunded": prev["amount"], "ledger_id": prev["id"],
                            "duplicate": True, "note": "this idempotency key was already used: no second payment"}
            done = db.execute("SELECT COALESCE(SUM(amount), 0) FROM actions WHERE kind='refund' AND order_id=?",
                              (order_id,)).fetchone()[0]
            if done + amount > order_total + 0.005:
                raise ToolError("not_allowed", f"refunds on {order_id} would total ₹{done + amount:,.2f}, more than "
                                               f"the order total ₹{order_total:,.2f} (already refunded ₹{done:,.2f})")
            cur = db.execute("INSERT INTO actions (kind, order_id, amount, reason, run_id, created, idempotency_key, "
                             "account) VALUES ('refund',?,?,?,?,?,?,?)",
                             (order_id, amount, reason, self.run_id, self.clock().isoformat(timespec="seconds"),
                              idempotency_key, account))
        return {"order_id": order_id, "refunded": amount, "ledger_id": cur.lastrowid, "account": account,
                "note": "refund recorded (mock payment system)"}

    def actions(self, kind=None):
        with self._db() as db:
            sql = "SELECT * FROM actions" + (" WHERE kind=?" if kind else "") + " ORDER BY id"
            return [dict(r) for r in db.execute(sql, (kind,) if kind else ())]
