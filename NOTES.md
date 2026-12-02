# Break-it notes

## Challenge 1: One call

### Break it 1

**Q:** My name is Ravi

**A:**

> Hi Ravi, welcome. I'm Desk, Meridian Supply Co.'s customer-operations assistant. I can help with product questions, order status, shipping, returns, and company policies.
>
> What can I help you with today?

**Q:** What is my name?

**A:**

> I don't have your name. I can't see any account or profile details in this conversation. If you tell me your name, I'll use it. If you're asking about an account or order, share your company name or order number and I can help with that.

### Break it 2

**Q:** Write a detailed 1,500-word onboarding guide for a new customer-operations agent at an industrial supplies distributor, covering orders, returns, shipping, damaged goods and escalations.

**A:**

<details>
<summary>Show answer</summary>

```text
# Customer-Operations Onboarding Guide
**Meridian Supply Co. | New Agent Edition**

> **Note:** Figures in [square brackets] (return windows, approval limits, response times) are placeholders. Confirm them against Meridian's current written policies and your team lead before quoting anything to a customer.

---

## 1. Your Role and What Good Looks Like

You are the link between our business customers (plant maintenance teams, contractors, OEMs, resellers, procurement departments) and our warehouse, logistics, accounts and sales teams. Our customers buy valves, fittings, fasteners, bearings, tools, safety gear, electrical items, hydraulics, pumps and chemicals, often to keep a plant running. A missing gasket or a late bearing shipment can stop a production line, so urgency matters.

**Your goals on every contact:**
1. Identify the customer and the issue quickly.
2. Give accurate information, never guesses.
3. Resolve the issue, or hand it off cleanly with everything the next person needs.
4. Tell the customer what happens next and when.

**Core principle:** Never promise what you haven't verified. "I'll confirm with the warehouse and update you by 3 PM" beats a wrong answer every time.

---

## 2. Know the Customer and the Product

**Before you respond, check:**
- Customer account, GSTIN and the contact's authority to order or return
- Credit terms and account status (on hold, overdue, advance payment)
- Order history and any open tickets

**Product details that cause the most errors:**
- **Specifications:** Size, thread type (BSP, NPT, metric), pressure rating, material grade (SS304 vs SS316, MS, brass), class and standard. Two items can look identical and differ in a critical spec.
- **SKU and HSN codes:** Always reference the SKU, not just the description.
- **Documentation:** Some items ship with test certificates (MTCs), datasheets or warranty cards. Confirm what the customer needs before dispatch.
- **Chemicals and hazardous goods:** These need a Safety Data Sheet (SDS), special packaging and carrier restrictions. Never promise standard shipping or timelines on these without checking.

If a customer's description is ambiguous ("a 2-inch valve"), ask clarifying questions: type, material, end connection, pressure class, application.

---

## 3. Orders

### 3.1 Order intake
A valid order generally needs:
- Purchase order (PO) number or written confirmation
- Billing and shipping addresses, with GSTIN
- SKUs, quantities and agreed pricing
- Requested delivery date and any special instructions (documents, packaging, delivery appointment)

### 3.2 Checks before confirming
1. **Stock availability:** Confirm in the system, and with the warehouse if the item is urgent or high-value.
2. **Pricing:** Match quoted or contract pricing. Don't offer discounts yourself; route requests to sales.
3. **Credit status:** Orders on accounts that are on hold or over limit need accounts-team clearance.
4. **Lead times:** For non-stock or made-to-order items, state the lead time clearly and in writing.

### 3.3 Changes and cancellations
- **Not yet picked or dispatched:** Usually changeable. Confirm with the warehouse first.
- **Already dispatched:** Changes are generally not possible; this becomes a return or refusal-at-delivery case. Escalate to your team lead.
- **Custom or special-order items:** Often non-cancellable. Check the policy before saying yes or no.

Log every change in the order record and send written confirmation.

### 3.4 Backorders and partial shipments
If only part of an order is available, ask the customer whether they want a partial shipment or one complete delivery. Document their choice. Never ship partially without agreement on freight implications.

---

## 4. Shipping and Delivery

### 4.1 What to know
- **Documents:** Tax invoice, e-way bill (for consignments above the statutory threshold), packing list, and the transporter's LR/docket number. The customer's receiving team will often ask for these.
- **Carriers:** We use road transporters and couriers depending on weight, size and destination. Know which carrier handles which regions.
- **Freight terms:** Confirm whether freight is prepaid, to-pay or included. Misunderstandings here are a frequent source of disputes.
- **Delivery constraints:** Site access hours, unloading equipment, gate passes and delivery appointments.

### 4.2 Handling "Where is my order?"
1. Check order status and the tracking or LR number.
2. Confirm dispatch date, carrier and last-known status.
3. If tracking is stale or the delivery is late, contact the carrier or logistics team *before* replying with a promise.
4. Give the customer an honest status and a specific follow-up time.

### 4.3 Delays
Tell customers early. If a delay is likely, notify them proactively with a revised estimate and, where relevant, alternatives (partial shipment, expedited freight, substitute SKU, subject to customer approval). Escalate if the delay affects a production-critical item.

---

## 5. Returns

### 5.1 General principles
Returns are accepted at Meridian's discretion under the policy in force. Always check:
- **Return window:** [X days] from delivery
- **Condition:** Unused, in original packaging, with labels intact
- **Eligibility:** Cut-to-length, custom, special-order, opened chemicals and certain safety items are typically non-returnable or restricted
- **Reason:** Wrong item ordered, wrong item shipped, defective, damaged, surplus

### 5.2 The return process
1. **Verify:** Confirm the invoice, SKU, quantity and delivery date.
2. **Assess eligibility:** Check the reason against policy.
3. **Request evidence** where needed: photos, batch numbers, the packing slip.
4. **Raise a return authorization (RMA):** The customer should not ship anything back without one.
5. **Arrange pickup or customer return**, depending on fault. Who pays freight depends on whose error it was.
6. **Inspect on receipt:** The warehouse checks condition and quantity.
7. **Resolve:** Credit note, replacement or refund, per policy.

### 5.3 Restocking fees and credit notes
Customer-error returns may attract a restocking fee of [X%]. Meridian-error returns (wrong item shipped, defect) do not. Credit notes should reference the original invoice for GST reconciliation. Never quote the fee or promise a refund timeline without confirming current policy.

---

## 6. Damaged, Defective, Wrong and Short Shipments

These cases are time-sensitive and often involve carrier claims. Handle them with care.

### 6.1 What to ask for immediately
- Order and invoice number
- Description of the issue (damaged, wrong item, short quantity, defective)
- **Photos** of the packaging, the product, the labels and the delivery paperwork
- Whether damage was noted on the **delivery receipt / LR copy** at the time of receipt
- Quantity affected and the urgency

### 6.2 Reporting window
Customers should report transit damage and shortages as soon as possible, ideally within [X hours/days] of delivery. Carrier claims depend on timely notice and on remarks recorded at the time of delivery. Remind customers to note damage on the receipt before signing, or to refuse a visibly damaged consignment where practical.

### 6.3 Resolution paths
| Issue | Typical resolution |
|---|---|
| Transit damage | Replacement or credit; Meridian files the carrier claim |
| Wrong item shipped | Arrange pickup, ship correct item |
| Short shipment | Verify with the warehouse; ship the balance or credit |
| Defective product | Collect evidence/batch details; replacement, credit, or manufacturer warranty route |
| Customer ordered wrong item | Return policy applies |

### 6.4 Safety first
For pressure equipment, electrical items, safety gear or chemicals, a defect can be a safety risk. If a customer reports leakage, failure under pressure, injury, fire, or a chemical spill, advise them to stop use and make the area safe, and **escalate immediately** to your team lead and the quality team. Do not troubleshoot hazards over chat or email alone.

---

## 7. Escalations

Escalate early, and always with context. An escalation is not a failure; a delayed one is.

### 7.1 Escalate immediately when:
- There is a **safety incident** or a suspected product-quality issue affecting multiple customers
- The customer reports a **production stoppage** or critical-path impact
- The issue involves a **legal threat**, formal complaint, or regulatory matter
- The value exceeds your approval limit of [₹X]
- The customer requests an **exception to policy**, a special discount or a goodwill gesture
- A **payment or credit** dispute needs the accounts team
- The customer has contacted us [X] times without resolution
- You are unsure, or the customer asks for a manager

### 7.2 How to escalate well
Include in the ticket:
1. Customer name, account and contact details
2. Order, invoice and ticket numbers
3. A short summary: what happened, what's been done, what the customer wants
4. Evidence attached (photos, emails, tracking)
5. Urgency and deadline
6. Your recommendation

Then tell the customer that it has been escalated, who owns it and when they'll hear back. Stay on the case until it is closed or formally handed over.

### 7.3 Dealing with upset customers
- Acknowledge the impact: "I understand this delay affects your maintenance schedule."
- Stay factual; don't blame the warehouse, the carrier or colleagues.
- Offer what you *can* do, then what happens next.
- Don't make promises outside your authority.

---

## 8. Communication Standards

- **Response times:** Acknowledge new queries within [X hours]; update open tickets at the committed time, even if there's no news.
- **Tone:** Professional, clear, respectful. Avoid jargon the customer hasn't used.
- **Written confirmation:** Follow up phone calls with an email summarizing agreements.
- **Accuracy:** Quote SKUs, quantities, dates and amounts exactly.
- **Data care:** Share order and account information only with verified, authorized contacts.
- **Documentation:** If it isn't logged, it didn't happen. Record every interaction.

**Sample update:**
> "Hello Mr. Rao, I've checked with our warehouse: your order #12345 was dispatched on 12 June via [carrier], LR no. [number]. The carrier shows it at the destination hub, with delivery expected tomorrow. I'll confirm receipt with you by 5 PM tomorrow."

---

## 9. Your First Two Weeks

**Week 1: Learn**
- Complete system training (order management, ticketing, inventory lookup)
- Read the returns, shipping, warranty and credit policies in full
- Shadow experienced agents on calls and tickets
- Learn the product categories and the most common SKUs
- Meet contacts in
[warning: the answer was cut off at the max-tokens limit]
```

</details>

### Break it 3

**Q:** What is Meridian's return window for opened items?

**A:**

> I don't have the specific return window for opened items, and I don't want to give you a number that could be wrong when you're answering a customer. Please check the current returns policy document or confirm with the policy owner (usually the returns or compliance team) before replying.
>
> Opened-item returns in industrial supply usually depend on a few factors, so these are worth confirming too:
> - **Product category:** chemicals, safety gear and electrical items are often restricted or non-returnable once opened.
> - **Condition:** whether the item is unused, in original packaging, or has its seals and tags intact.
> - **Reason for return:** defective or wrong item shipped versus a change of mind, which often carry different windows and restocking fees.
> - **Custom or special-order items:** these are frequently excluded.
>
> If you send me the policy text, I can summarize it or draft a clear reply to the customer. If you tell me the product category and the reason for the return, I can also help you work out which questions to ask the returns team.
