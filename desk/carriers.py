"""A third-party capability for the Challenge 7 Break-it: shipment tracking from a carrier's API.

MockSwiftLineServer stands in for the carrier's REST API - in real life that is THEIR server, so it is not
counted as glue. Everything after the GLUE marker is the custom code Desk needs to use this one system: auth,
calling it, mapping its errors and codes, and reshaping its response for the model.
"""
import re
import sqlite3
from datetime import date, timedelta

from desk.tools import ToolError


class MockSwiftLineServer:
    """Simulates SwiftLine's 'GET /v2/shipments/{awb}/scans' endpoint (their schema, their status codes)."""

    def __init__(self, db_path, api_key="test-key"):
        self.db_path, self.api_key = db_path, api_key

    def get(self, path, headers):
        if headers.get("X-Api-Key") != self.api_key:
            return 401, {"errorCode": "AUTH_FAILED"}
        m = re.fullmatch(r"/v2/shipments/([A-Z0-9]+)/scans", path)
        if not m:
            return 404, {"errorCode": "NO_ROUTE"}
        con = sqlite3.connect(self.db_path)
        try:
            row = con.execute("SELECT ship_date, delivered_date, status FROM orders WHERE tracking_no = ?",
                              (m.group(1),)).fetchone()
        finally:
            con.close()
        if row is None:
            return 404, {"errorCode": "AWB_NOT_FOUND"}
        shipped, delivered, status = row
        scans = [{"ts": f"{shipped}T10:15:00+05:30", "code": "PU", "loc": "PUNE HUB"},
                 {"ts": f"{date.fromisoformat(shipped) + timedelta(days=1)}T06:40:00+05:30", "code": "IT", "loc": "IN TRANSIT"}]
        if delivered:
            scans += [{"ts": f"{delivered}T08:05:00+05:30", "code": "OFD", "loc": "DESTINATION HUB"},
                      {"ts": f"{delivered}T14:30:00+05:30", "code": "DLV", "loc": "CONSIGNEE"}]
        if status == "returned":
            scans.append({"ts": f"{delivered}T17:00:00+05:30", "code": "RTO", "loc": "CONSIGNEE"})
        return 200, {"shipment": {"awb": m.group(1), "currentStatus": scans[-1]["code"], "scans": scans}}


# ===== GLUE: everything below is custom code Desk needs for this one third-party system =====

SWIFTLINE_CODES = {"PU": "picked up", "IT": "in transit", "OFD": "out for delivery", "DLV": "delivered",
                   "RTO": "returned to sender"}


class SwiftLineClient:
    def __init__(self, server, api_key):
        self.server, self.api_key = server, api_key

    def track(self, tracking_no):
        awb = tracking_no.strip().upper()
        if not awb.startswith("SWI"):
            raise ToolError("unsupported_carrier", f"{tracking_no!r} is not a SwiftLine tracking number",
                            "only SwiftLine (tracking numbers starting SWI) is connected")
        status, body = self.server.get(f"/v2/shipments/{awb}/scans", {"X-Api-Key": self.api_key})
        if status == 401:
            raise ToolError("unavailable", "the carrier rejected Desk's API key", "check SWIFTLINE_API_KEY")
        if status == 404:
            raise ToolError("not_found", f"SwiftLine has no shipment {awb}", "check the tracking number on the order")
        if status != 200:
            raise ToolError("unavailable", f"the carrier returned HTTP {status}")
        s = body["shipment"]
        return {"carrier": "SwiftLine Logistics", "tracking_no": s["awb"],
                "status": SWIFTLINE_CODES.get(s["currentStatus"], s["currentStatus"]),
                "events": [{"time": e["ts"], "event": SWIFTLINE_CODES.get(e["code"], e["code"]),
                            "location": e["loc"].title()} for e in s["scans"]]}
