"""Claude-as-judge tools: the calling agent does the judging, Mnemosyne keeps it honest.

Mnemosyne's principle is "code orchestrates, models judge". Until Nov 2026 the
model was an open LLM on Hugging Face Inference (Layer 2 extraction, Layer 4/5
reasoning). That path stopped working when the HF account ran out of credits
(402), and it was never the strongest judge available: the agent *calling* the
MCP server (Claude Code) reads papers and reasons better than a 72B open model.

So this module turns the judge around. Claude, connected over MCP, reads the
papers itself and hands its judgements back; Mnemosyne does what code is good at:

    store       per-project workspaces, exact papers by arXiv id, PDFs kept
    validate    extractions go through Layer 2's own validator (payload_to_units)
    index       embeddings (Layer 3-1) + knowledge graph (Layer 3-2) rebuilt
    connect     compare_papers: cross-paper unit pairs by embedding similarity,
                shared entities, each side's limitations/assumptions
    verify      every insight passes the verifier gate before it is banked,
                exactly like the autonomous analyst's

Tools (all JSON in / JSON out, safe over stdio -- layer output that prints is
redirected to stderr so it can't corrupt the MCP stream):

    workspace_status, use_workspace, find_papers, add_papers, get_paper,
    submit_extraction, compare_papers, submit_insight, list_insights
"""

import contextlib
import hashlib
import importlib
import json
import logging
import os
import re
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import numpy as np

import mnemosyne_paths as paths

logger = logging.getLogger(__name__)

UNIT_KEYS = ("claims", "methods", "datasets", "results", "assumptions", "limitations")
INSIGHT_KINDS = ("bridge", "contradiction", "synergy", "evidence", "hypothesis")
CLAUDE_MODEL_LABEL = "claude (Claude Code via Mnemosyne MCP)"


# ===========================================================================
# plumbing
# ===========================================================================

@contextlib.contextmanager
def _quiet():
    """Layers 1/3 print progress to stdout; over stdio MCP that is the protocol
    channel. Send it to stderr instead."""
    with contextlib.redirect_stdout(sys.stderr):
        yield


def _mod(name: str):
    return importlib.import_module(name)


def _root() -> str:
    return paths.storage_root()


def _p(name: str) -> str:
    return os.path.join(_root(), name)


def _read_latest(path: str, id_of) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            key = id_of(rec)
            prev = out.get(key)
            # carry file paths forward, as layer2.pipeline.load_papers does
            if prev and isinstance(rec.get("extra"), dict):
                for k in ("tei_path", "pdf_path"):
                    if (prev.get("extra") or {}).get(k) and not rec["extra"].get(k):
                        rec["extra"][k] = prev["extra"][k]
            out[key] = rec
    return out


def _papers() -> Dict[str, dict]:
    return _read_latest(_p("metadata.jsonl"),
                        lambda r: f"{r.get('source')}:{r.get('source_id')}")


def _extracted() -> Dict[str, dict]:
    return _read_latest(_p("extracted.jsonl"), lambda r: r["paper_id"])


def _read_lines(path: str) -> List[dict]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(l) for l in fh if l.strip()]


def _base_arxiv(x: str) -> str:
    """'arxiv:2007.12652v4' / '2007.12652v4' / '2007.12652' -> '2007.12652'."""
    x = x.split("arxiv:", 1)[-1].strip()
    return re.sub(r"v\d+$", "", x)


def _resolve(paper: str) -> Optional[str]:
    """Accept a full paper id, an arXiv id with or without version, or a unique
    title fragment; return the stored paper id."""
    papers = _papers()
    if paper in papers:
        return paper
    base = _base_arxiv(paper)
    for pid in papers:
        if pid.startswith("arxiv:") and _base_arxiv(pid) == base:
            return pid
    frag = paper.lower().strip()
    hits = [pid for pid, r in papers.items() if frag and frag in (r.get("title") or "").lower()]
    return hits[0] if len(hits) == 1 else None


def _reset_caches() -> None:
    """Drop every per-process cache that captured the old storage root."""
    from . import tools
    tools._all_chunks.cache_clear()
    _mod("layer3-1.search").reload()
    _mod("layer3-2.queries").reload()


def _reindex() -> Dict[str, Any]:
    """Embed whatever is new (Layer 3-1) and rebuild the graph (Layer 3-2)."""
    status: Dict[str, Any] = {}
    cfg31 = _mod("layer3-1.config").Config()
    try:
        fake = os.environ.get("MNEMOSYNE_FAKE_EMBEDDINGS") == "1"   # offline / tests
        with _quiet():
            _mod("layer3-1.index").run_index(cfg31, fake=fake)
        status["index"] = "ok"
    except RuntimeError as exc:          # no VOYAGE_API_KEY, model mismatch
        status["index"] = f"skipped: {str(exc).splitlines()[0]}"
    try:
        cfg32 = _mod("layer3-2.config").Config()
        with _quiet():
            store, report = _mod("layer3-2.builder").build(cfg32)
            store.save(cfg32.graph_path)
        status["graph"] = report.node_counts
    except FileNotFoundError as exc:
        status["graph"] = f"skipped: {exc}"
    _reset_caches()
    return status


# ===========================================================================
# workspace
# ===========================================================================

def workspace_status() -> Dict[str, Any]:
    """Show the active workspace (one corpus per research question): its papers
    with their extraction state, index/graph/insight counts, the other
    workspaces, and what is still to do (papers awaiting extraction, ...).
    Call this first in any Mnemosyne session."""
    papers, extracted = _papers(), _extracted()
    chunks = _read_lines(_p("chunks.jsonl"))
    indexed = {c["paper_id"] for c in chunks}
    rows, todo = [], []
    for pid, r in papers.items():
        ex = extracted.get(pid)
        pdf = (r.get("extra") or {}).get("pdf_path")
        n_units = sum(len(ex.get(k) or []) for k in UNIT_KEYS) if ex else 0
        rows.append({
            "paper_id": pid, "title": r.get("title"),
            "year": (r.get("published") or "")[:4] or None,
            "pdf_path": pdf if pdf and os.path.exists(pdf) else None,
            "extraction": (f"{ex.get('extraction_source')} by {ex.get('model')}, {n_units} units"
                           if ex else None),
            "indexed": pid in indexed,
        })
        if not ex:
            todo.append(f"extract {pid} (get_paper -> read -> submit_extraction)")
    insights = _read_lines(_p("insights.jsonl"))
    rejected = _read_lines(_p("rejected_insights.jsonl"))
    return {
        "workspace": paths.current_workspace(),
        "storage": _root(),
        "workspaces": paths.list_workspaces(),
        "papers": rows,
        "counts": {"papers": len(papers), "extracted": len(extracted),
                   "chunks_indexed": len(chunks),
                   "graph": os.path.exists(_p("graph.json")),
                   "insights_banked": len(insights),
                   "insights_rejected": len(rejected)},
        "todo": todo,
    }


def use_workspace(name: str) -> Dict[str, Any]:
    """Switch the active workspace (created on first use). Use one workspace per
    research question, e.g. "decision-trees"; "default" is the original corpus.
    Returns the new workspace's status."""
    if name == "default":
        os.environ.pop("MNEMOSYNE_WORKSPACE", None)
    else:
        os.makedirs(paths.workspace_path(name), exist_ok=True)   # validates the name
        os.environ["MNEMOSYNE_WORKSPACE"] = name
    os.environ.pop("MNEMOSYNE_STORAGE", None)
    _reset_caches()
    return workspace_status()


# ===========================================================================
# papers in
# ===========================================================================

def _arxiv():
    from layer1.config import Config as L1Config
    from layer1.fetchers.arxiv import ArxivFetcher
    return ArxivFetcher(L1Config())


def find_papers(query: str, k: int = 10) -> Dict[str, Any]:
    """Search arXiv by relevance WITHOUT adding anything, to pick neighbours of
    the papers you study. `query` is plain words (matched in title+abstract) or
    raw arXiv syntax (e.g. 'ti:"optimal decision trees"'). Shows which
    candidates are already in the workspace."""
    q = query if ":" in query else " AND ".join(f"all:{w}" for w in query.split())
    with _quiet():
        found = _arxiv().fetch(q, max_results=k, sort_by="relevance")
    have = {_base_arxiv(pid) for pid in _papers() if pid.startswith("arxiv:")}
    return {"query": q, "count": len(found), "results": [{
        "arxiv_id": p.source_id, "title": p.title, "year": (p.published or "")[:4],
        "authors": p.authors[:4], "in_workspace": _base_arxiv(p.source_id) in have,
        "abstract": p.abstract[:400] + ("..." if len(p.abstract) > 400 else ""),
    } for p in found]}


def add_papers(arxiv_ids: List[str], keep_pdf: bool = True) -> Dict[str, Any]:
    """Add exact papers to the active workspace by arXiv id (e.g. ["2007.12652"]).
    Stores metadata, keeps the PDF under <workspace>/pdfs/ so you can read the
    full text, then embeds the abstracts and rebuilds the graph. Papers already
    in the workspace are skipped."""
    have = {_base_arxiv(pid) for pid in _papers() if pid.startswith("arxiv:")}
    wanted = [i for i in dict.fromkeys(_base_arxiv(x) for x in arxiv_ids) if i not in have]
    skipped = [i for i in arxiv_ids if _base_arxiv(i) in have]
    if not wanted:
        return {"added": [], "skipped": skipped, "note": "nothing new"}
    fetcher = _arxiv()
    with _quiet():
        found = [p for p in fetcher.fetch_ids(wanted) if p.title and p.title != "Error"]
    os.makedirs(_p("pdfs"), exist_ok=True)
    added = []
    for paper in found:
        pdf_path = None
        if keep_pdf and paper.pdf_url:
            url = paper.pdf_url.replace("http://", "https://")
            with _quiet():                       # _get prints progress
                resp = fetcher._get(url)
            if resp is not None and resp.content[:4] == b"%PDF":
                pdf_path = os.path.join(_p("pdfs"), f"{paper.source_id}.pdf")
                with open(pdf_path, "wb") as fh:
                    fh.write(resp.content)
        paper.extra["pdf_path"] = pdf_path
        with open(_p("metadata.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(paper), ensure_ascii=False) + "\n")
        added.append({"paper_id": paper.paper_id, "title": paper.title,
                      "pdf_path": pdf_path})
    missing = sorted(set(wanted) - {_base_arxiv(p.source_id) for p in found})
    return {"added": added, "skipped": skipped, "not_found": missing,
            "workspace": paths.current_workspace(), "reindex": _reindex()}


def get_paper(paper: str, include_instructions: bool = True,
              pages: Optional[str] = None) -> Dict[str, Any]:
    """Everything needed to extract one paper yourself: metadata, the PDF's
    page count and section outline (heading -> page), GROBID sections when
    present, the existing extraction if any, and the extraction instructions +
    JSON schema that submit_extraction validates against. Read the text with
    `pages` ("5-12", at most 15 pages per call): plain text is far cheaper than
    page images, so use the outline to read only the method, theory, results
    and conclusion. `paper` may be a paper id, an arXiv id, or a unique title
    fragment."""
    pid = _resolve(paper)
    if pid is None:
        return {"error": f"no unique paper matches {paper!r} in workspace "
                         f"{paths.current_workspace()}"}
    rec = _papers()[pid]
    extra = rec.get("extra") or {}
    out: Dict[str, Any] = {
        "paper_id": pid, "title": rec.get("title"), "authors": rec.get("authors"),
        "published": rec.get("published"), "abstract": rec.get("abstract"),
        "pdf_path": extra.get("pdf_path") if extra.get("pdf_path") and os.path.exists(extra["pdf_path"]) else None,
    }
    if out["pdf_path"]:
        try:
            all_pages = _pdf_pages(out["pdf_path"])
            out["page_count"] = len(all_pages)
            if pages:
                wanted = _page_range(pages, len(all_pages))[:15]
                out["text"] = "\n".join(f"[[page {i}]]\n{all_pages[i - 1]}" for i in wanted)
                return out               # a page read needs nothing else
            out["outline"] = _outline(all_pages)
        except ImportError:
            out["pdf_text"] = "pip install pypdf to read the PDF as text"
        except ValueError:
            return {"error": f"pages must look like '5' or '5-12', got {pages!r}"}
    if extra.get("tei_path") and os.path.exists(extra["tei_path"]):
        doc = _mod("layer2.tei_parser").parse_tei_file(extra["tei_path"])
        if doc:
            out["sections"] = [{"heading": s.heading, "text": s.text} for s in doc.sections]
    ex = _extracted().get(pid)
    out["existing_extraction"] = ({k: ex.get(k) for k in UNIT_KEYS} | {
        "model": ex.get("model"), "extraction_source": ex.get("extraction_source")}) if ex else None
    if include_instructions:
        out["instructions"] = _mod("layer2.extractor").SYSTEM_PROMPT
        out["submit_with"] = ("submit_extraction(paper, units={claims:[...], methods:[...], "
                              "datasets:[...], results:[...], assumptions:[...], limitations:[...]})")
    return out


# ===========================================================================
# Claude's extraction in
# ===========================================================================

def _drop_unit_chunks(pid: str) -> int:
    """Remove a paper's unit chunks (not its abstract) from the vector store so
    a replaced extraction is re-embedded instead of left stale."""
    chunks_path, vec_path = _p("chunks.jsonl"), _p("vectors.npy")
    rows = _read_lines(chunks_path)
    if not rows or not os.path.exists(vec_path):
        return 0
    keep = [not (r["paper_id"] == pid and r["kind"] != "abstract") for r in rows]
    if all(keep):
        return 0
    vecs = np.load(vec_path)[np.array(keep)]
    with open(chunks_path, "w", encoding="utf-8") as fh:
        for r, k in zip(rows, keep):
            if k:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    np.save(vec_path, vecs)
    return keep.count(False)


def submit_extraction(paper: str, units: Dict[str, Any],
                      source: str = "pdf_full_text",
                      replace: bool = False) -> Dict[str, Any]:
    """Store YOUR extraction of a paper: `units` holds the lists claims,
    methods, datasets, results, assumptions, limitations, in the schema from
    get_paper's instructions. It is validated with Layer 2's own validator (all
    errors are returned so you can fix them in one go), then embedded and added
    to the graph. `source`: "pdf_full_text" (you read the PDF), "tei_full_text",
    or "abstract_only". Set replace=True to redo a paper already extracted."""
    pid = _resolve(paper)
    if pid is None:
        return {"stored": False, "error": f"no unique paper matches {paper!r}"}
    if pid in _extracted() and not replace:
        return {"stored": False, "error": f"{pid} is already extracted; pass replace=True to redo it"}
    if source not in ("pdf_full_text", "tei_full_text", "abstract_only"):
        return {"stored": False, "error": "source must be pdf_full_text, tei_full_text or abstract_only"}
    ext = _mod("layer2.extractor")
    try:
        validated = ext.payload_to_units(units, pid)
    except ValueError as exc:
        return {"stored": False, "validation_errors": str(exc).split("; ")}
    models = _mod("layer2.models")
    rec = _papers()[pid]
    ep = models.ExtractedPaper(
        paper_id=pid, title=rec.get("title") or "", extraction_source=source,
        model=CLAUDE_MODEL_LABEL,
        extracted_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **validated)
    dropped = _drop_unit_chunks(pid) if replace else 0
    from layer2.config import Config as L2Config
    _mod("layer2.pipeline").append_extracted(L2Config(), ep)
    return {"stored": True, "paper_id": pid,
            "units": {k: len(validated[k]) for k in UNIT_KEYS},
            "replaced_chunks": dropped, "reindex": _reindex()}


# ===========================================================================
# connecting papers
# ===========================================================================

# A unit on one side "bridges" to a unit on the other when they touch the same
# idea. The pair types below say what kind of research move the bridge suggests.
_GAP = {"limitation", "assumption"}
_OFFER = {"method", "claim", "result"}


def _bridge_type(ka: str, kb: str) -> str:
    if ka in _GAP and kb in _OFFER:
        return "A_gap->B_offer"
    if kb in _GAP and ka in _OFFER:
        return "B_gap->A_offer"
    if ka == kb == "method":
        return "shared_method"
    if ka in _GAP and kb in _GAP:
        return "shared_gap"
    return "related"


def _norm_name(s: str) -> str:
    return _mod("layer3-2.builder").normalize(s or "")


def _brief(c: dict) -> Dict[str, Any]:
    return {"chunk_id": c["chunk_id"], "kind": c["kind"], "text": c["text"]}


def compare_papers(paper_a: str, paper_b: str, k: int = 8,
                   include_baselines: bool = False,
                   per_unit: int = 2) -> Dict[str, Any]:
    """Find what links two papers, to seed a research idea. Returns:
    the most similar cross-paper unit pairs (embedding cosine, keyword overlap
    without a vector store), grouped by bridge type -- "A_gap->B_offer" (a
    limitation/assumption of A near a method/claim/result of B, i.e. B may fix
    A), "B_gap->A_offer", "shared_method", "shared_gap", "related" -- plus the
    method/dataset names both papers share and each paper's limitations and
    assumptions side by side. Methods a paper only *uses* (baselines such as
    CART) are left out unless include_baselines=True, and one unit appears at
    most `per_unit` times per group, so a single generic sentence cannot fill
    a group. You judge which links are real: check_novelty on the idea, then
    bank it with submit_insight(kind="bridge")."""
    pa, pb = _resolve(paper_a), _resolve(paper_b)
    if not pa or not pb:
        return {"error": f"could not resolve {paper_a!r} -> {pa}, {paper_b!r} -> {pb}"}
    if pa == pb:
        return {"error": "paper_a and paper_b are the same paper"}
    rows = _read_lines(_p("chunks.jsonl"))
    def usable(c, pid):
        if c["paper_id"] != pid or c["kind"] == "abstract":
            return False
        return include_baselines or not (
            c["kind"] == "method" and (c.get("metadata") or {}).get("role") == "used")
    idx_a = [i for i, c in enumerate(rows) if usable(c, pa)]
    idx_b = [i for i, c in enumerate(rows) if usable(c, pb)]
    if not idx_a or not idx_b:
        return {"error": "both papers need an extraction first (submit_extraction)",
                "units_a": len(idx_a), "units_b": len(idx_b)}

    vec_path = _p("vectors.npy")
    meta = {}
    if os.path.exists(_p("vectors.meta.json")):
        with open(_p("vectors.meta.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
    if os.path.exists(vec_path) and not str(meta.get("model", "")).startswith("fake-"):
        V = np.load(vec_path)
        sim = V[idx_a] @ V[idx_b].T              # rows are L2-normalised at add()
        mode = f"semantic ({meta.get('model')})"
    else:
        def toks(t):
            return {w for w in re.findall(r"[a-z0-9]+", t.lower()) if len(w) > 2}
        ta, tb = [toks(rows[i]["text"]) for i in idx_a], [toks(rows[j]["text"]) for j in idx_b]
        sim = np.array([[len(x & y) / (len(x | y) or 1) for y in tb] for x in ta])
        mode = "keyword (jaccard)"

    groups: Dict[str, List[dict]] = {}
    uses: Dict[tuple, int] = {}            # (group, chunk_id) -> times shown
    order = np.dstack(np.unravel_index(np.argsort(-sim, axis=None), sim.shape))[0]
    for ia, ib in order:
        ca, cb = rows[idx_a[ia]], rows[idx_b[ib]]
        t = _bridge_type(ca["kind"], cb["kind"])
        bucket = groups.setdefault(t, [])
        ka, kb = (t, ca["chunk_id"]), (t, cb["chunk_id"])
        if len(bucket) < k and uses.get(ka, 0) < per_unit and uses.get(kb, 0) < per_unit:
            uses[ka], uses[kb] = uses.get(ka, 0) + 1, uses.get(kb, 0) + 1
            bucket.append({"score": round(float(sim[ia, ib]), 4),
                           "a": _brief(ca), "b": _brief(cb)})
        if all(len(groups.get(g, [])) >= k for g in
               ("A_gap->B_offer", "B_gap->A_offer", "shared_method", "shared_gap", "related")):
            break

    def names(pid, kind):
        return {_norm_name((c.get("metadata") or {}).get("name") or c["text"].split(":", 1)[0]):
                (c.get("metadata") or {}).get("name") or c["text"].split(":", 1)[0]
                for c in rows if c["paper_id"] == pid and c["kind"] == kind}
    shared = {}
    for kind in ("method", "dataset"):
        na, nb = names(pa, kind), names(pb, kind)
        shared[kind + "s"] = sorted(na[n] for n in set(na) & set(nb))

    def side(pid):
        return {kind: [_brief(c) for c in rows if c["paper_id"] == pid and c["kind"] == kind]
                for kind in ("limitation", "assumption")}

    papers = _papers()
    return {
        "paper_a": {"paper_id": pa, "title": papers[pa].get("title")},
        "paper_b": {"paper_id": pb, "title": papers[pb].get("title")},
        "match": mode,
        "bridges": groups,
        "shared_entities": shared,
        "gaps": {"a": side(pa), "b": side(pb)},
        "next": "judge the bridges; for each idea run check_novelty, then "
                "submit_insight(kind='bridge', gap=..., offer=..., prior_work=..., novelty=...)",
    }


# ===========================================================================
# Claude's insights in (through the verifier gate)
# ===========================================================================

def _score(ins: dict) -> float:
    from analyst.engine import AnalysisEngine
    return AnalysisEngine._score(ins)


def submit_insight(kind: str, summary: str, details: Dict[str, Any],
                   provenance: Optional[List[str]] = None,
                   confidence: str = "medium") -> Dict[str, Any]:
    """Bank one of YOUR judgements as an insight, after the verifier checks it
    stands on the corpus (same gate as the autonomous analyst). Failures are
    kept in rejected_insights.jsonl with the reasons, so fix and resubmit.
    `details` per kind:
      bridge (preferred for linking papers):
                     {idea, gap:{chunk_id}, offer:{chunk_id},
                      prior_work:[paper_id, ...], novelty}
                     gap = a limitation/assumption of one paper, offer = a
                     method/claim/result another paper contributes (not a
                     baseline it only uses), prior_work = the closest papers
                     from check_novelty, novelty = what they do not do.
      contradiction: {claim_a:{chunk_id,paper_id,statement}, claim_b:{...}, explanation}
      synergy:       {method_a:{name,paper_id,description}, method_b:{...}, rationale}
      evidence:      {topic, verdict, supporting:[claim refs], contradicting:[claim refs]}
      hypothesis:    {hypothesis, rationale, grounded_in:["<paper_id> (<entity as written in its units>)", ...]}
    `provenance`: chunk ids / paper ids the insight rests on.
    `confidence`: high | medium | low."""
    if kind not in INSIGHT_KINDS:
        return {"banked": False, "errors": [f"kind must be one of {INSIGHT_KINDS}"]}
    provenance = list(provenance or [])
    if kind == "bridge":                 # the cited units are the provenance
        for side in ("gap", "offer"):
            cid = (details.get(side) or {}).get("chunk_id")
            if cid and cid not in provenance:
                provenance.append(cid)
        for pw in details.get("prior_work") or []:
            pid = pw.get("paper_id") if isinstance(pw, dict) else pw
            if pid and pid not in provenance:
                provenance.append(pid)
    body = {"kind": kind, "summary": summary, "details": details}
    ins = {
        "id": f"{kind}:{hashlib.sha1(json.dumps(body, sort_keys=True).encode()).hexdigest()[:10]}",
        "agent": "claude", "kind": kind, "summary": summary,
        "confidence": confidence, "provenance": provenance,
        "details": details, "stub": False,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    banked = _read_lines(_p("insights.jsonl"))
    if any(b.get("id") == ins["id"] for b in banked):
        return {"banked": False, "id": ins["id"], "errors": ["already banked"]}
    vmod = _mod("verifier.checks")
    try:
        corpus = vmod.Corpus.load(_root())
    except FileNotFoundError:
        return {"banked": False, "errors": ["no indexed corpus in this workspace yet"]}
    seen: set = set()
    vmod.check_all(banked, corpus, seen)
    v = vmod.check(ins, corpus, seen)
    ins["_score"] = _score(ins)
    target = "insights.jsonl" if v.passed else "rejected_insights.jsonl"
    rec = ins if v.passed else {**ins, "_errors": v.errors}
    with open(_p(target), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return {"banked": v.passed, "id": ins["id"], "score": ins["_score"],
            "errors": v.errors, "warnings": v.warnings}


def list_insights(top: int = 20, kind: Optional[str] = None,
                  include_rejected: bool = False) -> Dict[str, Any]:
    """The banked insights of the active workspace, best first (optionally one
    `kind`); with include_rejected, also the rejected ones and why."""
    rows = [r for r in _read_lines(_p("insights.jsonl")) if not kind or r.get("kind") == kind]
    rows.sort(key=lambda r: r.get("_score", 0), reverse=True)
    out = {"workspace": paths.current_workspace(), "count": len(rows), "insights": rows[:top]}
    if include_rejected:
        out["rejected"] = [{"id": r["id"], "summary": r.get("summary"), "errors": r.get("_errors")}
                           for r in _read_lines(_p("rejected_insights.jsonl"))]
    return out


def check_novelty(idea: str, k: int = 5, live_query: Optional[str] = None) -> Dict[str, Any]:
    """Closest prior work to a research idea, so a bridge insight can say what
    is actually new. Searches the active workspace's paper abstracts
    semantically (keyword fallback without a vector store). With `live_query`
    (a few keywords, e.g. 'optimal decision trees greedy guarantee') it also
    searches arXiv by relevance and lists papers NOT yet in the workspace:
    add the relevant ones with add_papers before citing them as prior_work."""
    from . import tools
    hits, mode = tools._search(idea, kind="abstract", k=k)
    out: Dict[str, Any] = {"idea": idea, "match": mode, "workspace_prior_work": [{
        "paper_id": h["paper_id"], "title": h["metadata"].get("title"),
        "score": h["score"], "abstract": h["text"][:600]} for h in hits]}
    if live_query:
        live = find_papers(live_query, k=k)
        out["arxiv_not_in_workspace"] = [r for r in live["results"] if not r["in_workspace"]]
    out["next"] = ("read the closest abstracts; in submit_insight(kind='bridge') cite them "
                   "as prior_work and state in `novelty` what they do not do")
    return out


# ---------------------------------------------------------------------------
# PDF text for get_paper (no GROBID needed): page ranges + a section outline
# ---------------------------------------------------------------------------

_HEADING = re.compile(r"^(\d+(?:\.\d+)*\.?)\s+([A-Z][A-Za-z0-9 ,:()'\-]{2,70})$")


def _pdf_pages(pdf_path: str) -> List[str]:
    """Per-page text of a PDF, cached as <pdf>.txt (form feed between pages)."""
    cache = pdf_path + ".txt"
    if os.path.exists(cache) and os.path.getmtime(cache) >= os.path.getmtime(pdf_path):
        return open(cache, encoding="utf-8").read().split("\f")
    import pypdf                       # optional dependency, only for this path
    pages = [(p.extract_text() or "") for p in pypdf.PdfReader(pdf_path).pages]
    with open(cache, "w", encoding="utf-8") as fh:
        fh.write("\f".join(pages))
    return pages


def _outline(pages: List[str]) -> List[Dict[str, Any]]:
    """Numbered section headings with their page, minus running page headers
    (a title that repeats on many pages, e.g. '12 Accurate decision trees')."""
    found = []
    for no, text in enumerate(pages, 1):
        for line in text.splitlines():
            m = _HEADING.match(line.strip())
            # a bare number above 12 is an algorithm line number, not a section
            if m and not (m.group(1).rstrip(".").isdigit() and int(m.group(1).rstrip(".")) > 12):
                found.append((no, m.group(1), m.group(2).strip()))
    counts: Dict[str, int] = {}
    for _, _, title in found:
        counts[title] = counts.get(title, 0) + 1
    seen, out = set(), []
    for no, num, title in found:
        if counts[title] > 2 or (num, title) in seen:
            continue
        seen.add((num, title))
        out.append({"section": f"{num} {title}", "page": no})
    return out


def _page_range(spec: str, n: int) -> List[int]:
    a, _, b = spec.partition("-")
    lo = max(1, int(a))
    hi = min(n, int(b) if b else lo)
    return list(range(lo, hi + 1))


CLAUDE_TOOLS = [workspace_status, use_workspace, find_papers, add_papers, get_paper,
                submit_extraction, compare_papers, check_novelty, submit_insight,
                list_insights]
