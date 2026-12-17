"""Tests for the asymmetric Nomic prefixes.

nomic-embed-text wants documents as "search_document: …" and queries as
"search_query: …". Getting this half-right does not raise — it silently compares
two different subspaces and returns plausible-looking garbage. Measured on the 50
forensic rows (each title used as a query for its own document): both prefixes
beat neither, 28/50 top-1 vs 26/50.

Run:  .venv/bin/python -m unittest discover -s tests -v
"""

import os
import pathlib
import re
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agents import sector_graph as sg  # noqa: E402


class _Emb:
    def __init__(self, vec):
        self.data = [{"embedding": vec}]


class PrefixAgreementTest(unittest.TestCase):
    """The agent and the ingest loader must agree, or the stores drift apart."""

    def _constant(self, filename: str, name: str) -> str:
        # Read the source instead of importing: the loader pulls pdfplumber,
        # which the test environment deliberately does not install.
        source = (ROOT / "src" / "ingestion" / filename).read_text()
        match = re.search(rf'^{name}\s*=\s*"([^"]*)"', source, re.MULTILINE)
        if match is None:
            self.fail(f"{name} not found in {filename}")
        return match.group(1)

    def test_query_prefix_matches_the_loader(self):
        loader_value = self._constant("reference_rag_loader.py", "NOMIC_QUERY_PREFIX")
        self.assertEqual(sg.NOMIC_QUERY_PREFIX, loader_value)

    def test_document_prefix_is_the_one_really_used(self):
        self.assertEqual(self._constant("reference_rag_loader.py", "NOMIC_DOC_PREFIX"), "search_document: ")

    def test_prefixes_are_not_interchangeable(self):
        self.assertNotEqual(sg.NOMIC_QUERY_PREFIX, "search_document: ")


class EmbedQueryTextTest(unittest.TestCase):
    def test_query_is_prefixed(self):
        seen = {}

        def fake_embedding(model, input, api_base, timeout):
            seen["input"] = input
            return _Emb([0.11, 0.22, 0.33])

        with mock.patch.object(sg, "embedding", side_effect=fake_embedding):
            vec = sg.embed_query_text("radar sighting")

        self.assertEqual(seen["input"], ["search_query: radar sighting"])
        self.assertEqual(vec, [0.11, 0.22, 0.33])

    def test_prefix_is_not_applied_twice(self):
        seen = {}
        with mock.patch.object(sg, "embedding", side_effect=lambda **kw: (seen.update(kw) or _Emb([0.1]))):
            sg.embed_query_text("x")
        self.assertFalse(seen["input"][0].startswith("search_query: search_query:"))

    def test_docker_service_name_does_not_suppress_localhost(self):
        """Regression: "http://ollama:11434" contains 11434 but resolves only inside
        the pipeline containers. The host must still fall back to localhost."""
        calls = []

        def fake(**kwargs):
            calls.append(kwargs["api_base"])
            if "ollama:" in kwargs["api_base"]:
                raise RuntimeError("name resolution")
            return _Emb([0.7])

        with mock.patch.dict(os.environ, {"OLLAMA_BASE_URL": "http://ollama:11434"}):
            with mock.patch.object(sg, "embedding", side_effect=fake):
                vec = sg.embed_query_text("radar")

        self.assertEqual(vec, [0.7])
        self.assertEqual(calls[0], "http://ollama:11434")
        self.assertIn("http://localhost:11434", calls)

    def test_all_endpoints_failing_returns_empty_list(self):
        with mock.patch.object(sg, "embedding", side_effect=RuntimeError("connection refused")):
            self.assertEqual(sg.embed_query_text("radar"), [])

    def test_second_endpoint_is_tried_after_the_first_fails(self):
        calls = []

        def flaky(**kwargs):
            calls.append(kwargs["api_base"])
            if len(calls) == 1:
                raise RuntimeError("down")
            return _Emb([0.5])

        # Pin the base URL: if it already contains 11434 the cascade has only one
        # candidate and there is no second endpoint to fall back to.
        with mock.patch.dict(os.environ, {"OLLAMA_BASE_URL": "http://localhost:9999"}):
            with mock.patch.object(sg, "embedding", side_effect=flaky):
                vec = sg.embed_query_text("radar")
        self.assertEqual(vec, [0.5])
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
