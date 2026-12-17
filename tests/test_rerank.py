"""Tests for the dependency-free reranker in src/agents/sector_graph.py.

The reranker used to build LlamaIndex TextNode/NodeWithScore objects and run
MetadataReplacementPostProcessor over them to expand a chunk to its stored
window. That is a dict lookup wearing a taxonomy, so these tests pin the
behaviour that replaced it — and one test pins the absence of the dependency,
since a stray import would drag 30 MB and NLTK back into the Airflow image.

Run:  .venv/bin/python -m unittest discover -s tests -v
"""

import os
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agents import sector_graph as sg  # noqa: E402


def lore_row(chunk, *, window=None, similarity=0.5, metadata=None):
    row = {"chunk_text": chunk, "similarity": similarity}
    if metadata is not None:
        row["metadata"] = metadata
    elif window is not None:
        row["metadata"] = {"window": window}
    return row


class WindowExpansionTest(unittest.TestCase):
    def test_stored_window_replaces_the_focal_passage(self):
        _, lore = sg.hybrid_rerank_and_expand(
            "radar",
            candidate_cases=[],
            candidate_lore=[lore_row("FOCAL", window="EXPANDED CONTEXT")],
        )
        self.assertEqual(lore[0]["chunk_text"], "EXPANDED CONTEXT")

    def test_missing_window_keeps_the_focal_passage(self):
        _, lore = sg.hybrid_rerank_and_expand(
            "radar",
            candidate_cases=[],
            candidate_lore=[lore_row("FOCAL ONLY")],
        )
        self.assertEqual(lore[0]["chunk_text"], "FOCAL ONLY")

    def test_null_metadata_does_not_blow_up(self):
        _, lore = sg.hybrid_rerank_and_expand(
            "radar",
            candidate_cases=[],
            candidate_lore=[{"chunk_text": "X", "similarity": 0.4, "metadata": None}],
        )
        self.assertEqual(lore[0]["chunk_text"], "X")

    def test_lore_is_ranked_and_truncated(self):
        # The boost is +0.04 per DISTINCT query term present, not per occurrence,
        # so "radar sighting" (0.50 + 0.08 = 0.58) outranks "radar" (0.52 + 0.04),
        # and a repeated word earns nothing extra.
        rows = [
            lore_row("radar sighting report", similarity=0.50),   # 0.58
            lore_row("radar", similarity=0.52),                   # 0.56
            lore_row("unrelated", similarity=0.20),               # 0.20
            lore_row("nothing relevant here", similarity=0.90),   # 0.90, control
        ]
        _, lore = sg.hybrid_rerank_and_expand("radar sighting", [], rows, top_k_lore=2)
        self.assertEqual(len(lore), 2)
        self.assertEqual(lore[0]["chunk_text"], "nothing relevant here")
        self.assertEqual(lore[1]["chunk_text"], "radar sighting report")

    def test_repeated_words_match_the_word_once(self):
        _, once = sg.hybrid_rerank_and_expand("radar", [], [lore_row("radar", similarity=0.5)], top_k_lore=1)
        _, many = sg.hybrid_rerank_and_expand("radar", [], [lore_row("radar radar radar radar", similarity=0.5)], top_k_lore=1)
        self.assertEqual(once[0]["similarity"], many[0]["similarity"])

    def test_keyword_hits_raise_the_score(self):
        _, lore = sg.hybrid_rerank_and_expand("radar sighting", [], [lore_row("radar sighting", similarity=0.5)])
        self.assertGreater(lore[0]["similarity"], 0.5)


class CaseRerankTest(unittest.TestCase):
    def test_telemetry_and_keywords_outrank_bare_similarity(self):
        bare = {"nara_id": "A", "document_title": "x", "transcript_excerpt": "y", "similarity": 0.70}
        rich = {"nara_id": "B", "document_title": "radar", "transcript_excerpt": "radar", "similarity": 0.66, "occupant_type": "human"}
        cases, _ = sg.hybrid_rerank_and_expand("radar", [bare, rich], [])
        self.assertEqual(cases[0]["nara_id"], "B")

    def test_scores_are_capped_below_one(self):
        hot = {"nara_id": "H", "document_title": "radar sighting report", "transcript_excerpt": "radar sighting report", "similarity": 0.99, "occupant_type": "human"}
        cases, _ = sg.hybrid_rerank_and_expand("radar sighting report", [hot], [])
        self.assertLess(cases[0]["similarity"], 1.0)


class NoLlamaIndexTest(unittest.TestCase):
    def test_module_does_not_import_llama_index(self):
        source = (ROOT / "src" / "agents" / "sector_graph.py").read_text()
        self.assertNotIn("llama_index", source)

    def test_requirements_do_not_pin_llama_index(self):
        req = (ROOT / "requirements.txt").read_text()
        self.assertNotIn("llama-index", req)


if __name__ == "__main__":
    unittest.main()
