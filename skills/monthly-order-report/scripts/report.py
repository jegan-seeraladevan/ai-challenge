"""Monthly order report for the monthly-order-report skill.

    python report.py --month 2026-10 [--customer Apex] [--db data/orders.db] [--catalog data/catalog.csv]

Prints a Markdown report: order count and value, status mix, orders delivered after the promised date, top products.
"""
import argparse
import csv
import sqlite3
import sys
from collections import Counter, defaultdict


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--month", required=True, help="YYYY-MM")
    p.add_argument("--customer", default=None)
    p.add_argument("--db", default="data/orders.db")
    p.add_argument("--catalog", default="data/catalog.csv")
    a = p.parse_args(argv)
    if len(a.month) != 7 or a.month[4] != "-":
        print("error: --month must look like 2026-10", file=sys.stderr)
        return 2
    db = sqlite3.connect(a.db)
    sql = ("SELECT o.id, c.name, o.status, o.total, o.promised_date, o.delivered_date FROM orders o "
           "JOIN customers c ON c.id = o.customer_id WHERE substr(o.order_date, 1, 7) = ?")
    params = [a.month]
    if a.customer:
        sql += " AND lower(c.name) LIKE ?"
        params.append(f"%{a.customer.lower()}%")
    orders = db.execute(sql + " ORDER BY o.id", params).fetchall()
    who = a.customer or "all customers"
    if not orders:
        print(f"# Orders in {a.month} ({who})\n\nNo orders.")
        return 0
    names = {}
    try:
        with open(a.catalog, encoding="utf-8") as f:
            names = {r["sku"]: r["name"] for r in csv.DictReader(f)}
    except OSError:
        pass
    ids = [o[0] for o in orders]
    marks = ",".join("?" * len(ids))
    by_sku = defaultdict(float)
    for sku, total in db.execute(f"SELECT sku, line_total FROM order_lines WHERE order_id IN ({marks})", ids):
        by_sku[sku] += total
    late = [o for o in orders if o[5] and o[4] and o[5] > o[4]]
    status = Counter(o[2] for o in orders)
    customers = sorted({o[1] for o in orders})
    print(f"# Orders in {a.month} ({who})\n")
    print(f"- Orders: {len(orders)} from {len(customers)} customer(s)")
    print(f"- Value: ₹{sum(o[3] for o in orders):,.2f}")
    print(f"- Status: " + ", ".join(f"{s} {n}" for s, n in status.most_common()))
    print(f"- Delivered after the promised date: {len(late)}")
    if late:
        print("\n| Order | Customer | Promised | Delivered |\n|---|---|---|---|")
        for o in late:
            print(f"| {o[0]} | {o[1]} | {o[4]} | {o[5]} |")
    print("\n## Top products by value\n\n| SKU | Product | Value (₹) |\n|---|---|---|")
    for sku, value in sorted(by_sku.items(), key=lambda kv: -kv[1])[:5]:
        print(f"| {sku} | {names.get(sku, '?')} | {value:,.2f} |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
