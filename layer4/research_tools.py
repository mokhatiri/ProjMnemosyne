"""The research tools: the calling assistant judges, Mnemosyne keeps it honest.

"Code orchestrates, models judge" used to mean an open LLM on Hugging Face did
the judging. The assistant that connects over MCP reads papers better, so these
tools hand it the judging and keep for code what code is good at: storing exact
sources, validating extractions, checking that quotes exist, choosing which
claims to compare next, counting independent support, and refusing anything that
is not traceable to a source.

The loop, one workspace per question:

    open_question -> find_papers / add_papers / add_source
                  -> get_paper -> submit_extraction        (read, with quotes)
                  -> next_judgements -> submit_judgements   (compare claims)
                  -> write_answer                           (cited, graded)
    and, for new ideas: compare_papers -> check_novelty -> submit_insight

Each function works on the ACTIVE workspace (mnemosyne_paths). Over MCP the
server adds an explicit ``workspace`` argument to every tool and activates it
for that one call (server.py): the server holds no session state, as the 2026
MCP specification asks, and two conversations cannot switch each other's corpus.

All JSON in / JSON out. Layer output that prints is redirected to stderr so it
cannot corrupt the MCP stream on stdout.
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
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

import mnemosyne_paths as paths
from layer1.base_fetcher import FetchError, pdf_location
from layer2.grounding import NOT_FOUND, VERIFIED, check_quote
from research import answer as answers
from research import bank, corpus as research_corpus
from research.judgements import RELATIONS, Ledger

logger = logging.getLogger(__name__)

UNIT_KEYS = ("claims", "methods", "datasets", "results", "assumptions", "limitations")
INSIGHT_KINDS = ("bridge", "contradiction", "synergy", "evidence", "hypothesis")
ASSISTANT_LABEL = "assistant (over MCP)"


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
    except Exception as exc:             # no key, quota, model mismatch: search falls back
        status["search"] = "by keywords, not meaning, until this is fixed"
        status["index"] = f"skipped: {(str(exc) or type(exc).__name__).splitlines()[0].split(". ")[0]}"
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
    """Where a research question stands: its papers and which still need
    extracting, how many claims are corroborated, disputed or single-source, how
    many claim pairs still need judging, and what to do next. Call this first.
    Call it with no workspace to list the workspaces that exist."""
    papers, extracted = _papers(), _extracted()
    rows, todo = [], []
    for pid, r in papers.items():
        ex = extracted.get(pid)
        rows.append({
            "paper_id": pid, "title": r.get("title"),
            "year": (r.get("published") or "")[:4] or None,
            "full_text": _full_text(r)[1] != "abstract",
            "units": sum(len(ex.get(k) or []) for k in UNIT_KEYS) if ex else 0,
        })
        if not ex:
            todo.append(f"extract {pid} (get_paper, read it, submit_extraction)")
    ledger = Ledger()
    agenda = ledger.agenda(k=0)
    if agenda["to_judge"]:
        todo.append(f"judge {agenda['to_judge']} claim pair(s) (next_judgements)")
    q = answers.question()
    if papers and not todo:
        todo.append("write_answer" if not research_corpus.read_jsonl("answers.jsonl")
                    else "answered; add papers to go deeper")
    if not papers:
        todo.append("find_papers, then add_papers")
    return {
        "workspace": paths.current_workspace(), "storage": _root(),
        "question": q["question"] if q else None,
        "papers": rows,
        "claims": ledger.counts(),
        "pairs": {"judged": agenda["judged"], "to_judge": agenda["to_judge"]},
        "insights": len(bank.load()),
        "answers": len(research_corpus.read_jsonl("answers.jsonl")),
        "todo": todo,
    }


def open_question(question: str) -> Dict[str, Any]:
    """Start (or rename) a workspace for ONE research question, e.g. workspace
    "note-taking", question "Does writing notes by hand improve recall?". Keep
    unrelated questions in separate workspaces: claims are only worth comparing
    when they are about the same thing."""
    if not question.strip():
        return {"error": "give the question in one sentence"}
    answers.set_question(question)
    return workspace_status()


# ===========================================================================
# papers in
# ===========================================================================

def _fetcher(source: str):
    from layer1.config import Config as L1Config
    from layer1.fetchers import ArxivFetcher, SemanticScholarFetcher
    return {"arxiv": ArxivFetcher, "semantic_scholar": SemanticScholarFetcher}[source](L1Config())


def _identity(records) -> set:
    """Every identifier of some paper records (DOI, arXiv id, title), so the
    same paper from two sources is stored once."""
    from layer1.coordinator import FetchCoordinator
    return {k for p in records for k in FetchCoordinator._identity_keys(p)}


def _stored_identity() -> set:
    from layer1.__main__ import stored_papers
    from layer1.config import Config as L1Config
    return _identity(stored_papers(L1Config()))


def find_papers(query: str, source: str = "arxiv", k: int = 10,
                start: int = 0) -> Dict[str, Any]:
    """Search for papers WITHOUT adding them. `source` is "arxiv" (computer
    science, maths, physics) or "semantic_scholar" (all fields: psychology,
    medicine, education, ...). `query` is a few plain keywords; on arXiv, raw
    syntax such as 'ti:"optimal decision trees"' works too. Page with `start`.
    An "error" means the search did not run; only "count": 0 means nothing was
    found. Also search for evidence AGAINST the answer you expect."""
    if source not in ("arxiv", "semantic_scholar"):
        return {"error": 'source must be "arxiv" or "semantic_scholar"'}
    k = max(1, min(k, 50))
    q = query
    if source == "arxiv" and ":" not in query:
        q = " AND ".join(f"all:{w}" for w in query.split())
    def search(text: str) -> list:
        with _quiet():
            return _fetcher(source).fetch(text, max_results=k, limit=k, start=start,
                                          sort_by="relevance")
    try:
        found = search(q)
        if q != query and len(found) < k and " AND " in q:
            # few papers hold every word: fill up with the best partial matches
            q = q.replace(" AND ", " OR ")
            ids = {p.source_id for p in found}
            found = (found + [p for p in search(q) if p.source_id not in ids])[:k]
    except FetchError as exc:
        hint = (" Set S2_API_KEY in .env (free from Semantic Scholar) to leave the shared "
                "anonymous quota." if source == "semantic_scholar"
                and not os.environ.get("S2_API_KEY") else "")
        return {"error": f"the search did not run: {exc}.{hint} Try again in a minute, use the "
                         "other source, or search the web and use add_source."}
    research_corpus.append_jsonl("searches.jsonl", [{
        "source": source, "query": q, "start": start, "found": len(found),
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}])
    have = _stored_identity()
    return {"query": q, "count": len(found), "next_start": start + len(found) if found else None,
            "results": [{
                "id": p.source_id if source == "arxiv" else f"s2:{p.source_id}",
                "title": p.title, "year": (p.published or "")[:4], "authors": p.authors[:4],
                "open_pdf": bool(p.pdf_url),
                "in_workspace": not have.isdisjoint(_identity([p])),
                "abstract": p.abstract[:400] + ("..." if len(p.abstract) > 400 else ""),
            } for p in found]}


def _store_paper(paper) -> None:
    with open(_p("metadata.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(asdict(paper), ensure_ascii=False) + "\n")


def add_papers(ids: List[str], keep_pdf: bool = True) -> Dict[str, Any]:
    """Add exact papers by id: arXiv ("2007.12652"), DOI ("doi:10.1037/x") or
    Semantic Scholar ("s2:<id>" as find_papers returns it). At most 10 per call.
    Keeps the open PDF when there is one, so the full text can be read and
    quoted. A paper already in the workspace is skipped, unless its PDF is still
    missing: then the download is tried again."""
    if len(ids) > 10:
        return {"error": f"{len(ids)} ids given; add at most 10 per call (each PDF is a download)"}
    arxiv_ids, s2_ids = [], []
    for x in dict.fromkeys(i.strip() for i in ids):
        if x.lower().startswith("doi:"):
            s2_ids.append("DOI:" + x[4:].strip())
        elif x.startswith("s2:"):
            s2_ids.append(x[3:])
        else:
            arxiv_ids.append(_base_arxiv(x))
    found, errors = [], []
    for source, wanted in (("arxiv", arxiv_ids), ("semantic_scholar", s2_ids)):
        if not wanted:
            continue
        try:
            with _quiet():
                got = [p for p in _fetcher(source).fetch_ids(wanted) if p.title]
        except FetchError as exc:
            errors.append(f"{exc}; not added: {', '.join(wanted)}. Try again in a minute")
            continue
        found += got
        if len(got) < len(wanted):
            errors.append(f"{source} returned {len(got)} of {len(wanted)} requested papers")
    os.makedirs(_p("pdfs"), exist_ok=True)
    have, stored, added, skipped = _stored_identity(), _papers(), [], []
    fetcher = _fetcher("arxiv")              # any fetcher can download a PDF
    for paper in found:
        keys = _identity([paper])
        known = not have.isdisjoint(keys)
        if known and (paper.paper_id not in stored
                      or _full_text(stored[paper.paper_id])[1] != "abstract"):
            skipped.append(paper.paper_id)
            continue
        have |= keys
        pdf_path = None
        if keep_pdf and paper.pdf_url:
            with _quiet():                       # _get prints progress
                resp = fetcher._get(pdf_location(paper.pdf_url), attempts=2)
            if resp is not None and resp.content[:4] == b"%PDF":
                pdf_path = _p(os.path.join("pdfs", re.sub(r"[^\w.-]", "_", paper.source_id) + ".pdf"))
                with open(pdf_path, "wb") as fh:
                    fh.write(resp.content)
        if known and not pdf_path:           # still no PDF: nothing changed
            skipped.append(paper.paper_id)
            continue
        paper.extra["pdf_path"] = pdf_path
        _store_paper(paper)
        added.append({"paper_id": paper.paper_id, "title": paper.title,
                      "full_text": bool(pdf_path)})
    return {"added": added, "skipped": skipped, "errors": errors,
            "reindex": _reindex() if added else None}


def add_source(url: str, title: str, text: str, authors: Optional[List[str]] = None,
               published: str = "") -> Dict[str, Any]:
    """Add something that is not on arXiv or Semantic Scholar: a web page, a
    GitHub README, a report, a paper you could only read as text. `text` is its
    text copied verbatim (not your summary), because quotes are checked against
    it. `published` is "YYYY" or "YYYY-MM-DD". Answers label it as a web page."""
    from layer1.models import Paper
    if not url.startswith(("http://", "https://")):
        return {"error": "url must be the page's address, starting with https://"}
    if len(text.split()) < 50:
        return {"error": "text is under 50 words; pass the source's own text, not a summary"}
    sid = hashlib.sha1(url.split("#")[0].rstrip("/").encode()).hexdigest()[:10]
    if f"web:{sid}" in _papers():
        return {"added": None, "skipped": f"web:{sid}", "note": "already in this workspace"}
    os.makedirs(_p("sources"), exist_ok=True)
    text_path = _p(os.path.join("sources", f"{sid}.txt"))
    with open(text_path, "w", encoding="utf-8") as fh:
        fh.write(text)
    paper = Paper(source="web", source_id=sid, title=title.strip(), abstract=text[:1200],
                  authors=authors or [], published=published or None,
                  extra={"url": url, "text_path": text_path})
    _store_paper(paper)
    return {"added": paper.paper_id, "title": paper.title, "reindex": _reindex()}


def _local(recorded: Optional[str], folder: str) -> Optional[str]:
    """A stored file, also when the workspace moved to another machine."""
    if not recorded:
        return None
    name = re.split(r"[\\/]", recorded)[-1]
    return next((p for p in (recorded, _p(os.path.join(folder, name))) if os.path.exists(p)), None)


_PAGE_CHARS = 4000


def _full_text(rec: dict) -> Tuple[List[str], str]:
    """(pages, kind) of the best text we hold: pdf | text | tei | abstract."""
    extra = rec.get("extra") or {}
    pdf = _local(extra.get("pdf_path"), "pdfs")
    if pdf:
        try:
            return _pdf_pages(pdf), "pdf"
        except ImportError:
            logger.warning("pip install pypdf to read PDFs as text")
        except Exception as exc:              # a damaged PDF must not hide the paper
            logger.warning("cannot read %s: %s", pdf, exc)
    txt = _local(extra.get("text_path"), "sources")
    if txt:
        with open(txt, encoding="utf-8") as fh:
            body = fh.read()
        return [body[i:i + _PAGE_CHARS] for i in range(0, len(body), _PAGE_CHARS)], "text"
    tei = _local(extra.get("tei_path"), "")
    doc = _mod("layer2.tei_parser").parse_tei_file(tei) if tei else None
    if doc:
        return [f"{s.heading}\n{s.text}" for s in doc.sections], "tei"
    return [rec.get("abstract") or ""], "abstract"


def get_paper(paper: str, pages: Optional[str] = None,
              include_instructions: bool = True) -> Dict[str, Any]:
    """Read one source. Without `pages`: metadata, page count, section outline
    (heading -> page), any existing extraction, and the schema that
    submit_extraction validates. With `pages` ("5" or "5-12", at most 15 per
    call): the text itself. Use the outline to read the method, results and
    limitations rather than everything. `paper` is a paper id, an arXiv id, or a
    unique piece of the title."""
    pid = _resolve(paper)
    if pid is None:
        return {"error": f"no unique paper matches {paper!r} in workspace "
                         f"{paths.current_workspace()} (workspace_status lists them)"}
    rec = _papers()[pid]
    text, kind = _full_text(rec)
    out: Dict[str, Any] = {"paper_id": pid, "title": rec.get("title"), "text_kind": kind,
                           "page_count": len(text)}
    if pages:
        try:
            wanted = _page_range(pages, len(text))[:15]
        except ValueError:
            return {"error": f"pages must look like '5' or '5-12', got {pages!r}"}
        out["text"] = "\n".join(f"[[page {i}]]\n{text[i - 1]}" for i in wanted)
        return out                       # a page read needs nothing else
    out.update({"authors": rec.get("authors"), "published": rec.get("published"),
                "abstract": rec.get("abstract"),
                "outline": _outline(text) if kind == "pdf" else None})
    if kind == "abstract":
        out["note"] = "only the abstract is available: extract with source='abstract_only'"
    ex = _extracted().get(pid)
    out["existing_extraction"] = ({k: ex.get(k) for k in UNIT_KEYS} | {
        "model": ex.get("model"), "extraction_source": ex.get("extraction_source")}) if ex else None
    if include_instructions:
        out["instructions"] = _mod("layer2.extractor").SYSTEM_PROMPT
        out["submit_with"] = ("submit_extraction(paper, units={claims:[...], methods:[...], "
                              "datasets:[...], results:[...], assumptions:[...], limitations:[...]}). "
                              "Copy each claim's `evidence` word for word: it is checked.")
    return out


# ===========================================================================
# the extraction in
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
                      source: str = "full_text",
                      replace: bool = False) -> Dict[str, Any]:
    """Store YOUR extraction of a paper: `units` holds the lists claims,
    methods, datasets, results, assumptions, limitations, in the schema from
    get_paper's instructions. All validation errors come back at once. A claim's
    `evidence` must be copied word for word from the paper (skip with "..."): a
    quote that is not in the text is refused. Leave it empty if you cannot
    quote; the claim is then marked as unquoted. `source`: "full_text" or
    "abstract_only". Set replace=True to redo a paper."""
    pid = _resolve(paper)
    if pid is None:
        return {"stored": False, "error": f"no unique paper matches {paper!r}"}
    if pid in _extracted() and not replace:
        return {"stored": False, "error": f"{pid} is already extracted; pass replace=True to redo it"}
    if source not in ("full_text", "abstract_only"):
        return {"stored": False, "error": "source must be full_text or abstract_only"}
    ext = _mod("layer2.extractor")
    try:
        validated = ext.payload_to_units(units, pid)
    except ValueError as exc:
        return {"stored": False, "validation_errors": str(exc).split("; ")}
    models = _mod("layer2.models")
    rec = _papers()[pid]
    pages, _kind = _full_text(rec)
    text = "\n".join([rec.get("title") or "", rec.get("abstract") or "", *pages])
    bad = []
    for n, claim in enumerate(validated["claims"]):
        claim.quote_check = check_quote(claim.evidence, text)
        if claim.quote_check == NOT_FOUND:
            bad.append(f"claims[{n}].evidence is not in the paper: {claim.evidence[:120]!r}. "
                       "Copy it word for word, or leave it empty")
    if bad:
        return {"stored": False, "validation_errors": bad}
    ep = models.ExtractedPaper(
        paper_id=pid, title=rec.get("title") or "", extraction_source=source,
        model=ASSISTANT_LABEL,
        extracted_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **validated)
    dropped = _drop_unit_chunks(pid) if replace else 0
    from layer2.config import Config as L2Config
    _mod("layer2.pipeline").append_extracted(L2Config(), ep)
    return {"stored": True, "paper_id": pid,
            "units": {k: len(validated[k]) for k in UNIT_KEYS},
            "quotes_verified": sum(c.quote_check == VERIFIED for c in validated["claims"]),
            "replaced_chunks": dropped, "reindex": _reindex()}


# ===========================================================================
# comparing claims, and the answer
# ===========================================================================

def next_judgements(k: int = 10) -> Dict[str, Any]:
    """The closest pairs of claims from different papers that nobody has judged
    yet, nearest first. Decide for each how the two bear on each other, then
    send them with submit_judgements. New papers bring new pairs, so ask again
    after adding some."""
    return {"relations": RELATIONS, **Ledger().agenda(k=max(1, min(k, 30)))}


def submit_judgements(judgements: List[Dict[str, str]]) -> Dict[str, Any]:
    """Record judgements: [{"a": claim_id, "b": claim_id, "relation": "supports"
    | "contradicts" | "qualifies" | "unrelated", "reason": "one sentence"}].
    Read the paper again (get_paper) when the two statements alone do not settle
    it; different populations or measures usually mean "qualifies", not
    "contradicts". Code counts the verdicts: a claim is corroborated only by a
    paper that shares no author with its own. You may judge any two claims, also
    ones next_judgements did not list (it can miss different wording)."""
    ledger = Ledger()
    out = ledger.record(judgements, judge=ASSISTANT_LABEL)
    touched = {x for j in judgements for x in (j.get("a"), j.get("b")) if x in ledger.claims}
    out["verdicts"] = [{k: v for k, v in ledger.verdict(c).items()
                        if k in ("claim_id", "status", "independent_support")}
                       for c in sorted(touched)]
    out["to_judge"] = ledger.agenda(k=0)["to_judge"]
    return out


def _lookup(query: str, kind: str, k: int) -> Tuple[List[dict], str]:
    """Semantic search when every unit is embedded, keyword search otherwise."""
    from . import tools
    if research_corpus.embedded():
        return tools._search(query, kind=kind, k=k)
    return tools._keyword_search(query, kind, k, {}), "keyword"


def search_corpus(query: str, kind: str = "claim", k: int = 10) -> Dict[str, Any]:
    """Search this workspace. `kind`: claim, method, dataset, result, assumption,
    limitation, or abstract (whole papers). Claims come with their verdict and
    the ids that write_answer cites."""
    kinds = ("claim", "method", "dataset", "result", "assumption", "limitation", "abstract")
    if kind not in kinds:
        return {"error": f"kind must be one of {kinds}"}
    hits, mode = _lookup(query, kind, max(1, min(k, 50)))
    ledger = Ledger() if kind == "claim" else None
    rows = []
    for h in hits:
        row = {"id": h["chunk_id"], "text": h["text"][:600], "score": h["score"],
               "paper": h["metadata"].get("title"), "year": h["metadata"].get("year")}
        if ledger and h["chunk_id"] in ledger.claims:
            v = ledger.verdict(h["chunk_id"])
            row.update(status=v["status"], independent_support=v["independent_support"])
        rows.append(row)
    return {"match": mode, "count": len(rows), "results": rows}


def write_answer(points: List[Dict[str, Any]], gaps: Optional[List[str]] = None,
                 summary: str = "") -> Dict[str, Any]:
    """Write the answer to the workspace's question. `points`: [{"text": "one
    finding, in plain words", "claims": [claim_id, ...]}]. `gaps`: what these
    sources do not answer. A point without a valid claim is refused. Each point
    is labelled corroborated, disputed or single source by code, and the claims
    against it are printed under it, so do not soften or hide a dispute in the
    text. Returns the path of the Markdown report."""
    return answers.write_answer(points, gaps=gaps, summary=summary)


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
    rows = [c for c in research_corpus.units() if c["paper_id"] in (pa, pb)]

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

    full, mode = research_corpus.similarity(rows)
    sim = full[np.ix_(idx_a, idx_b)]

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
# insights in (through the verifier gate)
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
        "agent": "assistant", "kind": kind, "summary": summary,
        "confidence": confidence, "provenance": provenance,
        "details": details, "stub": False,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    banked = _read_lines(_p("insights.jsonl"))
    if any(b.get("id") == ins["id"] for b in banked):
        return {"banked": False, "id": ins["id"], "errors": ["already banked"]}
    vmod = _mod("verifier.checks")
    corpus = vmod.Corpus.from_chunks(research_corpus.units())
    if not corpus.chunks:
        return {"banked": False, "errors": ["this workspace has no papers yet (add_papers)"]}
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


def list_insights(top: int = 10, kind: Optional[str] = None,
                  include_rejected: bool = False) -> Dict[str, Any]:
    """Banked insights, best first (optionally one `kind`). `_mark` is the
    user's own right/wrong mark; "wrong" ones sink. With include_rejected, also
    the refused ones and why."""
    rows = [r for r in bank.load() if not kind or r.get("kind") == kind]
    out = {"count": len(rows), "insights": rows[:max(1, min(top, 50))]}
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
    hits, mode = _lookup(idea, "abstract", k)
    out: Dict[str, Any] = {"idea": idea, "match": mode, "workspace_prior_work": [{
        "paper_id": h["paper_id"], "title": h["metadata"].get("title"),
        "score": h["score"], "abstract": h["text"][:600]} for h in hits]}
    if live_query:
        live = find_papers(live_query, k=k)
        out["arxiv_not_in_workspace"] = (live["error"] if "error" in live else
                                         [r for r in live["results"] if not r["in_workspace"]])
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
        with open(cache, encoding="utf-8") as fh:
            cached = fh.read()
        if cached:
            return cached.split("\f")
    import pypdf                       # optional dependency, only for this path
    # some PDFs decode to lone surrogates, which no file or JSON can hold
    pages = [(p.extract_text() or "").encode("utf-8", "ignore").decode("utf-8")
             for p in pypdf.PdfReader(pdf_path).pages]
    with open(cache + ".part", "w", encoding="utf-8") as fh:
        fh.write("\f".join(pages))
    os.replace(cache + ".part", cache)         # never leave a half-written cache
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


RESEARCH_TOOLS = [workspace_status, open_question, find_papers, add_papers, add_source,
                  get_paper, submit_extraction, next_judgements, submit_judgements,
                  search_corpus, write_answer, compare_papers, check_novelty,
                  submit_insight, list_insights]
# tools that change nothing, and tools that reach the internet (MCP annotations)
READ_ONLY = {"workspace_status", "get_paper", "next_judgements", "search_corpus",
             "compare_papers", "list_insights"}
OPEN_WORLD = {"find_papers", "add_papers", "check_novelty"}
