import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _ports import free_port  # noqa: E402

from weibo_report.app import SessionOwner, create_app
from weibo_report.core import ReportService, SQLiteStore


def chromium_executable():
    configured = os.environ.get("WEIBO_CHROMIUM_EXECUTABLE")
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
        print(f"Chromium under test: {cls.browser.version}")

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

    def start_app(self):
        port = free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        self.owner = SessionOwner(
            fixture_base_url=self.base_url,
            profile_dir=self.root / "profile",
            headless=True,
            executable_path=self.executable,
            receipt_timeout_ms=1200,
        )
        self.store = SQLiteStore(self.root / "report.sqlite3")
        self.service = ReportService(
            self.store,
            self.owner,
            artifact_dir=self.root / "artifacts",
            interval_seconds=0,
        )
        self.store.set_paused(False)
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
        card = self.page.locator(".task-card").filter(
            has_text=f"https://weibo.com/123/{mid}?fixture={scenario}"
        )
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
        self.assertEqual(self.page.locator(f"#receipt-{task_id}").inner_text(), "FAKE-001")
        task = self.store.get_task(int(task_id))
        self.assertEqual(task.state, "submitted")
        self.assertFalse(Path(task.evidence_image).is_absolute())
        self.assertTrue((self.root / "artifacts" / task.evidence_image).is_file())
        self.assertTrue((self.root / "profile").exists())
        self.assertEqual(self.owner.click_count, 1)
        self.assertTrue(any("example.invalid" in url for url in self.owner.blocked_urls))
        with urllib.request.urlopen(f"{self.base_url}/api/evidence/{task_id}") as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(response.read().startswith(b"\x89PNG"))
        smoke = ROOT / "artifacts" / "p2-ui-success.png"
        smoke.parent.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(smoke), full_page=True)

    def test_dismiss_and_reopen_dismissed_in_ui(self):
        self.start_app()
        self.page.goto(self.base_url)
        self.page.locator("#url-input").fill("https://weibo.com/123/AbC123?fixture=success")
        self.page.locator("#import-button").click()
        card = self.page.locator(".task-card").filter(
            has_text="https://weibo.com/123/AbC123?fixture=success"
        )
        card.wait_for()
        task_id = card.get_attribute("data-task-id")
        self.page.locator(f"#dismiss-reason-{task_id}").fill("只是转发媒体新闻，无可投诉内容")
        self.page.locator(f"#dismiss-{task_id}").click()
        expect(self.page.locator(f"#state-{task_id}")).to_have_text("不举报")
        self.page.locator(f"#reopen-reason-{task_id}").fill("重新核对后恢复待审")
        self.page.locator(f"#reopen-dismissed-{task_id}").click()
        expect(self.page.locator(f"#state-{task_id}")).to_have_text("pending_review")

    def test_state_filter_and_batch_dismiss_work_on_the_visible_rows(self):
        self.start_app()
        # The batch asks for confirmation before touching a whole page of
        # tasks; Playwright dismisses dialogs by default, which would make
        # this test pass over a handler that never ran.
        self.page.on("dialog", lambda dialog: dialog.accept())
        self.page.goto(self.base_url)
        self.page.locator("#url-input").fill(
            "https://weibo.com/123/AbC111?fixture=success\n"
            "https://weibo.com/123/AbC222?fixture=success"
        )
        self.page.locator("#import-button").click()
        self.page.locator(".task-card").first.wait_for()
        # Hide terminal rows: a queue that keeps every finished task on screen
        # stops being readable long before it stops growing.
        self.page.locator("#hide-terminal").check()
        self.page.locator("#state-filter").select_option("pending_review")
        expect(self.page.locator(".task-card")).to_have_count(2)
        self.page.locator("#dismiss-batch-reason").fill("只是转发媒体新闻，无可投诉内容")
        self.page.locator("#dismiss-batch-button").click()
        expect(self.page.locator("#filter-status")).to_have_text(
            "已标记 2 条，跳过 0 条", timeout=15000
        )
        # Both left pending_review, so the pending filter now shows nothing.
        expect(self.page.locator(".task-card")).to_have_count(0)
        self.page.locator("#state-filter").select_option("dismissed")
        expect(self.page.locator(".task-card")).to_have_count(2)

    def test_archive_filter_folds_and_restores_finished_rows(self):
        self.start_app()
        # The batch asks for confirmation, like dismiss-batch does.
        self.page.on("dialog", lambda dialog: dialog.accept())
        task_id = self.run_flow("success")
        expect(self.page.locator(f"#state-{task_id}")).to_have_text("submitted", timeout=15000)
        # The default view hides archived rows, so archiving folds the card.
        self.page.locator(f"#archive-reason-{task_id}").fill("本轮已结清")
        self.page.locator(f"#archive-{task_id}").click()
        expect(self.page.locator(".task-card")).to_have_count(0)
        # The archived view still shows the row with its stamp, and the
        # same reason box brings it back to the active view.
        self.page.locator("#archive-filter").select_option("archived")
        expect(self.page.locator(".task-card")).to_have_count(1)
        expect(self.page.locator(f"#archived-at-{task_id}")).to_contain_text("已归档", timeout=15000)
        self.page.locator(f"#archive-reason-{task_id}").fill("需要复查回执")
        self.page.locator(f"#unarchive-{task_id}").click()
        self.page.locator("#archive-filter").select_option("active")
        expect(self.page.locator(".task-card")).to_have_count(1)
        expect(self.page.locator(f"#state-{task_id}")).to_have_text("submitted")

    def test_login_session_controls_disabled_in_fixture(self):
        self.start_app()
        self.page.goto(self.base_url)
        expect(self.page.locator("#login-session-switch-button")).to_be_disabled()
        expect(self.page.locator("#login-session-select")).to_contain_text("默认登录态", timeout=15000)
        state = self.page.evaluate("fetch('/api/state').then(r => r.json())")
        self.assertEqual(state["active_login_session"]["key"], "default")
        self.assertEqual(len(state["login_sessions"]), 1)

    def test_target_filter_narrows_cards_by_account(self):
        self.start_app()
        self.page.goto(self.base_url)
        # Manual rows live on the unregistered target; a collected row
        # for a real account carries that account as its target.
        self.store.import_collected(
            "https://weibo.com/5890077522/TgtAbc12",
            source_uid="5890077522",
            source_text="测试正文",
        )
        self.page.locator("#url-input").fill(
            "https://weibo.com/123/AbC123?fixture=success"
        )
        self.page.locator("#import-button").click()
        self.page.locator(".task-card").first.wait_for()
        expect(self.page.locator(".task-card")).to_have_count(2)
        options = self.page.locator("#target-filter option").all_inner_texts()
        self.assertTrue(any("5890077522" in text for text in options), options)
        target_value = None
        for value in self.page.locator("#target-filter option").evaluate_all(
            "els => els.map(el => el.value)"
        ):
            if value != "":
                target_value = value
                break
        self.assertIsNotNone(target_value)
        self.page.locator("#target-filter").select_option(target_value)
        expect(self.page.locator(".task-card")).to_have_count(1)
        self.page.locator("#target-filter").select_option("")
        expect(self.page.locator(".task-card")).to_have_count(2)

    def test_no_receipt_ui_closure_does_not_resubmit(self):
        self.start_app()
        task_id = self.run_flow("no-receipt")
        state = self.page.locator(f"#state-{task_id}")
        expect(state).to_have_text("unknown", timeout=15000)
        task = self.store.get_task(int(task_id))
        self.assertEqual(task.error_code, "no_receipt")
        self.assertFalse(Path(task.evidence_image).is_absolute())
        self.assertTrue((self.root / "artifacts" / task.evidence_image).is_file())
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
        expect(self.page.locator(f"#state-{task_id}")).to_have_text("submitted", timeout=15000)
        self.assertEqual(self.owner.call_count, 2)
        self.assertEqual(self.owner.click_count, 1)

    def test_pre_submit_failure_is_independent_for_each_task(self):
        self.start_app()
        first_id = self.run_flow("success")
        expect(self.page.locator(f"#state-{first_id}")).to_have_text("submitted")
        second_id = self.run_flow("pre-submit-failure", mid="Def456")
        expect(self.page.locator(f"#state-{second_id}")).to_have_text("submitted")
        self.assertEqual(self.owner.call_count, 3)
        self.assertEqual(self.owner.click_count, 2)

    def test_captcha_fixture_pauses_queue(self):
        self.start_app()
        task_id = self.run_flow("captcha")
        expect(self.page.locator(f"#state-{task_id}")).to_have_text("failed", timeout=15000)
        self.assertEqual(self.store.get_task(int(task_id)).error_code, "captcha")
        self.assertTrue(self.store.queue_paused())
        self.assertEqual(self.owner.click_count, 0)
        expect(self.page.locator("#paused")).to_have_text("是")

    def test_login_expired_fixture_pauses_queue(self):
        self.start_app()
        task_id = self.run_flow("login-expired")
        expect(self.page.locator(f"#state-{task_id}")).to_have_text("failed", timeout=15000)
        self.assertEqual(self.store.get_task(int(task_id)).error_code, "login_expired")
        self.assertTrue(self.store.queue_paused())
        self.assertEqual(self.owner.click_count, 0)

    def test_selector_drift_fixture_pauses_queue(self):
        self.start_app()
        task_id = self.run_flow("selector-drift")
        expect(self.page.locator(f"#state-{task_id}")).to_have_text("failed", timeout=15000)
        self.assertEqual(self.store.get_task(int(task_id)).error_code, "selector_drift")
        self.assertTrue(self.store.queue_paused())
        self.assertEqual(self.owner.click_count, 0)

    def test_no_tags_fixture_pauses_queue(self):
        self.start_app()
        task_id = self.run_flow("no-tags")
        expect(self.page.locator(f"#state-{task_id}")).to_have_text("failed", timeout=15000)
        self.assertEqual(self.store.get_task(int(task_id)).error_code, "selector_drift")
        self.assertTrue(self.store.queue_paused())
        self.assertEqual(self.owner.click_count, 0)

    def test_unclickable_control_pauses_queue(self):
        self.start_app()
        task_id = self.run_flow("unclickable")
        expect(self.page.locator(f"#state-{task_id}")).to_have_text("failed", timeout=15000)
        self.assertEqual(self.store.get_task(int(task_id)).error_code, "selector_drift")
        self.assertTrue(self.store.queue_paused())
        self.assertEqual(self.owner.click_count, 0)

    def test_unknown_review_unlock_and_explicit_reconfirmation(self):
        self.start_app()
        old_id = self.run_flow("no-receipt")
        expect(self.page.locator(f"#state-{old_id}")).to_have_text("unknown", timeout=15000)
        self.page.locator(f"#unknown-note-{old_id}").fill("人工查看本地记录，结果仍需复核")
        self.page.locator(f"#review-unknown-{old_id}").click()
        expect(self.page.locator(f"#unknown-reviewed-{old_id}")).to_have_text("已人工核对")

        self.page.locator(f"#unlock-evidence-{old_id}").fill("人工复核后的新证据")
        self.page.locator(f"#unlock-reason-{old_id}").fill("新证据需要重新确认")
        self.page.locator(f"#unlock-approved-{old_id}").check()
        self.page.locator(f"#unlock-{old_id}").click()
        new_card = self.page.locator(f'.task-card[data-previous-task-id="{old_id}"]')
        new_card.wait_for()
        new_id = new_card.get_attribute("data-task-id")
        expect(self.page.locator(f"#state-{new_id}")).to_have_text("pending_review")
        self.assertEqual(self.owner.click_count, 1)

        self.page.locator(f"#confirm-{new_id}").click()
        expect(self.page.locator(f"#state-{new_id}")).to_have_text("confirmed")
        self.assertEqual(self.owner.click_count, 1)

    def test_csv_import_and_pause_controls_in_ui(self):
        self.start_app()
        self.page.goto(self.base_url)
        self.page.locator("#url-input").fill(
            "note,url\n"
            "one,https://weibo.com/123/AbC123?fixture=success\n"
            "two,https://weibo.com/123/XyZ789?fixture=success\n"
            "duplicate,https://m.weibo.cn/status/AbC123"
        )
        self.page.locator("#import-button").click()
        expect(self.page.locator(".task-card")).to_have_count(2)
        self.page.locator("#pause-toggle").click()
        expect(self.page.locator("#paused")).to_have_text("是")
        self.page.locator("#pause-toggle").click()
        expect(self.page.locator("#paused")).to_have_text("否")

    def test_the_evidence_picker_uploads_and_saves_a_picture(self):
        """The browser never reveals a local path, so the picker uploads first."""
        self.start_app()
        self.service.image_evidence_types = frozenset({"色情低俗/低俗信息"})
        self.page.goto(self.base_url)
        self.page.locator("#url-input").fill("https://weibo.com/123/AbC123?fixture=success")
        self.page.locator("#import-button").click()
        card = self.page.locator(".task-card").filter(
            has_text="https://weibo.com/123/AbC123?fixture=success"
        )
        card.wait_for()
        task_id = card.get_attribute("data-task-id")
        self.page.locator(f"#report-type-{task_id}").fill("色情低俗/低俗信息")
        self.page.locator(f"#explanation-{task_id}").fill("浏览器固定说明")
        picture = self.root / "picked.png"
        picture.write_bytes(b"\x89PNG\r\n\x1a\n fixture")
        self.page.set_input_files(f"#evidence-file-{task_id}", str(picture))
        expect(self.page.locator(f"#evidence-{task_id}")).to_have_value(
            re.compile(r"evidence[\\/][0-9a-f]{32}\.png")
        )
        expect(self.page.locator(f"#material-status-{task_id}")).to_have_text("已保存")
        self.page.locator(f"#confirm-{task_id}").click()
        expect(self.page.locator(f"#state-{task_id}")).to_have_text("confirmed", timeout=15000)

    def test_redraft_fallback_filter_only_picks_the_fallen_back_tasks(self):
        with mock.patch.dict(os.environ, {
            "WEIBO_REPORT_DATA_DIR": str(self.root / "data"),
            "WEIBO_LLM_DISABLE": "1",
        }):
            self.start_app()

        for mid, notes in (
            ("FbA123", "模型拟定失败（http 429），已回退关键词规则"),
            ("NoB123", "模型判断该条不属于可投诉类型，请人工核对"),
            ("FbC123", "已回退关键词规则"),
        ):
            self.store.import_collected(
                "https://weibo.com/123/" + mid,
                source_text="随便一段正文，用于重新拟定",
                proposal_confidence="none",
                proposal_notes=notes,
            )

        self.page.on("dialog", lambda dialog: dialog.accept())
        self.page.goto(self.base_url)
        self.page.locator("#redraft-fallback-only").check()
        self.page.locator("#redraft-button").click()
        expect(self.page.locator("#redraft-status")).to_contain_text(
            "重拟 2 条", timeout=15000
        )



    def test_manual_review_picture_entry_and_batch_exclusion(self):
        self.start_app()
        evidence_dir = self.root / 'artifacts' / 'evidence'
        evidence_dir.mkdir(parents=True, exist_ok=True)
        picture = evidence_dir / 'collected-BrowserOcr1-1.jpg'
        picture.write_bytes(bytes([255, 216, 255, 224]) + b'x' * 20)
        manual = self.store.import_collected(
            'https://weibo.com/123/BrowserOcr1',
            report_type='诈骗信息/兼职诈骗',
            explanation='看图核对',
            evidence=str(picture),
            source_text='图片正文',
            proposal_confidence='low',
            proposal_notes='待看图：OCR 未通过双证门槛，请看图核对命中词',
        )
        normal = self.store.import_collected(
            'https://weibo.com/123/Nrm123',
            report_type='诈骗信息/兼职诈骗',
            explanation='文本命中',
            evidence='https://weibo.com/123/Nrm123',
            source_text='文本',
            proposal_confidence='high',
            proposal_notes='规则=cheap-job-scam；命中=刷单',
        )
        self.page.goto(self.base_url)
        link = self.page.locator(f'#collected-image-{manual.id}')
        expect(link).to_be_visible(timeout=15000)
        self.assertEqual(link.get_attribute('href'), f'/api/collected-image/{manual.id}')
        self.assertEqual(self.page.locator(f'#collected-image-{normal.id}').count(), 0)
        accept = self.page.locator(f'#evidence-file-{manual.id}').get_attribute('accept')
        self.assertIn('image/jpeg', accept)
        # Fixture mode serves the wider IMAGE_SUFFIXES gate; the picker follows it.
        self.assertIn('image/webp', accept)
        self.page.locator('#confirm-all-button').click()
        expect(self.page.locator(f'#state-{normal.id}')).to_have_text('confirmed', timeout=15000)
        expect(self.page.locator(f'#state-{manual.id}')).to_have_text('pending_review', timeout=15000)
        expect(self.page.locator('#queue-status')).to_contain_text('待看图', timeout=15000)


if __name__ == "__main__":
    unittest.main()
