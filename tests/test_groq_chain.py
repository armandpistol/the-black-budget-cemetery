"""Tests for the Groq model chain in src/agents/sector_graph.py.

Run:  .venv/bin/python -m unittest discover -s tests -v

Why these exist: a retired model id or a reasoning model that returns empty
content both fail *silently* — the agent just reports nothing. These tests pin
the two behaviours that make that failure recoverable: candidate ordering, and
advancing to the next model instead of re-asking a model that answered empty.
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.agents import sector_graph as sg  # noqa: E402

# See sector_graph.REASONING_TAG_RE: the delimiters are assembled here too.
THINK_OPEN = "<" + "think" + ">"
THINK_CLOSE = "<" + "/think" + ">"


class _Msg:
    def __init__(self, content):
        self.content = content


class _Choice:
    def __init__(self, content):
        self.message = _Msg(content)


class _Resp:
    def __init__(self, content):
        self.choices = [_Choice(content)]


def _models_payload(*ids):
    return {"data": [{"id": i} for i in ids]}


class CandidateOrderingTest(unittest.TestCase):
    def test_available_models_are_returned_in_preferred_order(self):
        # Deliberately out of order, and including a model that is not preferred.
        payload = _models_payload(
            "openai/gpt-oss-20b", "unlisted-model", "qwen/qwen3.8-27b", "allam-2-7b"
        )
        with mock.patch.object(sg.req, "get", return_value=mock.Mock(status_code=200, json=lambda: payload)):
            got = sg.get_groq_candidates("gsk_test")
        self.assertEqual(got, ["qwen/qwen3.8-27b", "openai/gpt-oss-20b", "allam-2-7b"])

    def test_non_reasoning_model_outranks_reasoning_models(self):
        with mock.patch.object(
            sg.req,
            "get",
            return_value=mock.Mock(status_code=200, json=lambda: _models_payload("openai/gpt-oss-120b", "qwen/qwen3.8-27b")),
        ):
            got = sg.get_groq_candidates("gsk_test")
        self.assertEqual(got[0], "qwen/qwen3.8-27b")

    def test_retired_models_are_skipped_not_fatal(self):
        with mock.patch.object(
            sg.req,
            "get",
            return_value=mock.Mock(status_code=200, json=lambda: _models_payload("openai/gpt-oss-120b")),
        ):
            got = sg.get_groq_candidates("gsk_test")
        self.assertEqual(got, ["openai/gpt-oss-120b"])
        self.assertNotIn("llama-3.1-8b-instant", got)

    def test_api_failure_falls_back_to_a_model_that_exists(self):
        with mock.patch.object(sg.req, "get", side_effect=Exception("network down")):
            self.assertEqual(sg.get_groq_candidates("gsk_test"), ["openai/gpt-oss-120b"])

    def test_bad_status_falls_back(self):
        with mock.patch.object(sg.req, "get", return_value=mock.Mock(status_code=403, json=lambda: {})):
            self.assertEqual(sg.get_groq_candidates("gsk_test"), ["openai/gpt-oss-120b"])

    def test_active_model_is_the_first_candidate(self):
        with mock.patch.object(sg, "get_groq_candidates", return_value=["qwen/qwen3.8-27b"]):
            self.assertEqual(sg.get_active_groq_model("gsk_test"), "groq/qwen/qwen3.8-27b")


class ChainWalkTest(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_empty_content_advances_to_the_next_candidate(self):
        tried = []

        def fake_completion(model, **kwargs):
            tried.append(model)
            if model.endswith("qwen/qwen3.8-27b"):
                return _Resp("")  # reasoning model burned its budget
            return _Resp("low")

        with mock.patch.object(sg, "get_groq_candidates", return_value=["qwen/qwen3.8-27b", "openai/gpt-oss-120b"]):
            with mock.patch.object(sg, "completion", side_effect=fake_completion):
                got = sg.call_interrogation_llm("sys", "user")

        self.assertEqual(got, "low")
        self.assertEqual(tried, ["groq/qwen/qwen3.8-27b", "groq/openai/gpt-oss-120b"])

    def test_empty_content_is_never_retried_on_the_same_model(self):
        tried = []

        def fake_completion(model, **kwargs):
            tried.append(model)
            return _Resp("")

        with mock.patch.object(sg, "get_groq_candidates", return_value=["qwen/qwen3.8-27b", "allam-2-7b"]):
            with mock.patch.object(sg, "completion", side_effect=fake_completion):
                with self.assertRaises(RuntimeError):
                    sg.call_interrogation_llm("sys", "user")

        # One call per candidate, not three per model.
        self.assertEqual(tried, ["groq/qwen/qwen3.8-27b", "groq/allam-2-7b"])

    def test_exhaustion_error_names_every_candidate(self):
        with mock.patch.object(sg, "get_groq_candidates", return_value=["qwen/qwen3.8-27b", "allam-2-7b"]):
            with mock.patch.object(sg, "completion", return_value=_Resp("")):
                with self.assertRaises(RuntimeError) as ctx:
                    sg.call_interrogation_llm("sys", "user")
        message = str(ctx.exception)
        self.assertIn("qwen/qwen3.8-27b", message)
        self.assertIn("allam-2-7b", message)

    def test_rate_limit_retries_the_same_model_then_succeeds(self):
        tried = []

        def fake_completion(model, **kwargs):
            tried.append(model)
            if len(tried) == 1:
                raise Exception("rate_limit_exceeded 429")
            return _Resp("ok")

        with mock.patch.object(sg, "get_groq_candidates", return_value=["qwen/qwen3.8-27b"]):
            with mock.patch.object(sg, "completion", side_effect=fake_completion):
                with mock.patch.object(sg.time, "sleep") as slept:
                    self.assertEqual(sg.call_interrogation_llm("sys", "user"), "ok")
        self.assertEqual(tried, ["groq/qwen/qwen3.8-27b", "groq/qwen/qwen3.8-27b"])
        slept.assert_called_once()

    def test_missing_key_fails_loudly(self):
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": ""}):
            with self.assertRaises(ValueError):
                sg.call_interrogation_llm("sys", "user")

    def test_placeholder_key_is_rejected(self):
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "gsk_your_groq_api_key_here"}):
            with self.assertRaises(ValueError):
                sg.call_interrogation_llm("sys", "user")

    def test_think_blocks_are_stripped_from_the_reply(self):
        with mock.patch.object(sg, "get_groq_candidates", return_value=["qwen/qwen3.8-27b"]):
            with mock.patch.object(sg, "completion", return_value=_Resp(THINK_OPEN + "hmm" + THINK_CLOSE + '{"ok":true}')):
                got = sg.call_interrogation_llm("sys", "user")
        self.assertEqual(got, '{"ok":true}')


if __name__ == "__main__":
    unittest.main()
