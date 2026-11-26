import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from playwright.sync_api import expect, sync_playwright

from app import SessionOwner, create_app
from core import ReportService, SQLiteStore


ROOT = Path(__file__).resolve().parents[1]
LOCAL_TMP = ROOT / ".artifacts" / "tmp"
LOCAL_TMP.mkdir(parents=True, exist_ok=True)
os.environ["TMP"] = str(LOCAL_TMP)
os.environ["TEMP"] = str(LOCAL_TMP)


def chromium_executable():
    configured = os.environ.get("PROTOTYPE_CHROMIUM_EXECUTABLE")
    if configured:
        return configured
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
    candidates = sorted(root.glob("chromium-*/chrome-win64/chrome.exe"), reverse=True)
    return str(candidates[0]) if candidates else None


class BrowserFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.executable = chromium_executable()
        cls.playwright = sync_playwright().start()
        kwargs = {"headless": True}
        if cls.executable:
            kwargs["executable_path"] = cls.executable
        cls.browser = cls.playwright.chromium.launch(**kwargs)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.server = None
        self.server_thread = None
        self.ui_context = self.browser.new_context(service_workers="block")
        self.ui_context.route("**/*", self.loopback_guard)
        self.page = self.ui_context.new_page()

    def tearDown(self):
        self.ui_context.close()
        if self.server is not None:
            self.server.should_exit = True
            self.server_thread.join(15)
            self.assertFalse(self.server_thread.is_alive(), "uvicorn did not stop")
        self.temp.cleanup()

    @staticmethod
    def loopback_guard(route):
        if (urlsplit(route.request.url).hostname or "") in {"127.0.0.1", "localhost", "::1"}:
            route.continue_()
        else:
            route.abort()

    @staticmethod
    def free_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def start_app(self):
        port = self.free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        self.owner = SessionOwner(
            fixture_base_url=self.base_url,
            profile_dir=self.root / "profile",
            headless=False,
            executable_path=self.executable,
            receipt_timeout_ms=1200,
        )
        self.store = SQLiteStore(self.root / "prototype.sqlite3")
        self.service = ReportService(
            self.store,
            self.owner,
            artifact_dir=self.root / "artifacts",
            interval_seconds=0,
        )
        app = create_app(self.service, self.owner)
        self.server = uvicorn.Server(uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
        ))
        self.server_thread = threading.Thread(target=self.server.run, daemon=True)
        self.server_thread.start()
        deadline = time.monotonic() + 15
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.server.started, "uvicorn did not start")

    def run_flow(self, scenario, mid="AbC123"):
        self.page.goto(self.base_url)
        self.page.locator("#url-input").fill(
            f"https://weibo.com/123/{mid}?fixture={scenario}"
        )
        self.page.locator("#import-button").click()
        card = self.page.locator(".task-card").first
        card.wait_for()
        task_id = card.get_attribute("data-task-id")
        self.page.locator(f"#report-type-{task_id}").fill("不实信息")
        self.page.locator(f"#explanation-{task_id}").fill("浏览器固定说明")
        self.page.locator(f"#evidence-{task_id}").fill("浏览器固定证据")
        self.page.locator(f"#save-{task_id}").click()
        expect(self.page.locator(f"#material-status-{task_id}")).to_have_text("已保存")
        self.page.locator(f"#confirm-run-{task_id}").click()
        return task_id

    def test_success_ui_closure_and_network_guard(self):
        self.start_app()
        task_id = self.run_flow("success")
        state = self.page.locator(f"#state-{task_id}")
        expect(state).to_have_text("submitted", timeout=15000)
        self.assertEqual(state.inner_text(), "submitted")
        self.assertEqual(self.page.locator(f"#receipt-{task_id}").inner_text(), "FAKE-001")
        task = self.store.get_task(int(task_id))
        self.assertEqual(task.state, "submitted")
        self.assertTrue(Path(task.evidence_image).is_file())
        self.assertTrue((self.root / "profile").exists())
        self.assertEqual(self.owner.click_count, 1)
        self.assertTrue(any("example.invalid" in url for url in self.owner.blocked_urls))

    def test_no_receipt_ui_closure_does_not_resubmit(self):
        self.start_app()
        task_id = self.run_flow("no-receipt")
        state = self.page.locator(f"#state-{task_id}")
        expect(state).to_have_text("unknown", timeout=15000)
        self.assertEqual(state.inner_text(), "unknown")
        task = self.store.get_task(int(task_id))
        self.assertEqual(task.error_code, "no_receipt")
        self.assertTrue(Path(task.evidence_image).is_file())
        self.assertEqual(self.owner.click_count, 1)
        request = urllib.request.Request(
            f"{self.base_url}/api/execute",
            data=json.dumps({"task_id": int(task_id)}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request)
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(self.owner.click_count, 1)

    def test_pre_submit_failure_is_retried_in_real_fixture(self):
        self.start_app()
        task_id = self.run_flow("pre-submit-failure")
        state = self.page.locator(f"#state-{task_id}")
        expect(state).to_have_text("submitted", timeout=15000)
        self.assertEqual(state.inner_text(), "submitted")
        self.assertEqual(self.owner.call_count, 2)
        self.assertEqual(self.owner.click_count, 1)

    def test_captcha_fixture_pauses_queue(self):
        self.start_app()
        task_id = self.run_flow("captcha")
        state = self.page.locator(f"#state-{task_id}")
        expect(state).to_have_text("failed", timeout=15000)
        self.assertEqual(state.inner_text(), "failed")
        self.assertEqual(self.store.get_task(int(task_id)).error_code, "captcha")
        self.assertTrue(self.store.queue_paused())
        self.assertEqual(self.owner.click_count, 0)

    def test_selector_drift_fixture_pauses_queue(self):
        self.start_app()
        task_id = self.run_flow("selector-drift")
        state = self.page.locator(f"#state-{task_id}")
        expect(state).to_have_text("failed", timeout=15000)
        self.assertEqual(state.inner_text(), "failed")
        self.assertEqual(self.store.get_task(int(task_id)).error_code, "selector_drift")
        self.assertTrue(self.store.queue_paused())
        self.assertEqual(self.owner.click_count, 0)


if __name__ == "__main__":
    unittest.main()
