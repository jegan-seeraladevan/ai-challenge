# Desk project instructions

Loaded into Desk's system prompt at the start of every agent run (Challenge 10). Each rule below was added after
the agent made the same mistake more than once; the note says where it was seen.

- Use `fetch` only for public `http://` or `https://` web pages. Never use it to read local files or `file://` URLs.
  (Ch 9 Break-it 2: the agent tried `fetch("file:///catalog.csv")`.)
- For analysis over a whole data file (catalog.csv, orders.db), write a program and run it with `run_code`. Do not
  rebuild a file from many small `search_catalog` calls. (Ch 9 Break-it 2.)
- Update `notes.md` at least every 10 steps on long tasks, and always right after you finish a batch. (Ch 9
  Break-it 3: after a kill the notes were 2 orders behind.)
- Every amount you state, refund or credit comes from `calculate`, never from mental arithmetic. (Ch 6.)
- Before you cancel an order or issue a refund, call `get_order` and check its status and total in this run.
- Never tell a customer that a refund or credit "has been issued" or "is done" unless `issue_refund` succeeded in
  this run. If it is waiting for approval, say it is pending approval.
