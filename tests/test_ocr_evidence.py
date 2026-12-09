import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from weibo_report.core import MaterialError
from weibo_report.evidence_fetch import download_evidence_image
from weibo_report.ocr import OcrBox, OcrResult, assess_ocr
from weibo_report.planner import MAX_EXPLANATION_LENGTH, Rule, propose_ocr

RAPID = [OcrBox("刷单兼职日结", 0.86), OcrBox("这是一个说明", 0.88)]
WIN_AGREE = ["刷单兼职日结", "这是一个说明"]


class EvidenceFetchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.artifacts = self.root / "artifacts"

    def tearDown(self):
        self.temp.cleanup()

    def test_writes_validated_jpeg_under_source_prefix(self):
        url = "https://weibo.example/live/AbCdEf12.jpg"
        payload = b"\xff\xd8\xff\xe0" + b"x" * 100

        def fetch(_url):
            return payload

        saved = download_evidence_image(fetch, url, self.artifacts, "AbCdEf12")
        self.assertTrue(saved.startswith("evidence/collected-AbCdEf12-"))
        self.assertTrue((self.artifacts / saved).is_file())
        self.assertEqual((self.artifacts / saved).read_bytes(), payload)

    def test_fetch_failure_raises_material_error(self):
        def fetch(_url):
            raise urllib.error.URLError("down")

        with self.assertRaises(MaterialError):
            download_evidence_image(fetch, "https://weibo.example/live/AbCdEf12.jpg", self.artifacts, "AbCdEf12")

    def test_oversized_download_is_refused(self):
        payload = b"\xff\xd8\xff\xe0" + b"x" * (11 * 1024 * 1024)

        def fetch(_url):
            return payload

        with self.assertRaises(MaterialError):
            download_evidence_image(fetch, "https://weibo.example/live/AbCdEf12.jpg", self.artifacts, "AbCdEf12")
        self.assertEqual(list(self.artifacts.rglob("*.jpg")), [])

    def test_unusable_image_is_refused(self):
        def fetch(_url):
            return b"not an image"

        with self.assertRaises(MaterialError):
            download_evidence_image(fetch, "https://weibo.example/live/AbCdEf12.jpg", self.artifacts, "AbCdEf12")

    def test_real_mode_webp_suffix_is_refused_at_download_not_at_submit(self):
        payload = b"RIFF" + b"x" * 4 + b"WEBP" + b"x" * 100

        def fetch(_url):
            return payload

        with self.assertRaises(MaterialError):
            download_evidence_image(
                fetch,
                "https://weibo.example/live/AbCdEf12.webp",
                self.artifacts,
                "AbCdEf12",
                allowed_suffixes={".png", ".jpg", ".jpeg"},
            )

    def test_target_is_resolved_inside_artifact_dir(self):
        target = (self.artifacts / "evidence" / "collected-AbCdEf12-1.jpg").resolve()
        self.assertTrue(target.is_relative_to(self.artifacts.resolve()))


class AssessOcrTest(unittest.TestCase):
    def test_passes_only_when_score_and_word_agree(self):
        report = assess_ocr(OcrResult(RAPID, WIN_AGREE, min_score=0.86, n_boxes=2))
        self.assertTrue(report.passed)
        self.assertEqual(report.verdict, "pass")
        self.assertFalse(report.needs_manual_review)

    def test_mid_score_is_capped_and_marked_manual(self):
        rapid = [OcrBox("刷单兼职日结", 0.724)]
        report = assess_ocr(OcrResult(rapid, ["刷单兼职日结"], min_score=0.724, n_boxes=1))
        self.assertFalse(report.passed)
        self.assertEqual(report.verdict, "capped")
        self.assertTrue(report.needs_manual_review)

    def test_wrong_character_score_is_not_a_pass(self):
        rapid = [OcrBox("胤单兼职日结", 0.823)]
        report = assess_ocr(OcrResult(rapid, ["刷单兼职日结"], min_score=0.823, n_boxes=1))
        self.assertFalse(report.passed)

    def test_zero_boxes_needs_manual_review(self):
        report = assess_ocr(OcrResult([], [], min_score=None, n_boxes=0))
        self.assertTrue(report.needs_manual_review)

    def test_windows_empty_needs_manual_review(self):
        report = assess_ocr(OcrResult(RAPID, [], min_score=0.86, n_boxes=2))
        self.assertTrue(report.needs_manual_review)

    def test_below_sixty_hit_box_needs_manual_review(self):
        rapid = [OcrBox("刷单", 0.55)]
        report = assess_ocr(OcrResult(rapid, ["刷单"], min_score=0.55, n_boxes=1))
        self.assertEqual(report.verdict, "manual")


class ProposeOcrTest(unittest.TestCase):
    RULES = [
        Rule(
            "fraud-parttime",
            "诈骗信息/兼职诈骗",
            ("刷单", "兼职日结"),
            "该虚构样例拟定说明",
            3,
        )
    ]

    def test_passed_ocr_drafts_with_source_tag(self):
        report = assess_ocr(OcrResult(RAPID, WIN_AGREE, min_score=0.86, n_boxes=2))
        proposal = propose_ocr(report, self.RULES)
        self.assertEqual(proposal.report_type, "诈骗信息/兼职诈骗")
        self.assertIn("来源=OCR", "；".join(proposal.notes))
        self.assertIn("命中=刷单", "；".join(proposal.notes))
        self.assertLessEqual(len(proposal.explanation), MAX_EXPLANATION_LENGTH)

    def test_capped_ocr_never_exceeds_low(self):
        rapid = [OcrBox("刷单兼职日结", 0.724)]
        report = assess_ocr(OcrResult(rapid, ["刷单兼职日结"], min_score=0.724, n_boxes=1))
        proposal = propose_ocr(report, self.RULES)
        self.assertEqual(proposal.confidence, "low")
        self.assertIn("待看图", "；".join(proposal.notes))

    def test_no_hit_ocr_is_manual_review_only(self):
        rapid = [OcrBox("好的，收到", 0.9)]
        report = assess_ocr(OcrResult(rapid, ["好的，收到"], min_score=0.9, n_boxes=1))
        proposal = propose_ocr(report, self.RULES)
        self.assertEqual(proposal.report_type, "")
        self.assertEqual(proposal.confidence, "none")
        self.assertTrue(any("待看图" in note for note in proposal.notes))

    def test_empty_ocr_keeps_manual_review_marker(self):
        report = assess_ocr(OcrResult([], [], min_score=None, n_boxes=0))
        proposal = propose_ocr(report, self.RULES)
        self.assertEqual(proposal.report_type, "")
        self.assertTrue(any("待看图" in note for note in proposal.notes))

if __name__ == "__main__":
    unittest.main()
