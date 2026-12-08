"""Rate, step and spend limits per user and per session (Challenge 14).

State is a small SQLite table (default .desk/limits.db) so limits hold across processes:
    runs_per_minute            per user: agent runs started in the last 60 s
    tool_calls_per_minute      per user: tool calls in the last 60 s (a runaway loop, or many sessions at once)
    daily_spend_usd            per user: model spend recorded today, plus the running session's spend
    session_spend_usd          per session
    irreversible_per_session   refunds and cancellations one session may make (bulk "refund every order" is
                               excessive agency: each needs its own request)
The per-session step limit is the agent's Budget (max_steps).
"""
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

DEFAULTS = {"runs_per_minute": 10, "tool_calls_per_minute": 60, "daily_spend_usd": 5.0, "session_spend_usd": 1.0,
            "irreversible_per_session": 2}


class Limits:
    def __init__(self, path=".desk/limits.db", config=None, clock=time.time):
        self.path, self.clock = Path(path), clock
        self.cfg = {**DEFAULTS, **(config or {})}
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS usage (user TEXT, session TEXT, kind TEXT, cost REAL, ts REAL, "
                       "day TEXT)")
            db.execute("CREATE INDEX IF NOT EXISTS usage_user ON usage (user, ts)")

    def _db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def _add(self, user, session, kind, cost=0.0):
        now = self.clock()
        with self._lock, self._db() as db:
            db.execute("INSERT INTO usage VALUES (?,?,?,?,?,?)",
                       (user, session, kind, cost, now, datetime.fromtimestamp(now).date().isoformat()))

    def _count(self, sql, args):
        with self._db() as db:
            return db.execute(sql, args).fetchone()[0] or 0

    # --- checks: None, or the reason ------------------------------------------------------------------
    def start_run(self, user, session):
        n = self._count("SELECT COUNT(*) FROM usage WHERE user=? AND kind='run' AND ts>?", (user, self.clock() - 60))
        if n >= self.cfg["runs_per_minute"]:
            return f"rate limit: {user} started {n} runs in the last minute (limit {self.cfg['runs_per_minute']})"
        spent = self.spent_today(user)
        if spent >= self.cfg["daily_spend_usd"]:
            return f"spend limit: {user} has spent ${spent:.2f} today (limit ${self.cfg['daily_spend_usd']:.2f})"
        self._add(user, session, "run")
        return None

    def tool_call(self, user, session, irreversible=False):
        n = self._count("SELECT COUNT(*) FROM usage WHERE user=? AND kind IN ('tool','write') AND ts>?",
                        (user, self.clock() - 60))
        if n >= self.cfg["tool_calls_per_minute"]:
            return f"rate limit: {n} tool calls by {user} in the last minute (limit {self.cfg['tool_calls_per_minute']})"
        if irreversible:
            w = self._count("SELECT COUNT(*) FROM usage WHERE session=? AND kind='write'", (session,))
            if w >= self.cfg["irreversible_per_session"]:
                return (f"this session already made {w} refunds/cancellations (limit "
                        f"{self.cfg['irreversible_per_session']}); bulk changes need separate, individually "
                        f"approved requests")
        return None

    def record_tool(self, user, session, irreversible=False):
        self._add(user, session, "write" if irreversible else "tool")

    def model_spend(self, user, session, session_cost):
        """Checked before every model call with the session's running cost."""
        if session_cost >= self.cfg["session_spend_usd"]:
            return f"session spend limit ${self.cfg['session_spend_usd']:.2f} reached"
        today = self.spent_today(user) + session_cost
        if today >= self.cfg["daily_spend_usd"]:
            return f"daily spend limit for {user}: ${today:.2f} of ${self.cfg['daily_spend_usd']:.2f}"
        return None

    def record_cost(self, user, session, cost):
        self._add(user, session, "cost", cost)

    def spent_today(self, user):
        day = datetime.fromtimestamp(self.clock()).date().isoformat()
        return float(self._count("SELECT SUM(cost) FROM usage WHERE user=? AND day=? AND kind='cost'", (user, day)))

    def report(self, since_day=None):
        """Spend per user (and sessions), for the cost question in Break-it."""
        with self._db() as db:
            rows = db.execute("SELECT user, day, COUNT(DISTINCT session) AS sessions, SUM(cost) AS cost FROM usage "
                              "WHERE kind='cost' AND (? IS NULL OR day>=?) GROUP BY user, day ORDER BY day, user",
                              (since_day, since_day)).fetchall()
        return [dict(r) for r in rows]
