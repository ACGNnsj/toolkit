import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from weibo_report.app import SessionOwner
from weibo_report.core import DomainError, ReportService, SQLiteStore


class FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    async def fill(self, _):
        return None

    async def count(self):
        return 1 if self.selector in {"#submit-report", "#receipt"} else 0

    async def is_visible(self):
        return self.selector != "#submit-report" or self.page.submit_visible

    async def is_enabled(self):
        return self.page.submit_enabled

    async def click(self, **_):
        if (
            isinstance(self.page.click_error, PlaywrightTimeoutError)
            and not self.page.timeout_after_dom
        ):
            raise self.page.click_error
        self.page.dom_clicks += 1
        if self.page.click_error:
            raise self.page.click_error

    async def wait_for(self, **_):
        return None

    async def inner_text(self):
        return "FAKE-FAULT-001"


class FakePage:
    def __init__(self, click_error=None, screenshot_error=False, timeout_after_dom=False):
        self.click_error = click_error
        self.screenshot_error = screenshot_error
        self.timeout_after_dom = timeout_after_dom
        self.submit_visible = True
        self.submit_enabled = True
        self.dom_clicks = 0

    def locator(self, selector):
        return FakeLocator(self, selector)

    async def goto(self, *_, **__):
        return None

    async def screenshot(self, path, **_):
        if self.screenshot_error:
            raise PlaywrightError("screenshot failed")
        Path(path).write_bytes(b"local fixture image")


class SessionOwnerFaultTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.owner = SessionOwner(
            "http://127.0.0.1:8000", self.root / "profile", headless=True
        )
        self.store = SQLiteStore(self.root / "report.sqlite3")
        self.service = ReportService(
            self.store, self.owner, artifact_dir=self.root / "artifacts", interval_seconds=0
        )
        self.store.set_paused(False)
        task = self.service.import_urls(
            ["https://weibo.com/123/AbC123?fixture=success"]
        )[0]
        saved = self.service.update_material(
            task.id, report_type="不实信息", explanation="固定说明", evidence="固定证据"
        )
        self.task = self.service.confirm(
            saved.id, expected_material_hash=saved.material_hash
        )

    def tearDown(self):
        self.temp.cleanup()

    async def test_click_error_after_dom_dispatch_is_unknown_and_never_replayed(self):
        page = FakePage(click_error=PlaywrightError("Target closed after DOM click"))
        self.owner._ensure_page = AsyncMock(return_value=page)

        result = await self.service.execute_current(self.task.id)

        self.assertEqual(result.state, "unknown")
        self.assertEqual(result.error_code, "post_submit_error")
        self.assertEqual(page.dom_clicks, 1)
        self.assertEqual(self.owner.call_count, 1)
        self.assertEqual(self.owner.click_count, 1)
        self.assertIsNotNone(self.store.last_submit_at())

    async def test_browser_start_error_finishes_failed_after_one_retry(self):
        self.owner._ensure_page = AsyncMock(
            side_effect=PlaywrightError("browser launch failed")
        )

        result = await self.service.execute_current(self.task.id)

        self.assertEqual(result.state, "failed")
        self.assertEqual(result.error_code, "pre_submit_error")
        self.assertEqual(self.owner.call_count, 2)
        self.assertEqual(self.owner.click_count, 0)

    async def test_failed_browser_launch_stops_each_playwright_before_retry(self):
        runtimes = []

        class FailingChromium:
            async def launch_persistent_context(self, **_):
                raise PlaywrightError("browser launch failed")

        class FakePlaywright:
            def __init__(self):
                self.chromium = FailingChromium()
                self.stop_count = 0

            async def stop(self):
                self.stop_count += 1

        class FakeManager:
            async def start(self):
                runtime = FakePlaywright()
                runtimes.append(runtime)
                return runtime

        with patch("weibo_report.app.async_playwright", side_effect=lambda: FakeManager()):
            result = await self.service.execute_current(self.task.id)
        await self.owner.close()

        self.assertEqual(result.state, "failed")
        self.assertEqual(result.error_code, "pre_submit_error")
        self.assertEqual(self.owner.call_count, 2)
        self.assertEqual(len(runtimes), 2)
        self.assertEqual([runtime.stop_count for runtime in runtimes], [1, 1])

    async def test_click_timeout_before_observed_dispatch_is_unknown_and_never_replayed(self):
        page = FakePage(click_error=PlaywrightTimeoutError("click actionability timeout"))
        self.owner._ensure_page = AsyncMock(return_value=page)

        result = await self.service.execute_current(self.task.id)

        self.assertEqual(result.state, "unknown")
        self.assertEqual(result.error_code, "post_submit_error")
        self.assertEqual(self.owner.call_count, 1)
        self.assertEqual(page.dom_clicks, 0)

    async def test_click_timeout_after_dom_dispatch_requires_unknown_review(self):
        page = FakePage(
            click_error=PlaywrightTimeoutError("click timed out after DOM dispatch"),
            timeout_after_dom=True,
        )
        self.owner._ensure_page = AsyncMock(return_value=page)

        result = await self.service.execute_current(self.task.id)

        self.assertEqual(result.state, "unknown")
        self.assertEqual(result.error_code, "post_submit_error")
        self.assertEqual(page.dom_clicks, 1)
        self.assertEqual(self.owner.call_count, 1)
        with self.assertRaises(DomainError):
            self.service.unlock_repeat(
                self.task.id,
                report_type="不实信息",
                explanation="未经核对不得解锁",
                evidence="新的证据",
                reason="尝试绕过人工核对",
                approved=True,
            )
        self.assertEqual(len(self.store.list_tasks()), 1)

    async def test_disabled_submit_control_pauses_before_click(self):
        page = FakePage()
        page.submit_enabled = False
        self.owner._ensure_page = AsyncMock(return_value=page)

        result = await self.service.execute_current(self.task.id)

        self.assertEqual(result.state, "failed")
        self.assertEqual(result.error_code, "selector_drift")
        self.assertTrue(self.store.queue_paused())
        self.assertEqual(self.owner.call_count, 1)
        self.assertEqual(self.owner.click_count, 0)

    async def test_success_stores_relative_evidence_path(self):
        self.owner._ensure_page = AsyncMock(return_value=FakePage())

        result = await self.service.execute_current(self.task.id)

        self.assertEqual(result.state, "submitted")
        self.assertEqual(result.evidence_image, f"task-{self.task.id}-submitted.png")
        self.assertFalse(Path(result.evidence_image).is_absolute())

    async def test_missing_screenshot_keeps_receipt_and_exposes_missing_evidence(self):
        self.owner._ensure_page = AsyncMock(
            return_value=FakePage(screenshot_error=True)
        )

        result = await self.service.execute_current(self.task.id)

        self.assertEqual(result.state, "submitted")
        self.assertEqual(result.receipt_id, "FAKE-FAULT-001")
        self.assertIsNone(result.evidence_image)


if __name__ == "__main__":
    unittest.main()
