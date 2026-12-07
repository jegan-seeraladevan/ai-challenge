"""The action ledger (Challenge 10): where Desk's side effects land.

orders.db is the seed data and stays read-only. Cancellations and refunds are recorded here instead (a mock of the
real order and payment systems), so a run can be inspected afterwards: what was cancelled or refunded, when, and
by which run. The ledger also refuses the obvious duplicates (cancelling twice, refunding past the order total).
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

    def refund(self, order_id, amount, reason, order_total):
        with self._db() as db:
            done = db.execute("SELECT COALESCE(SUM(amount), 0) FROM actions WHERE kind='refund' AND order_id=?",
                              (order_id,)).fetchone()[0]
            if done + amount > order_total + 0.005:
                raise ToolError("not_allowed", f"refunds on {order_id} would total ₹{done + amount:,.2f}, more than "
                                               f"the order total ₹{order_total:,.2f} (already refunded ₹{done:,.2f})")
            cur = db.execute("INSERT INTO actions (kind, order_id, amount, reason, run_id, created) "
                             "VALUES ('refund',?,?,?,?,?)",
                             (order_id, amount, reason, self.run_id, self.clock().isoformat(timespec="seconds")))
        return {"order_id": order_id, "refunded": amount, "ledger_id": cur.lastrowid,
                "note": "refund recorded (mock payment system)"}

    def actions(self, kind=None):
        with self._db() as db:
            sql = "SELECT * FROM actions" + (" WHERE kind=?" if kind else "") + " ORDER BY id"
            return [dict(r) for r in db.execute(sql, (kind,) if kind else ())]
