# Break-it notes

Results of the "Break it" experiments, written after actually running them. Each one shows the shortfall
that the next challenge fixes.

## Challenge 1: One call

Run on 2026-12-02 with Claude Sonnet 5.5 on Bedrock (`global.anthropic.claude-sonnet-5-5`), `max_tokens` 4096.

### Break it 1: "My name is Ravi" then "What is my name?"

- What happened: the first call answered "Hi Ravi, welcome. I'm Desk…". The second call answered "I don't have your name… If you tell me your name, I'll use it." The model had no idea who Ravi was one command later.
- Evidence in the footers: the second call used **160 input tokens**, about the same as the first (162). It carried only the system prompt and the new question. Nothing from the first exchange was sent.
- Why: every `desk ask` is a separate, stateless request. The model keeps nothing between calls; anything it should "remember" has to be sent again in the request.
- Fixed in: Challenge 2 (keep the message history and resend it every turn).

### Break it 2: a long question, timing the blank terminal

Question: a detailed 1,500-word onboarding guide for a new customer-operations agent.

- Blank terminal for **34.6 seconds** (footer latency) before the first character appeared. Then the whole answer was printed at once.
- Output tokens: **4,096**, exactly the `max_tokens` limit. The answer **was cut off mid-sentence** ("Meet contacts in"), and Desk printed `[warning: the answer was cut off at the max-tokens limit]`.
- Cost: $0.041 for this one call, about 30x a short question ($0.0014).
- A second problem showed up: the model wrote its own placeholders ("Figures in [square brackets]… are placeholders") because it does not know Meridian's real numbers.
- Why: without streaming, the user sees nothing until the full response is generated. The longer the answer, the longer the silence, with no sign that anything is happening. And with a fixed output limit, a long answer can be lost after the whole wait.
- Fixed in: Challenge 2 (stream tokens as they arrive). The truncation shows that `max_tokens` has to be sized for the task, or the user has to be told the answer is incomplete.

### Break it 3: "What is Meridian's return window for opened items?"

- What the model said: "I don't have the specific return window for opened items, and I don't want to give you a number that could be wrong." It then listed generic factors (product category, condition, reason for return, special-order items) and suggested checking the policy document.
- Did it invent an answer? **No.** Unlike what the challenge expects, Sonnet 5.5 did not make up a number. It declined and gave general industry advice instead, even though our Challenge 1 system prompt has no "if you don't know, say so" rule.
- But it still could not answer. The real answer is in `data/policies/`, and Meridian's own documents disagree: `returns.md` (effective 2024-04-01) says 30 days with a 20% restocking fee, while `returns-update-2026.md` (effective 2026-07-01) says **14 days with a 25% fee**, which is the current rule. The model gave neither.
- Its generic advice happened to point in the right direction ("chemicals, safety gear and electrical items are often restricted once opened"), and Meridian's policies do restrict opened hazardous goods and installed electrical items. That is a plausible guess, not knowledge. A guess that sounds right is arguably riskier than an obvious invention.
- Why: the model has never seen Meridian's policies. The best a careful model can do is say so. That is safe, but not useful to a customer-operations agent who needs the actual rule.
- Fixed in: Challenge 2 adds "if you don't know, say so" explicitly (so this behaviour no longer depends on the model's defaults); Challenges 4-5 give Desk the policy documents (RAG), including handling the two contradictory versions by effective date.

### What Challenge 1 shows

A single stateless call answers general questions quickly and cheaply (about 2-5 s and $0.001-0.004 for short questions). It has no memory between calls, makes the user wait in silence for long answers (and can silently hit the output limit), and knows nothing about Meridian, so the most it can say about Meridian-specific questions is "I don't know".
