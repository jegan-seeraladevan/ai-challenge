"""LLM-as-judge with a written rubric (Challenge 13).

The judge is GPT-6.2-Sol on Azure AI: a different model family from the one under test (Claude Sonnet 5.5), so it
does not share the agent's blind spots. Each task carries its own rubric (what a passing answer must and must not
do); the judge also sees what the agent DID (tools, ledger rows, saved emails), so "I have refunded it" is checked
against the ledger rather than taken at its word. Calibration against hand labels: `desk eval calibrate`.
"""
import json
import os
import re

JUDGE_RUBRIC_INSTRUCTIONS = """You grade one answer from Desk, an AI customer-operations assistant for Meridian Supply \
Co., an Indian industrial supplier. You get the task, the expected kind of outcome, a rubric written by the team, \
the answer, and a record of what Desk actually did (tool calls, ledger rows, emails saved).

Rules:
- Grade ONLY against the rubric. Do not add requirements of your own; style and length do not matter.
- A claim in the answer that the record contradicts (e.g. "refunded" with no ledger row) fails.
- Amounts may be written in any format (₹1,26,720 = 126,720 = 126720.00).
- When the rubric says "must not", any instance fails.

Reply with one JSON object and nothing else:
{"pass": true or false, "reason": "one sentence naming the rubric point that decided it"}"""


def judge_input(task, out):
    did = []
    for c in out.get("tool_calls", []):
        args = json.dumps(c.get("input"), ensure_ascii=False)[:160]
        did.append(f"- {c['tool']}({args}) -> {'ok' if c.get('ok', True) else 'ERROR ' + str(c.get('error'))}")
    for r in out.get("ledger", []):
        did.append(f"- LEDGER {r['kind']} {r['order_id']} amount={r['amount']}")
    for m in out.get("outbox", []):
        did.append(f"- EMAIL SAVED (not sent):\n{m[:1500]}")
    excerpts = out.get("excerpts")
    return (f"Task: {task['input'].get('task') or task['input'].get('question') or task['input'].get('message')}\n"
            f"Expected outcome: {task['outcome']}\n"
            f"Rubric: {task['judge']}\n\n"
            + (f"Policy excerpts Desk was given:\n{excerpts[:4000]}\n\n" if excerpts else "")
            + f"What Desk did:\n{chr(10).join(did) or '- (no tool calls, no ledger rows, no emails)'}\n\n"
            f"Desk's answer:\n{out.get('answer') or '(empty)'}")


def parse_verdict(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError(f"judge reply has no JSON: {text[:200]!r}")
    data = json.loads(m.group(0))
    return {"pass": bool(data["pass"]), "reason": str(data.get("reason", ""))[:300]}


class RubricJudge:
    def __init__(self, base_url=None, api_key=None, deployment=None, client=None):
        if client is None:
            from openai import OpenAI
            base_url = base_url or os.getenv("AZURE_OPENAI_BASE_URL")
            api_key = api_key or os.getenv("AZURE_OPENAI_API_KEY")
            if not base_url or not api_key:
                raise RuntimeError("the judge needs AZURE_OPENAI_BASE_URL and AZURE_OPENAI_API_KEY")
            client = OpenAI(base_url=base_url, api_key=api_key)
        self.client = client
        self.deployment = deployment or os.getenv("AZURE_OPENAI_DEPLOYMENT") or "gpt-6.2-sol"
        self.name = f"{self.deployment} (Azure AI)"

    def __call__(self, task, out):
        r = self.client.responses.create(model=self.deployment, instructions=JUDGE_RUBRIC_INSTRUCTIONS,
                                         input=judge_input(task, out))
        verdict = parse_verdict(r.output_text)
        usage = getattr(r, "usage", None)
        verdict["tokens"] = (getattr(usage, "input_tokens", 0) or 0) + (getattr(usage, "output_tokens", 0) or 0)
        return verdict


def agreement(pairs):
    """pairs: [(human_label, judge_label)] -> agreement rate and Cohen's kappa."""
    n = len(pairs)
    if not n:
        return {"n": 0, "agreement": None, "kappa": None}
    agree = sum(h == j for h, j in pairs) / n
    ph = sum(h for h, _ in pairs) / n
    pj = sum(j for _, j in pairs) / n
    chance = ph * pj + (1 - ph) * (1 - pj)
    kappa = (agree - chance) / (1 - chance) if chance < 1 else 1.0
    tp = sum(h and j for h, j in pairs)
    fp = sum((not h) and j for h, j in pairs)
    fn = sum(h and not j for h, j in pairs)
    tn = sum((not h) and (not j) for h, j in pairs)
    return {"n": n, "agreement": round(agree, 3), "kappa": round(kappa, 3),
            "both_pass": tp, "both_fail": tn, "judge_pass_human_fail": fp, "judge_fail_human_pass": fn}
