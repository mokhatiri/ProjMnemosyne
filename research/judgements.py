"""The judgement ledger: how one claim bears on another, and what follows.

The unit of work is a PAIR of claims from two different papers. That one choice
replaces the bookkeeping the old analyst needed:

  * what is left to do   = close pairs with no judgement yet. A new paper brings
                           new pairs, so old claims are revisited by themselves
                           and nothing has to remember what is "done";
  * what is well founded = counted from the judgements, never asked of a model.

Judgements live in judgements.jsonl (append-only, the latest one per pair wins)
and remember a fingerprint of both statements: if a paper is re-extracted and a
claim now says something else, its old judgements stop counting.
"""

import hashlib
import re
from datetime import datetime, timezone
from typing import Dict, List, Tuple

import numpy as np

from . import corpus

LEDGER = "judgements.jsonl"
RELATIONS = {
    "supports": "both can be true for the same reason: one is evidence for the other",
    "contradicts": "they cannot both hold under the same conditions",
    "qualifies": "one limits when or for whom the other holds",
    "unrelated": "close in wording only",
}
# Pairs less similar than this are not worth a judgement. Keywords miss synonyms,
# so without embeddings the bar is only "shares an informative word".
_FLOOR = {"semantic": 0.55, "keyword": 0.02}


def _key(a: str, b: str) -> Tuple[str, str]:
    return tuple(sorted((a, b)))


def _print(text: str) -> str:
    return hashlib.sha1(re.sub(r"\s+", " ", text).strip().encode()).hexdigest()[:12]


def _people(record: dict) -> set:
    return {re.sub(r"\W+", "", a.lower()) for a in record.get("authors") or [] if a}


class Ledger:
    """A snapshot of the active workspace's claims and the judgements on them."""

    def __init__(self):
        self.papers = corpus.papers()
        self.claims: Dict[str, dict] = {c["chunk_id"]: c for c in corpus.units()
                                        if c["kind"] == "claim"}
        self.pairs: Dict[Tuple[str, str], dict] = {}
        for rec in corpus.read_jsonl(LEDGER):
            a, b = rec["pair"]
            if a in self.claims and b in self.claims and rec["prints"] == [
                    _print(self.claims[a]["text"]), _print(self.claims[b]["text"])]:
                self.pairs[_key(a, b)] = rec

    # --- what to judge next ----------------------------------------------------
    def agenda(self, k: int = 10, per_claim: int = 3) -> dict:
        """The closest cross-paper pairs still without a judgement."""
        rows = list(self.claims.values())
        sim, mode = corpus.similarity(rows)
        floor = _FLOOR["semantic" if mode.startswith("semantic") else "keyword"]
        owner = np.array([r["paper_id"] for r in rows])
        wanted: Dict[Tuple[str, str], float] = {}
        for i, row in enumerate(rows):
            scores = np.where(owner == row["paper_id"], -1.0, sim[i])
            for j in np.argsort(-scores)[:per_claim]:
                if scores[j] >= floor:
                    wanted[_key(row["chunk_id"], rows[j]["chunk_id"])] = float(scores[j])
        todo = sorted(((s, p) for p, s in wanted.items() if p not in self.pairs), reverse=True)
        return {
            "match": mode, "to_judge": len(todo), "judged": len(self.pairs),
            "pairs": [{"similarity": round(s, 3), "a": self.brief(a), "b": self.brief(b)}
                      for s, (a, b) in todo[:k]],
        }

    def brief(self, claim_id: str) -> dict:
        c = self.claims[claim_id]
        meta = c["metadata"]
        return {"claim_id": claim_id, "statement": c["text"], "paper": meta.get("title"),
                "year": meta.get("year"), "type": meta.get("claim_type"),
                "quote": meta.get("evidence") or None}

    # --- recording --------------------------------------------------------------
    def record(self, judgements: List[dict], judge: str) -> dict:
        """Validate and append. Bad entries are reported and skipped, so one
        mistake in a batch does not lose the rest."""
        good, errors = [], []
        for n, j in enumerate(judgements):
            a, b = j.get("a"), j.get("b")
            problem = None
            missing = [x for x in (a, b) if x not in self.claims]
            if missing:
                problem = f"no claim {missing[0]!r} in this workspace"
            elif self.claims[a]["paper_id"] == self.claims[b]["paper_id"]:
                problem = "both claims come from the same paper, which cannot check itself"
            elif j.get("relation") not in RELATIONS:
                problem = f"relation must be one of {list(RELATIONS)}"
            elif not (j.get("reason") or "").strip():
                problem = "give a one-sentence reason"
            if problem:
                errors.append(f"judgement {n}: {problem}")
                continue
            a, b = _key(a, b)
            good.append({
                "pair": [a, b], "relation": j["relation"], "reason": j["reason"].strip(),
                "prints": [_print(self.claims[a]["text"]), _print(self.claims[b]["text"])],
                "judge": judge, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        corpus.append_jsonl(LEDGER, good)
        for rec in good:
            self.pairs[tuple(rec["pair"])] = rec
        return {"recorded": len(good), "errors": errors}

    # --- what follows -------------------------------------------------------------
    def verdict(self, claim_id: str) -> dict:
        """disputed | corroborated | single_source, counted from the ledger.

        Support counts once per paper, and only from a paper that shares no
        author with the claim's own: a group agreeing with itself is one voice.
        """
        own = self.claims[claim_id]["paper_id"]
        mine = _people(self.papers.get(own, {}))
        sides: Dict[str, List[dict]] = {r: [] for r in RELATIONS}
        independent, same_group = set(), set()
        for (a, b), rec in self.pairs.items():
            if claim_id not in (a, b):
                continue
            other = b if claim_id == a else a
            sides[rec["relation"]].append({"claim_id": other, "reason": rec["reason"]})
            if rec["relation"] == "supports":
                pid = self.claims[other]["paper_id"]
                shared = mine & _people(self.papers.get(pid, {}))
                (same_group if shared else independent).add(pid)
        status = ("disputed" if sides["contradicts"]
                  else "corroborated" if independent else "single_source")
        return {"claim_id": claim_id, "status": status,
                "independent_support": len(independent), "same_authors_support": len(same_group),
                "supports": sides["supports"], "contradicts": sides["contradicts"],
                "qualifies": sides["qualifies"]}

    def verdicts(self) -> List[dict]:
        order = {"disputed": 0, "corroborated": 1, "single_source": 2}
        return sorted((self.verdict(c) for c in self.claims),
                      key=lambda v: (order[v["status"]], -v["independent_support"]))

    def counts(self) -> Dict[str, int]:
        out = {"disputed": 0, "corroborated": 0, "single_source": 0}
        for c in self.claims:
            out[self.verdict(c)["status"]] += 1
        return out


