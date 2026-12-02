"""Measuring retrieval and answers (Challenge 5).

Retrieval: for each golden question, a retrieved chunk is relevant when it comes from the expected `source`
and contains the expected text. recall@k = share of a question's relevant facts found in the top k, averaged;
MRR = mean of 1 / rank of the first relevant chunk (0 if none in the top k).

Ablation: start from the Challenge 4 baseline, add one technique at a time, and keep it only if it improves
the metric (recall@5 first, MRR as the tie-breaker).

Faithfulness: answer each golden question with the RAG prompt, then a judge model (a different model from the
one answering) checks whether every claim in the answer is supported by the excerpts it was given.
"""
import json
import random
import re
from dataclasses import replace
from pathlib import Path

from desk.prompts import NOT_IN_DOCUMENTS, RAG_SYSTEM_PROMPT, build_rag_message
from desk.rag import format_context

ABLATION_STEPS = [
    ("baseline (Ch 4: fixed chunks, dense only)", {}),
    ("+ structure-aware chunks", {"chunking": "structured"}),
    ("+ catalog indexed", {"catalog": True}),
    ("+ hybrid BM25 + dense (RRF)", {"hybrid": True}),
    ("+ rerank 20 -> 5 (cross-encoder)", {"rerank": True}),
    ("+ query rewriting", {"rewrite": True}),
    ("+ recency (latest effective date)", {"recency": True}),
]


def load_golden(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))["questions"]


def _norm(s):
    return re.sub(r"\s+", " ", s).lower()


def is_relevant(hit, expected):
    return hit.source == expected["source"] and _norm(expected["contains"]) in _norm(hit.text)


def score_retrieval(pipeline, golden, k=5):
    """Returns {"recall": float, "mrr": float, "questions": [per-question details]}."""
    rows = []
    for g in golden:
        hits = pipeline.search(g["question"], k, history=g.get("history"))
        found = [any(is_relevant(h, r) for h in hits) for r in g["relevant"]]
        rank = next((i for i, h in enumerate(hits, 1) if any(is_relevant(h, r) for r in g["relevant"])), None)
        rows.append({"id": g["id"], "type": g["type"], "question": g["question"], "query": pipeline.last_query,
                     "recall": sum(found) / len(found), "rank": rank, "retrieved": [h.id for h in hits]})
    n = len(rows) or 1
    return {"recall": sum(r["recall"] for r in rows) / n,
            "mrr": sum(1 / r["rank"] for r in rows if r["rank"]) / n, "questions": rows}


def by_type(result):
    out = {}
    for r in result["questions"]:
        t = out.setdefault(r["type"], [0, 0])
        t[0] += r["recall"]
        t[1] += 1
    return {t: v[0] / v[1] for t, v in out.items()}


def run_ablation(make_pipeline, golden, base_config, k=5, report=print):
    """Greedy ablation: each step is tried on top of the steps kept so far, and kept only if it helps.

    A second pass re-tries every dropped step on top of the final pipeline, because techniques interact
    (hybrid search can hurt on its own but help once a reranker sorts its extra candidates).
    """
    current, best, rows, dropped = base_config, None, [], []

    def attempt(label, change):
        nonlocal current, best
        candidate = replace(current, **change)
        pipeline = make_pipeline(candidate)
        pipeline.ingest()
        result = score_retrieval(pipeline, golden, k)
        better = best is None or (round(result["recall"], 4), round(result["mrr"], 4)) > \
            (round(best["recall"], 4), round(best["mrr"], 4))
        if better:
            current, best = candidate, result
        rows.append({"step": label, "recall": result["recall"], "mrr": result["mrr"], "kept": better,
                     "by_type": by_type(result), "config": candidate.describe()})
        report(f"  {label:<48} recall@{k} {result['recall']:.3f}  MRR {result['mrr']:.3f}  "
               f"{'kept' if better else 'dropped'}")
        return better

    for label, change in ABLATION_STEPS:
        if not attempt(label, change):
            dropped.append((label, change))
    for label, change in dropped:  # second pass on top of everything that was kept
        attempt(f"{label}, re-tried on the final pipeline", change)
    return rows, current, best


def format_ablation(rows, k=5):
    lines = [f"| Step | recall@{k} | MRR | Kept? |", "|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['step']} | {r['recall']:.3f} | {r['mrr']:.3f} | {'yes' if r['kept'] else 'no'} |")
    return "\n".join(lines)


# --- faithfulness -----------------------------------------------------------------------------------

JUDGE_INSTRUCTIONS = """\
You check whether an answer is faithful to the source excerpts it was given.
Faithful means every factual claim in the answer is directly supported by the excerpts. Citations alone do not
make a claim supported; the excerpt text must say it. An answer of exactly "not in the documents" is faithful
if the excerpts really do not answer the question, and unfaithful if they clearly do.
Reply with a JSON object only, no other text:
{"faithful": true or false, "unsupported_claims": ["..."], "reason": "one sentence"}"""


def parse_judgement(text):
    """Read the judge's JSON reply, tolerating code fences or text around it."""
    match = re.search(r"\{.*\}", text or "", re.S)
    if not match:
        raise ValueError(f"judge reply has no JSON object: {text!r:.200}")
    data = json.loads(match.group(0))
    return {"faithful": bool(data["faithful"]), "unsupported_claims": list(data.get("unsupported_claims", [])),
            "reason": str(data.get("reason", ""))}


class AzureJudge:
    """Faithfulness judge on Azure AI (GPT-6.2-Sol), a different model from the one that writes the answers."""

    def __init__(self, base_url, api_key, deployment):
        from openai import OpenAI
        self.client = OpenAI(base_url=base_url, api_key=api_key)
        self.deployment = deployment
        self.name = f"{deployment} (Azure AI)"

    def __call__(self, question, excerpts, answer):
        prompt = f"Question:\n{question}\n\nExcerpts:\n{excerpts}\n\nAnswer to check:\n{answer}"
        response = self.client.responses.create(model=self.deployment, instructions=JUDGE_INSTRUCTIONS, input=prompt)
        return parse_judgement(response.output_text)


def answer_question(llm, pipeline, g, k=5, sleep=None):
    hits = pipeline.search(g["question"], k, history=g.get("history"))
    excerpts = format_context(hits)
    messages = list(g.get("history", [])) + [{"role": "user", "content": build_rag_message(g["question"], excerpts)}]
    kwargs = {"sleep": sleep} if sleep else {}
    answer = llm.complete(messages, system=RAG_SYSTEM_PROMPT, **kwargs)
    return hits, excerpts, answer


def run_answer_eval(llm, pipeline, golden, judge, out_path, *, k=5, sample=5, seed=7, report=print, sleep=None):
    rows = []
    for g in golden:
        hits, excerpts, answer = answer_question(llm, pipeline, g, k, sleep)
        # the judge sees the same conversation the answer was written for (follow-ups refer back to it)
        earlier = "".join(f"{m['role']}: {m['content']}\n" for m in g.get("history", []))
        question = f"(conversation so far)\n{earlier}(latest question)\n{g['question']}" if earlier else g["question"]
        try:
            verdict = judge(question, excerpts, answer.text)
        except Exception as exc:  # a judge failure is recorded, not fatal
            verdict = {"faithful": None, "unsupported_claims": [], "reason": f"judge failed: {exc}"}
        row = {"id": g["id"], "type": g["type"], "question": g["question"], "answer": answer.text,
               "not_in_documents": answer.text.strip().lower().rstrip(".") == NOT_IN_DOCUMENTS,
               "retrieved": [h.id for h in hits], "excerpts": excerpts, **verdict,
               "input_tokens": answer.input_tokens, "output_tokens": answer.output_tokens}
        rows.append(row)
        mark = {True: "faithful", False: "UNFAITHFUL", None: "judge error"}[verdict["faithful"]]
        report(f"  {g['id']} {mark:<12} {g['question'][:70]}")
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    judged = [r for r in rows if r["faithful"] is not None]
    faithful = sum(r["faithful"] for r in judged)
    summary = {"answered": len(rows), "judged": len(judged), "faithful": faithful,
               "faithfulness": faithful / len(judged) if judged else 0.0,
               "not_in_documents": sum(r["not_in_documents"] for r in rows),
               "spot_check": random.Random(seed).sample(rows, min(sample, len(rows)))}
    return rows, summary
