"""Advanced, measured retrieval (Challenge 5).

Every technique is a switch in RetrievalConfig, so the ablation can turn them on one at a time and keep
only what improves the golden-set metric:

  chunking="structured"  split on '##' headings, never cut a table, prefix each chunk with
                         "<title> > <section> (effective <date>)"
  catalog=True           also index catalog.csv, one chunk per product (needed for exact SKU lookup)
  hybrid=True            BM25 keyword search + dense vectors, merged with reciprocal rank fusion (RRF)
  rerank=True            retrieve `candidates` (20), rescore each (query, chunk) pair with a cross-encoder, keep k
  rewrite=True           turn a follow-up plus the chat history into a standalone search query (LLM)
  recency=True           when documents on the same topic disagree, put the newest document first, pull it in if
                         it was missed, and mark older ones as superseded

The chosen configuration is saved in retrieval.json (written by `desk ablation --save`) and used by ask/chat.
"""
import csv
import json
import re
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from desk.rag import CHARS_PER_TOKEN, CHUNK_TOKENS, Chunk, Hit, LocalEmbedder, PolicyIndex, chunk_file

CONFIG_FILE = "retrieval.json"
RRF_K = 60
_EFFECTIVE = re.compile(r"\*\*Effective date:\*\*\s*(\d{4}-\d{2}-\d{2})")
_TOKEN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


@dataclass(frozen=True)
class RetrievalConfig:
    chunking: str = "fixed"  # "fixed" (Challenge 4) or "structured"
    catalog: bool = False
    hybrid: bool = False
    rerank: bool = False
    rewrite: bool = False
    recency: bool = False
    candidates: int = 20

    @property
    def collection(self):
        return f"c5_{self.chunking}{'_catalog' if self.catalog else ''}"

    def describe(self):
        on = [n for n in ("catalog", "hybrid", "rerank", "rewrite", "recency") if getattr(self, n)]
        return f"{self.chunking} chunks" + (" + " + " + ".join(on) if on else "")


def load_config(path=CONFIG_FILE):
    p = Path(path)
    if not p.exists():
        return RetrievalConfig()
    data = json.loads(p.read_text(encoding="utf-8"))
    known = {f.name for f in fields(RetrievalConfig)}
    return RetrievalConfig(**{k: v for k, v in data.items() if k in known})


def save_config(config, path=CONFIG_FILE):
    Path(path).write_text(json.dumps(asdict(config), indent=2) + "\n", encoding="utf-8")


# --- chunking ----------------------------------------------------------------------------------------

def structured_chunks(path, max_tokens=CHUNK_TOKENS):
    """Split a policy on '##' headings. Paragraphs (and so tables) are never cut; long sections are split
    between paragraphs. Each chunk starts with a context header: title > section (effective date)."""
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    title = next((l[2:].strip() for l in text.splitlines() if l.startswith("# ")), path.stem)
    m = _EFFECTIVE.search(text)
    effective = m.group(1) if m else ""
    sections, heading, body = [], "Overview", []
    for line in text.splitlines():
        if line.startswith("# ") or _EFFECTIVE.search(line):
            continue  # title and metadata line live in the header
        if line.startswith("## "):
            sections.append((heading, body))
            heading, body = line[3:].strip(), []
        else:
            body.append(line)
    sections.append((heading, body))

    chunks, n, limit = [], 0, max_tokens * CHARS_PER_TOKEN
    for heading, lines in sections:
        paragraphs = [p.strip() for p in "\n".join(lines).split("\n\n") if p.strip()]
        pieces, current = [], []
        for p in paragraphs:
            if current and sum(len(x) for x in current) + len(p) > limit:
                pieces.append("\n\n".join(current))
                current = []
            current.append(p)
        if current:
            pieces.append("\n\n".join(current))
        for piece in pieces:
            n += 1
            header = f"{title} > {heading}" + (f" (effective {effective})" if effective else "")
            chunks.append(Chunk(id=f"{path.name}#{n}", source=path.name, index=n, text=f"{header}\n{piece}",
                                title=title, section=heading, effective=effective))
    return chunks


def catalog_chunks(path):
    """One chunk per product, ID catalog.csv#<SKU>."""
    path = Path(path)
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return [Chunk(id=f"{path.name}#{r['sku']}", source=path.name, index=i, kind="product", title="Product catalog",
                  section=r["sku"],
                  text=(f"{r['sku']} | {r['name']} | category: {r['category']} | unit: {r['unit']} | "
                        f"list price: Rs {r['unit_price']} | stock: {r['stock']} | specs: {r['specs']}"))
            for i, r in enumerate(rows, 1)]


# --- building blocks ---------------------------------------------------------------------------------

STOPWORDS = frozenset("""a an and are as at be by can do does for from has have how i if in is it its of on or
our so than that the their them then there these this to us was we what when where which who whom why will with
you your""".split())


def tokenize(text):
    """Lowercase word tokens; hyphenated identifiers like ms-vlv-0200 stay one token."""
    return _TOKEN.findall(text.lower())


def keyword_tokens(text):
    """Tokens for BM25: common function words are dropped so they cannot create keyword matches."""
    return [t for t in tokenize(text) if t not in STOPWORDS]


def rrf(*rankings, k=RRF_K):
    """Reciprocal rank fusion: score(id) = sum over rankings of 1 / (k + rank). Returns ids, best first."""
    scores = {}
    for ranking in rankings:
        for rank, doc_id in enumerate(ranking, 1):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
    return sorted(scores, key=lambda d: -scores[d]), scores


def family(source):
    """Documents on the same topic share the first word of their file name: returns.md / returns-update-2026.md."""
    return Path(source).stem.split("-")[0]


class LocalReranker:
    """Cross-encoder ms-marco-MiniLM-L-12-v2 run locally with ONNX (fastembed, ~120 MB, downloaded once)."""
    name = "ms-marco-MiniLM-L-12-v2 (local ONNX cross-encoder)"

    def __init__(self):
        import os
        import warnings
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")  # Windows without symlinks: harmless
        warnings.filterwarnings("ignore", message=".*symlinks.*")
        from fastembed.rerank.cross_encoder import TextCrossEncoder
        self._model = TextCrossEncoder("Xenova/ms-marco-MiniLM-L-12-v2")

    def __call__(self, query, texts):
        return [float(s) for s in self._model.rerank(query, list(texts))]


_shared = {}


def shared(kind):
    """Load the local embedding / rerank models once per process."""
    if kind not in _shared:
        _shared[kind] = LocalEmbedder() if kind == "embedder" else LocalReranker()
    return _shared[kind]


# --- the pipeline ------------------------------------------------------------------------------------

class Pipeline:
    def __init__(self, rag_dir, config, *, embedder=None, reranker=None, rewriter=None,
                 policies="data/policies", catalog="data/catalog.csv"):
        self.config = config
        self.policies, self.catalog = Path(policies), Path(catalog)
        self.embedder = embedder or shared("embedder")
        self.index = PolicyIndex(rag_dir, self.embedder, collection=config.collection)
        self._reranker = reranker
        self.rewriter = rewriter
        self._bm25 = None
        self.last_query = None

    @property
    def reranker(self):
        if self._reranker is None:
            self._reranker = shared("reranker")
        return self._reranker

    def count(self):
        return self.index.count()

    def documents(self, folder=None):
        folder = Path(folder) if folder else self.policies
        files = sorted(folder.glob("*.md"))
        if not files:
            raise FileNotFoundError(f"no .md files found in {folder}")
        split = structured_chunks if self.config.chunking == "structured" else chunk_file
        chunks = [c for f in files for c in split(f)]
        if self.config.catalog:
            chunks += catalog_chunks(self.catalog)
        return files, chunks

    def ingest(self, folder=None):
        files, chunks = self.documents(folder)
        self._bm25 = None
        return {"files": len(files), **self.index.sync(chunks)}

    def _keyword(self, query, n):
        if self._bm25 is None:
            from rank_bm25 import BM25Okapi
            docs = self.index.all()
            self._bm25 = (BM25Okapi([keyword_tokens(d.text) for d in docs]), docs)
        bm25, docs = self._bm25
        scores = bm25.get_scores(keyword_tokens(query))
        ranked = sorted(range(len(docs)), key=lambda i: -scores[i])
        return [docs[i] for i in ranked[:n] if scores[i] > 0]

    def search(self, query, k=5, history=None):
        cfg = self.config
        if cfg.rewrite and history and self.rewriter:
            query = self.rewriter(query, history)
        self.last_query = query
        wide = cfg.hybrid or cfg.rerank
        dense = self.index.search(query, cfg.candidates if wide else k)
        if cfg.hybrid:
            keyword = self._keyword(query, cfg.candidates)
            by_id = {h.id: h for h in dense + keyword}
            order, scores = rrf([h.id for h in dense], [h.id for h in keyword])
            hits = [replace(by_id[i], score=round(scores[i], 5)) for i in order[:cfg.candidates]]
        else:
            hits = dense
        if cfg.rerank and hits:
            scores = self.reranker(query, [h.text for h in hits])
            hits = [replace(h, score=round(s, 4)) for s, h in sorted(zip(scores, hits), key=lambda x: -x[0])]
        hits = hits[:k]
        if cfg.recency:
            hits = self._prefer_latest(query, hits, k)
        return hits

    def _prefer_latest(self, query, hits, k):
        """Within a topic family, the newest document goes first; a missed newer document is pulled in;
        older ones are labelled as superseded."""
        newest = {}
        for d in self.index.all():
            if d.effective:
                f = family(d.source)
                if f not in newest or d.effective > newest[f][1]:
                    newest[f] = (d.source, d.effective)
        out = list(hits)
        for h in hits:
            f = family(h.source)
            if f in newest and h.effective and newest[f][0] != h.source and \
                    not any(x.source == newest[f][0] for x in out):
                extra = self.index.search(query, 1, where={"source": newest[f][0]})
                if extra:
                    out.insert(out.index(h), extra[0])
        result = []
        for h in out:
            f = family(h.source)
            if f in newest and h.effective and newest[f][0] != h.source:
                h = replace(h, note=f"superseded by {newest[f][0]}, effective {newest[f][1]}")
            result.append(h)
        # Each family keeps the positions its hits occupy, but the newest document fills the earliest ones.
        # Hits from other families stay exactly where they were.
        for f in {family(h.source) for h in result}:
            slots = [i for i, h in enumerate(result) if family(h.source) == f]
            members = [result[i] for i in slots if not result[i].note] + [result[i] for i in slots if result[i].note]
            for i, h in zip(slots, members):
                result[i] = h
        return result[:k]
