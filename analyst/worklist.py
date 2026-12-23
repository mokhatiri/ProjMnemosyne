"""Self-directed target selection: what should the analyst look at next?

Instead of a human passing `--topic`, the analyst derives its to-do list from the
corpus:

  * one global synergy probe and one global research-gap probe,
  * per claim, an evidence probe: what do OTHER papers say about it?
  * per method, a contradiction probe seeded on the method's name.

A Task id ends in a fingerprint of the evidence it would look at (the nearest
claims in other papers, or the set of methods). While that evidence is the same
the id is the same and the work is not repeated; when a new paper changes it, the
id changes and the question is asked again.
"""

import hashlib
import importlib
import logging
from dataclasses import dataclass
from typing import List, Optional

from research import corpus

logger = logging.getLogger(__name__)


@dataclass
class Task:
    """One unit of analysis the engine can run. ``id`` is deterministic."""
    id: str
    agent: str                      # "contradiction" | "synergy" | "gap" | "evidence"
    topic: Optional[str]            # seed topic, or None for the global agents


def _claims() -> List[dict]:
    return [c for c in corpus.units() if c["kind"] == "claim"]


def graph_method_labels() -> List[str]:
    """Method node labels from the knowledge graph (the concepts to seed on).
    Empty if the graph hasn't been built yet."""
    queries = importlib.import_module("layer3-2.queries")
    try:
        store = queries.load()
    except FileNotFoundError:
        logger.warning("knowledge graph not built; run the pipeline first "
                       "(python -m pipeline) -- analyst has nothing to scan")
        return []
    return sorted({data.get("label") for _, data in store.g.nodes(data=True)
                   if data.get("type") == "Method" and data.get("label")})


def _fingerprint(parts) -> str:
    return hashlib.sha1("|".join(sorted(parts)).encode("utf-8")).hexdigest()[:8]


def build_tasks(method_labels: List[str], near: int = 5) -> List[Task]:
    """The full self-generated to-do list for the current corpus."""
    whole = _fingerprint(method_labels)
    tasks: List[Task] = [
        Task(f"synergy:*@{whole}", "synergy", None),
        Task(f"gap:*@{whole}", "gap", None),
    ]
    claims = _claims()
    if not claims:
        return tasks
    # one similarity table for every probe: claims first, then method names
    probes = claims + [{"chunk_id": m, "paper_id": None, "text": m} for m in method_labels]
    sim, _ = corpus.similarity(probes)

    def nearest(row: int, skip_paper) -> List[str]:
        others = [n for n in range(len(claims))
                  if claims[n]["paper_id"] != skip_paper and sim[row, n] > 0]
        others.sort(key=lambda n: -sim[row, n])
        return [claims[n]["chunk_id"] for n in others[:near]]

    for n, c in enumerate(claims):
        found = nearest(n, c["paper_id"])
        if found:                       # nothing to weigh it against yet
            tasks.append(Task(f"evidence:{c['chunk_id']}@{_fingerprint([c['text'], *found])}",
                              "evidence", c["text"]))
    for n, label in enumerate(method_labels, len(claims)):
        found = nearest(n, None)
        if len({f.split("#")[0] for f in found}) > 1:      # a contradiction takes two papers
            tasks.append(Task(f"contradiction:{label}@{_fingerprint(found)}",
                              "contradiction", label))
    return tasks
