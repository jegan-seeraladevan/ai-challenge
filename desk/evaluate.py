"""Field-level accuracy of extracted OrderRequests against hand labels (Challenge 3).

Every labelled email is scored field by field. An email that landed in needs_review (no result) counts as
wrong on every field, so the score reflects the whole pipeline, not only the emails that happened to pass.

The SKU check covers every extracted email (labelled or not): each SKU the model filled in is checked
against catalog.csv (does it exist?) and against the email text (was it actually written there, or guessed?).
"""
import csv
import json
import re
from collections import Counter
from pathlib import Path

FIELDS = [
    ("customer", "customer company"),
    ("primary_intent", "primary intent"),
    ("intents", "all intents (set)"),
    ("order_refs", "order references (set)"),
    ("requested_date", "requested date"),
    ("urgency", "urgency"),
    ("item_count", "number of line items"),
    ("item_actions", "line-item actions"),
    ("item_skus", "line-item SKUs (null if not in email)"),
    ("item_quantities", "line-item quantities"),
]
_COMPANY_NOISE = {"pvt", "ltd", "private", "limited", "co", "company", "the", "and"}


def _company(name):
    words = re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower()).split()
    return " ".join(w for w in words if w not in _COMPANY_NOISE)


def _same_company(a, b):
    a, b = _company(a), _company(b)
    return bool(a and b) and (a == b or a in b or b in a)


def _field_checks(pred, label):
    """Return {field: bool} for one email."""
    p_items, l_items = pred["line_items"], label["line_items"]
    return {
        "customer": _same_company(pred["customer"], label["customer"]),
        "primary_intent": pred["primary_intent"] == label["primary_intent"],
        "intents": set(pred["intents"]) == set(label["intents"]),
        "order_refs": set(pred["order_refs"]) == set(label["order_refs"]),
        "requested_date": pred["requested_date"] == label["requested_date"],
        "urgency": pred["urgency"] == label["urgency"],
        "item_count": len(p_items) == len(l_items),
        "item_actions": Counter(i["action"] for i in p_items) == Counter(i["action"] for i in l_items),
        "item_skus": Counter(i["sku"] for i in p_items) == Counter(i["sku"] for i in l_items),
        "item_quantities": Counter(float(i["quantity"]) for i in p_items) == Counter(float(i["quantity"]) for i in l_items),
    }


def load_jsonl(path):
    path = Path(path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def evaluate(results, labels):
    """Return (scores {field: (correct, total)}, per_email [(file, status, failed_fields)])."""
    by_file = {r["file"]: r["order_request"] for r in results}
    scores = {f: [0, 0] for f, _ in FIELDS}
    per_email = []
    for label in labels:
        pred = by_file.get(label["file"])
        checks = _field_checks(pred, label) if pred else {f: False for f, _ in FIELDS}
        for f, ok in checks.items():
            scores[f][0] += ok
            scores[f][1] += 1
        status = "ok" if pred else "missing (needs review)"
        per_email.append((label["file"], status, [f for f, ok in checks.items() if not ok], pred, label))
    return {f: tuple(v) for f, v in scores.items()}, per_email


def sku_check(results, catalog_path, email_dir):
    """Every SKU the model filled in: does it exist in the catalog, and was it written in the email?"""
    with open(catalog_path, newline="", encoding="utf-8") as f:
        catalog = {row["sku"] for row in csv.DictReader(f)}
    filled = unknown = not_in_email = 0
    problems = []
    for r in results:
        email_text = (Path(email_dir) / r["file"]).read_text(encoding="utf-8") if email_dir else ""
        for item in r["order_request"]["line_items"]:
            sku = item["sku"]
            if not sku:
                continue
            filled += 1
            missing = sku not in catalog
            guessed = bool(email_text) and sku not in email_text
            unknown += missing
            not_in_email += guessed
            if missing or guessed:
                why = " and ".join(w for w, on in (("not in catalog", missing), ("not written in the email", guessed)) if on)
                problems.append(f"{r['file']}: {sku} ({item['description'][:50]}) - {why}")
    described = sum(1 for r in results for i in r["order_request"]["line_items"] if not i["sku"])
    return {"filled": filled, "unknown": unknown, "not_in_email": not_in_email,
            "described_without_sku": described, "problems": problems}


def format_report(scores, per_email, skus, results, reviews, show_details=False):
    lines = [f"Extraction accuracy on {len(per_email)} hand-labelled email(s)", ""]
    lines.append(f"{'field':<40} {'correct':>9} {'accuracy':>9}")
    lines.append("-" * 60)
    for f, title in FIELDS:
        c, t = scores[f]
        lines.append(f"{title:<40} {c:>4}/{t:<4} {100 * c / t if t else 0:>8.1f}%")
    exact = sum(1 for _, _, failed, _, _ in per_email if not failed)
    lines += ["-" * 60, f"{'emails with every field correct':<40} {exact:>4}/{len(per_email):<4} "
              f"{100 * exact / len(per_email) if per_email else 0:>8.1f}%", ""]
    total = len(results) + len(reviews)
    lines.append(f"Pipeline: {len(results)}/{total} email(s) valid, {len(reviews)} in needs_review")
    lines.append(f"SKU check (all extracted emails): {skus['filled']} SKU(s) filled in, "
                 f"{skus['unknown']} not in catalog.csv, {skus['not_in_email']} not written in the email; "
                 f"{skus['described_without_sku']} item(s) left as description with no SKU")
    for p in skus["problems"]:
        lines.append(f"  ! {p}")
    if show_details:
        lines += ["", "Per email:"]
        for file, status, failed, pred, label in per_email:
            lines.append(f"  {file}: {status}" + (f" - wrong: {', '.join(failed)}" if failed and pred else ""))
            for f in failed if pred else []:
                lines.append(f"      {f}: got {_show(pred, f)} | expected {_show(label, f)}")
    return "\n".join(lines)


def _show(record, field):
    if field.startswith("item_"):
        key = {"item_count": None, "item_actions": "action", "item_skus": "sku", "item_quantities": "quantity"}[field]
        return len(record["line_items"]) if key is None else [i[key] for i in record["line_items"]]
    return record[field]
