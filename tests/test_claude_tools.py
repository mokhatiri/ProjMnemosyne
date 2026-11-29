"""Offline tests of the Claude-as-judge tools (layer4/claude_tools.py).

Each test runs in a throwaway storage root (MNEMOSYNE_STORAGE) with the fake
embedder, so no network and no API key is touched.
"""

import json
import os
import shutil
import tempfile
import unittest

from layer4 import claude_tools as ct

A, B = "arxiv:1111.00001v1", "arxiv:2222.00002v1"

UNITS_A = {
    "claims": [{"statement": "Exact dynamic programming finds optimal depth-limited trees.",
                "claim_type": "empirical", "confidence": "explicit"}],
    "methods": [{"name": "Depth-two specialised solver", "role": "introduced",
                 "description": "computes optimal depth-two trees with frequency counts"}],
    "limitations": [{"statement": "Runtime grows exponentially with tree depth and number of features."}],
}
UNITS_B = {
    "claims": [{"statement": "Regularised impurity greedy splits bound tree depth and size.",
                "claim_type": "theoretical", "confidence": "explicit"}],
    "methods": [{"name": "Regularized impurity reduction", "role": "introduced",
                 "description": "greedy splitting criterion penalising unbalanced splits"}],
    "results": [{"metric": "tree depth", "value": "logarithmic in the number of features"}],
}


class ClaudeToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._env = {k: os.environ.get(k) for k in
                     ("MNEMOSYNE_STORAGE", "MNEMOSYNE_WORKSPACE", "MNEMOSYNE_FAKE_EMBEDDINGS")}
        os.environ["MNEMOSYNE_STORAGE"] = self.tmp
        os.environ.pop("MNEMOSYNE_WORKSPACE", None)
        os.environ["MNEMOSYNE_FAKE_EMBEDDINGS"] = "1"
        ct._reset_caches()
        with open(os.path.join(self.tmp, "metadata.jsonl"), "w", encoding="utf-8") as fh:
            for pid, title in ((A, "Optimal trees by dynamic programming"),
                               (B, "Regularised impurity reduction for greedy trees")):
                src, sid = pid.split(":", 1)
                fh.write(json.dumps({"source": src, "source_id": sid, "title": title,
                                     "abstract": title + ".", "published": "2022-01-01",
                                     "extra": {}}) + "\n")

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        ct._reset_caches()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_resolve_accepts_base_arxiv_id_and_title(self):
        self.assertEqual(ct._resolve("1111.00001"), A)
        self.assertEqual(ct._resolve("arxiv:2222.00002"), B)
        self.assertEqual(ct._resolve("impurity reduction"), B)
        self.assertIsNone(ct._resolve("no such paper"))

    def test_invalid_extraction_returns_all_errors(self):
        bad = {"claims": [{"statement": "", "claim_type": "vibes", "confidence": "explicit"}]}
        out = ct.submit_extraction(A, bad)
        self.assertFalse(out["stored"])
        self.assertEqual(len(out["validation_errors"]), 2)

    def test_submit_then_duplicate_then_replace(self):
        out = ct.submit_extraction(A, UNITS_A)
        self.assertTrue(out["stored"], out)
        self.assertEqual(out["reindex"]["index"], "ok")
        self.assertFalse(ct.submit_extraction(A, UNITS_A)["stored"])
        smaller = {"claims": UNITS_A["claims"]}
        out = ct.submit_extraction(A, smaller, replace=True)
        self.assertTrue(out["stored"])
        self.assertEqual(out["replaced_chunks"], 3)
        chunks = ct._read_lines(os.path.join(self.tmp, "chunks.jsonl"))
        kinds = sorted(c["kind"] for c in chunks if c["paper_id"] == A)
        self.assertEqual(kinds, ["abstract", "claim"])

    def test_compare_finds_gap_to_offer_bridge(self):
        ct.submit_extraction(A, UNITS_A)
        ct.submit_extraction(B, UNITS_B)
        out = ct.compare_papers("1111.00001", "2222.00002")
        self.assertIn("keyword", out["match"])
        gaps = out["bridges"].get("A_gap->B_offer", [])
        self.assertTrue(gaps)
        self.assertEqual(gaps[0]["a"]["kind"], "limitation")
        self.assertEqual(len(out["gaps"]["a"]["limitation"]), 1)

    def test_insight_gate_banks_and_rejects(self):
        ct.submit_extraction(A, UNITS_A)
        ct.submit_extraction(B, UNITS_B)
        good = ct.submit_insight(
            "hypothesis", "Use RIR's split bound to prune the DP search",
            {"hypothesis": "h", "rationale": "r",
             "grounded_in": [f"{A} (Depth-two specialised solver)",
                             f"{B} (Regularized impurity reduction)"]},
            provenance=[A, B])
        self.assertTrue(good["banked"], good)
        bad = ct.submit_insight(
            "hypothesis", "Grounded in nothing real",
            {"hypothesis": "h", "rationale": "r", "grounded_in": ["arxiv:9999.99999 (x)"]})
        self.assertFalse(bad["banked"])
        self.assertTrue(any("not in the corpus" in e for e in bad["errors"]))
        listed = ct.list_insights(include_rejected=True)
        self.assertEqual(listed["count"], 1)
        self.assertEqual(len(listed["rejected"]), 1)
        again = ct.submit_insight(
            "hypothesis", "Use RIR's split bound to prune the DP search",
            {"hypothesis": "h", "rationale": "r",
             "grounded_in": [f"{A} (Depth-two specialised solver)",
                             f"{B} (Regularized impurity reduction)"]},
            provenance=[A, B])
        self.assertFalse(again["banked"])

    # --- v2 (after the MurTree + RIR run) --------------------------------------

    def _both(self):
        a = dict(UNITS_A, methods=UNITS_A["methods"] + [
            {"name": "CART", "role": "used", "description": "baseline greedy learner"}])
        b = dict(UNITS_B, methods=UNITS_B["methods"] + [
            {"name": "CART", "role": "used", "description": "baseline greedy learner"}])
        ct.submit_extraction(A, a)
        ct.submit_extraction(B, b)

    def test_compare_drops_baselines_and_caps_repeats(self):
        self._both()
        out = ct.compare_papers(A, B, k=10, per_unit=1)
        texts = [p[s]["text"] for g in out["bridges"].values() for p in g for s in ("a", "b")]
        self.assertFalse(any(t.startswith("CART") for t in texts))
        for group in out["bridges"].values():
            ids = [p["a"]["chunk_id"] for p in group] + [p["b"]["chunk_id"] for p in group]
            self.assertEqual(len(ids), len(set(ids)))
        with_base = ct.compare_papers(A, B, include_baselines=True)
        self.assertEqual(with_base["shared_entities"]["methods"], ["CART"])
        texts = [p[s]["text"] for g in with_base["bridges"].values() for p in g for s in ("a", "b")]
        self.assertTrue(any(t.startswith("CART") for t in texts))

    def _bridge(self, **over):
        d = {"idea": "use B's split rule where A cannot search",
             "gap": {"chunk_id": f"{A}#limitation:0"},
             "offer": {"chunk_id": f"{B}#method:0"},
             "prior_work": [B], "novelty": "B never meets exact search"}
        d.update(over)
        return ct.submit_insight("bridge", "B's rule fills A's depth gap", d)

    def test_bridge_banked_with_auto_provenance(self):
        self._both()
        out = self._bridge()
        self.assertTrue(out["banked"], out)
        ins = ct.list_insights()["insights"][0]
        self.assertIn(f"{A}#limitation:0", ins["provenance"])
        self.assertIn(B, ins["provenance"])

    def test_bridge_rejections(self):
        self._both()
        cases = {
            "prior_work": self._bridge(prior_work=[]),
            "not a bridge": self._bridge(offer={"chunk_id": f"{A}#method:0"}),
            "baseline": self._bridge(offer={"chunk_id": f"{B}#method:1"}),
            "limitation or assumption": self._bridge(gap={"chunk_id": f"{A}#claim:0"}),
            "novelty": self._bridge(novelty=" "),
        }
        for needle, out in cases.items():
            self.assertFalse(out["banked"], needle)
            self.assertTrue(any(needle in e for e in out["errors"]), (needle, out["errors"]))

    def test_outline_and_page_range(self):
        pages = ["1 Introduction\nbody\n2 Accurate trees", "2 Accurate trees\n3 Method\n4.1 Bound\n23 StoreInCache (T, D)",
                 "4 Accurate trees\n6. Conclusion"]
        sections = [o["section"] for o in ct._outline(pages)]
        self.assertEqual(sections, ["1 Introduction", "3 Method", "4.1 Bound", "6. Conclusion"])
        self.assertEqual(ct._page_range("2-9", 5), [2, 3, 4, 5])
        self.assertEqual(ct._page_range("3", 5), [3])

    def test_status_lists_todo(self):
        st = ct.workspace_status()
        self.assertEqual(st["counts"]["papers"], 2)
        self.assertEqual(len(st["todo"]), 2)


if __name__ == "__main__":
    unittest.main()
