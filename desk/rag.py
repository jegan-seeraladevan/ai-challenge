"""Naive retrieval-augmented generation over Meridian's policy documents (Challenge 4).

Deliberately simple - Challenge 5 (desk/retrieval.py) measures and improves it:
  - fixed-size chunks (~500 tokens, 50 overlap, estimated as 4 characters per token), cut at a word boundary
  - one dense embedding per chunk (local all-MiniLM-L6-v2 via ONNX - no cloud embedding model is available)
  - cosine similarity search, top k

Chunk IDs are "<file>#<n>" (n starts at 1), so a citation like [returns.md#3] names a stored chunk directly.
Ingest is idempotent: chunks are upserted by ID, unchanged chunks are skipped (content hash), and chunks of
edited or deleted files that no longer exist are removed.
"""
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

CHARS_PER_TOKEN = 4
CHUNK_TOKENS = 500
OVERLAP_TOKENS = 50
COLLECTION = "policies"


@dataclass(frozen=True)
class Chunk:
    id: str
    source: str
    index: int
    text: str
    title: str = ""
    section: str = ""
    effective: str = ""  # effective date of the source document (YYYY-MM-DD), if known
    kind: str = "policy"  # "policy" or "product"

    @property
    def sha(self):
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Hit:
    id: str
    source: str
    text: str
    score: float  # cosine similarity (or a fused / rerank score in Challenge 5)
    title: str = ""
    effective: str = ""
    note: str = ""  # e.g. "superseded by ..." (Challenge 5 recency)


def chunk_text(text, chunk_tokens=CHUNK_TOKENS, overlap_tokens=OVERLAP_TOKENS):
    """Split text into windows of about chunk_tokens, each starting overlap_tokens before the previous end."""
    size, overlap = chunk_tokens * CHARS_PER_TOKEN, overlap_tokens * CHARS_PER_TOKEN
    text = text.strip()
    chunks, start = [], 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):  # do not cut a word in half: back up to the last whitespace in the window
            space = text.rfind(" ", start + size // 2, end)
            newline = text.rfind("\n", start + size // 2, end)
            end = max(space, newline) if max(space, newline) > 0 else end
        chunks.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
        while start < end and not text[start - 1].isspace():  # start the overlap on a word boundary
            start += 1
    return [c for c in chunks if c]


def chunk_file(path):
    path = Path(path)
    return [Chunk(id=f"{path.name}#{i}", source=path.name, index=i, text=t)
            for i, t in enumerate(chunk_text(path.read_text(encoding="utf-8")), 1)]


class LocalEmbedder:
    """all-MiniLM-L6-v2 (384 dimensions) run locally with ONNX through Chroma's bundled model."""
    name = "all-MiniLM-L6-v2 (local ONNX)"

    def __init__(self):
        from chromadb.utils.embedding_functions import DefaultEmbeddingFunction
        self._fn = DefaultEmbeddingFunction()

    def __call__(self, texts):
        return [list(map(float, v)) for v in self._fn(list(texts))]


class PolicyIndex:
    def __init__(self, path, embedder=None, collection=COLLECTION):
        import chromadb
        from chromadb.config import Settings as ChromaSettings

        self.path = Path(path)
        self.embedder = embedder or LocalEmbedder()
        client = chromadb.PersistentClient(path=str(self.path), settings=ChromaSettings(anonymized_telemetry=False))
        self.collection = client.get_or_create_collection(collection, embedding_function=None,
                                                          metadata={"hnsw:space": "cosine"})

    def count(self):
        return self.collection.count()

    def ingest(self, folder):
        """Index every .md file in folder with fixed-size chunks (Challenge 4)."""
        files = sorted(Path(folder).glob("*.md"))
        if not files:
            raise FileNotFoundError(f"no .md files found in {folder}")
        stats = self.sync([c for f in files for c in chunk_file(f)])
        return {"files": len(files), **stats}

    def sync(self, chunks):
        """Make the collection hold exactly these chunks. Returns added / updated / unchanged / removed counts."""
        existing = self.collection.get(include=["metadatas"])
        old = {i: m.get("sha") for i, m in zip(existing["ids"], existing["metadatas"])}
        new_ids = {c.id for c in chunks}
        stale = [i for i in old if i not in new_ids]
        if stale:
            self.collection.delete(ids=stale)
        changed = [c for c in chunks if old.get(c.id) != c.sha]
        for start in range(0, len(changed), 200):  # batches keep memory flat for the catalog
            batch = changed[start:start + 200]
            self.collection.upsert(
                ids=[c.id for c in batch], documents=[c.text for c in batch],
                embeddings=self.embedder([c.text for c in batch]),
                metadatas=[{"source": c.source, "index": c.index, "sha": c.sha, "title": c.title,
                            "section": c.section, "effective": c.effective, "kind": c.kind} for c in batch])
        added = sum(1 for c in changed if c.id not in old)
        return {"chunks": len(chunks), "added": added, "updated": len(changed) - added,
                "unchanged": len(chunks) - len(changed), "removed": len(stale), "total": self.count()}

    @staticmethod
    def _hit(i, d, m, score):
        return Hit(id=i, source=m["source"], text=d, score=round(score, 4),
                   title=m.get("title", ""), effective=m.get("effective", ""))

    def search(self, query, k=4, history=None, where=None):
        """Dense search. `history` is accepted for interface compatibility and ignored (naive RAG)."""
        if self.count() == 0:
            return []
        res = self.collection.query(query_embeddings=self.embedder([query]), n_results=min(k, self.count()),
                                    include=["documents", "metadatas", "distances"], where=where)
        return [self._hit(i, d, m, 1 - dist)
                for i, d, m, dist in zip(res["ids"][0], res["documents"][0], res["metadatas"][0], res["distances"][0])]

    def all(self):
        """Every stored chunk as a Hit with score 0 (for keyword search)."""
        res = self.collection.get(include=["documents", "metadatas"])
        return [self._hit(i, d, m, 0.0) for i, d, m in zip(res["ids"], res["documents"], res["metadatas"])]


def format_context(hits):
    """The excerpts as they are put in the prompt, each labelled with its citation ID (and date/notes if known)."""
    parts = []
    for h in hits:
        label = f"[{h.id}]"
        details = [d for d in (f"effective {h.effective}" if h.effective else "", h.note) if d]
        if details:
            label += " (" + "; ".join(details) + ")"
        parts.append(f"{label}\n{h.text}")
    return "\n\n".join(parts)


def cited_ids(answer):
    """Citation IDs used in an answer, e.g. [returns.md#3] or [returns.md#3, catalog.csv#MS-VLV-0200]."""
    found = []
    for group in re.findall(r"\[([^\[\]]*\.(?:md|csv)#[^\[\]]+)\]", answer):
        for part in re.split(r"[,;]\s*", group):
            part = part.strip()
            if re.fullmatch(r"[\w.\-]+\.(?:md|csv)#[\w\-]+", part) and part not in found:
                found.append(part)
    return found
