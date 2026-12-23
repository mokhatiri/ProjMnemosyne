"""The research loop: quotes, claim-pair judgements, graded answers, feedback.

Offline: a throwaway storage root and hand-written papers.
"""

import json
import os

import pytest

import mnemosyne_paths as paths
from layer2.grounding import check_quote
from layer4 import research_tools as rt
from research import answer, bank, corpus
from research.judgements import Ledger

TEXT = {
    "a": ("Handwriting and recall", ["Ana Silva"],
          "Students who took notes by hand recalled more concepts one week later."),
    "b": ("Notes by hand, again", ["Bo Lind"],
          "Taking notes by hand led students to recall more concepts after one week."),
    "c": ("A failed replication", ["Cy Moe"],
          "Students who took notes by hand did not recall more concepts one week later."),
    "d": ("Same lab follow-up", ["Ana Silva", "Dee Roy"],
          "Notes taken by hand improved the concepts students recall one week later."),
}


def pid(x):
    return f"arxiv:2401.0000{'abcd'.index(x)}v1"


def claim(x):
    return pid(x) + "#claim:0"


def add_paper(x):
    title, authors, sentence = TEXT[x]
    corpus.append_jsonl("metadata.jsonl", [{
        "source": "arxiv", "source_id": pid(x).split(":")[1], "title": title,
        "authors": authors, "abstract": sentence, "published": "2024-01-01", "extra": {}}])
    return rt.submit_extraction(pid(x), {"claims": [{
        "statement": sentence, "claim_type": "empirical", "confidence": "explicit",
        "evidence": sentence}]}, source="abstract_only")


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("MNEMOSYNE_STORAGE", str(tmp_path))
    monkeypatch.setenv("MNEMOSYNE_FAKE_EMBEDDINGS", "1")
    monkeypatch.delenv("MNEMOSYNE_WORKSPACE", raising=False)
    rt._reset_caches()
    yield tmp_path
    rt._reset_caches()


def judge(a, b, relation, reason="because"):
    return rt.submit_judgements([{"a": claim(a), "b": claim(b),
                                  "relation": relation, "reason": reason}])


# --- quotes -------------------------------------------------------------------

@pytest.mark.parametrize("quote, text, expected", [
    ("improves recall by 12%", "It impro-\nves  recall by 12 % overall.", "verified"),
    ("efficient retrieval works", "e\ufb03cient retrieval works", "verified"),
    ("The method works well ... on every dataset", "The method works well, we find, on every dataset.", "verified"),
    ("on every dataset ... the method works well", "The method works well on every dataset.", "not_found"),
    ("improves recall by 21%", "improves recall by 12%", "not_found"),
    ("a b", "a b c", "not_found"),
    ("", "text", "no_quote"),
])
def test_check_quote(quote, text, expected):
    assert check_quote(quote, text) == expected


def test_invented_quote_is_refused(store):
    add_paper("a")
    out = rt.submit_extraction(pid("a"), {"claims": [{
        "statement": "s", "claim_type": "empirical", "confidence": "explicit",
        "evidence": "Handwriting doubles your intelligence."}]},
        source="abstract_only", replace=True)
    assert not out["stored"]
    assert "claims[0].evidence" in out["validation_errors"][0]


# --- judgements -----------------------------------------------------------------

def test_new_paper_reopens_the_agenda(store):
    add_paper("a"), add_paper("b")
    assert rt.next_judgements()["to_judge"] == 1
    judge("a", "b", "supports")
    assert rt.next_judgements()["to_judge"] == 0
    add_paper("c")
    assert rt.next_judgements()["to_judge"] == 2


def test_verdicts_need_an_independent_paper(store):
    for x in "abcd":
        add_paper(x)
    judge("a", "d", "supports")
    v = Ledger().verdict(claim("a"))
    assert (v["status"], v["same_authors_support"]) == ("single_source", 1)
    judge("a", "b", "supports")
    assert Ledger().verdict(claim("a"))["status"] == "corroborated"
    judge("a", "c", "contradicts")
    assert Ledger().verdict(claim("a"))["status"] == "disputed"


def test_bad_judgements_are_reported_and_the_rest_kept(store):
    add_paper("a"), add_paper("b")
    out = rt.submit_judgements([
        {"a": claim("a"), "b": claim("a"), "relation": "supports", "reason": "x"},
        {"a": claim("a"), "b": "nope", "relation": "supports", "reason": "x"},
        {"a": claim("a"), "b": claim("b"), "relation": "agrees", "reason": "x"},
        {"a": claim("a"), "b": claim("b"), "relation": "supports", "reason": " "},
        {"a": claim("a"), "b": claim("b"), "relation": "supports", "reason": "same result"}])
    assert out["recorded"] == 1 and len(out["errors"]) == 4


def test_judgement_lapses_when_the_claim_changes(store):
    add_paper("a"), add_paper("b")
    judge("a", "b", "supports")
    rt.submit_extraction(pid("a"), {"claims": [{
        "statement": "Notes by hand take students longer than typed notes.",
        "claim_type": "empirical", "confidence": "explicit"}]},
        source="abstract_only", replace=True)
    assert Ledger().pairs == {}


# --- answers ----------------------------------------------------------------------

def test_answer_prints_the_dispute(store):
    answer.set_question("Does handwriting help recall?")
    for x in "abc":
        add_paper(x)
    judge("a", "b", "supports")
    judge("a", "c", "contradicts", "the replication found no difference")
    out = answer.write_answer([{"text": "Handwriting helps recall.", "claims": [claim("a")]}],
                              gaps=["Effects beyond a week"])
    text = open(out["path"], encoding="utf-8").read()
    assert out["points"][0]["status"] == "disputed"
    assert "did not recall more" in text and "the replication found no difference" in text
    assert "Effects beyond a week" in text and "https://arxiv.org/abs/2401.00000v1" in text
    assert out["warning"]                     # b and c were never compared


def test_uncited_point_stops_the_answer(store):
    add_paper("a")
    out = answer.write_answer([{"text": "ok", "claims": [claim("a")]},
                               {"text": "trust me", "claims": []}])
    assert not out["written"] and "point 1" in out["errors"][0]
    assert not (store / "answers").exists()


# --- sources and workspaces ----------------------------------------------------------

def test_web_source_can_be_quoted(store):
    body = "Spaced repetition beats massed practice in this trial. " * 12
    pid_ = rt.add_source("https://example.org/post", "A post", body)["added"]
    assert rt.get_paper(pid_, pages="1")["text"].count("Spaced repetition") > 1
    out = rt.submit_extraction(pid_, {"claims": [{
        "statement": "Spacing wins.", "claim_type": "empirical", "confidence": "explicit",
        "evidence": "Spaced repetition beats massed practice"}]})
    assert out["quotes_verified"] == 1
    assert rt.add_source("https://example.org/post/#top", "A post", body)["skipped"] == pid_


def test_workspaces_do_not_mix(store):
    for name in ("one", "two"):
        with paths.use(name):
            os.makedirs(paths.storage_root())
            answer.set_question(name)
    with paths.use("one"):
        rt._reset_caches()
        add_paper("a")
        assert len(corpus.papers()) == 1
    with paths.use("two"):
        assert corpus.papers() == {} and answer.question()["question"] == "two"
    with pytest.raises(ValueError):
        with paths.use("../escape"):
            pass


def test_search_does_not_miss_unembedded_papers(store, monkeypatch):
    add_paper("a")
    monkeypatch.setattr(corpus, "embedded", lambda: False)
    monkeypatch.setattr(rt, "_reindex", lambda: {})      # e.g. out of embedding quota
    add_paper("b")
    rt._reset_caches()
    out = rt.search_corpus("notes hand recall")
    assert out["match"] == "keyword" and out["count"] == 2


# --- the bank ----------------------------------------------------------------------------

def insight(n, agent="synergy", **extra):
    return {"id": f"{agent}:{n}", "agent": agent, "kind": agent, "summary": str(n),
            "_score": 5.0, "details": {}, **extra}


def test_marks_rank_insights_and_their_agent(store):
    corpus.append_jsonl("insights.jsonl", [insight(1), insight(2), insight(1, "gap")])
    assert bank.mark("synergy:1", "wrong")["ok"]
    assert not bank.mark("synergy:9", "wrong")["ok"]
    assert not bank.mark("synergy:1", "maybe")["ok"]
    assert [i["id"] for i in bank.load()] == ["gap:1", "synergy:2", "synergy:1"]
    bank.mark("synergy:1", None)
    assert {i["_score"] for i in bank.load()} == {5.0}


def test_insights_todays_rules_refuse_are_flagged(store):
    corpus.append_jsonl("insights.jsonl", [insight(1, "evidence", details={"topic": "LoRA"}),
                                           insight(3, "contradiction", details={"claim_a": {"paper_id": "p"}, "claim_b": {"paper_id": "p"}}),
                                           insight(2)])
    first, *old = bank.load()
    assert first["id"] == "synergy:2" and len(old) == 2 and all(i["_outdated"] for i in old)


def test_plain_keywords_widen_when_too_strict(store, monkeypatch):
    from layer1.models import Paper
    asked = []

    class Fake:
        def fetch(self, q, **kw):
            asked.append(q)
            n = 1 if " AND " in q else 5
            return [Paper(source="arxiv", source_id=f"2401.0000{i}v1", title=f"T{i}") for i in range(n)]
    monkeypatch.setattr(rt, "_fetcher", lambda source: Fake())
    out = rt.find_papers("spaced repetition memory", k=4)
    assert asked == ["all:spaced AND all:repetition AND all:memory",
                     "all:spaced OR all:repetition OR all:memory"]
    assert [r["title"] for r in out["results"]] == ["T0", "T1", "T2", "T3"]


def test_newer_evidence_replaces_older(store):
    corpus.append_jsonl("insights.jsonl", [
        insight(1, "evidence", details={"claim_id": "x"}),
        insight(2, "evidence", details={"claim_id": "x"}),
        insight(3, "evidence", details={"claim_id": "y"})])
    assert {i["id"] for i in bank.load()} == {"evidence:2", "evidence:3"}
    json.dumps(bank.load())
