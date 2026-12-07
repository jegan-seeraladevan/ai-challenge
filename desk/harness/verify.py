"""Validators (Challenge 10): the checks behind self-verification and the verify-before-finish hook.

check_draft(path) looks at one saved draft email:
  - it names at least one order ID, and every order ID it names exists in orders.db
  - the recipient is the email on record for that order's customer
  - no placeholders are left ([Name], {{amount}}, <order>, XXX, TBD, ...)
"""
import re
import sqlite3
from pathlib import Path

ORDER_ID = re.compile(r"\bMS-?(\d{5})\b")
PLACEHOLDER = re.compile(r"\[[A-Z][A-Za-z ]{1,30}\]|\{\{.*?\}\}|<[a-z_ ]{2,30}>|\bXXX+\b|\bTBD\b|\bTODO\b|\[insert", re.I)


def read_draft(path):
    text = Path(path).read_text(encoding="utf-8")
    head, _, body = text.partition("\n\n")
    fields = dict(line.split(": ", 1) for line in head.splitlines() if ": " in line)
    return fields.get("To", "").strip(), fields.get("Subject", "").strip(), body


def check_draft(path, db_path="data/orders.db"):
    """Returns a list of problems (empty when the draft passes)."""
    try:
        to, subject, body = read_draft(path)
    except OSError as exc:
        return [f"cannot read the draft: {exc}"]
    problems = []
    ids = sorted({f"MS-{m}" for m in ORDER_ID.findall(subject + "\n" + body)})
    if not ids:
        problems.append("it does not reference any order ID (MS-xxxxx)")
    db = sqlite3.connect(db_path)
    try:
        emails = set()
        for oid in ids:
            row = db.execute("SELECT c.email FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.id = ?",
                             (oid,)).fetchone()
            if row is None:
                problems.append(f"it references {oid}, which is not a real order")
            else:
                emails.add((row[0] or "").lower())
    finally:
        db.close()
    if emails and to.lower() not in emails:
        problems.append(f"it is addressed to {to}, but the order's customer contact is {', '.join(sorted(emails))}")
    placeholders = sorted(set(m.group(0) for m in PLACEHOLDER.finditer(subject + "\n" + body)))
    if placeholders:
        problems.append(f"it still contains placeholders: {', '.join(placeholders)}")
    return problems
