"""An answer to the workspace's question, assembled from cited points.

The writer supplies points, each citing claims by id. Code decides how well each
point stands and prints it next to the text, together with any claim that
disputes it, so an answer cannot quietly leave out the papers that disagree.
"""

import json
import os
from datetime import datetime, timezone
from typing import Dict, List, Optional

from . import corpus
from .judgements import Ledger

_LABEL = {"corroborated": "Corroborated", "disputed": "Disputed",
          "single_source": "Single source"}


def question() -> Optional[dict]:
    full = corpus.path("question.json")
    if not os.path.exists(full):
        return None
    with open(full, encoding="utf-8") as fh:
        return json.load(fh)


def set_question(text: str) -> dict:
    os.makedirs(os.path.dirname(corpus.path("question.json")), exist_ok=True)
    rec = {"question": text.strip(),
           "opened_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    with open(corpus.path("question.json"), "w", encoding="utf-8") as fh:
        json.dump(rec, fh, ensure_ascii=False, indent=2)
    return rec


def _standing(ledger: Ledger, claim_ids: List[str]) -> dict:
    """How well a point stands: disputed if any cited claim is; corroborated if
    one of them is backed by an independent paper; otherwise a single source,
    however many claims (or unconnected papers) it cites."""
    verdicts = [ledger.verdict(c) for c in claim_ids]
    statuses = {v["status"] for v in verdicts}
    status = next((s for s in ("disputed", "corroborated") if s in statuses), "single_source")
    against = [x for v in verdicts for x in v["contradicts"]]
    limits = [x for v in verdicts for x in v["qualifies"]]
    # citing both sides is fine, but the point is still disputed
    return {"status": status, "against": against, "limits": limits,
            "unverified_quotes": [c for c in claim_ids
                                  if ledger.claims[c]["metadata"].get("quote_check") != "verified"]}


def write_answer(points: List[dict], gaps: Optional[List[str]] = None,
                 summary: str = "") -> dict:
    """Validate, grade and save. Nothing is written if any point has no valid
    citation: fix or drop the point, then call again."""
    ledger = Ledger()
    errors = []
    if not points:
        errors.append("no points given")
    for n, p in enumerate(points):
        ids = p.get("claims") or []
        if not (p.get("text") or "").strip():
            errors.append(f"point {n}: empty text")
        if not ids:
            errors.append(f"point {n}: cites no claim; support it or move it to gaps")
        errors += [f"point {n}: no claim {c!r} in this workspace"
                   for c in ids if c not in ledger.claims]
    if errors:
        return {"written": False, "errors": errors}

    refs: Dict[str, int] = {}               # paper id -> [n]

    def cite(claim_id: str) -> str:
        pid = ledger.claims[claim_id]["paper_id"]
        return f"[{refs.setdefault(pid, len(refs) + 1)}]"

    def cites(ids: List[str]) -> str:
        return " ".join(dict.fromkeys(cite(c) for c in ids))

    q = question()
    graded, lines = [], [f"# {q['question'] if q else 'Answer'}", ""]
    if summary.strip():
        lines += [summary.strip(), ""]
    for p in points:
        ids = list(dict.fromkeys(p["claims"]))
        st = _standing(ledger, ids)
        graded.append({"text": p["text"].strip(), "claims": ids, **st})
        lines.append(f"- **{_LABEL[st['status']]}.** {p['text'].strip()} {cites(ids)}")
        for title, side in (("Against", st["against"]), ("Holds only within limits", st["limits"])):
            for x in {x["claim_id"]: x for x in side}.values():
                lines.append(f"  - {title}: {ledger.claims[x['claim_id']]['text']} "
                             f"{cite(x['claim_id'])} ({x['reason']})")
        if st["unverified_quotes"]:
            lines.append(f"  - No verified quote for {len(st['unverified_quotes'])} of "
                         f"{len(ids)} cited claim(s).")
    if gaps:
        lines += ["", "## Not answered by these sources", ""] + [f"- {g}" for g in gaps]
    lines += ["", "## Sources", ""]
    for pid, n in refs.items():
        r = ledger.papers[pid]
        link = r.get("url") or (f"https://arxiv.org/abs/{r['source_id']}"
                                if r.get("source") == "arxiv" else
                                (r.get("extra") or {}).get("url") or r.get("pdf_url")
                                or (f"https://doi.org/{r['doi']}" if r.get("doi") else ""))
        kind = " (web page)" if r.get("source") == "web" else ""
        lines.append(f"{n}. {r.get('title')}, {(r.get('published') or 'n.d.')[:4]}{kind}. {link}")
    searches = corpus.read_jsonl("searches.jsonl")
    if searches:
        lines += ["", "## How it was searched", ""]
        for s in {(s["source"], s["query"]): s for s in searches}.values():
            lines.append(f"- {s['source']}: `{s['query']}` ({s['found']} results, {s['at'][:10]})")

    stamp = datetime.now(timezone.utc)
    os.makedirs(corpus.path("answers"), exist_ok=True)
    out = corpus.path(os.path.join("answers", stamp.strftime("%Y-%m-%d-%H%M%S") + ".md"))
    with open(out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    corpus.append_jsonl("answers.jsonl", [{"at": stamp.isoformat(timespec="seconds"),
                                           "file": os.path.basename(out), "summary": summary,
                                           "points": graded, "gaps": gaps or []}])
    left = ledger.agenda(k=0)["to_judge"]
    return {"written": True, "path": out, "points": graded, "sources": len(refs),
            "warning": (f"{left} close claim pair(s) are still unjudged; a dispute may be "
                        "hiding there (next_judgements)") if left else None}
