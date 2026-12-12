"""The classify retrieval query is only a search string: an over-long one is cut, never fatal."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.provider import LocalAI, ProviderError
from test_teams_assistant_provider import Registry, Runner


def classify(query):
    runner = Runner({"project_related": True, "query": query, "private_ask": "none"})
    return LocalAI({}, registry=Registry(), runner=runner).classify("Long coworker message?")


class ClassifyQueryTests(unittest.TestCase):
    def test_over_long_query_is_cut_at_a_word_boundary(self):
        original = " ".join("word%04d" % number for number in range(170))  # 1529 code points.
        self.assertGreater(len(original), 1500)
        query = classify(original)["query"]
        self.assertLessEqual(len(query), 1000)
        self.assertGreaterEqual(len(query), 900)
        self.assertTrue(original.startswith(query))
        self.assertTrue(original[len(query)].isspace())  # No word is split.

    def test_over_long_query_without_a_boundary_is_cut_to_a_thousand_code_points(self):
        original = "\N{GRINNING FACE}" + "x" * 1499
        self.assertEqual(classify(original)["query"], original[:1000])

    def test_nul_and_non_string_queries_still_raise(self):
        for bad in ("WEB\0billing", "x" * 1500 + "\0", 1500, None, ["WEB billing"]):
            with self.subTest(bad=bad), self.assertRaises(ProviderError):
                classify(bad)


if __name__ == "__main__":
    unittest.main()
