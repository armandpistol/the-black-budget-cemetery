"""Tests for the lexical vault fallback (no Ollama required).

The old text-mode branch returned the first six chunks by chunk_id with a
hardcoded 0.850 similarity — unrelated passages that the reranker then placed
above real matches. These tests pin the replacement: rank by lexical overlap,
return nothing when nothing matches, never invent a score.

Run:  .venv/bin/python -m unittest discover -s tests -v
"""

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agents import sector_graph as sg  # noqa: E402


class FakeCursor:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.sql: str = ""
        self.params: tuple = ()

    def execute(self, sql, params=None):
        self.sql = sql
        self.params = params if params is not None else ()

    def fetchall(self):
        return self.rows


class TextModeQueryTest(unittest.TestCase):
    def test_query_ranks_by_lexical_overlap(self):
        cursor = FakeCursor()
        sg.fetch_lore_text_mode(cursor, "radar OR sighting")
        sql = " ".join(cursor.sql.split())
        self.assertIn("ts_rank_cd", sql)
        self.assertIn("websearch_to_tsquery", sql)
        self.assertIn("@@", sql)
        self.assertIn("ORDER BY similarity DESC", sql)

    def test_no_hardcoded_score_remains(self):
        cursor = FakeCursor()
        sg.fetch_lore_text_mode(cursor, "radar")
        sql = " ".join(cursor.sql.split())
        self.assertNotIn("0.850", sql)
        # chunk_id may break ties, but it must never lead the ordering: that was
        # the old behaviour (insertion order masquerading as relevance).
        self.assertNotIn("ORDER BY chunk_id", sql)
        self.assertIn("ORDER BY similarity DESC", sql)

    def test_query_string_is_reused_for_rank_and_filter(self):
        cursor = FakeCursor()
        sg.fetch_lore_text_mode(cursor, "foo OR bar")
        self.assertEqual(cursor.params, ("foo OR bar", "foo OR bar", 6))

    def test_limit_is_parameterised(self):
        cursor = FakeCursor()
        sg.fetch_lore_text_mode(cursor, "foo", limit=2)
        self.assertEqual(cursor.params[2], 2)

    def test_rows_become_dicts(self):
        rows = [{"chunk_text": "a", "similarity": 0.31}]
        cursor = FakeCursor(rows)
        self.assertEqual(sg.fetch_lore_text_mode(cursor, "a"), rows)

    def test_no_match_returns_empty_lore(self):
        cursor = FakeCursor([])
        self.assertEqual(sg.fetch_lore_text_mode(cursor, "zzzz"), [])


class RerankConsumesTextModeTest(unittest.TestCase):
    def test_lexical_lore_still_expands_to_its_window(self):
        cursor = FakeCursor(
            [{"chunk_text": "radar hit", "similarity": 0.2, "metadata": {"window": "wide context"}}]
        )
        lore = sg.fetch_lore_text_mode(cursor, "radar")
        _, reranked = sg.hybrid_rerank_and_expand("radar", [], lore)
        self.assertEqual(reranked[0]["chunk_text"], "wide context")

    def test_empty_lore_does_not_break_the_reranker(self):
        cases, lore = sg.hybrid_rerank_and_expand(
            "radar", [{"nara_id": "A", "similarity": 0.5}], []
        )
        self.assertEqual(lore, [])
        self.assertEqual(len(cases), 1)


if __name__ == "__main__":
    unittest.main()
