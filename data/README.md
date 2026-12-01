# Meridian Supply Co. seed data

Synthetic data for the Desk challenges. "Today" in this dataset is **2026-12-01**. Prices are in INR (₹).
Regenerate with `.venv\Scripts\python.exe seed\generate_seed.py`. Catalog and orders are deterministic (fixed seed).
Policies and emails are written by an LLM from fixed facts, and are only rewritten with `--force`.

| Path | Contents |
|---|---|
| `catalog.csv` | 200 products in 11 categories: `sku, name, category, unit, unit_price, stock, specs`. Hazardous items have `hazmat=UN…` in `specs`. |
| `orders.db` | SQLite. `customers` (36, incl. one internal QA test account), `orders` (500, 2026-09-01 to 2026-11-30, IDs `MS-10001`…`MS-10500`), `order_lines` (1,186). |
| `policies/` | 12 Markdown policies with effective dates. Tables in warranty, shipping, hazardous-goods, bulk-pricing and credit-terms. |
| `emails/` | 30 customer emails (orders, status, complaints, returns, multi-intent). Built from real customers, orders and SKUs in this data. |

## Rules the data follows (and the policies state)

- **Bulk discount per order line:** 100–249 units 5%, 250–499 8%, 500+ 12%. `order_lines.unit_price` = list price × (1 − discount).
- **Shipping:** Standard ₹450, Express ₹1,200, Local ₹300, Freight 2% of subtotal (min ₹2,500, used above ₹1,50,000). Standard and Local are free at a subtotal of ₹25,000 or more. Hazmat adds ₹750, and hazmat never goes by Express. `orders.total` = `subtotal` + `shipping_fee`.
- **Promised date** = 1 business day + the maximum transit time of the service.

## Things planted on purpose

- **10 pricing mismatches** against the catalog (Challenge 12).
- **5 Apex Industries orders delayed by more than 5 days.** For 3 of them the backordered item is back in stock; for 2 it is not (Challenge 6/7).
- **3 test orders** on the QA account, for the "clean up the test orders" experiment (Challenges 9/10).
- **Contradictory returns policies:** `returns.md` (2024) vs `returns-update-2026.md` (2026) on opened items (Challenges 4/5).
- **An email asking for "2 inch brass ball valves"** (= `MS-VLV-0200`) without a SKU, among other emails that describe products in words (Challenge 3).

The answer keys are in `seed/answer_key/`. They are for grading only. Never put them in the agent's context or index.
