"""Challenge 4 tests: chunking, idempotent ingest, retrieval, RAG answers with citations.

Uses a real Chroma index in a temp folder, with a tiny deterministic bag-of-words embedder instead of the
ONNX model, so the tests stay offline and fast while exercising the real upsert/query code.
"""
import hashlib
import io
import json
import math
import re

import pytest

from desk.cli import main
from desk.llm import BedrockLLM
from desk.prompts import CHAT_RAG_SYSTEM_PROMPT, RAG_SYSTEM_PROMPT, SYSTEM_PROMPT
from desk.rag import CHARS_PER_TOKEN, PolicyIndex, chunk_file, chunk_text, cited_ids
from test_ch02 import FakeStreamingBedrock, reply


class WordEmbedder:
    """Deterministic bag-of-words embedding (64 dims): texts sharing words get similar vectors."""
    name = "test bag-of-words"

    def __call__(self, texts):
        out = []
        for t in texts:
            v = [0.0] * 64
            for w in re.findall(r"[a-z0-9]+", t.lower()):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 64] += 1.0
            v[0] += 0.01
            n = math.sqrt(sum(x * x for x in v))
            out.append([x / n for x in v])
        return out


RETURNS = "# Returns Policy\n\nOpened items may be returned within 30 days with a 20% restocking fee. " \
          "Every return needs an RMA number.\n"
SHIPPING = "# Shipping Policy\n\nStandard shipping is free when the order subtotal is 25000 rupees or more. " \
           "Express delivery takes one to two business days.\n"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("desk.cli._load_env", lambda: None)
    for name in ("BEDROCK_MODEL_ID", "DESK_SIMULATE", "DESK_MAX_TOKENS", "DESK_RAG_TOP_K"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DESK_MODEL", "test-model")
    monkeypatch.setenv("DESK_RAG_DIR", str(tmp_path / "rag"))
    policies = tmp_path / "policies"
    policies.mkdir()
    (policies / "returns.md").write_text(RETURNS, encoding="utf-8")
    (policies / "shipping.md").write_text(SHIPPING, encoding="utf-8")
    return tmp_path


def make_index(env):
    return PolicyIndex(env / "rag", embedder=WordEmbedder())


@pytest.fixture
def index(env):
    idx = make_index(env)
    idx.ingest(env / "policies")
    return idx


class FakeBedrock:
    def __init__(self, *texts):
        self.texts, self.bodies = list(texts), []

    def invoke_model(self, **kwargs):
        self.bodies.append(json.loads(kwargs["body"]))
        body = {"content": [{"type": "text", "text": self.texts.pop(0)}],
                "usage": {"input_tokens": 500, "output_tokens": 50}, "stop_reason": "end_turn"}
        return {"body": io.BytesIO(json.dumps(body).encode())}


def ask(argv, fake, index):
    return main(["ask", *argv], llm_factory=lambda s, fault: BedrockLLM(s, client=fake, fault=fault),
                sleep=lambda s: None, index_factory=lambda: index)


# --- chunking ----------------------------------------------------------------------------------

def test_chunks_are_about_500_tokens_with_overlap_and_cover_the_text():
    words = [f"word{i}" for i in range(1500)]
    text = " ".join(words)
    chunks = chunk_text(text)
    assert len(chunks) > 1
    assert all(len(c) <= 500 * CHARS_PER_TOKEN for c in chunks)
    for a, b in zip(chunks, chunks[1:]):
        first_word_of_b = b.split()[0]
        assert first_word_of_b in a.split()            # b starts inside a: they overlap
        overlap = a[a.rindex(first_word_of_b):]
        assert 30 * CHARS_PER_TOKEN <= len(overlap) <= 60 * CHARS_PER_TOKEN  # ~50 tokens
    assert set(" ".join(chunks).split()) == set(words)  # nothing lost
    assert all(not c.startswith(" ") and c.split()[0] in words for c in chunks)  # no word cut in half


def test_chunk_ids_are_file_and_1_based_number(env):
    chunks = chunk_file(env / "policies" / "returns.md")
    assert [c.id for c in chunks] == ["returns.md#1"] and chunks[0].source == "returns.md"


# --- idempotent ingest -------------------------------------------------------------------------------

def test_ingest_twice_creates_no_duplicates(env):
    idx = make_index(env)
    first = idx.ingest(env / "policies")
    second = idx.ingest(env / "policies")
    assert first["added"] == 2 and first["total"] == 2
    assert second == {**second, "added": 0, "updated": 0, "unchanged": 2, "removed": 0, "total": 2}
    assert make_index(env).count() == 2  # persisted on disk


def test_ingest_updates_edited_files_and_removes_deleted_ones(env, index):
    (env / "policies" / "returns.md").write_text(RETURNS.replace("30 days", "14 days"), encoding="utf-8")
    (env / "policies" / "shipping.md").unlink()
    stats = index.ingest(env / "policies")
    assert stats["updated"] == 1 and stats["removed"] == 1 and stats["total"] == 1
    assert "14 days" in index.search("returns opened items", 1)[0].text


# --- retrieval and citations -----------------------------------------------------------------------

def test_search_returns_the_most_similar_chunks_first(index):
    hits = index.search("what is the restocking fee for an opened return", 2)
    assert hits[0].id == "returns.md#1" and hits[0].score > hits[1].score


def test_cited_ids_are_parsed_from_the_answer():
    assert cited_ids("Fee is 20% [returns.md#1]. Free over 25k [shipping.md#1, returns.md#1].") == \
        ["returns.md#1", "shipping.md#1"]


def test_ask_answers_from_the_top_excerpts_with_citations(env, index, capsys):
    fake = FakeBedrock("Opened items can be returned within 30 days with a 20% fee [returns.md#1].")
    code = ask(["What is the restocking fee for opened returns?", "--top-k", "1"], fake, index)
    body, out = fake.bodies[0], capsys.readouterr().out
    assert code == 0 and body["system"] == RAG_SYSTEM_PROMPT
    content = body["messages"][0]["content"]
    assert "[returns.md#1]" in content and "shipping.md" not in content   # top-1 excerpt only
    assert content.endswith("Question: What is the restocking fee for opened returns?")
    assert "Sources: returns.md#1" in out and "tokens in:" in out


def test_out_of_scope_answer_has_no_sources(env, index, capsys):
    ask(["Who won the cricket match?"], FakeBedrock("not in the documents"), index)
    assert "Sources: none (not in the documents)" in capsys.readouterr().out


def test_citation_of_an_excerpt_that_was_not_retrieved_is_flagged(env, index, capsys):
    ask(["fee?", "--top-k", "1"], FakeBedrock("It is 20% [returns.md#1] and see [warranty.md#4]."), index)
    assert "warranty.md#4 is cited but was not among the retrieved excerpts" in capsys.readouterr().err


def test_debug_prints_retrieved_excerpts_and_scores(env, index, capsys):
    ask(["restocking fee", "--debug"], FakeBedrock("x [returns.md#1]"), index)
    err = capsys.readouterr().err
    assert "[retrieved 2 excerpt(s)" in err and re.search(r"1\. returns\.md#1\s+score 0\.\d{3}", err)


def test_empty_index_asks_for_ingest(env, capsys):
    code = ask(["fee?"], FakeBedrock("x"), make_index(env))
    assert code == 2 and "Run `desk ingest` first" in capsys.readouterr().err


def test_no_rag_keeps_the_challenge_1_call(env, index):
    fake = FakeBedrock("plain answer")
    ask(["fee?", "--no-rag"], fake, index)
    assert fake.bodies[0]["system"] == SYSTEM_PROMPT and fake.bodies[0]["messages"][0]["content"] == "fee?"


# --- RAG in chat ------------------------------------------------------------------------------------

def test_chat_retrieves_with_the_latest_message_and_keeps_history_plain(env, index, capsys):
    fake = FakeStreamingBedrock(reply("Fee is 20% [returns.md#1]."), reply("not in the documents"))
    lines = ["What is the restocking fee for opened returns?", "what about for bulk?"]
    code = main(["chat", "--top-k", "1"], llm_factory=lambda s, fault: BedrockLLM(s, client=fake, fault=fault),
                sleep=lambda s: None, input_fn=lambda p="": lines.pop(0) if lines else (_ for _ in ()).throw(EOFError),
                index_factory=lambda: index)
    first, second = fake.bodies
    assert code == 0 and first["system"] == CHAT_RAG_SYSTEM_PROMPT
    assert "[returns.md#1]" in first["messages"][-1]["content"]
    # second turn: earlier turn is plain text; only the newest message carries excerpts
    assert second["messages"][0] == {"role": "user", "content": "What is the restocking fee for opened returns?"}
    assert second["messages"][-1]["content"].endswith("Question: what about for bulk?")
    assert "Sources: returns.md#1" in capsys.readouterr().out


# --- the ingest command ----------------------------------------------------------------------------

def test_ingest_command_reports_and_is_idempotent(env, capsys):
    idx = make_index(env)
    run = lambda: main(["ingest", "policies"], index_factory=lambda: idx)
    assert run() == 0 and run() == 0
    out = capsys.readouterr().out
    assert "2 added, 0 updated, 0 unchanged" in out and "0 added, 0 updated, 2 unchanged, 0 removed" in out


def test_ingest_needs_no_model_settings(env, monkeypatch, capsys):
    monkeypatch.delenv("DESK_MODEL")
    assert main(["ingest", "policies"], index_factory=lambda: make_index(env)) == 0
