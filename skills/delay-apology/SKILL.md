---
name: delay-apology
description: Apologise to a customer for a late or delayed order, with the policy compensation worked out and the draft checked.
---
# Delay apology

Use this when a customer's order is late (status `delayed`, or delivered after the promised date) and they need an
apology and, where the policy allows, compensation.

1. `get_order` for the order. Note the status, the promised date, `days_past_promised_date`, the notes (which SKU is
   backordered) and the customer's contact email.
2. If an item is backordered, `check_stock` on that SKU so the email can say whether it is back in stock.
3. `search_policies` for "apology and compensation for orders delivered late". Use the excerpt's rule and cite it.
   Do not quote a credit percentage from memory.
4. If a credit applies, work it out with `calculate` on the order total (or on the delayed lines, if the policy says
   so). Credits above ₹5,000 need a manager's approval: say that it is pending, never that it is done.
5. `recall_memory` for the customer: follow any standing instructions (courier, delivery days, invoice address).
6. `draft_email` to the customer contact on the order. Include the order ID in the subject, a plain apology, the
   reason (the backordered item), the new expected date if known, and the credit (or that it is pending approval).
   No placeholders. Sign as "Meridian Customer Operations".
7. `verify_work`, and fix anything it reports before you finish.
