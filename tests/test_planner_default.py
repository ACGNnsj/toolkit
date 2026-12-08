import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from weibo_report.planner import DEFAULT_EXPLANATION, propose, propose_or_default


class DefaultTypeTest(unittest.TestCase):
    def test_falls_back_only_when_nothing_matches(self):
        fallback = propose_or_default("今天天气不错", default_type="不实信息/其他不实信息")
        self.assertEqual(fallback.report_type, "不实信息/其他不实信息")
        self.assertEqual(fallback.confidence, "default")
        self.assertEqual(fallback.explanation, DEFAULT_EXPLANATION)
        self.assertTrue(fallback.notes)

    def test_a_keyword_match_still_wins_over_the_default(self):
        proposal = propose_or_default("刷单兼职日结", default_type="不实信息/其他不实信息")
        self.assertEqual(proposal.report_type, "诈骗信息/兼职诈骗")

    def test_no_default_keeps_the_empty_proposal(self):
        proposal = propose_or_default("今天天气不错")
        self.assertEqual(proposal.report_type, "")
        self.assertEqual(proposal.confidence, "none")

    def test_default_explanation_is_within_the_form_limit(self):
        self.assertLessEqual(len(DEFAULT_EXPLANATION), 140)
        self.assertTrue(DEFAULT_EXPLANATION.strip())

    def test_matched_proposal_is_unchanged_by_the_default_helper(self):
        direct = propose("赌博 下注平台")
        via_default = propose_or_default("赌博 下注平台", default_type="不实信息/其他不实信息")
        self.assertEqual(direct.report_type, via_default.report_type)
        self.assertEqual(direct.explanation, via_default.explanation)



class RulesShapeTest(unittest.TestCase):
    """A malformed rules file is a configuration error, never a crash."""

    def write(self, payload):
        import tempfile

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / "rules.json"
        path.write_text(payload, encoding="utf-8")
        return path

    def test_a_scalar_document_is_rejected_as_a_value_error(self):
        from weibo_report.planner import load_rules

        for payload in ("null", "true", "5", '"oops"'):
            with self.assertRaises(ValueError):
                load_rules(self.write(payload))

    def test_an_object_without_rules_falls_back_to_the_builtin_table(self):
        from weibo_report.planner import DEFAULT_RULES, load_rules

        self.assertEqual(load_rules(self.write("{}")), list(DEFAULT_RULES))


if __name__ == "__main__":
    unittest.main()
