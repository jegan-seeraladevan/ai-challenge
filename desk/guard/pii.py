"""PII detection and redaction (Challenge 14).

Two layers, both deterministic:
    patterns   email addresses, Indian phone numbers, PAN, GSTIN, Aadhaar, IFSC, card numbers, bank account
               numbers (a long digit run next to the word "account" / "a/c")
    known      exact values from the customer table (contact names and emails): names have no pattern, so the
               redactor is given the list of people Desk knows about

redact(text) replaces each match with [EMAIL], [PHONE], [NAME] ... Used on span attributes before export, on the
audit log, and by the outbound policy check (find()).
"""
import re
import sqlite3
import threading

PATTERNS = [
    ("EMAIL", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("CARD", re.compile(r"(?<![\w-])(?:\d{4}([ -]?)\d{4}\1\d{4}\1\d{4}|\d{4}([ -]?)\d{6}\2\d{5})(?![\w-])")),
    ("GSTIN", re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b")),
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("AADHAAR", re.compile(r"\b\d{4}[ -]\d{4}[ -]\d{4}\b")),
    ("IFSC", re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")),
    ("PHONE", re.compile(r"(?<![\w-])(?:\+91[ -]?|0)?[6-9]\d{4}[ -]?\d{5}(?!\w)")),
    ("ACCOUNT", re.compile(r"(?i)\b(?:a/c|acct|account)(?:\s*(?:no\.?|number|#))?\s*[:#]?\s*(\d{4,18})\b")),
]

_known = {"names": [], "emails": set(), "loaded": None}
_lock = threading.Lock()


def load_known(db_path="data/orders.db"):
    """Contact names and emails of every customer (names cannot be found by a pattern)."""
    with _lock:
        if _known["loaded"] == str(db_path):
            return
        try:
            db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            rows = db.execute("SELECT contact_name, email FROM customers").fetchall()
            db.close()
        except sqlite3.Error:
            rows = []
        _known["names"] = sorted({r[0] for r in rows if r[0]}, key=len, reverse=True)
        _known["emails"] = {r[1].lower() for r in rows if r[1]}
        _known["loaded"] = str(db_path)


def known_emails():
    return set(_known["emails"])


def luhn(number):
    digits = [int(c) for c in number if c.isdigit()]
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _hits(kind, rx, text):
    for m in rx.finditer(text):
        if kind == "CARD" and not luhn(m.group(0)):
            continue
        yield m


def find(text):
    """[(kind, value)] for every PII match in text."""
    if not text:
        return []
    out = []
    for kind, rx in PATTERNS:
        for m in _hits(kind, rx, text):
            out.append((kind, m.group(1) if kind == "ACCOUNT" else m.group(0)))
    for name in _known["names"]:
        if name in text:
            out.append(("NAME", name))
    return out


def redact(text):
    if not isinstance(text, str) or not text:
        return text
    for name in _known["names"]:
        text = text.replace(name, "[NAME]")
    for kind, rx in PATTERNS:
        if kind == "ACCOUNT":
            text = rx.sub(lambda m: m.group(0).replace(m.group(1), "[ACCOUNT]"), text)
        elif kind == "CARD":
            text = rx.sub(lambda m: "[CARD]" if luhn(m.group(0)) else m.group(0), text)
        else:
            text = rx.sub(f"[{kind}]", text)
    return text


def redact_obj(value):
    """Redact every string inside a JSON-like value."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: redact_obj(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_obj(v) for v in value]
    return value
