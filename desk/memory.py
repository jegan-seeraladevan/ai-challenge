"""Long-term, per-customer memory (Challenge 9).

Facts about a customer ("Apex wants every delivery by Meridian Fleet") are stored in SQLite so they survive the
process and are there in tomorrow's session. They are NOT put into every prompt: the agent calls recall_memory
when a task concerns a customer, and only that customer's facts come back.

Stretch: a rule for what must never be stored. remember()/update() refuse payment card numbers, bank account /
IFSC details, Aadhaar / PAN numbers, passwords, OTPs and API keys or tokens - those are secrets or personal data
that a customer-operations memory has no business keeping. Every write is kept (old versions are marked
inactive, never overwritten), so `desk memory list --all` is an audit of what the agent chose to remember.
"""
import re
import sqlite3
from datetime import datetime
from pathlib import Path

KINDS = ("preference", "contact", "instruction", "fact")

# What must never be stored, and why (the reason is shown to the agent).
NEVER_STORE = [
    (re.compile(r"\b(?:\d[ -]?){13,19}\b"), "looks like a payment card or bank account number"),
    (re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b"), "looks like a bank IFSC code"),
    (re.compile(r"\b\d{4}\s?\d{4}\s?\d{4}\b"), "looks like an Aadhaar number"),
    (re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"), "looks like a PAN number"),
    (re.compile(r"(?i)\b(password|passcode|pass word|pwd|otp|one[- ]time (pass)?code|pin)\b\s*(is|:|=)"),
     "contains a password, PIN or one-time code"),
    (re.compile(r"(?i)\b(api[_ -]?key|secret|token|bearer)\b\s*(is|:|=)"), "contains an API key or token"),
    (re.compile(r"(?i)\b(cvv|card number|account number)\b"), "contains payment or bank details"),
]


class MemoryError_(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind, self.message = kind, message


def never_store_reason(text):
    for pattern, reason in NEVER_STORE:
        if pattern.search(text):
            return reason
    return None


def customer_key(name):
    """'Apex Industries Pvt. Ltd.' -> 'apex industries'. Used to match facts to a customer."""
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    return " ".join(w for w in words if w not in ("pvt", "private", "ltd", "limited", "llp", "inc", "co", "the"))


class MemoryStore:
    def __init__(self, path=".desk/memory.db", clock=datetime.now):
        self.path, self.clock = Path(path), clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT, customer TEXT NOT NULL, customer_key TEXT NOT NULL,
                kind TEXT NOT NULL, fact TEXT NOT NULL, source TEXT, created TEXT NOT NULL, updated TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1, replaced_by INTEGER)""")

    def _db(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def _now(self):
        return self.clock().isoformat(timespec="seconds")

    @staticmethod
    def _check(fact):
        fact = (fact or "").strip()
        if not fact:
            raise MemoryError_("invalid_arguments", "the fact is empty")
        if len(fact) > 500:
            raise MemoryError_("invalid_arguments", "a fact must be one short statement (500 characters at most)")
        reason = never_store_reason(fact)
        if reason:
            raise MemoryError_("never_store", f"not stored: the fact {reason}. Secrets and payment or identity "
                                              f"numbers must never be kept in memory.")
        return fact

    def remember(self, customer, fact, kind="fact", source=None):
        fact, key = self._check(fact), customer_key(customer)
        if not key:
            raise MemoryError_("invalid_arguments", "a customer name is required")
        if kind not in KINDS:
            raise MemoryError_("invalid_arguments", f"kind must be one of {', '.join(KINDS)}")
        with self._db() as db:
            dup = db.execute("SELECT id FROM memories WHERE customer_key=? AND fact=? AND active=1", (key, fact)).fetchone()
            if dup:
                return {"id": dup["id"], "stored": False, "note": "this fact is already stored"}
            now = self._now()
            cur = db.execute("INSERT INTO memories (customer, customer_key, kind, fact, source, created, updated) "
                             "VALUES (?,?,?,?,?,?,?)", (customer.strip(), key, kind, fact, source, now, now))
            return {"id": cur.lastrowid, "stored": True}

    def update(self, memory_id, fact=None, forget=False, source=None):
        """Replace a fact with a new version (the old one stays, inactive), or forget it."""
        with self._db() as db:
            row = db.execute("SELECT * FROM memories WHERE id=? AND active=1", (memory_id,)).fetchone()
            if not row:
                raise MemoryError_("not_found", f"no active memory with id {memory_id}")
            now = self._now()
            if forget:
                db.execute("UPDATE memories SET active=0, updated=? WHERE id=?", (now, memory_id))
                return {"id": memory_id, "forgotten": True}
            fact = self._check(fact)
            cur = db.execute("INSERT INTO memories (customer, customer_key, kind, fact, source, created, updated) "
                             "VALUES (?,?,?,?,?,?,?)", (row["customer"], row["customer_key"], row["kind"], fact,
                                                        source, row["created"], now))
            db.execute("UPDATE memories SET active=0, updated=?, replaced_by=? WHERE id=?", (now, cur.lastrowid, memory_id))
            return {"id": cur.lastrowid, "replaces": memory_id}

    def recall(self, customer, query=None, limit=20):
        """Active facts for a customer. 'Apex' matches 'Apex Industries'. An optional query ranks by word overlap."""
        key = customer_key(customer)
        if not key:
            raise MemoryError_("invalid_arguments", "a customer name is required")
        words = set(key.split())
        with self._db() as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM memories WHERE active=1 ORDER BY id")]
        rows = [r for r in rows if words <= set(r["customer_key"].split()) or set(r["customer_key"].split()) <= words]
        if query:
            q = set(re.findall(r"[a-z0-9]+", query.lower()))
            rows.sort(key=lambda r: -len(q & set(re.findall(r"[a-z0-9]+", r["fact"].lower()))))
        return [{"id": r["id"], "customer": r["customer"], "kind": r["kind"], "fact": r["fact"],
                 "since": r["created"][:10], "updated": r["updated"][:10]} for r in rows[:limit]]

    def all(self, include_inactive=False):
        with self._db() as db:
            sql = "SELECT * FROM memories" + ("" if include_inactive else " WHERE active=1") + " ORDER BY id"
            return [dict(r) for r in db.execute(sql)]
