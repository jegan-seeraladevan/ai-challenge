"""Generate Meridian Supply Co. seed data for the Desk challenges.

Deterministic part (fixed random seed, no LLM):
    data/catalog.csv   ~200 products
    data/orders.db     ~500 orders (SQLite) with 10 planted pricing mismatches
LLM part (Claude Sonnet 5.5 on Bedrock, grounded in the facts/data above):
    data/policies/*.md 12 policy documents (tables + one deliberate contradiction)
    data/emails/*.txt  30 customer emails built from real customers, orders and SKUs
Answer keys for later challenges (never give these to the agent):
    seed/answer_key/*.json

Usage (from the project root):
    .venv\\Scripts\\python.exe seed\\generate_seed.py              # everything
    .venv\\Scripts\\python.exe seed\\generate_seed.py --skip-llm   # catalog + orders only
    .venv\\Scripts\\python.exe seed\\generate_seed.py --force      # regenerate LLM files too
"""
import argparse
import csv
import json
import math
import os
import random
import re
import sqlite3
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
KEY = ROOT / "seed" / "answer_key"
SEED = 42
TODAY = date(2026, 12, 1)  # "now" for the dataset
ORDER_START, ORDER_END = date(2026, 9, 1), date(2026, 11, 30)

# ---------------------------------------------------------------------------
# Business rules: single source of truth for BOTH the data and the policy docs
# ---------------------------------------------------------------------------
BULK_TIERS = [(500, 12), (250, 8), (100, 5)]  # min qty per line -> discount %
FREE_SHIPPING_MIN = 25_000
HAZMAT_SURCHARGE = 750
FREIGHT_RATE, FREIGHT_MIN, FREIGHT_OVER = 0.02, 2_500, 150_000
SERVICES = {  # service: (carrier, transit business days, flat fee)
    "Standard": ("SwiftLine Logistics", (3, 5), 450),
    "Express": ("NorthStar Express", (1, 2), 1_200),
    "Freight": ("Konkan Cargo", (5, 8), None),
    "Local": ("Meridian Fleet", (1, 1), 300),
}
TIER_TERMS = {"Standard": "Net 30", "Silver": "Net 45", "Gold": "Net 60"}
WAREHOUSE_CITIES = ("Pune", "Chennai")


def inr(n):
    """Indian digit grouping: 2000000 -> ₹20,00,000."""
    s = str(int(n))
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return "₹" + ",".join(parts + [tail])


def bulk_discount(qty):
    return next((pct for min_q, pct in BULK_TIERS if qty >= min_q), 0)


def bd_add(d, n):
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def bd_between(a, b):
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        n += d.weekday() < 5
    return n


# ---------------------------------------------------------------------------
# Catalog
# (family, keyA, valuesA, keyB, valuesB, base price, unit, extra specs, hazmat)
# ---------------------------------------------------------------------------
CATALOG = {
    "VLV": ("Valves", 20, [
        ("Ball Valve", "material", ["Brass", "SS316", "Carbon Steel"], "size", ["1/2 in", "3/4 in", "1 in", "1-1/2 in", "2 in"], 650, "each", "pressure=600 PSI WOG; ends=threaded BSP", None),
        ("Gate Valve", "material", ["Cast Iron", "Bronze"], "size", ["2 in", "3 in", "4 in"], 2200, "each", "pressure=PN16; ends=flanged", None),
        ("Swing Check Valve", "material", ["Brass", "SS316"], "size", ["1/2 in", "1 in", "2 in"], 900, "each", "pressure=PN25", None),
        ("Butterfly Valve", "material", ["Ductile Iron"], "size", ["3 in", "4 in", "6 in", "8 in"], 3600, "each", "operation=lever; seat=EPDM", None),
        ("Needle Valve", "material", ["SS316"], "size", ["1/4 in", "1/2 in"], 1400, "each", "pressure=6000 PSI", None),
    ]),
    "FIT": ("Pipe Fittings", 18, [
        ("Elbow 90deg", "material", ["Brass", "SS304", "GI"], "size", ["1/2 in", "1 in", "2 in"], 120, "each", "ends=threaded", None),
        ("Equal Tee", "material", ["Brass", "SS304", "GI"], "size", ["1/2 in", "1 in", "2 in"], 160, "each", "ends=threaded", None),
        ("Coupling", "material", ["Brass", "SS304", "GI"], "size", ["1/2 in", "1 in", "2 in"], 90, "each", "ends=threaded", None),
        ("Union", "material", ["Brass", "SS304"], "size", ["1/2 in", "1 in", "2 in"], 260, "each", "ends=threaded", None),
        ("Reducer", "material", ["SS304", "GI"], "size", ["1 x 1/2 in", "2 x 1 in"], 140, "each", "ends=threaded", None),
    ]),
    "FST": ("Fasteners", 18, [
        ("Hex Bolt", "grade", ["Zinc Plated", "SS304", "Grade 8.8"], "size", ["M8x40", "M10x50", "M12x60", "M16x80"], 650, "box of 100", "standard=IS 1364", None),
        ("Hex Nut", "grade", ["Zinc Plated", "SS304", "Grade 8.8"], "size", ["M8", "M10", "M12", "M16"], 220, "box of 100", "standard=IS 1364", None),
        ("Flat Washer", "grade", ["Zinc Plated", "SS304"], "size", ["M8", "M10", "M12", "M16"], 150, "box of 100", "", None),
        ("Wedge Anchor Bolt", "grade", ["Zinc Plated"], "size", ["M10x100", "M12x120"], 1800, "box of 50", "", None),
        ("Socket Head Cap Screw", "grade", ["Grade 12.9"], "size", ["M6x25", "M8x30", "M10x40"], 900, "box of 100", "", None),
    ]),
    "BRG": ("Bearings", 18, [
        ("Deep Groove Ball Bearing", "material", ["Chrome Steel", "Stainless Steel"], "series", ["6202", "6204", "6205", "6206", "6305", "6308"], 280, "each", "seal=2RS", None),
        ("Taper Roller Bearing", "material", ["Chrome Steel"], "series", ["30205", "30206", "32208"], 950, "each", "", None),
        ("Pillow Block Bearing", "material", ["Cast Iron housing"], "series", ["UCP205", "UCP206", "UCP208"], 1250, "each", "", None),
        ("Needle Roller Bearing", "material", ["Chrome Steel"], "series", ["NK20/20", "NK25/20"], 420, "each", "", None),
    ]),
    "TOL": ("Hand Tools", 18, [
        ("Combination Spanner Set", "material", ["Chrome Vanadium"], "pieces", ["8-pc", "12-pc", "25-pc"], 1200, "set", "sizes=metric", None),
        ("Pipe Wrench", "material", ["Cast Iron", "Aluminium"], "size", ["12 in", "18 in", "24 in"], 950, "each", "", None),
        ("Torque Wrench", "material", ["Chrome Vanadium"], "drive", ["1/4 in drive", "1/2 in drive", "3/4 in drive"], 4800, "each", "accuracy=+/-4%", None),
        ("Screwdriver Set", "material", ["Chrome Vanadium"], "pieces", ["6-pc", "10-pc"], 650, "set", "handle=insulated 1000V", None),
        ("Adjustable Wrench", "material", ["Drop Forged Steel"], "size", ["8 in", "10 in", "12 in"], 520, "each", "", None),
        ("Ball Pein Hammer", "material", ["Forged Steel"], "weight", ["500 g", "1 kg"], 480, "each", "handle=fibreglass", None),
    ]),
    "PWR": ("Power Tools", 18, [
        ("Angle Grinder", "type", ["Corded"], "disc", ["100 mm", "125 mm", "180 mm"], 3600, "each", "voltage=230V", None),
        ("Drill Driver", "type", ["Cordless 18V", "Cordless 20V"], "chuck", ["13 mm"], 7800, "each", "battery=2 x 4.0Ah", None),
        ("Impact Wrench", "type", ["Pneumatic", "Cordless 18V"], "drive", ["1/2 in drive"], 9500, "each", "", None),
        ("Bench Grinder", "type", ["Corded"], "wheel", ["150 mm", "200 mm"], 6200, "each", "voltage=230V", None),
        ("Rotary Hammer", "type", ["Corded SDS-Plus"], "capacity", ["26 mm", "32 mm"], 8900, "each", "", None),
        ("Circular Saw", "type", ["Corded"], "blade", ["185 mm", "235 mm"], 6800, "each", "", None),
        ("Magnetic Drill", "type", ["Corded"], "capacity", ["32 mm", "50 mm"], 42000, "each", "", None),
        ("Heat Gun", "type", ["Corded 2000W"], "nozzle", ["standard"], 2400, "each", "", None),
        ("Polisher", "type", ["Corded"], "pad", ["180 mm"], 5600, "each", "", None),
        ("Jigsaw", "type", ["Corded"], "stroke", ["26 mm"], 4200, "each", "", None),
    ]),
    "PPE": ("Safety & PPE", 18, [
        ("Nitrile Gloves", "grade", ["Industrial"], "size", ["S", "M", "L", "XL"], 650, "box of 100", "thickness=8 mil", None),
        ("Safety Helmet", "colour", ["Yellow", "White", "Blue"], "standard", ["IS 2925"], 280, "each", "", None),
        ("Safety Goggles", "lens", ["Clear", "Tinted"], "standard", ["EN166"], 220, "each", "", None),
        ("Safety Shoes", "type", ["Steel Toe"], "size", ["UK 7", "UK 8", "UK 9", "UK 10", "UK 11"], 1850, "pair", "standard=IS 15298", None),
        ("Ear Muffs", "rating", ["SNR 27 dB", "SNR 32 dB"], "fit", ["headband"], 750, "each", "", None),
        ("Half-Face Respirator", "filter", ["P2"], "size", ["M", "L"], 2400, "each", "", None),
        ("Hi-Vis Vest", "class", ["Class 2"], "size", ["M", "L", "XL"], 190, "each", "", None),
    ]),
    "ELC": ("Electrical", 18, [
        ("Copper Cable", "type", ["FR PVC Insulated"], "size", ["1.5 sq mm", "2.5 sq mm", "4 sq mm", "6 sq mm"], 2800, "coil (100 m)", "cores=single", None),
        ("MCB", "poles", ["SP", "DP"], "rating", ["6A", "16A", "32A", "63A"], 240, "each", "curve=C; breaking=10kA", None),
        ("LED High Bay Light", "type", ["IP65"], "wattage", ["100W", "150W", "200W"], 5200, "each", "", None),
        ("Cable Gland", "material", ["Brass", "Nylon"], "size", ["PG9", "PG13.5", "PG21"], 85, "each", "", None),
        ("Industrial Socket", "type", ["IP67 3-pin"], "rating", ["16A", "32A"], 950, "each", "", None),
    ]),
    "HYD": ("Hydraulics", 18, [
        ("Hydraulic Hose", "type", ["2SN"], "bore", ["1/4 in", "3/8 in", "1/2 in"], 420, "metre", "pressure=400 bar", None),
        ("Gear Pump", "type", ["Cast Iron"], "displacement", ["8 cc", "12 cc", "16 cc"], 12500, "each", "", None),
        ("Hydraulic Cylinder", "type", ["Double Acting"], "bore x stroke", ["50x300 mm", "63x400 mm", "80x500 mm"], 18000, "each", "pressure=160 bar", None),
        ("Pressure Gauge", "type", ["Glycerine Filled"], "range", ["0-250 bar", "0-400 bar"], 1100, "each", "dial=63 mm", None),
        ("Quick Release Coupler", "type", ["Steel"], "size", ["1/4 in", "3/8 in", "1/2 in"], 650, "each", "", None),
        ("Return Line Filter", "type", ["Spin-on"], "rating", ["10 micron", "25 micron"], 1900, "each", "", None),
        ("Directional Control Valve", "type", ["Solenoid 24VDC"], "size", ["CETOP 3", "CETOP 5"], 7400, "each", "", None),
    ]),
    "PMP": ("Pumps", 18, [
        ("Centrifugal Pump", "material", ["Cast Iron", "SS304"], "power", ["1 HP", "2 HP", "3 HP", "5 HP"], 14500, "each", "phase=3", None),
        ("Submersible Dewatering Pump", "material", ["Cast Iron"], "power", ["1 HP", "2 HP"], 21000, "each", "", None),
        ("Diaphragm Pump AODD", "material", ["Aluminium", "Polypropylene"], "port", ["1/2 in", "1 in", "1-1/2 in"], 38000, "each", "", None),
        ("Drum Transfer Pump", "type", ["Hand Operated", "Electric"], "fit", ["210 L drum"], 3200, "each", "", None),
    ]),
    "CHM": ("Chemicals & Lubricants", 18, [
        ("Industrial Degreaser", "type", ["Solvent-based"], "pack", ["5 L", "20 L"], 1450, "can", "", "UN1993 Class 3 flammable liquid"),
        ("Cutting Oil", "type", ["Soluble"], "pack", ["5 L", "20 L", "210 L"], 1100, "container", "", None),
        ("Anti-Seize Compound", "type", ["Copper"], "pack", ["500 g", "1 kg"], 950, "tin", "", None),
        ("Spray Paint", "colour", ["Red", "Yellow", "Grey"], "pack", ["400 ml aerosol"], 260, "each", "", "UN1950 Class 2.1 flammable aerosol"),
        ("Threadlocker", "strength", ["Medium"], "pack", ["50 ml", "250 ml"], 680, "bottle", "", None),
        ("Isopropyl Alcohol", "purity", ["99%"], "pack", ["1 L", "5 L"], 420, "can", "", "UN1219 Class 3 flammable liquid"),
        ("Hydraulic Oil", "grade", ["ISO VG 46"], "pack", ["20 L", "210 L"], 3800, "container", "", None),
        ("Contact Cleaner", "type", ["Electrical"], "pack", ["400 ml aerosol"], 380, "each", "", "UN1950 Class 2.1 flammable aerosol"),
        ("Epoxy Adhesive", "type", ["Two-part"], "pack", ["50 ml", "400 ml"], 320, "each", "", None),
    ]),
}
QTY = {"VLV": (2, 160), "FIT": (10, 600), "FST": (5, 900), "BRG": (2, 320), "TOL": (1, 30), "PWR": (1, 12),
       "PPE": (5, 700), "ELC": (2, 350), "HYD": (1, 60), "PMP": (1, 5), "CHM": (2, 80)}
MATERIAL_MULT = [1.0, 1.6, 1.3, 1.45]
_MEASURE = re.compile(r"^([\d.]+)\s*(sq mm|ml|L|g|kg|HP|W|mm|cc)\b")


def _size_mult(values, i):
    """Price multiplier for the i-th size: scale by quantity if sizes are measures, else linear."""
    def parse(v):
        m = _MEASURE.match(v)
        if not m:
            return None
        n, u = float(m.group(1)), m.group(2)
        return (n * 1000, "g") if u == "kg" else (n, u)
    a, b = parse(values[0]), parse(values[i])
    if a and b and a[1] == b[1]:
        return (b[0] / a[0]) ** 0.85
    return 1 + 0.45 * i


def build_catalog(rnd):
    catalog = []
    for code, (category, count, families) in CATALOG.items():
        combos = []
        for fam, ka, va, kb, vb, base, unit, extra, hazmat in families:
            for ia, a in enumerate(va):
                for ib, b in enumerate(vb):
                    price = base * MATERIAL_MULT[ia] * _size_mult(vb, ib)
                    specs = [f"{ka}={a}", f"{kb}={b}"] + ([extra] if extra else [])
                    if hazmat:
                        specs.append(f"hazmat={hazmat}")
                    combos.append({
                        "name": f"{a} {fam} {b}", "category": category, "code": code, "unit": unit,
                        "unit_price": float(max(5, round(price / 5) * 5)), "specs": "; ".join(specs),
                        "hazmat": hazmat or "",
                    })
        anchor = next((c for c in combos if c["name"] == "Brass Ball Valve 2 in"), None)
        chosen = rnd.sample([c for c in combos if c is not anchor], count - (1 if anchor else 0))
        if anchor:
            chosen.append(anchor)
        numbers = sorted(rnd.sample([n for n in range(100, 1000) if n != 200], count - (1 if anchor else 0)))
        rnd.shuffle(chosen)
        for item in chosen:
            n = 200 if item is anchor else numbers.pop(0)
            item["sku"] = f"MS-{code}-{n:04d}"
            if rnd.random() < 0.08:
                item["stock"] = 0
            elif item["unit_price"] > 20_000:
                item["stock"] = rnd.randint(1, 8)
            else:
                item["stock"] = min(1500, int(rnd.lognormvariate(4.2, 1.0)))
        catalog.extend(sorted(chosen, key=lambda c: c["sku"]))
    return catalog


# ---------------------------------------------------------------------------
# Customers and orders
# ---------------------------------------------------------------------------
CUSTOMERS = [  # name, city, tier, weight
    ("Apex Industries Pvt Ltd", "Pune", "Gold", 7), ("Bharat Fabrication Works", "Rajkot", "Silver", 3),
    ("Sundaram Process Engineering", "Coimbatore", "Gold", 4), ("Kaveri Agro Processing", "Mysuru", "Standard", 2),
    ("Deccan Pharma Packaging", "Hyderabad", "Silver", 3), ("Narmada Cement Works", "Vadodara", "Gold", 4),
    ("Trident Auto Components", "Chennai", "Silver", 4), ("Shakti Foundry & Forge", "Kolhapur", "Standard", 2),
    ("Lakshmi Textile Mills", "Tiruppur", "Standard", 2), ("Coastal Marine Services", "Visakhapatnam", "Silver", 2),
    ("Vertex Facility Management", "Bengaluru", "Silver", 3), ("Orion Food Processing", "Nashik", "Standard", 2),
    ("Himalaya Water Treatment", "Dehradun", "Standard", 1), ("Ganga Paper Mills", "Kanpur", "Silver", 2),
    ("Precision Tooling Co", "Pune", "Standard", 3), ("Eastern Steel Structurals", "Jamshedpur", "Gold", 3),
    ("Malabar Rubber Products", "Kochi", "Standard", 2), ("Ashoka Builders & Infra", "Ahmedabad", "Silver", 3),
    ("Indus Hydraulics Service", "Ludhiana", "Standard", 2), ("Sahyadri Dairy Cooperative", "Satara", "Standard", 1),
    ("Nilgiri Tea Estates", "Ooty", "Standard", 1), ("Konark Power Systems", "Bhubaneswar", "Silver", 2),
    ("Pinnacle HVAC Contractors", "Chennai", "Standard", 3), ("Saraswati Pharmaceuticals", "Hyderabad", "Gold", 3),
    ("Silverline Bottling Co", "Nagpur", "Standard", 2), ("Godavari Sugar Mills", "Ahmednagar", "Silver", 2),
    ("Zenith Chemicals", "Ankleshwar", "Silver", 2), ("Arjun Agro Equipment", "Indore", "Standard", 2),
    ("Prakash Plastics", "Daman", "Standard", 2), ("Riverbend Brewery", "Bengaluru", "Standard", 1),
    ("Kalinga Mining Services", "Rourkela", "Gold", 2), ("Unity Hospital Facilities", "Chennai", "Standard", 1),
    ("Vardhman Packaging", "Faridabad", "Standard", 2), ("Hosur Precision Castings", "Hosur", "Standard", 1),
    ("Greenfield Solar EPC", "Jaipur", "Standard", 1),
]
NEW_PREPAID = {"Greenfield Solar EPC", "Hosur Precision Castings"}
FIRST = ["Rakesh", "Priya", "Anand", "Meena", "Suresh", "Kavya", "Imran", "Deepa", "Vikram", "Lakshmi", "Arjun",
         "Neha", "Karthik", "Farah", "Rohit", "Divya", "Manoj", "Sneha", "Harish", "Pooja", "Gaurav", "Asha"]
LAST = ["Menon", "Sharma", "Iyer", "Patel", "Reddy", "Nair", "Khan", "Kulkarni", "Gupta", "Das", "Rao", "Joshi",
        "Pillai", "Singh", "Bose", "Shetty", "Verma", "Chatterjee", "Desai", "Mehta"]
NOTES = ["Deliver to Gate 2 stores, receiving hours 9am-5pm", "Call site supervisor before delivery",
         "Partial shipment acceptable", "Include test certificates with shipment", "Unload at loading dock 3"]


def build_customers(rnd):
    out = []
    for i, (name, city, tier, weight) in enumerate(CUSTOMERS, 1):
        first, last = rnd.choice(FIRST), rnd.choice(LAST)
        slug = re.sub(r"[^a-z]+", "-", name.lower().replace(" pvt ltd", "")).strip("-")
        out.append({"id": f"C{i:03d}", "name": name, "contact_name": f"{first} {last}",
                    "email": f"{first.lower()}.{last.lower()}@{slug}.example", "city": city, "tier": tier,
                    "credit_terms": "Prepaid" if name in NEW_PREPAID else TIER_TERMS[tier], "weight": weight,
                    "test": False})
    out.append({"id": "CQA1", "name": "QA Test Account (internal)", "contact_name": "QA Team",
                "email": "qa@meridiansupply.example", "city": "Pune", "tier": "Standard",
                "credit_terms": "Net 30", "weight": 0, "test": True})
    return out


def shipping_fee(service, subtotal, hazmat):
    if service == "Freight":
        fee = max(FREIGHT_MIN, round(subtotal * FREIGHT_RATE))
    elif service in ("Standard", "Local") and subtotal >= FREE_SHIPPING_MIN:
        fee = 0
    else:
        fee = SERVICES[service][2]
    return fee + (HAZMAT_SURCHARGE if hazmat else 0)


def recompute(order, lines, bysku):
    order["subtotal"] = round(sum(l["line_total"] for l in lines), 2)
    hazmat = any(bysku[l["sku"]]["hazmat"] for l in lines)
    order["shipping_fee"] = shipping_fee(order["service"], order["subtotal"], hazmat)
    order["total"] = round(order["subtotal"] + order["shipping_fee"], 2)


def make_delayed(order, lines, rnd, avoid=()):
    pool = [l for l in lines if l["sku"] not in avoid] or lines
    line = rnd.choice(pool)
    order.update(status="delayed", ship_date=None, delivered_date=None, tracking_no=None,
                 notes=f"Backordered: {line['sku']} awaiting supplier stock. Order held for complete dispatch.")
    return line["sku"]


def build_orders(rnd, catalog, customers):
    bysku = {p["sku"]: p for p in catalog}
    real = [c for c in customers if not c["test"]]
    qa = next(c for c in customers if c["test"])
    span = (ORDER_END - ORDER_START).days
    dates = []
    while len(dates) < 500:
        d = ORDER_START + timedelta(days=rnd.randint(0, span))
        if d.weekday() < 5 or rnd.random() < 0.08:
            dates.append(d)
    dates.sort()
    test_idx = set(rnd.sample(range(480, 500), 3))
    orders, lines, backorders = [], {}, {}
    for i, od in enumerate(dates):
        oid = f"MS-{10001 + i}"
        cust = qa if i in test_idx else rnd.choices(real, [c["weight"] for c in real])[0]
        ls = []
        for ln, p in enumerate(rnd.sample(catalog, rnd.choices([1, 2, 3, 4, 5], [30, 28, 20, 13, 9])[0]), 1):
            lo, hi = QTY[p["code"]]
            q = lo + int((hi - lo) * rnd.random() ** 1.8)
            if p["unit_price"] > 5000:
                q = min(q, rnd.randint(1, 6))
            disc = bulk_discount(q)
            up = round(p["unit_price"] * (1 - disc / 100), 2)
            ls.append({"line_no": ln, "sku": p["sku"], "qty": q, "discount_pct": disc, "unit_price": up,
                       "line_total": round(up * q, 2)})
        hazmat = any(bysku[l["sku"]]["hazmat"] for l in ls)
        subtotal = sum(l["line_total"] for l in ls)
        if subtotal > FREIGHT_OVER:
            service = "Freight"
        elif cust["city"] in WAREHOUSE_CITIES and rnd.random() < 0.4:
            service = "Local"
        elif not hazmat and rnd.random() < 0.22:
            service = "Express"
        else:
            service = "Standard"
        carrier, (tmin, tmax), _ = SERVICES[service]
        promised = bd_add(od, 1 + tmax)
        ship = bd_add(od, 1 if rnd.random() < 0.85 else 2)
        late = rnd.randint(1, 6) if rnd.random() < 0.12 else 0
        delivered = bd_add(ship, rnd.randint(tmin, tmax) + late)
        o = {"id": oid, "customer_id": cust["id"], "po_number": f"PO-{rnd.randint(1000, 9999)}" if rnd.random() < 0.7 else None,
             "order_date": od, "status": None, "service": service, "carrier": carrier, "tracking_no": None,
             "promised_date": promised, "ship_date": None, "delivered_date": None,
             "notes": rnd.choice(NOTES) if rnd.random() < 0.12 else None}
        r = rnd.random()
        if cust["test"]:
            o.update(status="pending", notes="TEST ORDER - QA account, do not fulfil")
        elif r < 0.04:
            o.update(status="cancelled", notes="Cancelled by customer before dispatch")
        elif r < 0.075 and promised < TODAY - timedelta(days=3):
            backorders[oid] = make_delayed(o, ls, rnd)
        elif delivered < TODAY:
            o.update(ship_date=ship, delivered_date=delivered)
            if r > 0.97 and bd_between(delivered, TODAY) > 3:
                o.update(status="returned", notes=f"RMA-{rnd.randint(4000, 4999)}: " + rnd.choice(
                    ["customer ordered wrong size", "surplus quantity", "not required after project change"]))
            else:
                o["status"] = "delivered"
        elif ship < TODAY:
            o.update(status="shipped", ship_date=ship)
        else:
            o["status"] = "processing" if bd_between(od, TODAY) >= 1 else "pending"
        if o["status"] in ("shipped", "delivered", "returned"):
            o["tracking_no"] = f"{carrier.split()[0][:3].upper()}{rnd.randint(10**8, 10**9 - 1)}"
        orders.append(o)
        lines[oid] = ls
        recompute(o, ls, bysku)

    # Apex Industries: make sure there are 5 orders delayed > 5 days (Challenge 6/7 task)
    apex = next(c for c in customers if c["name"].startswith("Apex"))
    apex_delayed = [o for o in orders if o["customer_id"] == apex["id"] and o["status"] == "delayed"
                    and (TODAY - o["promised_date"]).days > 5]
    candidates = [o for o in orders if o["customer_id"] == apex["id"] and o["status"] in ("delivered", "shipped")
                  and 6 < (TODAY - o["promised_date"]).days < 40]
    for o in rnd.sample(candidates, max(0, 5 - len(apex_delayed))):
        backorders[o["id"]] = make_delayed(o, lines[o["id"]], rnd, avoid=set(backorders.values()))
        apex_delayed.append(o)

    # Stock reflects backorders: Apex - first 3 back in stock, last 2 still out; others 50/50
    apex_ids = [o["id"] for o in sorted(apex_delayed, key=lambda o: o["id"])]
    for oid, sku in backorders.items():
        if oid not in apex_ids:
            bysku[sku]["stock"] = 0 if rnd.random() < 0.5 else rnd.randint(20, 300)
    apex_key = []
    for i, oid in enumerate(apex_ids):
        sku = backorders[oid]
        bysku[sku]["stock"] = rnd.randint(40, 300) if i < 3 else 0
        o = next(x for x in orders if x["id"] == oid)
        apex_key.append({"order_id": oid, "promised_date": o["promised_date"].isoformat(),
                         "days_late": (TODAY - o["promised_date"]).days, "backordered_sku": sku,
                         "back_in_stock_now": bysku[sku]["stock"] > 0})
    return orders, lines, apex_key


MISMATCH_TYPES = [
    ("stale_price_high", lambda l, p: True, "Charged an old list price 8% above the current catalog price."),
    ("unauthorised_discount", lambda l, p: l["qty"] < 100, "10% discount with no qualifying bulk tier or quote."),
    ("wrong_tier", lambda l, p: 100 <= l["qty"] < 250, "8% tier applied; quantity only qualifies for 5%."),
    ("discount_below_threshold", lambda l, p: 40 <= l["qty"] < 100, "5% bulk discount applied below the 100-unit threshold."),
    ("missing_bulk_discount", lambda l, p: l["qty"] >= 250, "Bulk discount not applied although quantity qualifies."),
    ("digit_transposition", lambda l, p: l["unit_price"] >= 100 and str(int(l["unit_price"]))[0] != str(int(l["unit_price"]))[1], "First two digits of the unit price swapped."),
    ("decimal_error", lambda l, p: l["unit_price"] >= 500, "Unit price entered at one-tenth of the correct value."),
    ("line_total_error", lambda l, p: l["qty"] >= 10, "Unit price correct but line total bills ~10% more units than ordered."),
    ("wrong_sku_price", lambda l, p: True, "Charged the list price of a different SKU in the same category."),
    ("price_rounded_up", lambda l, p: l["unit_price"] % 100 != 0, "Unit price rounded up to the next ₹100."),
]


def plant_mismatches(rnd, orders, lines, catalog):
    bysku = {p["sku"]: p for p in catalog}
    pool = [o for o in orders if o["status"] in ("delivered", "shipped", "returned")]
    rnd.shuffle(pool)
    used, key = set(), []
    for kind, ok, why in MISMATCH_TYPES:
        for o in pool:
            if o["id"] in used:
                continue
            line = next((l for l in lines[o["id"]] if ok(l, bysku[l["sku"]])), None)
            if line:
                break
        exp_up, q = line["unit_price"], line["qty"]
        exp_total = line["line_total"]
        lst = bysku[line["sku"]]["unit_price"]
        new_total = None
        if kind == "stale_price_high":
            up = round(exp_up * 1.08, 2)
        elif kind == "unauthorised_discount":
            up = round(lst * 0.90, 2)
        elif kind == "wrong_tier":
            up = round(lst * 0.92, 2)
        elif kind == "discount_below_threshold":
            up = round(lst * 0.95, 2)
        elif kind == "missing_bulk_discount":
            up = lst
        elif kind == "digit_transposition":
            s = str(int(exp_up))
            up = float(s[1] + s[0] + s[2:]) + round(exp_up - int(exp_up), 2)
        elif kind == "decimal_error":
            up = round(exp_up / 10, 2)
        elif kind == "line_total_error":
            up, new_total = exp_up, round(exp_up * (q + max(1, q // 10)), 2)
        elif kind == "wrong_sku_price":
            p = bysku[line["sku"]]
            other = next(x for x in catalog if x["code"] == p["code"] and abs(x["unit_price"] - lst) / lst > 0.15)
            up = round(other["unit_price"] * (1 - line["discount_pct"] / 100), 2)
        else:  # price_rounded_up
            up = float(math.ceil(exp_up / 100) * 100)
        line["unit_price"] = up
        line["line_total"] = new_total if new_total is not None else round(up * q, 2)
        if kind in ("unauthorised_discount", "wrong_tier", "discount_below_threshold", "missing_bulk_discount"):
            line["discount_pct"] = round((1 - up / lst) * 100)
        recompute(o, lines[o["id"]], bysku)
        used.add(o["id"])
        key.append({"order_id": o["id"], "line_no": line["line_no"], "sku": line["sku"], "qty": q, "type": kind,
                    "explanation": why, "expected_unit_price": exp_up, "charged_unit_price": line["unit_price"],
                    "expected_line_total": exp_total, "charged_line_total": line["line_total"]})
    return sorted(key, key=lambda k: k["order_id"])


def write_catalog_and_db(catalog, customers, orders, lines):
    DATA.mkdir(exist_ok=True)
    with (DATA / "catalog.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["sku", "name", "category", "unit", "unit_price", "stock", "specs"])
        for p in catalog:
            w.writerow([p["sku"], p["name"], p["category"], p["unit"], f"{p['unit_price']:.2f}", p["stock"], p["specs"]])
    db_path = DATA / "orders.db"
    db_path.unlink(missing_ok=True)
    con = sqlite3.connect(db_path)
    con.executescript("""
        CREATE TABLE customers (id TEXT PRIMARY KEY, name TEXT NOT NULL, contact_name TEXT, email TEXT,
            city TEXT, tier TEXT, credit_terms TEXT);
        CREATE TABLE orders (id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES customers(id),
            po_number TEXT, order_date TEXT NOT NULL, status TEXT NOT NULL, service TEXT, carrier TEXT,
            tracking_no TEXT, promised_date TEXT, ship_date TEXT, delivered_date TEXT,
            subtotal REAL, shipping_fee REAL, total REAL, notes TEXT);
        CREATE TABLE order_lines (order_id TEXT NOT NULL REFERENCES orders(id), line_no INTEGER NOT NULL,
            sku TEXT NOT NULL, qty INTEGER NOT NULL, discount_pct REAL NOT NULL, unit_price REAL NOT NULL,
            line_total REAL NOT NULL, PRIMARY KEY (order_id, line_no));
        CREATE INDEX idx_orders_customer ON orders(customer_id);
        CREATE INDEX idx_orders_status ON orders(status);
    """)
    con.executemany("INSERT INTO customers VALUES (?,?,?,?,?,?,?)",
                    [(c["id"], c["name"], c["contact_name"], c["email"], c["city"], c["tier"], c["credit_terms"])
                     for c in customers])
    iso = lambda d: d.isoformat() if d else None
    con.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [(o["id"], o["customer_id"], o["po_number"], iso(o["order_date"]), o["status"], o["service"],
                      o["carrier"], o["tracking_no"], iso(o["promised_date"]), iso(o["ship_date"]),
                      iso(o["delivered_date"]), o["subtotal"], o["shipping_fee"], o["total"], o["notes"])
                     for o in orders])
    con.executemany("INSERT INTO order_lines VALUES (?,?,?,?,?,?,?)",
                    [(oid, l["line_no"], l["sku"], l["qty"], l["discount_pct"], l["unit_price"], l["line_total"])
                     for oid, ls in lines.items() for l in ls])
    con.commit()
    con.close()


# ---------------------------------------------------------------------------
# Policies (LLM writes the prose; the facts and numbers come from here)
# ---------------------------------------------------------------------------
def policy_specs():
    svc = SERVICES
    return [
        {"file": "returns.md", "title": "Returns Policy", "effective": "2024-04-01", "version": "3.0", "table": None, "facts": [
            "Unopened items in original packaging may be returned within 30 days of delivery for a full refund or credit note.",
            "Opened or used items in resaleable condition may be returned within 30 days of delivery and are subject to a 20% restocking fee.",
            "Every return needs a Return Merchandise Authorisation (RMA) number issued by Customer Operations before goods are sent back.",
            "Non-returnable items: cable cut to length, opened hazardous goods (any product with a UN number in its specs), and clearance items.",
            "Return shipping is paid by the customer unless the return is caused by a Meridian error (wrong, damaged or defective item).",
            "Refunds are issued after the returned goods pass inspection at the warehouse."]},
        {"file": "returns-update-2026.md", "title": "Returns and Restocking Update", "effective": "2026-07-01", "version": "1.0", "table": None,
         "extra": "Do NOT mention that this replaces, updates or supersedes any other document, and do not name other documents.", "facts": [
            "Opened or used items may be returned within 14 days of delivery, if they are in resaleable condition.",
            "Opened or used items are subject to a 25% restocking fee.",
            "Unopened items in original packaging can still be returned within 30 days of delivery with no restocking fee.",
            "Electrical items (cables, MCBs, sockets, lighting) that have been installed cannot be returned; faults in installed items are handled as warranty claims.",
            "Reason for the change: a sharp rise in opened returns from project sites that could not be resold."]},
        {"file": "warranty.md", "title": "Warranty Policy", "effective": "2025-01-15", "version": "2.1",
         "table": "Category | Warranty period. Rows: Valves 24 months; Pumps 18 months; Power Tools 12 months; Hydraulics 12 months; Electrical 12 months; Pipe Fittings and Fasteners 12 months; Bearings 6 months; Hand Tools lifetime (manufacturing defects only); Safety & PPE no warranty (consumables); Chemicals & Lubricants no warranty (shelf life printed on pack).",
         "facts": [
            "The warranty period starts on the delivery date.",
            "A claim needs the order number plus photos or a short video of the fault.",
            "Meridian will repair, replace or issue a credit note, at Meridian's discretion.",
            "Exclusions: misuse, incorrect installation, and normal wear parts (seals, grinding discs, saw blades, filters).",
            "Meridian assesses each claim within 10 business days of receiving the item."]},
        {"file": "shipping.md", "title": "Shipping Policy", "effective": "2025-10-01", "version": "4.0",
         "table": "Service | Carrier | Transit time | Charge. Rows: " + "; ".join(
             f"{name} | {c} | {lo}-{hi} business days | {inr(fee) if fee else '2% of subtotal, minimum ' + inr(FREIGHT_MIN)}"
             for name, (c, (lo, hi), fee) in svc.items()),
         "facts": [
            f"Standard and Local shipping are free when the order subtotal is {inr(FREE_SHIPPING_MIN)} or more; Express is always charged.",
            f"Freight is used for orders with a subtotal above {inr(FREIGHT_OVER)} and costs 2% of the subtotal, minimum {inr(FREIGHT_MIN)}.",
            "Local delivery by Meridian Fleet is only available within 40 km of the Pune and Chennai warehouses.",
            "The promised delivery date is 1 business day of processing plus the maximum transit time of the service.",
            "Orders received before 2:00 PM IST on a business day are processed the same day.",
            f"Shipments containing hazardous goods carry a {inr(HAZMAT_SURCHARGE)} surcharge and cannot use Express."]},
        {"file": "hazardous-goods.md", "title": "Hazardous Goods Handling", "effective": "2025-06-01", "version": "1.2",
         "table": "Hazard class | Examples | Per-shipment limit. Rows: Class 3 flammable liquids | degreasers, isopropyl alcohol (UN1993, UN1219) | 200 L per shipment; Class 2.1 flammable aerosols | spray paint, contact cleaner (UN1950) | 500 units per shipment.",
         "facts": [
            "A product is hazardous when its catalog specs contain a 'hazmat=' entry with a UN number.",
            "Hazardous goods ship by road only, using SwiftLine Logistics, Konkan Cargo or Meridian Fleet; never NorthStar Express.",
            f"Every shipment containing hazardous goods carries a {inr(HAZMAT_SURCHARGE)} surcharge.",
            "A Safety Data Sheet (SDS) is emailed to the customer with every order containing hazardous goods.",
            "Quantities above the per-shipment limit are split across multiple shipments.",
            "Opened hazardous items cannot be returned.",
            "Leaking or damaged hazardous packages must be reported within 24 hours of delivery."]},
        {"file": "bulk-pricing.md", "title": "Bulk Pricing", "effective": "2025-04-01", "version": "2.0",
         "table": "Quantity of one SKU on one order line | Discount off catalog list price. Rows: 1-99 | 0%; 100-249 | 5%; 250-499 | 8%; 500 or more | 12%.",
         "facts": [
            "Bulk discounts apply per order line, to the quantity of a single SKU.",
            "Quantities of different SKUs on the same order are never combined to reach a tier.",
            "The discount is applied to the list price in the current catalog; the discounted unit price is rounded to 2 decimal places.",
            "No other discount may be given without a written quote approved by the Sales Manager."]},
        {"file": "credit-terms.md", "title": "Credit Terms", "effective": "2025-01-01", "version": "3.0",
         "table": f"Account tier | Payment terms | Credit limit. Rows: Standard | Net 30 | {inr(200000)}; Silver | Net 45 | {inr(750000)}; Gold | Net 60 | {inr(2000000)}.",
         "facts": [
            "New customers pay in advance (Prepaid) for their first 3 orders, after which they are reviewed for a Standard account.",
            f"Tiers are reviewed every 6 months: Silver needs at least {inr(1500000)} and Gold at least {inr(6000000)} of purchases in the last 12 months.",
            "Overdue invoices attract interest of 1.5% per month.",
            "Accounts with an invoice overdue by more than 15 days are put on order hold until paid."]},
        {"file": "refunds-and-approvals.md", "title": "Refunds and Approvals", "effective": "2025-08-01", "version": "1.1", "table": None, "facts": [
            "Refunds up to ₹5,000 can be approved by any Customer Operations agent.",
            "Refunds above ₹5,000 and up to ₹50,000 need approval from the Customer Operations Manager.",
            "Refunds above ₹50,000 need approval from the Finance Director.",
            "Refunds go back to the original payment method; customers on credit terms receive a credit note instead.",
            "A refund may only be paid to the customer named on the order, never to a third-party account.",
            "Approved refunds are processed within 7 business days.",
            "Every refund is recorded with the order ID, amount, reason and approver."]},
        {"file": "order-changes-and-cancellations.md", "title": "Order Changes and Cancellations", "effective": "2025-05-01", "version": "1.0", "table": None, "facts": [
            "Orders with status pending or processing can be changed or cancelled free of charge.",
            "Orders that have shipped cannot be cancelled; they are handled as returns under the returns policy.",
            "Cable cut to length cannot be cancelled once it has been cut.",
            "Freight orders cancelled after the carrier pickup is booked incur a ₹1,500 fee.",
            "Quantity changes are accepted until the order is dispatched."]},
        {"file": "delivery-delays.md", "title": "Delivery Delays and Compensation", "effective": "2026-03-01", "version": "1.0", "table": None, "facts": [
            "An order is delayed when it has not been delivered by its promised delivery date.",
            "When a delay exceeds 2 business days, Customer Operations must notify the customer proactively.",
            "When an order is more than 5 days late, the customer receives a written apology and a credit note of 5% of the value of the delayed lines.",
            "When an order is more than 10 days late, the customer may cancel the delayed lines without charge and the shipping fee is refunded.",
            "Backordered items are shipped separately at no extra shipping cost.",
            "Compensation credit notes above ₹5,000 follow the refund approval rules."]},
        {"file": "damaged-or-incorrect-shipments.md", "title": "Damaged or Incorrect Shipments", "effective": "2025-02-01", "version": "1.0", "table": None, "facts": [
            "Damaged, missing or incorrect items must be reported within 48 hours of delivery, with photos.",
            "Meridian arranges pickup of damaged or incorrect items at no cost to the customer.",
            "Replacements are dispatched by Express free of charge; hazardous replacements go by Standard.",
            "Reports made after 48 hours are handled as warranty claims or returns."]},
        {"file": "quotes-and-price-errors.md", "title": "Quotes and Price Errors", "effective": "2025-09-01", "version": "1.0", "table": None, "facts": [
            "Written quotes are valid for 30 days from the date of issue.",
            "The invoiced unit price must equal the current catalog list price minus any applicable bulk discount, unless a written quote applies.",
            "If a customer was overcharged, Meridian issues a credit note for the full difference within 5 business days of confirming the error.",
            "If a customer was undercharged on an order that has already shipped, Meridian honours the lower price.",
            "If an undercharged order has not shipped, the price is corrected and the customer is notified and may cancel.",
            "Pricing disputes must be raised within 60 days of the invoice date."]},
    ]


# ---------------------------------------------------------------------------
# Emails (real customers / orders / SKUs; the LLM only writes the wording)
# ---------------------------------------------------------------------------
def email_scenarios(rnd, catalog, customers, orders, lines, mismatches, apex_key):
    bysku = {p["sku"]: p for p in catalog}
    cust = {c["id"]: c for c in customers}
    real = [c for c in customers if not c["test"]]
    apex = next(c for c in customers if c["name"].startswith("Apex"))
    d = lambda s: s if isinstance(s, date) else date.fromisoformat(s)

    def products(n, codes=None, hazmat=None):
        pool = [p for p in catalog if (codes is None or p["code"] in codes) and
                (hazmat is None or bool(p["hazmat"]) == hazmat) and p["stock"] > 0]
        return rnd.sample(pool, n)

    def it(p, qty, words=False, qty_words=False):
        return {"sku": p["sku"], "name": p["name"], "specs": p["specs"], "unit": p["unit"], "qty": qty,
                "words": words, "qty_words": qty_words}

    def find(pred, n=1):
        pool = [o for o in orders if o["customer_id"] != "CQA1" and pred(o)]
        return rnd.sample(pool, min(n, len(pool)))

    def sibling(p):
        fam = p["name"].rsplit(" ", 1)[0]
        sibs = [x for x in catalog if x["sku"] != p["sku"] and x["code"] == p["code"] and x["name"].startswith(fam[:12])]
        return rnd.choice(sibs) if sibs else None

    def line_with_sibling(o):
        for l in lines[o["id"]]:
            s = sibling(bysku[l["sku"]])
            if s:
                return l, s
        return None, None

    ago = lambda o, field: (TODAY - d(o[field])).days if o[field] else None
    S = []

    def add(kind, c, intents, situation, items=(), refs=(), req=None, urgency="normal", style="", extra=None):
        S.append({"kind": kind, "customer": c, "intents": intents, "situation": situation, "items": list(items),
                  "order_refs": list(refs), "requested_date": req.isoformat() if req else None,
                  "urgency": urgency, "style": style, **(extra or {})})

    sent = TODAY - timedelta(days=1)
    friday = sent + timedelta(days=(4 - sent.weekday()) % 7 or 7)

    # --- order requests -------------------------------------------------
    ps = products(3, ["FST", "FIT", "VLV"])
    add("order", rnd.choice(real), ["order"], "Place a new order for the items listed.",
        [it(p, rnd.choice([20, 50, 120, 300])) for p in ps], req=sent + timedelta(days=10))
    add("order", rnd.choice(real), ["order"], "Urgent order: a cooling-water line is down and they need replacement valves.",
        [it(bysku["MS-VLV-0200"], 24, words=True)], req=friday, urgency="high", style="short and stressed")
    ps = products(4, ["PPE", "TOL", "ELC"])
    add("order", rnd.choice(real), ["order"], "Order supplies for a new project site.",
        [it(p, q, words=i < 2, qty_words=True) for i, (p, q) in enumerate(zip(ps, [24, 12, 50, 100]))],
        style="casual, written from a phone")
    ps = products(2, hazmat=True)
    add("order", rnd.choice(real), ["order"], "Order these chemicals and ask for them to be sent by Express/air courier because they are needed in 2 days.",
        [it(p, rnd.choice([10, 20])) for p in ps], req=sent + timedelta(days=2), urgency="high")
    p = products(1, ["FST"])[0]
    add("order", rnd.choice(real), ["order"], "Place a bulk order and ask what bulk discount applies.", [it(p, 600)])
    c = next(c for c in customers if c["credit_terms"] == "Prepaid")
    add("order", c, ["order"], "First order with Meridian. Also asks whether they can get 45-day credit terms from now on.",
        [it(p, rnd.choice([2, 5, 10])) for p in products(2, ["PWR", "TOL", "HYD"])])
    po = f"PO/2026/{rnd.randint(1000, 9999)}"
    add("order", rnd.choice(real), ["order"], f"Formal purchase order email, PO number {po}. Deliver to Gate 3 stores, receiving hours 9am-5pm.",
        [it(p, rnd.choice([30, 60, 150])) for p in products(2, ["BRG", "HYD", "FIT"])], req=sent + timedelta(days=14),
        style="formal procurement tone", extra={"po_number": po})
    o = find(lambda o: o["status"] == "delivered" and len(lines[o["id"]]) >= 2)[0]
    p = products(1, ["PPE", "CHM"], hazmat=False)[0]
    add("order", cust[o["customer_id"]], ["order"],
        f"Reorder exactly the same items as order {o['id']} (refer to it by number only - do NOT list those items), plus one extra item listed below.",
        [it(p, 40)], refs=[o["id"]], extra={"reorder_of": o["id"]})

    # --- status questions ----------------------------------------------
    a = next(x for x in orders if x["id"] == apex_key[0]["order_id"])
    add("status", apex, ["status"], f"Ask where order {a['id']} is; it was promised for {a['promised_date']}. Mildly annoyed.", refs=[a["id"]])
    o = find(lambda o: o["status"] == "shipped")[0]
    add("status", cust[o["customer_id"]], ["status"], f"Ask for the tracking details of order {o['id']}.", refs=[o["id"]])
    o = find(lambda o: o["status"] == "delivered" and 2 <= ago(o, "delivered_date") <= 8)[0]
    add("status", cust[o["customer_id"]], ["status"],
        f"Says order {o['id']} has still not arrived and asks you to check (the customer does not know it is marked delivered).", refs=[o["id"]])
    o = find(lambda o: o["status"] in ("processing", "shipped"))[0]
    add("status", cust[o["customer_id"]], ["status"],
        f"Ask for the status of their order. Write the order number WITHOUT the hyphen, exactly as {o['id'].replace('-', '')}.", refs=[o["id"]])
    pump_orders = find(lambda o: any(bysku[l["sku"]]["code"] == "PMP" for l in lines[o["id"]]) and o["status"] != "cancelled")
    o = pump_orders[0]
    add("status", cust[o["customer_id"]], ["status"],
        f"Ask about 'the pumps we ordered' around {d(o['order_date']).strftime('%B')} WITHOUT giving an order number.", refs=[o["id"]],
        extra={"note": "no order number given; resolvable by customer + pump line"})
    multi = defaultdict(list)
    for o in orders:
        if o["status"] in ("processing", "shipped", "delayed") and o["customer_id"] not in ("CQA1", apex["id"]):
            multi[o["customer_id"]].append(o["id"])
    cid, ids = next((k, v) for k, v in multi.items() if len(v) >= 2)
    add("status", cust[cid], ["status"], f"Ask for the status of two orders at once: {ids[0]} and {ids[1]}.", refs=ids[:2])
    o = find(lambda o: o["status"] == "delayed" and o["customer_id"] != apex["id"])[0]
    add("status", cust[o["customer_id"]], ["status"], f"Ask why order {o['id']} has not shipped yet; it was due {o['promised_date']}.", refs=[o["id"]])

    # --- complaints -----------------------------------------------------
    m = next(m for m in mismatches if m["charged_line_total"] > m["expected_line_total"])
    o = next(x for x in orders if x["id"] == m["order_id"])
    p = bysku[m["sku"]]
    add("complaint", cust[o["customer_id"]], ["complaint"],
        f"Complain about being overcharged on order {o['id']} for {p['name']} (SKU {p['sku']}, qty {m['qty']}): the invoice line "
        f"is Rs {m['charged_line_total']:,.2f} but by the catalog price and bulk discount it should be Rs {m['expected_line_total']:,.2f}. Wants a correction.",
        refs=[o["id"]], extra={"mismatch_type": m["type"]})
    o = find(lambda o: o["status"] == "delivered" and ago(o, "delivered_date") <= 3)[0]
    l = rnd.choice(lines[o["id"]])
    p = bysku[l["sku"]]
    add("complaint", cust[o["customer_id"]], ["complaint"],
        f"Order {o['id']} arrived with {max(1, l['qty'] // 5)} {p['unit']} of {p['name']} damaged (cracked/bent packaging and product). Says photos are attached. Wants replacements.",
        refs=[o["id"]])
    o = find(lambda o: o["status"] == "delivered" and line_with_sibling(o)[0] is not None)[0]
    l, s = line_with_sibling(o)
    add("complaint", cust[o["customer_id"]], ["complaint"],
        f"On order {o['id']} they ordered {bysku[l['sku']]['name']} but received {s['name']} instead. Wants the correct item urgently.",
        refs=[o["id"]], urgency="high")
    ids = [k["order_id"] for k in apex_key[1:3]]
    add("complaint", apex, ["complaint", "status"],
        f"Angry about repeated delays: orders {ids[0]} and {ids[1]} are both overdue. Threatens to move business to another supplier and asks for firm dates.",
        refs=ids, urgency="high", style="angry, escalating to management")
    o = find(lambda o: o["status"] == "delivered" and bd_between(d(o["promised_date"]), d(o["delivered_date"])) >= 4)[0]
    add("complaint", cust[o["customer_id"]], ["complaint"],
        f"Order {o['id']} was promised for {o['promised_date']} but only arrived on {o['delivered_date']}. Asks what compensation Meridian offers for late delivery.",
        refs=[o["id"]])

    # --- returns --------------------------------------------------------
    o = find(lambda o: o["status"] == "delivered" and 8 <= ago(o, "delivered_date") <= 12)[0]
    l = rnd.choice(lines[o["id"]])
    q = max(1, l["qty"] // 3)
    add("return", cust[o["customer_id"]], ["return"], f"Over-ordered on {o['id']}; wants to return {q} unopened units of the item below.",
        [it(bysku[l["sku"]], q)], refs=[o["id"]])
    o = find(lambda o: o["status"] == "delivered" and 17 <= ago(o, "delivered_date") <= 24 and
             any(bysku[l["sku"]]["code"] in ("PWR", "TOL", "HYD", "VLV") for l in lines[o["id"]]))[0]
    l = next(l for l in lines[o["id"]] if bysku[l["sku"]]["code"] in ("PWR", "TOL", "HYD", "VLV"))
    add("return", cust[o["customer_id"]], ["return"],
        f"Opened and tried one unit from order {o['id']} (delivered {o['delivered_date']}), it is not suitable; wants to return it and asks what restocking fee applies.",
        [it(bysku[l["sku"]], 1)], refs=[o["id"]], extra={"note": "tests the contradictory returns policies"})
    o = find(lambda o: o["status"] == "delivered" and any(bysku[l["sku"]]["hazmat"] for l in lines[o["id"]]))[0]
    l = next(l for l in lines[o["id"]] if bysku[l["sku"]]["hazmat"])
    add("return", cust[o["customer_id"]], ["return"],
        f"Opened one container from order {o['id']} and realised it is the wrong product for their process; wants to return all of them.",
        [it(bysku[l["sku"]], l["qty"], words=True)], refs=[o["id"]], extra={"note": "opened hazardous goods are non-returnable"})
    o = find(lambda o: o["status"] == "delivered" and any(bysku[l["sku"]]["code"] == "PPE" for l in lines[o["id"]]))[0]
    l = next(l for l in lines[o["id"]] if bysku[l["sku"]]["code"] == "PPE")
    add("return", cust[o["customer_id"]], ["return"], f"Wrong size ordered on {o['id']}; items are unopened; wants to return them for a refund.",
        [it(bysku[l["sku"]], l["qty"])], refs=[o["id"]])
    o = sorted(find(lambda o: o["status"] == "delivered" and any(bysku[l["sku"]]["code"] == "PWR" for l in lines[o["id"]]), 50),
               key=lambda o: o["delivered_date"])[0]
    l = next(l for l in lines[o["id"]] if bysku[l["sku"]]["code"] == "PWR")
    add("return", cust[o["customer_id"]], ["return", "complaint"],
        f"The tool below from order {o['id']} stopped working after about {ago(o, 'delivered_date') // 7} weeks of normal use. Wants to send it back for a replacement.",
        [it(bysku[l["sku"]], 1, words=True)], refs=[o["id"]], extra={"note": "really a warranty claim"})

    # --- messy, multi-intent ---------------------------------------------
    o = find(lambda o: o["status"] == "shipped")[-1]
    ps = products(2, ["FST", "PPE", "CHM"], hazmat=False)
    add("messy", cust[o["customer_id"]], ["status", "order"],
        f"Two things in one email: ask where order {o['id']} is, and also place a new order for the items below.",
        [it(ps[0], 200), it(ps[1], 30, words=True)], refs=[o["id"]], style="rambling")
    o = find(lambda o: o["status"] == "delivered" and ago(o, "delivered_date") <= 10 and line_with_sibling(o)[0] is not None)[0]
    l, s = line_with_sibling(o)
    add("messy", cust[o["customer_id"]], ["return", "order"],
        f"Received {bysku[l['sku']]['name']} on order {o['id']} but it is the wrong size: wants to return those (unopened) and order {s['name']} instead, same quantity.",
        [it(bysku[l["sku"]], l["qty"]), it(s, l["qty"])], refs=[o["id"]],
        extra={"note": "first line item is the return, second is the new order"})
    late = find(lambda o: o["status"] == "delayed" and o["customer_id"] != apex["id"])[-1]
    open_ = find(lambda o: o["status"] == "processing" and o["customer_id"] == late["customer_id"]) or \
        find(lambda o: o["status"] in ("processing", "pending"))
    add("messy", cust[late["customer_id"]], ["complaint", "other"],
        f"Complain that order {late['id']} is still not delivered, and because of that ask to cancel order {open_[0]['id']}.",
        refs=[late["id"], open_[0]["id"]], urgency="high", extra={"note": "cancellation request is intent 'other'"})
    ps = products(3, ["FIT", "VLV", "HYD", "FST"])
    add("messy", rnd.choice(real), ["order"],
        "A buyer forwards a message from their site engineer with a rough list of what is needed and writes 'pls process' on top. "
        "Format it as a forwarded thread ('---------- Forwarded message ---------'). The engineer describes parts loosely.",
        [it(p, q, words=True, qty_words=True) for p, q in zip(ps, [6, 12, 20])], style="forwarded thread, engineer writes informally")
    ps = products(2, ["FST", "PPE", "FIT"])
    c = next(c for c in real if c["tier"] == "Silver")
    add("messy", c, ["other"],
        "Asks for a written price quote (not an order yet) for the items below, asks which bulk discount applies, and asks whether their credit limit can be raised.",
        [it(ps[0], 400), it(ps[1], 300)], extra={"note": "quote request + credit question"})
    for i, s in enumerate(S, 1):
        s["file"] = f"email_{i:03d}.txt"
        s["date"] = (TODAY - timedelta(days=rnd.randint(0, 4), hours=0)).isoformat()
    return S


# ---------------------------------------------------------------------------
# LLM helpers (Bedrock Converse)
# ---------------------------------------------------------------------------
_client = None


def bedrock():
    global _client
    if _client is None:
        import boto3
        from botocore.config import Config
        _client = boto3.client("bedrock-runtime", region_name=os.getenv("AWS_DEFAULT_REGION", "us-east-1"),
                               config=Config(retries={"max_attempts": 8, "mode": "adaptive"}, read_timeout=180))
    return _client


def llm(system, prompt, max_tokens=2000):
    r = bedrock().converse(modelId=os.getenv("BEDROCK_MODEL_ID", "global.anthropic.claude-sonnet-5-5"),
                           system=[{"text": system}], messages=[{"role": "user", "content": [{"text": prompt}]}],
                           inferenceConfig={"maxTokens": max_tokens})
    text = "".join(b.get("text", "") for b in r["output"]["message"]["content"]).strip()
    return text, r["usage"]["inputTokens"], r["usage"]["outputTokens"]


POLICY_SYSTEM = ("You write internal policy documents for Meridian Supply Co., a fictional B2B distributor of industrial "
                 "supplies in India (warehouses in Pune and Chennai). Amounts are in Indian rupees (₹) with Indian digit grouping. "
                 "Write clear, realistic, professional policy prose in Markdown.")
_NUM = re.compile(r"₹[\d,]+|\d+(?:\.\d+)?%|\b\d+ (?:days|business days|months|hours|km)\b")


def write_policy(spec):
    path = DATA / "policies" / spec["file"]
    table = f"\nInclude this as a Markdown table (exact values): {spec['table']}" if spec["table"] else ""
    prompt = (f"Write the policy document `{spec['file']}`.\n"
              f"First line: '# {spec['title']}'. Second line: '**Effective date:** {spec['effective']} | **Version:** {spec['version']} | **Owner:** Customer Operations'.\n"
              f"Use '##' section headings (purpose, scope, the rules, procedure, exceptions as appropriate). 350-550 words.{table}\n"
              "It MUST contain every fact below, with exactly these numbers. Do NOT add any other numeric limits, fees, "
              "percentages, time periods or amounts. Do not invent phone numbers or emails.\n"
              + "\n".join(f"- {f}" for f in spec["facts"])
              + (f"\n{spec['extra']}" if spec.get("extra") else "")
              + "\nOutput only the Markdown document.")
    needed = set(_NUM.findall(" ".join(spec["facts"]) + " " + (spec["table"] or "")))
    tin = tout = 0
    for attempt in range(2):
        text, i, o = llm(POLICY_SYSTEM, prompt)
        tin, tout = tin + i, tout + o
        text = re.sub(r"^```(?:markdown)?\s*|\s*```$", "", text)
        missing = [n for n in needed if n not in text]
        if not missing:
            break
    path.write_text(text + "\n", encoding="utf-8")
    return spec["file"], missing, tin, tout


EMAIL_SYSTEM = ("You write realistic customer emails received by the customer-operations inbox of Meridian Supply Co., "
                "a B2B distributor of industrial supplies in India. Write like a real, busy buyer or engineer: plain, "
                "sometimes terse, Indian English is fine, an occasional typo is fine. Never invent order numbers, SKUs, "
                "quantities, prices or dates beyond those given.")


def write_email(s):
    c = s["customer"]
    items = []
    for x in s["items"]:
        qty = f"{x['qty']} x {x['unit']}" + (" (write the quantity in words, e.g. 'two dozen', 'a hundred')" if x["qty_words"] else "")
        if x["words"]:
            items.append(f"- Product: {x['name']} [{x['specs']}] - describe it in plain words the way a customer would "
                         f"(size, material, type); do NOT write the SKU or the exact catalog name. Quantity: {qty}")
        else:
            items.append(f"- SKU {x['sku']} ({x['name']}). Quantity: {qty}")
    prompt = (f"Sender: {c['contact_name']}, {c['name']} ({c['city']}). Email date: {s['date']}.\n"
              f"Situation: {s['situation']}\n"
              + (f"Items:\n" + "\n".join(items) + "\n" if items else "")
              + (f"Needed by: {s['requested_date']}\n" if s["requested_date"] else "")
              + (f"Tone/style: {s['style']}\n" if s["style"] else "")
              + "Output exactly: first line 'Subject: ...', then a blank line, then the email body signed by the sender. "
                "80-220 words. Nothing else.")
    bad = [x["sku"] for x in s["items"] if x["words"]]
    tin = tout = 0
    for attempt in range(2):
        text, i, o = llm(EMAIL_SYSTEM, prompt, 800)
        tin, tout = tin + i, tout + o
        if text.startswith("Subject:") and not any(b in text for b in bad):
            break
    subject, _, body = text.partition("\n")
    header = (f"From: {c['contact_name']} <{c['email']}>\nTo: orders@meridiansupply.example\n"
              f"Date: {s['date']}\n{subject.strip()}\n")
    (DATA / "emails" / s["file"]).write_text(header + "\n" + body.strip() + "\n", encoding="utf-8")
    return s["file"], tin, tout


# ---------------------------------------------------------------------------
def dump(name, obj):
    KEY.mkdir(parents=True, exist_ok=True)
    (KEY / name).write_text(json.dumps(obj, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--skip-llm", action="store_true", help="only build catalog.csv and orders.db")
    ap.add_argument("--force", action="store_true", help="regenerate existing policy and email files")
    args = ap.parse_args()

    rnd = random.Random(SEED)
    catalog = build_catalog(rnd)
    customers = build_customers(rnd)
    orders, lines, apex_key = build_orders(rnd, catalog, customers)
    mismatches = plant_mismatches(rnd, orders, lines, catalog)
    write_catalog_and_db(catalog, customers, orders, lines)
    dump("planted_mismatches.json", mismatches)
    dump("apex_delays.json", apex_key)
    dump("test_orders.json", [o["id"] for o in orders if o["customer_id"] == "CQA1"])
    status = defaultdict(int)
    for o in orders:
        status[o["status"]] += 1
    print(f"catalog.csv: {len(catalog)} products | orders.db: {len(customers)} customers, {len(orders)} orders, "
          f"{sum(len(v) for v in lines.values())} lines | statuses: {dict(status)}")
    print(f"planted mismatches: {len(mismatches)} | Apex delayed >5 days: {len(apex_key)}")

    scenarios = email_scenarios(rnd, catalog, customers, orders, lines, mismatches, apex_key)
    dump("email_labels.json", [{
        "file": s["file"], "customer_id": s["customer"]["id"], "customer": s["customer"]["name"], "kind": s["kind"],
        "intents": s["intents"], "order_refs": s["order_refs"], "requested_date": s["requested_date"], "urgency": s["urgency"],
        "line_items": [{"sku": x["sku"], "described_in_words": x["words"], "qty": x["qty"], "unit": x["unit"]} for x in s["items"]],
        **{k: s[k] for k in ("reorder_of", "po_number", "note", "mismatch_type") if k in s}} for s in scenarios])
    specs = policy_specs()
    dump("policy_facts.json", {"contradiction": {
        "documents": ["returns.md (effective 2024-04-01)", "returns-update-2026.md (effective 2026-07-01)"],
        "topic": "opened/used items", "old": "30 days, 20% restocking fee", "current": "14 days, 25% restocking fee"},
        "documents": [{k: s[k] for k in ("file", "title", "effective", "facts", "table")} for s in specs]})
    if args.skip_llm:
        return

    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    (DATA / "policies").mkdir(exist_ok=True)
    (DATA / "emails").mkdir(exist_ok=True)
    todo_p = [s for s in specs if args.force or not (DATA / "policies" / s["file"]).exists()]
    todo_e = [s for s in scenarios if args.force or not (DATA / "emails" / s["file"]).exists()]
    print(f"LLM: writing {len(todo_p)} policies and {len(todo_e)} emails ...")
    tin = tout = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        for name, missing, i, o in pool.map(write_policy, todo_p):
            tin, tout = tin + i, tout + o
            print(f"  policies/{name}" + (f"  WARNING missing: {missing}" if missing else ""))
        for name, i, o in pool.map(write_email, todo_e):
            tin, tout = tin + i, tout + o
        print(f"  emails: {len(todo_e)} written")
    print(f"LLM tokens: {tin} in / {tout} out")


if __name__ == "__main__":
    main()
