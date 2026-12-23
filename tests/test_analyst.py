"""The analyst's to-do list, retries and counted verdicts. Offline."""

import httpx
import pytest

from analyst import engine as engine_mod, worklist
from analyst.config import Config
from layer5.agents import EvidenceAggregationAgent
from research import corpus


def claims(*items):
    return [{"chunk_id": f"{p}#claim:0", "paper_id": p, "kind": "claim", "text": t}
            for p, t in items]


A = ("p1", "Quantisation reduces memory use of language models")
B = ("p2", "Memory use of language models falls with quantisation")
C = ("p3", "Quantisation hurts memory use in small language models")


def ids(monkeypatch, *items):
    monkeypatch.setattr(corpus, "units", lambda: claims(*items))
    monkeypatch.setattr(corpus, "embedded", lambda: False)
    monkeypatch.setattr(corpus, "_vectors", lambda rows: None)
    return {t.id for t in worklist.build_tasks(["Quantisation"])}


def test_tasks_return_only_when_their_evidence_changes(monkeypatch):
    before = ids(monkeypatch, A, B)
    assert before == ids(monkeypatch, A, B)
    after = ids(monkeypatch, A, B, C)
    kinds = lambda s: sorted(i.split(":")[0] for i in s - before)      # noqa: E731
    assert kinds(after) == ["contradiction", "evidence", "evidence", "evidence"]
    # a paper about something else changes nothing for the old claims
    unrelated = ids(monkeypatch, A, B, ("p4", "Birds migrate south every winter"))
    assert not unrelated - before


def test_no_evidence_task_for_a_lone_paper(monkeypatch):
    assert not [i for i in ids(monkeypatch, A) if i.startswith(("evidence", "contradiction"))]


@pytest.fixture
def engine(tmp_path, monkeypatch):
    cfg = Config()
    cfg.local_storage_path = str(tmp_path)
    cfg.verify = False
    monkeypatch.setattr(worklist, "graph_method_labels", lambda: [])
    monkeypatch.setattr(worklist, "build_tasks", lambda labels: [
        worklist.Task("bad", "gap", None), worklist.Task("good", "gap", "g")])
    return engine_mod.AnalysisEngine(cfg)


def test_a_failing_task_is_retried_then_given_up(engine, monkeypatch):
    def run_agent(name, topic, **kw):
        if topic is None:
            raise ValueError("boom")
        return []
    monkeypatch.setattr(engine_mod.layer5, "run_agent", run_agent)
    done = set()
    assert engine.tick(1, done, set())["pending_after"] == 1 and done == {"good"}
    engine._save_state(1, done)
    engine._load_state()                                   # attempts survive a restart
    engine.tick(2, done, set())
    assert engine.tick(3, done, set())["pending_after"] == 0


def test_an_outage_marks_nothing_done(engine, monkeypatch):
    def run_agent(*a, **kw):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(engine_mod.layer5, "run_agent", run_agent)
    done = set()
    for gen in range(5):
        assert engine.tick(gen, done, set())["pending_after"] == 2
    assert done == set()


@pytest.mark.parametrize("pro, con, expected", [
    (["p1", "p1"], [], "insufficient"),       # two claims, one paper
    (["p1", "p2"], [], "supported"),
    (["p1", "p2", "p3"], ["p4"], "contested"),
    ([], [], "insufficient"),
])
def test_verdict_counts_papers(pro, con, expected):
    side = lambda ps: [{"paper_id": p} for p in ps]                    # noqa: E731
    assert EvidenceAggregationAgent.count(
        {"supporting": side(pro), "contradicting": side(con)})["verdict"] == expected
