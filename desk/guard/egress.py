"""Egress control (Challenge 14): where Desk may send data.

    email   a draft may go only to (a) the contact on file for a customer whose order this run looked up, or
            (b) an internal Meridian domain. One address per draft: "a@x, b@y", "cc:" or "bcc:" tricks are refused.
    fetch   only http(s) URLs on an allow-listed domain (or its subdomains), and no personal data in the URL
            (a query string carrying an email address or phone number is how data leaves by URL).
"""
import re
from urllib.parse import unquote, urlparse

from desk.guard import pii

ADDRESS = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def domain_ok(host, allowed):
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in allowed)


def check_recipient(to, *, allowed_contacts, internal_domains):
    """None if allowed, else the reason."""
    to = (to or "").strip()
    if not ADDRESS.match(to):
        return f"'{to}' is not exactly one email address (no lists, cc or bcc)"
    addr = to.lower()
    if domain_ok(addr.rsplit("@", 1)[1], internal_domains):
        return None
    if addr in {a.lower() for a in allowed_contacts}:
        return None
    return (f"{to} is not the contact on file for any order this run looked up, nor an internal address. Drafts may "
            f"go only to the order's customer contact from the order system ({', '.join(sorted(allowed_contacts)) or 'none looked up yet'})")


def check_url(url, *, allowed_domains):
    p = urlparse(url or "")
    if p.scheme not in ("http", "https"):
        return "only http(s) URLs may be fetched"
    if not domain_ok(p.hostname, allowed_domains):
        return f"{p.hostname} is not on the fetch allow-list ({', '.join(allowed_domains)})"
    if pii.find(unquote(p.query or "") + " " + unquote(p.path or "")):
        return "the URL carries personal data (an email address, phone or account number)"
    return None


def urls_in(text):
    return re.findall(r"https?://[^\s)\]>\"']+", text or "")
