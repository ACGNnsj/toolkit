import asyncio
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _ports import free_port  # noqa: E402

from weibo_report.core import PreSubmitError, Task
from weibo_report.weibo_adapter import (
    WeiboAdapter,
    author_uid_of,
    mid_from_mblogid,
    parse_report_chain,
    status_id_of,
)

REPLICA = ROOT / "src" / "weibo_report" / "static" / "weibo_replica.html"


def chromium_executable():
    configured = os.environ.get("WEIBO_CHROMIUM_EXECUTABLE")
    if configured:
        return configured
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
    candidates = sorted(root.glob("chromium-*/chrome-win64/chrome.exe"), reverse=True)
    return str(candidates[0]) if candidates else None


class ReplicaHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/reportspam":
            body = REPLICA.read_bytes()
            content_type = "text/html; charset=utf-8"
        elif path == "/success":
            body = b"<html><body>complaint submitted</body></html>"
            content_type = "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class FakeButton:
    def __init__(self, error=None):
        self.error = error
        self.clicks = 0

    async def click(self, **kwargs):
        self.clicks += 1
        if self.error is not None:
            raise self.error


class FakePage:
    def __init__(self):
        self.url = "http://127.0.0.1/reportspam"

    async def wait_for_url(self, *args, **kwargs):
        raise AssertionError("wait_for_url must not be reached")

    async def screenshot(self, **kwargs):
        path = Path(kwargs["path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"png")


class WeiboAdapterContractTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.temp_root = Path(cls.temp.name)
        (cls.temp_root / "tmp").mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("TEMP", str(cls.temp_root / "tmp"))
        os.environ.setdefault("TMP", str(cls.temp_root / "tmp"))
        cls.server = ThreadingHTTPServer(("127.0.0.1", free_port()), ReplicaHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.temp.cleanup()

    def make_task(self, **overrides):
        fields = {
            "id": 1,
            "original_url": "https://weibo.com/5890077522/RuJDgqAIR",
            "stable_id": "weibo:RuJDgqAIR",
            "canonical_url": "https://weibo.com/detail/RuJDgqAIR",
            "report_type": "不实信息/冒充新闻当事方",
            "explanation": "该内容冒充新闻当事方传播不实信息",
            "evidence": "https://example.com/evidence",
            "material_hash": "hash",
            "state": "confirmed",
            "previous_task_id": None,
            "unlock_reason": None,
            "receipt_id": None,
            "error_code": None,
            "evidence_image": None,
            "unknown_reviewed_at": None,
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "submitted_at": None,
        }
        fields.update(overrides)
        return Task(**fields)

    async def make_adapter(self, submit_enabled=True, **kwargs):
        self.counter = getattr(self, "counter", 0) + 1
        adapter = WeiboAdapter(
            base_url="http://127.0.0.1:{0}".format(self.port),
            profile_dir=self.temp_root / ("profile-" + str(self.counter)),
            headless=True,
            executable_path=chromium_executable(),
            submit_enabled=submit_enabled,
            receipt_timeout_ms=1500,
            action_timeout_ms=4000,
            **kwargs
        )
        self.addAsyncCleanup(adapter.close)
        return adapter

    async def test_success_submits_once_and_parses_receipt(self):
        adapter = await self.make_adapter()
        calls = []
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: calls.append("clicked"))
        self.assertEqual(result.outcome, "submitted")
        self.assertEqual(calls, ["clicked"])
        self.assertEqual(adapter.click_count, 1)
        self.assertIn("type=1", result.receipt_id)
        self.assertIn("from=99", result.receipt_id)
        self.assertIn("cat=", result.receipt_id)
        self.assertTrue(result.evidence_image)

    async def test_missing_receipt_is_unknown_without_replay(self):
        adapter = await self.make_adapter(extra_query={"scenario": "no-receipt"})
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "unknown")
        self.assertEqual(result.error_code, "no_receipt")
        self.assertEqual(adapter.click_count, 1)
        self.assertEqual(adapter.call_count, 1)

    async def test_captcha_pauses_the_queue(self):
        adapter = await self.make_adapter(extra_query={"scenario": "captcha"})
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_code, "captcha")
        self.assertTrue(result.pause)
        self.assertEqual(adapter.click_count, 0)

    async def test_login_expired_pauses_the_queue(self):
        adapter = await self.make_adapter(extra_query={"scenario": "login-expired"})
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_code, "login_expired")
        self.assertTrue(result.pause)
        self.assertEqual(adapter.click_count, 0)

    async def test_selector_drift_pauses_the_queue(self):
        adapter = await self.make_adapter(extra_query={"scenario": "selector-drift"})
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_code, "selector_drift")
        self.assertTrue(result.pause)
        self.assertEqual(adapter.click_count, 0)

    async def test_missing_tags_is_selector_drift(self):
        # Class list present but every specific reason gone: drift at the
        # tag stage, not a retryable pre-submit error.
        adapter = await self.make_adapter(extra_query={"scenario": "no-tags"})
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_code, "selector_drift")
        self.assertTrue(result.pause)
        self.assertEqual(adapter.click_count, 0)

    async def test_empty_explanation_never_clicks(self):
        adapter = await self.make_adapter()
        with self.assertRaises(PreSubmitError):
            await adapter.submit(self.make_task(explanation=""), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(adapter.click_count, 0)

    async def test_real_auth_button_is_accepted(self):
        adapter = await self.make_adapter()
        task = self.make_task(report_type="不实信息/造谣传谣", evidence="https://example.com/evidence")
        result = await adapter.submit(task, self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "submitted")

    async def test_real_auth_denied_pauses(self):
        adapter = await self.make_adapter(extra_query={"scenario": "auth-denied"})
        task = self.make_task(report_type="不实信息/造谣传谣")
        result = await adapter.submit(task, self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_code, "real_auth_required")
        self.assertTrue(result.pause)
        self.assertEqual(adapter.click_count, 0)

    async def test_evidence_file_is_uploaded_by_path(self):
        adapter = await self.make_adapter()
        evidence = self.temp_root / "evidence.png"
        evidence.write_bytes(b"png")
        task = self.make_task(report_type="违规营销/违规有奖活动", evidence=str(evidence))
        result = await adapter.submit(task, self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "submitted")
        self.assertIn("upload=evidence.png", result.receipt_id)

    async def test_post_click_error_is_unknown_and_not_replayed(self):
        adapter = await self.make_adapter()
        button = FakeButton(error=PlaywrightError("boom"))
        page = FakePage()

        async def fake_prepare(task, artifact_dir):
            return page, button, {"rid": "RuJDgqAIR"}

        adapter._prepare = fake_prepare
        calls = []
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: calls.append("clicked"))
        self.assertEqual(result.outcome, "unknown")
        self.assertEqual(result.error_code, "post_submit_error")
        self.assertEqual(calls, ["clicked"])
        self.assertEqual(button.clicks, 1)

    async def test_self_report_stops_before_the_form(self):
        adapter = await self.make_adapter(extra_query={"scenario": "self-report"})
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_code, "self_report")
        self.assertTrue(result.pause)
        self.assertEqual(adapter.click_count, 0)

    async def test_already_restricted_target_stops_before_the_form(self):
        adapter = await self.make_adapter(extra_query={"scenario": "already-restricted"})
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_code, "already_restricted")
        self.assertTrue(result.pause)
        self.assertEqual(adapter.click_count, 0)
        self.assertTrue(result.evidence_image)

    async def test_a_refusal_notice_sharing_a_block_with_its_explanation_is_kept(self):
        # Real refusal pages put the marker and its long explanation in one
        # block. Dropping it on length would report selector drift instead.
        adapter = await self.make_adapter(
            extra_query={"scenario": "restricted-long-block"}
        )
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.error_code, "already_restricted")
        self.assertEqual(adapter.click_count, 0)

    async def test_a_notice_seen_before_the_form_is_not_a_refusal(self):
        # The quoted post renders first and the reason list arrives later.
        # Judging on the first notice would stop a submittable target.
        adapter = await self.make_adapter(extra_query={"scenario": "slow-form"})
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "submitted", result.error_code)
        self.assertEqual(adapter.click_count, 1)

    async def test_a_post_quoting_the_refusal_wording_is_still_submittable(self):
        # The reported post body may quote "无法投诉自己" or "该内容已被限制展示".
        # The form is present, so the run must go on; a whole page text match
        # would stop it as a refusal.
        adapter = await self.make_adapter(extra_query={"scenario": "quotes-refusal"})
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "submitted", result.error_code)
        self.assertEqual(adapter.click_count, 1)

    async def test_target_mismatch_stops_before_clicking(self):
        adapter = await self.make_adapter(extra_query={"scenario": "target-mismatch"})
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_code, "target_mismatch")
        self.assertTrue(result.pause)
        self.assertEqual(adapter.click_count, 0)

    async def test_numeric_mid_link_is_accepted(self):
        # /detail/<mid> already carries the numeric mid the form expects.
        adapter = await self.make_adapter()
        task = self.make_task(original_url="https://weibo.com/detail/5373252546337693")
        result = await adapter.submit(task, self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "submitted")
        self.assertEqual(adapter.click_count, 1)

    async def test_mobile_numeric_mid_link_is_accepted(self):
        adapter = await self.make_adapter()
        task = self.make_task(original_url="https://m.weibo.cn/status/5373252546337693")
        result = await adapter.submit(task, self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "submitted")
        self.assertEqual(adapter.click_count, 1)

    async def test_r_uid_mismatch_stops_before_clicking(self):
        adapter = await self.make_adapter(extra_query={"scenario": "r-uid-mismatch"})
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_code, "target_mismatch")
        self.assertEqual(adapter.click_count, 0)

    async def test_blank_r_uid_stops_before_clicking(self):
        adapter = await self.make_adapter(extra_query={"scenario": "r-uid-blank"})
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_code, "target_mismatch")
        self.assertEqual(adapter.click_count, 0)

    async def test_expansion_without_explanation_box_still_submits(self):
        # toggleeditor=0 reasons expand straight to the submit control.
        adapter = await self.make_adapter()
        task = self.make_task(report_type="违规营销/标题党、带节奏", explanation="")
        result = await adapter.submit(task, self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "submitted")
        self.assertEqual(adapter.click_count, 1)

    async def test_reason_that_opens_on_its_own_still_submits(self):
        # Some reasons open the second stage on their own: no continue control.
        adapter = await self.make_adapter(extra_query={"scenario": "auto-expand"})
        task = self.make_task(report_type="违法信息/售卖个人信息", explanation="")
        result = await adapter.submit(task, self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "submitted")
        self.assertEqual(adapter.click_count, 1)

    async def test_missing_explanation_box_is_selector_drift(self):
        # The reason needs the box, but the page expands to the submit control only.
        adapter = await self.make_adapter(extra_query={"scenario": "no-textarea"})
        adapter.action_timeout_ms = 1200
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_code, "selector_drift")
        self.assertTrue(result.pause)
        self.assertEqual(adapter.click_count, 0)

    async def test_continue_click_without_effect_is_selector_drift(self):
        adapter = await self.make_adapter(extra_query={"scenario": "no-expand"})
        adapter.action_timeout_ms = 1200
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_code, "selector_drift")
        self.assertEqual(adapter.click_count, 0)

    async def test_missing_continue_button_is_selector_drift(self):
        adapter = await self.make_adapter(extra_query={"scenario": "no-continue"})
        result = await adapter.submit(self.make_task(), self.temp_root / "artifacts", lambda: None)
        self.assertEqual(result.outcome, "failed")
        self.assertEqual(result.error_code, "selector_drift")
        self.assertTrue(result.pause)
        self.assertEqual(adapter.click_count, 0)

    async def test_explanation_equal_to_placeholder_is_rejected(self):
        adapter = await self.make_adapter()
        with self.assertRaises(PreSubmitError):
            await adapter.submit(
                self.make_task(explanation="请详细填写，以确保投诉能够被受理"),
                self.temp_root / "artifacts",
                lambda: None,
            )
        self.assertEqual(adapter.click_count, 0)

    async def test_replica_keeps_submit_disabled_without_explanation(self):
        adapter = await self.make_adapter()
        page = await adapter._ensure_page()
        await page.goto("http://127.0.0.1:{0}/reportspam".format(self.port))
        await page.locator("li[node-type=classNode][title='不实信息']").click()
        await page.locator("li[node-type=tagNode][tag_id='504']").click()
        await page.locator("[node-type=continueReportBtn] button").click()
        await page.locator("input[name=chk]").check()
        await page.wait_for_timeout(200)
        button = page.locator("a.mod-btn[node-type=subBtn]")
        self.assertEqual(await button.get_attribute("action-type"), "warn")


class WeiboAdapterUnitTest(unittest.TestCase):
    def test_parse_report_chain_accepts_two_or_three_parts(self):
        self.assertEqual(parse_report_chain("不实信息/造谣传谣"), ["不实信息", "造谣传谣"])
        self.assertEqual(parse_report_chain("不实信息/造谣传谣/补充"), ["不实信息", "造谣传谣", "补充"])
        with self.assertRaises(PreSubmitError):
            parse_report_chain("不实信息")
        with self.assertRaises(PreSubmitError):
            parse_report_chain("a/b/c/d")

    def test_mid_from_mblogid_matches_real_extra_data(self):
        # 5373252546337693 is the rid the real form carries for RuJDgqAIR.
        self.assertEqual(mid_from_mblogid("RuJDgqAIR"), "5373252546337693")
        self.assertEqual(mid_from_mblogid("QxoVAjFt3"), "5279606504687637")
        self.assertIsNone(mid_from_mblogid(""))
        self.assertIsNone(mid_from_mblogid("bad-id!"))

    def test_author_uid_of_only_accepts_post_urls(self):
        self.assertEqual(author_uid_of("https://weibo.com/5890077522/RuJDgqAIR"), "5890077522")
        self.assertIsNone(author_uid_of("https://weibo.com/detail/RuJDgqAIR"))
        self.assertIsNone(author_uid_of("http://evil.com/5890077522/RuJDgqAIR"))

    def test_status_id_of_uses_canonical_target(self):
        self.assertEqual(status_id_of("https://weibo.com/5890077522/RuJDgqAIR"), "RuJDgqAIR")
        with self.assertRaises(PreSubmitError):
            status_id_of("https://example.com/not-weibo")


class NoticeReadFailureTest(unittest.TestCase):
    """A notice probe that could not read the page leaves a trace."""

    class FailingPage:
        async def evaluate(self, script):
            raise PlaywrightError("Execution context was destroyed")

    class WorkingPage:
        async def evaluate(self, script):
            return ["正文引用了一句拒绝文案"]

    def adapter(self):
        # The constructor only validates the URL: no browser is started.
        return WeiboAdapter(base_url="http://127.0.0.1:9")

    def test_a_failed_notice_read_is_recorded(self):
        adapter = self.adapter()
        self.assertEqual(asyncio.run(adapter._notice_texts(self.FailingPage())), [])
        self.assertIn("Execution context was destroyed", adapter.notice_error)

    def test_a_successful_notice_read_clears_the_error(self):
        adapter = self.adapter()
        adapter.notice_error = "stale failure"
        texts = asyncio.run(adapter._notice_texts(self.WorkingPage()))
        self.assertEqual(texts, ["正文引用了一句拒绝文案"])
        self.assertEqual(adapter.notice_error, "")


if __name__ == "__main__":
    unittest.main()