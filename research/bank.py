"""Reading the insight bank: what is current, what you marked, what ranks first.

insights.jsonl is append-only, so four things are worked out when reading it:
  * a newer evidence verdict on the same claim replaces the older one;
  * insights today's rules would not bank (_outdated says why) score half;
  * your marks (feedback.jsonl) are attached, and "wrong" insights sink;
  * each agent's scores are scaled by how often you found it right, so an agent
    that keeps being wrong stops filling the top of the list.
"""

from datetime import datetime, timezone
from typing import Dict, List, Optional

from . import corpus

MARKS = ("right", "wrong")


def marks() -> Dict[str, dict]:
    """Latest mark per insight id; a cleared mark disappears."""
    out: Dict[str, dict] = {}
    for rec in corpus.read_jsonl("feedback.jsonl"):
        out[rec["insight_id"]] = rec
    return {k: v for k, v in out.items() if v.get("mark") in MARKS}


def mark(insight_id: str, value: Optional[str], note: str = "") -> dict:
    """Record a person's verdict on an insight (None clears it)."""
    if value is not None and value not in MARKS:
        return {"ok": False, "error": f"mark must be one of {MARKS}"}
    if not any(i.get("id") == insight_id for i in corpus.read_jsonl("insights.jsonl")):
        return {"ok": False, "error": f"no insight {insight_id!r} in this workspace"}
    corpus.append_jsonl("feedback.jsonl", [{
        "insight_id": insight_id, "mark": value, "note": note,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}])
    return {"ok": True, "insight_id": insight_id, "mark": value}


def _trust(insights: List[dict], marked: Dict[str, dict]) -> Dict[str, float]:
    """Per agent, 0.5 to 1.5: 1.0 with no marks, moving slowly at first (two
    imaginary marks, one each way, keep a single click from deciding)."""
    out = {}
    for agent in {i.get("agent") for i in insights}:
        got = [marked[i["id"]]["mark"] for i in insights
               if i.get("agent") == agent and i.get("id") in marked]
        out[agent] = 0.5 + (got.count("right") + 1) / (len(got) + 2)
    return out


def _outdated(ins: dict) -> Optional[str]:
    d = ins.get("details") or {}
    if ins.get("kind") == "evidence" and not d.get("claim_id"):
        return "judged a method's name, not a claim"
    papers = {(d.get(side) or {}).get("paper_id") for side in ("claim_a", "claim_b")}
    if ins.get("kind") == "contradiction" and len(papers) == 1:
        return "both claims are from one paper"
    return None


def load() -> List[dict]:
    """Current insights, best first. ``_score`` is the ranked score; the raw one
    and the agent's trust are kept beside it so a reader can see why."""
    current: Dict[str, dict] = {}
    for ins in corpus.read_jsonl("insights.jsonl"):
        claim = (ins.get("details") or {}).get("claim_id")
        key = f"evidence:{claim}" if ins.get("kind") == "evidence" and claim else ins.get("id")
        current.pop(key, None)
        current[key] = ins
    insights, marked = list(current.values()), marks()
    trust = _trust(insights, marked)
    for ins in insights:
        ins["_outdated"] = _outdated(ins)
        ins["_raw_score"] = ins.get("_score", 0) * (0.5 if ins["_outdated"] else 1)
        ins["_trust"] = round(trust[ins.get("agent")], 2)
        ins["_mark"] = marked.get(ins.get("id"), {}).get("mark")
        ins["_score"] = 0.0 if ins["_mark"] == "wrong" else round(
            ins["_raw_score"] * trust[ins.get("agent")], 2)
    return sorted(insights, key=lambda i: i["_score"], reverse=True)
