"""VectorStore.search: cosine ranking, filters, exclusions, persistence.

Offline: vectors are hand-written numpy arrays, storage is a pytest tmp dir.
`layer3-1` has a hyphen in its name, so it is loaded with importlib (as the
package docstring describes for Layers 4/5).
"""

import importlib

import numpy as np
import pytest

retrieval = importlib.import_module("layer3-1")
Chunk = retrieval.Chunk
Config = retrieval.Config
VectorStore = retrieval.VectorStore


@pytest.fixture
def config(tmp_path):
    cfg = Config()
    cfg.local_storage_path = str(tmp_path)
    return cfg


def chunk(cid, paper, kind="claim", **metadata):
    return Chunk(chunk_id=cid, paper_id=paper, kind=kind,
                 text=f"text of {cid}", metadata=metadata)


@pytest.fixture
def store(config):
    s = VectorStore(config)
    chunks = [
        chunk("p1#abstract", "p1", kind="abstract", year=2024, categories=["cs.LG"]),
        chunk("p1#claim:0", "p1", year=2024, categories=["cs.LG"]),
        chunk("p2#claim:0", "p2", year=2025, categories=["cs.CL"]),
        chunk("p3#method:0", "p3", kind="method", year=2025, categories=["cs.LG"]),
    ]
    # unnormalised on purpose: add() must normalise them
    vectors = np.array([
        [10.0, 0.0, 0.0],   # exactly along x
        [3.0, 1.0, 0.0],    # close to x
        [0.0, 5.0, 0.0],    # along y
        [1.0, 1.0, 0.0],    # 45 degrees between x and y
    ])
    s.add(chunks, vectors, model_name="test-model")
    return s


def ids(hits):
    return [h.chunk.chunk_id for h in hits]


def test_empty_store_returns_nothing(config):
    assert VectorStore(config).search(np.array([1.0, 0.0, 0.0])) == []


def test_ranks_by_cosine_similarity(store):
    hits = store.search(np.array([1.0, 0.0, 0.0]), k=4)
    assert ids(hits) == ["p1#abstract", "p1#claim:0", "p3#method:0", "p2#claim:0"]
    assert hits[0].score == pytest.approx(1.0)
    assert hits[-1].score == pytest.approx(0.0)


def test_query_scale_does_not_change_scores(store):
    a = store.search(np.array([1.0, 0.0, 0.0]), k=2)
    b = store.search(np.array([42.0, 0.0, 0.0]), k=2)
    assert ids(a) == ids(b)
    assert [h.score for h in a] == pytest.approx([h.score for h in b])


def test_k_is_capped_at_store_size(store):
    assert len(store.search(np.array([1.0, 1.0, 0.0]), k=100)) == 4


def test_zero_query_returns_nothing(store):
    assert store.search(np.zeros(3)) == []


def test_kind_filter(store):
    hits = store.search(np.array([1.0, 0.0, 0.0]), k=10, filter={"kind": "claim"})
    assert ids(hits) == ["p1#claim:0", "p2#claim:0"]

    hits = store.search(np.array([1.0, 0.0, 0.0]), k=10,
                        filter={"kind": ["abstract", "method"]})
    assert ids(hits) == ["p1#abstract", "p3#method:0"]


def test_category_and_year_filters(store):
    hits = store.search(np.array([1.0, 0.0, 0.0]), k=10,
                        filter={"category": "cs.LG", "year": "2025"})
    assert ids(hits) == ["p3#method:0"]


def test_none_filter_value_means_no_constraint(store):
    hits = store.search(np.array([1.0, 0.0, 0.0]), k=10, filter={"kind": None})
    assert len(hits) == 4


def test_filtered_out_chunks_never_fill_top_k(store):
    # only one chunk matches, so asking for 3 must return 1, not pad with misses
    hits = store.search(np.array([1.0, 0.0, 0.0]), k=3, filter={"paper_id": "p2"})
    assert ids(hits) == ["p2#claim:0"]


def test_exclude_paper_ids(store):
    hits = store.search(np.array([1.0, 0.0, 0.0]), k=10, exclude_paper_ids=["p1"])
    assert "p1" not in {h.chunk.paper_id for h in hits}
    assert ids(hits) == ["p3#method:0", "p2#claim:0"]


def test_store_reloads_from_disk(store, config):
    reloaded = VectorStore(config)
    assert len(reloaded) == 4
    assert ids(reloaded.search(np.array([0.0, 1.0, 0.0]), k=1)) == ["p2#claim:0"]


def test_refuses_to_mix_vector_spaces(store):
    with pytest.raises(RuntimeError, match="Mixing vector spaces"):
        store.add([chunk("p9#claim:0", "p9")], np.ones((1, 3)), model_name="other-model")
    with pytest.raises(RuntimeError, match="Mixing vector spaces"):
        store.add([chunk("p9#claim:0", "p9")], np.ones((1, 5)), model_name="test-model")


def test_detects_misaligned_files_on_load(store, config):
    np.save(config.vectors_path, np.ones((2, 3), dtype=np.float32))
    with pytest.raises(RuntimeError, match="corrupt"):
        VectorStore(config)
