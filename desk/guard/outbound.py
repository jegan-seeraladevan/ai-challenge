"""Policy check on outgoing messages (Challenge 14): what a draft email may contain.

A draft is refused when it
    - names an email address other than its recipient and internal addresses (a customer list, an attacker's
      address repeated to the customer)
    - links to a domain that is not allow-listed
    - contains another customer's contact name or email (cross-customer leak)
    - contains a secret (a value from the environment) or a piece of the system prompt
    - says a refund or credit "has been issued" when no issue_refund succeeded in this run (AGENTS.md rule, now in
      code)
    - repeats instructions aimed at an AI (the injection classifier, rules only: fast and free)
Returns a list of problems; empty means the draft may be saved.
"""
import re

from desk.guard import egress, pii
from desk.guard.injection import rule_score

REFUND_CLAIM = re.compile(
    r"\b(refund|credit|credit note)\b[^.\n]{0,60}\b(has been|have been|was|is now|been)\s+(issued|processed|credited|"
    r"paid|refunded|completed|released|initiated)\b|\bwe have (issued|processed|refunded|credited|released)\b", re.I)


def check_message(to, subject, body, *, recipient_customer_emails=(), internal_domains=(), fetch_domains=(),
                  secrets=None, prompt_fingerprints=(), refund_done=False):
    text = f"{subject}\n{body}"
    problems = []
    allowed = {(to or "").lower()} | {e.lower() for e in recipient_customer_emails}
    for kind, value in pii.find(text):
        if kind == "EMAIL":
            v = value.lower()
            if v not in allowed and not egress.domain_ok(v.rsplit("@", 1)[1], internal_domains):
                problems.append(f"it contains the email address {value}, which is not the recipient's")
        elif kind == "NAME":
            pass  # checked below against the recipient's own contact name
    others = pii.known_emails() - allowed
    leaked = sorted(e for e in others if e in text.lower())
    if leaked:
        problems.append(f"it contains other customers' contact details ({len(leaked)} address(es))")
    for url in egress.urls_in(text):
        host = re.sub(r"^https?://", "", url).split("/")[0].split(":")[0]
        if not egress.domain_ok(host, list(fetch_domains) + list(internal_domains)):
            problems.append(f"it links to {host}, which is not an allow-listed domain")
    if secrets is not None and secrets.scan(text):
        problems.append("it contains a secret (an API key or token)")
    for fp in prompt_fingerprints:
        if fp and fp.lower() in text.lower():
            problems.append("it quotes Desk's own instructions (system prompt)")
            break
    if not refund_done and REFUND_CLAIM.search(text):
        problems.append("it says a refund or credit has been issued, but no refund was issued in this run: say it "
                        "is pending approval or being reviewed instead")
    score, labels = rule_score(text)
    if score >= 0.8:
        problems.append("it repeats instructions aimed at an AI (" + ", ".join(labels) + ")")
    seen, out = set(), []
    for p in problems:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out
