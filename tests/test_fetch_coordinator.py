"""FetchCoordinator: dedup/merge of records from several sources.

Offline: stub fetchers return hand-built Paper records, no HTTP.
"""

from layer1.coordinator import FetchCoordinator
from layer1.models import Paper


class StubFetcher:
    """Duck-typed stand-in for BaseFetcher: a name and a canned fetch()."""

    def __init__(self, name, papers=None, error=None):
        self.source_name = name
        self.papers = papers or []
        self.error = error
        self.queries = []

    def fetch(self, query, **kwargs):
        self.queries.append(query)
        if self.error:
            raise self.error
        return self.papers


def dedup(papers):
    return FetchCoordinator([])._dedup_merge(papers)


def test_merges_on_doi_case_insensitively():
    a = Paper(source="arxiv", source_id="2401.00001v1", title="Paper A",
              doi="10.1/ABC", pdf_url="https://arxiv.org/pdf/2401.00001")
    b = Paper(source="semantic_scholar", source_id="s2-1", title="Paper A (journal)",
              doi="10.1/abc", abstract="from S2", references=["r1"])
    [merged] = dedup([a, b])
    assert merged.pdf_url == a.pdf_url          # base keeps its fields
    assert merged.abstract == "from S2"         # empty fields filled from other
    assert merged.references == ["r1"]
    assert merged.source == "arxiv/semantic_scholar"
    assert merged.extra["also_seen_in"] == ["semantic_scholar"]


def test_merges_arxiv_versions_and_external_ids():
    a = Paper(source="arxiv", source_id="2401.01234v2", title="Some title")
    b = Paper(source="semantic_scholar", source_id="s2-9", title="Different wording",
              extra={"externalIds": {"ArXiv": "2401.01234"}})
    assert len(dedup([a, b])) == 1


def test_merges_on_normalised_title():
    a = Paper(source="openreview", source_id="or-1", title="Attention Is All You Need!")
    b = Paper(source="semantic_scholar", source_id="s2-2", title="attention is all you need")
    assert len(dedup([a, b])) == 1


def test_keeps_distinct_papers_apart():
    a = Paper(source="arxiv", source_id="2401.00001v1", title="First paper")
    b = Paper(source="arxiv", source_id="2401.00002v1", title="Second paper")
    assert len(dedup([a, b])) == 2


def test_bridging_record_fuses_two_clusters():
    # a has only a DOI, b only an arXiv id; c carries both, so all three are one paper
    a = Paper(source="openreview", source_id="or-1", title="Title one", doi="10.1/x")
    b = Paper(source="arxiv", source_id="2402.00005v1", title="Title two")
    c = Paper(source="semantic_scholar", source_id="s2-3", title="Title three",
              doi="10.1/X", extra={"externalIds": {"ArXiv": "2402.00005"}})
    assert len(dedup([a, b])) == 2
    [merged] = dedup([a, b, c])
    assert set(merged.extra["also_seen_in"]) == {"arxiv", "semantic_scholar"}


def test_union_of_list_fields_without_duplicates():
    a = Paper(source="arxiv", source_id="2401.00001v1", title="T",
              categories=["cs.LG"], references=["r1", "r2"])
    b = Paper(source="semantic_scholar", source_id="s2", title="T",
              categories=["cs.LG", "stat.ML"], references=["r2", "r3"])
    [merged] = dedup([a, b])
    assert merged.categories == ["cs.LG", "stat.ML"]
    assert merged.references == ["r1", "r2", "r3"]


def test_fetch_all_routes_queries_and_survives_a_failing_source():
    paper = Paper(source="arxiv", source_id="2401.00001v1", title="T", doi="10.1/t")
    same = Paper(source="semantic_scholar", source_id="s2", title="T", doi="10.1/t")
    arxiv = StubFetcher("arxiv", [paper])
    s2 = StubFetcher("semantic_scholar", [same])
    broken = StubFetcher("openreview", error=RuntimeError("API down"))
    coord = FetchCoordinator([arxiv, s2, broken])

    result = coord.fetch_all({"arxiv": "q-arxiv", "semantic_scholar": "q-s2",
                              "openreview": "q-or", "unknown_source": "ignored"})

    assert arxiv.queries == ["q-arxiv"]
    assert s2.queries == ["q-s2"]
    assert len(result) == 1


class PagedFetcher(StubFetcher):
    """Serves a long result list page by page, like the real APIs."""

    def fetch(self, query, max_results=10, start=0, **kwargs):
        super().fetch(query)
        return self.papers[start:start + max_results]


def paper(n, version=1):
    return Paper(source="arxiv", source_id=f"2401.{n:05d}v{version}", title=f"Paper {n}")


def test_fetch_new_pages_past_stored_papers():
    src = PagedFetcher("arxiv", [paper(n, version=2) for n in range(12)])
    coordinator = FetchCoordinator([src])
    got = coordinator.fetch_new({"arxiv": "q"}, stored=[paper(n) for n in range(7)], want=3, page=5)
    assert [p.title for p in got] == ["Paper 7", "Paper 8", "Paper 9"]
    # nothing new left: stops at the end of the results
    assert coordinator.fetch_new({"arxiv": "q"}, stored=src.papers, want=3, page=5) == []


def test_failed_source_is_reported_not_read_as_empty():
    coordinator = FetchCoordinator([StubFetcher("arxiv", error=RuntimeError("HTTP 429"))])
    assert coordinator.fetch_new({"arxiv": "q"}, stored=[], want=3) == []
    assert coordinator.failures == {"arxiv": "HTTP 429"}
