"""The units of the active workspace, and the similarity between them.

Units are rebuilt from Layer 1/2's own files (the source of truth) instead of
read from the vector store, so the research loop works in a workspace that was
never embedded. Vectors are used when they exist and still match the text.
"""

import importlib
import json
import math
import os
import re
from collections import Counter
from dataclasses import asdict
from typing import Dict, List, Tuple

import numpy as np

from mnemosyne_paths import storage_root


def path(name: str) -> str:
    return os.path.join(storage_root(), name)


def read_jsonl(filename: str) -> List[dict]:
    """All records of one of the workspace's append-only files ([] if absent)."""
    full = path(filename)
    if not os.path.exists(full):
        return []
    out = []
    with open(full, encoding="utf-8") as fh:
        for line in fh:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:   # blank or half-written line
                continue
    return out


def append_jsonl(filename: str, records: List[dict]) -> None:
    os.makedirs(storage_root(), exist_ok=True)
    with open(path(filename), "a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def papers() -> Dict[str, dict]:
    """Latest metadata record per paper id."""
    return {f"{r.get('source')}:{r.get('source_id')}": r
            for r in read_jsonl("metadata.jsonl")}


def units() -> List[dict]:
    """Every unit (and abstract) of the workspace, as chunk dicts."""
    build = importlib.import_module("layer3-1.index").build_chunks
    extracted = {r["paper_id"]: r for r in read_jsonl("extracted.jsonl")}
    return [asdict(c) for pid, rec in papers().items()
            for c in build(rec, extracted.get(pid))]


def _vectors(rows: List[dict]):
    """(matrix aligned with rows, model) from the store, or None if any row is
    missing there, was re-extracted since, or was embedded by the offline fake."""
    if not (os.path.exists(path("vectors.npy")) and os.path.exists(path("vectors.meta.json"))):
        return None
    with open(path("vectors.meta.json"), encoding="utf-8") as fh:
        model = str(json.load(fh).get("model", ""))
    if model.startswith("fake-"):
        return None
    stored = {(c["chunk_id"], c["text"]): i for i, c in enumerate(read_jsonl("chunks.jsonl"))}
    idx = [stored.get((r["chunk_id"], r["text"])) for r in rows]
    if None in idx:
        return None
    return np.load(path("vectors.npy"))[idx], model


def embedded() -> bool:
    """Does the vector store cover every current unit with real embeddings? If
    not, semantic search would silently miss whatever was added since."""
    return _vectors(units()) is not None


_STOP = set("the and for with that this from are was were can its than their which when into "
            "not but have has been more most such these those they them our also each between "
            "using used use over under only".split())


def _tokens(text: str) -> List[str]:
    words = (w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in _STOP)
    return [w[:-1] if w.endswith("s") and len(w) > 4 else w for w in words]


def similarity(rows: List[dict]) -> Tuple[np.ndarray, str]:
    """Pairwise similarity of ``rows`` and how it was computed: embeddings when
    available, else TF-IDF cosine over the same texts (no key needed)."""
    if not rows:
        return np.zeros((0, 0)), "none"
    found = _vectors(rows)
    if found:
        return found[0] @ found[0].T, f"semantic ({found[1]})"
    docs = [Counter(_tokens(r["text"])) for r in rows]
    df = Counter(w for d in docs for w in d)
    vocab = {w: i for i, w in enumerate(df)}
    m = np.zeros((len(rows), max(len(vocab), 1)))
    for i, d in enumerate(docs):
        for w, n in d.items():
            m[i, vocab[w]] = (1 + math.log(n)) * math.log(1 + len(rows) / df[w])
    m /= np.maximum(np.linalg.norm(m, axis=1, keepdims=True), 1e-9)
    return m @ m.T, "keyword (tf-idf)"
