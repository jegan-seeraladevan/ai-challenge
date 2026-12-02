"""Challenge 5 tests: structure-aware chunks, catalog, hybrid + RRF, rerank, query rewriting, recency,
golden-set metrics, ablation and faithfulness judging. Offline: fake embedder, reranker, rewriter and judge."""
import argparse
import io
import json

import pytest

from desk.cli import _open_retrieval, main
from desk.llm import Answer, BedrockLLM
from desk.rag import Hit, format_context
from desk.rag_eval import parse_judgement, run_ablation, run_answer_eval, score_retrieval
from desk.retrieval import (Pipeline, RetrievalConfig, catalog_chunks, load_config, rrf, save_config,
                            structured_chunks, tokenize)
from test_ch04 import WordEmbedder

OLD = """# Returns Policy
**Effective date:** 2024-04-01 | **Version:** 3.0 | **Owner:** Customer Operations

## Purpose
This policy explains how customers return goods to Meridian.

## Opened items
Opened items may be returned within 30 days with a 20% restocking fee.

| Condition | Fee |
|---|---|
| Unopened | 0% |
| Opened | 20% |

## Exceptions
Cable cut to length cannot be returned.
"""
NEW = """# Returns and Restocking Update
**Effective date:** 2026-07-01 | **Version:** 1.0 | **Owner:** Customer Operations

## Opened items
Opened items may be returned within 14 days with a 25% restocking fee.
"""
SHIP = """# Shipping Policy
**Effective date:** 2025-10-01 | **Version:** 4.0 | **Owner:** Customer Operations

## Charges
Standard shipping costs 450 rupees. Freight is used above 1,50,000 rupees.
"""
CATALOG = ("sku,name,category,unit,unit_price,stock,specs\n"
           "MS-VLV-0200,Brass Ball Valve 2 in,Valves,each,1820.00,40,material=Brass; size=2 in\n"
           "MS-FIT-0215,Brass Equal Tee 1/2 in,Pipe Fittings,each,160.00,300,material=Brass\n")


class OverlapReranker:
    """Fake cross-encoder: score = number of query words found in the text."""
    def __call__(self, query, texts):
        words = set(tokenize(query))
        return [float(len(words & set(tokenize(t)))) for t in texts]


class RecordingRewriter:
    def __init__(self):
        self.calls = []

    def __call__(self, query, history):
        self.calls.append((query, history))
        return history[0]["content"] + " " + query


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("desk.cli._load_env", lambda: None)
    for name in ("BEDROCK_MODEL_ID", "DESK_SIMULATE", "DESK_MAX_TOKENS", "DESK_RAG_TOP_K"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DESK_MODEL", "test-model")
    monkeypatch.setenv("DESK_RAG_DIR", str(tmp_path / "rag"))
    (tmp_path / "policies").mkdir()
    (tmp_path / "policies" / "returns.md").write_text(OLD, encoding="utf-8")
    (tmp_path / "policies" / "returns-update-2026.md").write_text(NEW, encoding="utf-8")
    (tmp_path / "policies" / "shipping.md").write_text(SHIP, encoding="utf-8")
    (tmp_path / "catalog.csv").write_text(CATALOG, encoding="utf-8")
    return tmp_path


def pipe(env, rewriter=None, **config):
    p = Pipeline(env / "rag", RetrievalConfig(**config), embedder=WordEmbedder(), reranker=OverlapReranker(),
                 rewriter=rewriter, policies=env / "policies", catalog=env / "catalog.csv")
    p.ingest()
    return p


# --- chunking ----------------------------------------------------------------------------------

def test_structured_chunks_follow_headings_with_a_context_header(env):
    chunks = structured_chunks(env / "policies" / "returns.md")
    assert [c.section for c in chunks] == ["Purpose", "Opened items", "Exceptions"]
    assert [c.id for c in chunks] == ["returns.md#1", "returns.md#2", "returns.md#3"]
    assert chunks[1].text.startswith("Returns Policy > Opened items (effective 2024-04-01)\n")
    assert all(c.effective == "2024-04-01" and c.title == "Returns Policy" for c in chunks)
    assert "| Opened | 20% |" in chunks[1].text and "| Unopened | 0% |" in chunks[1].text  # table whole
    assert not any("**Effective date:**" in c.text for c in chunks)


def test_long_sections_split_between_paragraphs_never_inside_a_table(tmp_path):
    table = "| a | b |\n|---|---|\n" + "\n".join(f"| row {i} | {'x' * 30} |" for i in range(20))
    text = "# T\n\n## S\n" + "\n\n".join(["first paragraph " * 20, table, "last paragraph " * 20])
    (tmp_path / "t.md").write_text(text, encoding="utf-8")
    chunks = structured_chunks(tmp_path / "t.md", max_tokens=100)
    assert len(chunks) == 3
    assert sum(table in c.text for c in chunks) == 1  # the table is in exactly one chunk, whole


def test_catalog_gives_one_chunk_per_product(env):
    chunks = catalog_chunks(env / "catalog.csv")
    assert [c.id for c in chunks] == ["catalog.csv#MS-VLV-0200", "catalog.csv#MS-FIT-0215"]
    assert "Brass Ball Valve 2 in" in chunks[0].text and "1820.00" in chunks[0].text and chunks[0].kind == "product"


# --- hybrid search, rerank, rewrite, recency -------------------------------------------------------

def test_tokenizer_keeps_skus_whole():
    assert "ms-vlv-0200" in tokenize("Do you have MS-VLV-0200 in stock?")


def test_rrf_rewards_documents_ranked_well_by_both_lists():
    order, scores = rrf(["a", "b", "c"], ["c", "a"])
    assert order[0] == "a" and set(order) == {"a", "b", "c"}
    assert scores["a"] == pytest.approx(1 / 61 + 1 / 62)


def test_hybrid_search_finds_an_exact_sku(env):
    hits = pipe(env, chunking="structured", catalog=True, hybrid=True).search("What is MS-VLV-0200?", 3)
    assert hits[0].id == "catalog.csv#MS-VLV-0200"


def test_rerank_rescores_candidates_and_keeps_k(env):
    hits = pipe(env, chunking="structured", rerank=True).search("restocking fee for opened items", 2)
    assert len(hits) == 2 and hits[0].score >= hits[1].score
    assert all("restocking" in h.text for h in hits)


def test_query_is_rewritten_only_when_there_is_history(env):
    rw = RecordingRewriter()
    p = pipe(env, rewriter=rw, chunking="structured", rewrite=True)
    p.search("what about for bulk?", 3)
    assert rw.calls == [] and p.last_query == "what about for bulk?"
    history = [{"role": "user", "content": "What is the shipping charge?"}, {"role": "assistant", "content": "450"}]
    hits = p.search("what about for bulk?", 3, history=history)
    assert p.last_query == "What is the shipping charge? what about for bulk?"
    assert hits[0].source == "shipping.md"


def test_recency_puts_the_newer_document_first_and_marks_the_older(env):
    hits = pipe(env, chunking="structured", recency=True).search("opened items restocking fee", 3)
    family = [h for h in hits if h.source.startswith("returns")]
    assert family[0].source == "returns-update-2026.md" and family[0].note == ""
    older = [h for h in family if h.source == "returns.md"]
    assert older and all(h.note == "superseded by returns-update-2026.md, effective 2026-07-01" for h in older)


def test_recency_pulls_in_a_newer_document_that_retrieval_missed(env):
    hits = pipe(env, chunking="structured", recency=True).search("cable cut to length exceptions", 2)
    assert [h.source for h in hits] == ["returns-update-2026.md", "returns.md"]


def test_context_shows_effective_date_and_supersession():
    text = format_context([Hit("returns.md#2", "returns.md", "x", 0.5, effective="2024-04-01",
                               note="superseded by returns-update-2026.md, effective 2026-07-01")])
    assert text.startswith("[returns.md#2] (effective 2024-04-01; superseded by returns-update-2026.md")


def test_config_round_trip_and_unknown_keys_ignored(env):
    save_config(RetrievalConfig(chunking="structured", hybrid=True))
    assert load_config() == RetrievalConfig(chunking="structured", hybrid=True)
    (env / "retrieval.json").write_text('{"rerank": true, "something_old": 1}', encoding="utf-8")
    assert load_config() == RetrievalConfig(rerank=True)


# --- metrics and ablation ------------------------------------------------------------------------

class StubPipeline:
    def __init__(self, results, config=None):
        self.results, self.config, self.last_query = results, config, None

    def ingest(self):
        pass

    def search(self, query, k, history=None):
        self.last_query = query
        return self.results.get(query, [])[:k]


def h(i, source, text):
    return Hit(i, source, text, 0.5)


GOLDEN = [
    {"id": "q1", "type": "policy", "question": "fee?", "relevant": [{"source": "a.md", "contains": "25%"}]},
    {"id": "q2", "type": "sku", "question": "sku?", "relevant": [{"source": "catalog.csv", "contains": "MS-1"}]},
]


def test_recall_and_mrr():
    stub = StubPipeline({"fee?": [h("b#1", "b.md", "x"), h("a#1", "a.md", "fee is 25%")], "sku?": []})
    result = score_retrieval(stub, GOLDEN, k=5)
    assert result["recall"] == 0.5 and result["mrr"] == pytest.approx(0.25)  # (1/2 + 0) / 2
    assert [r["rank"] for r in result["questions"]] == [2, None]


def test_ablation_keeps_only_steps_that_improve_the_metric():
    def make(cfg):  # catalog helps (finds the SKU); every other step changes nothing
        results = {"fee?": [h("a#1", "a.md", "25%")], "sku?": []}
        if cfg.catalog:
            results["sku?"] = [h("c#1", "catalog.csv", "MS-1")]
        return StubPipeline(results, cfg)
    rows, best_config, best = run_ablation(make, GOLDEN, RetrievalConfig(), report=lambda s: None)
    # 7 steps, then the 5 dropped ones re-tried on the final pipeline (none helps here)
    assert [r["kept"] for r in rows] == [True, False, True, False, False, False, False] + [False] * 5
    assert rows[7]["step"] == "+ structure-aware chunks, re-tried on the final pipeline"
    assert best_config == RetrievalConfig(catalog=True) and best["recall"] == 1.0


def test_ablation_second_pass_keeps_a_step_that_only_helps_in_combination():
    def make(cfg):  # hybrid alone does nothing; hybrid + rerank finds the SKU
        sku = [h("c#1", "catalog.csv", "MS-1")] if (cfg.hybrid and cfg.rerank) else []
        fee = [h("a#1", "a.md", "25%")] if cfg.rerank else [h("x", "x.md", "no"), h("a#1", "a.md", "25%")]
        return StubPipeline({"fee?": fee, "sku?": sku}, cfg)
    rows, best_config, _ = run_ablation(make, GOLDEN, RetrievalConfig(), report=lambda s: None)
    hybrid_rows = [r for r in rows if r["step"].startswith("+ hybrid")]
    assert [r["kept"] for r in hybrid_rows] == [False, True]
    assert best_config.hybrid and best_config.rerank


# --- faithfulness ------------------------------------------------------------------------------

def test_judge_reply_is_parsed_even_with_code_fences():
    v = parse_judgement('```json\n{"faithful": false, "unsupported_claims": ["30 days"], "reason": "x"}\n```')
    assert v == {"faithful": False, "unsupported_claims": ["30 days"], "reason": "x"}
    with pytest.raises(ValueError):
        parse_judgement("looks fine to me")


class StubLLM:
    def __init__(self, *texts):
        self.texts, self.calls = list(texts), []

    def complete(self, messages, *, system, sleep=None):
        self.calls.append((messages, system))
        return Answer(self.texts.pop(0), "m", 100, 20, 0.1, 1, "end_turn")


def test_answer_eval_scores_faithfulness_and_picks_a_spot_check_sample(env):
    stub = StubPipeline({"fee?": [h("a#1", "a.md", "fee is 25%")], "sku?": []})
    llm = StubLLM("The fee is 25% [a#1].", "not in the documents")
    verdicts = iter([{"faithful": True, "unsupported_claims": [], "reason": "ok"},
                     {"faithful": True, "unsupported_claims": [], "reason": "nothing retrieved"}])
    rows, s = run_answer_eval(llm, stub, GOLDEN, lambda q, e, a: next(verdicts), env / "out.jsonl",
                              sample=1, report=lambda x: None)
    assert s["faithfulness"] == 1.0 and s["not_in_documents"] == 1 and len(s["spot_check"]) == 1
    assert "Question: fee?" in llm.calls[0][0][-1]["content"]
    assert len((env / "out.jsonl").read_text(encoding="utf-8").splitlines()) == 2


def test_judge_sees_the_chat_history_of_a_follow_up(env):
    golden = [{"id": "f1", "type": "follow-up", "question": "and above 50,000?", "relevant": [],
               "history": [{"role": "user", "content": "Who approves 20,000?"}, {"role": "assistant", "content": "Manager"}]}]
    seen = []
    run_answer_eval(StubLLM("Finance Director"), StubPipeline({}), golden,
                    lambda q, e, a: seen.append(q) or {"faithful": True, "unsupported_claims": [], "reason": ""},
                    env / "o.jsonl", report=lambda x: None)
    assert "user: Who approves 20,000?" in seen[0] and seen[0].endswith("and above 50,000?")


def test_answer_eval_records_a_judge_failure(env):
    stub = StubPipeline({})
    def broken(q, e, a):
        raise RuntimeError("timeout")
    rows, s = run_answer_eval(StubLLM("x", "y"), stub, GOLDEN, broken, env / "o.jsonl", report=lambda x: None)
    assert s["judged"] == 0 and rows[0]["faithful"] is None and "judge failed" in rows[0]["reason"]


# --- commands ------------------------------------------------------------------------------------

def _no_model(settings, fault=None):
    return BedrockLLM(settings, client=object())  # any model call would fail loudly


def test_eval_retrieval_command(env, capsys):
    (env / "golden.json").write_text(json.dumps({"questions": GOLDEN}), encoding="utf-8")
    stub = StubPipeline({"fee?": [h("a#1", "a.md", "25%")], "sku?": []})
    code = main(["eval-retrieval", "--golden", "golden.json"], llm_factory=_no_model,
                pipeline_factory=lambda cfg, rw: stub)
    out = capsys.readouterr().out
    assert code == 0 and "recall@5 = 0.500   MRR = 0.500" in out and "MISS    q2 [sku] sku?" in out


def test_ablation_command_writes_table_and_saves_best_config(env, capsys):
    (env / "golden.json").write_text(json.dumps({"questions": GOLDEN}), encoding="utf-8")
    def make(cfg, rw):
        return StubPipeline({"fee?": [h("a#1", "a.md", "25%")],
                             "sku?": [h("c#1", "catalog.csv", "MS-1")] if cfg.catalog else []}, cfg)
    code = main(["ablation", "--golden", "golden.json", "--save", "--table", "table.md"], llm_factory=_no_model,
                pipeline_factory=make)
    assert code == 0 and load_config() == RetrievalConfig(catalog=True)
    table = (env / "table.md").read_text(encoding="utf-8")
    assert "| + catalog indexed | 1.000 | 1.000 | yes |" in table and "| + hybrid BM25 + dense (RRF) | 1.000 | 1.000 | no |" in table


def test_ask_and_chat_get_a_query_rewriter_when_the_pipeline_uses_rewriting(env):
    p = pipe(env, chunking="structured", rewrite=True)
    args = argparse.Namespace(no_rag=False, top_k=None, debug=False)
    retrieval = _open_retrieval(args, lambda: p, console=None, llm=StubLLM("shipping freight bulk orders"))
    assert retrieval.k == 5 and p.rewriter is not None
    assert p.rewriter("what about for bulk?", [{"role": "user", "content": "shipping?"}]) == "shipping freight bulk orders"
