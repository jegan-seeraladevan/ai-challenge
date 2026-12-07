---
name: monthly-order-report
description: Produce a month's order report (orders, value, status mix, late deliveries, top products) for one customer or for all customers.
---
# Monthly order report

Use this when someone asks for a summary of a month's orders: "how did October go for Apex?", "monthly report for
November", "orders and late deliveries last month".

1. Work out the month as `YYYY-MM`. "Last month" is the month before today's date.
2. Run the report script:
   `run_skill_script(skill="monthly-order-report", script="report.py", args=["--month", "YYYY-MM"])`
   and add `"--customer", "<name or part of it>"` to the args for one customer.
3. The script reads the order system directly and prints a Markdown report: totals, the status mix, orders delivered
   after their promised date, and the top products by value. Its numbers are exact, so do not recalculate them.
4. Give the user the report, then two or three sentences on what stands out (late deliveries, delayed orders still
   open, unusual spend). Do not draft emails unless you are asked to.
