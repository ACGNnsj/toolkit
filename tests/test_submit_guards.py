import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _ports import free_port as _free_port  # noqa: E402

from weibo_report.core import (
    DailyLimitReached,
    InvalidTransition,
    ReportService,
    SQLiteStore,
    SubmissionResult,
)


class FakeClock:
    def __init__(self, value=None):
        self.value = value or datetime(2026, 11, 26, 8, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


class FakeSubmitter:
    def __init__(self, outcomes=()):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.clicks = 0

    async def submit(self, task, artifact_dir, on_click):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome.outcome in {"submitted", "unknown"}:
            self.clicks += 1
            on_click()
        return outcome


class SubmitGuardTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.clock = FakeClock()
        self.sleeps = []

        async def fake_sleep(seconds):
            self.sleeps.append(seconds)
            self.clock.advance(seconds)

        self.fake_sleep = fake_sleep

    def tearDown(self):
        self.temp.cleanup()

    def make_service(self, outcomes=(), **kwargs):
        submitter = FakeSubmitter(outcomes)
        store = SQLiteStore(
            self.root / "report.sqlite3", clock=lambda: self.clock().isoformat()
        )
        service = ReportService(
            store,
            submitter,
            artifact_dir=self.root / "artifacts",
            clock=self.clock,
            sleep=self.fake_sleep,
            **kwargs,
        )
        store.set_paused(False)
        return service, store, submitter

    def confirmed_task(self, service, mid="AbC123"):
        task = service.import_urls([f"https://weibo.com/123/{mid}"])[0]
        service.update_material(
            task.id, report_type="不实信息", explanation="fixture", evidence="fixture evidence"
        )
        task = service.store.get_task(task.id)
        service.confirm(task.id, expected_material_hash=task.material_hash)
        return service.store.get_task(task.id)

    def test_attempt_audit_covers_retry_and_independent_click_boundary(self):
        from weibo_report.core import PreSubmitError

        service, store, _ = self.make_service([
            PreSubmitError("navigation failed"),
            SubmissionResult("submitted", receipt_id="FAKE-P3-001"),
        ])
        task = self.confirmed_task(service)
        self.assertEqual(asyncio.run(service.execute_current(task.id)).state, "submitted")

        attempts = store.list_attempts(task.id)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0]["attempt_no"], 1)
        self.assertIsNone(attempts[0]["clicked_at"])
        self.assertEqual(attempts[0]["outcome"], "failed")
        self.assertEqual(attempts[0]["error_code"], "pre_submit_error")
        self.assertIsNotNone(attempts[0]["finished_at"])
        self.assertEqual(attempts[1]["attempt_no"], 2)
        self.assertEqual(attempts[1]["outcome"], "submitted")
        self.assertIsNotNone(attempts[1]["clicked_at"])
        self.assertEqual(store.last_submit_at(), attempts[1]["clicked_at"])
        self.assertLess(attempts[1]["started_at"], attempts[1]["clicked_at"] + "1")

    def test_clicked_at_persistence_failure_means_zero_browser_clicks(self):
        class AuditSubmitter:
            def __init__(self):
                self.browser_clicks = 0

            async def submit(self, task, artifact_dir, on_click):
                on_click()
                self.browser_clicks += 1
                return SubmissionResult("submitted", receipt_id="MUST-NOT-HAPPEN")

        submitter = AuditSubmitter()
        store = SQLiteStore(self.root / "report.sqlite3")
        service = ReportService(store, submitter, self.root / "artifacts")
        store.set_paused(False)
        task = self.confirmed_task(service)
        with patch.object(
            store, "record_click", side_effect=sqlite3.OperationalError("injected audit failure")
        ):
            result = asyncio.run(service.execute_current(task.id))

        self.assertEqual(result.state, "failed")
        self.assertEqual(result.error_code, "click_audit_error")
        self.assertEqual(submitter.browser_clicks, 0)
        self.assertTrue(store.queue_paused())
        attempts = store.list_attempts(task.id)
        self.assertEqual(len(attempts), 1)
        self.assertIsNone(attempts[0]["clicked_at"])

    def test_click_and_receipt_across_local_midnight_use_their_own_dates(self):
        plus_eight = timezone(timedelta(hours=8))
        self.clock.value = datetime(2026, 11, 26, 15, 59, tzinfo=timezone.utc)

        class CrossMidnightSubmitter(FakeSubmitter):
            async def submit(self, task, artifact_dir, on_click):
                self.calls += 1
                self.clicks += 1
                on_click()
                return self.advance_receipt()

            def advance_receipt(self):
                raise NotImplementedError

        submitter = CrossMidnightSubmitter()
        store = SQLiteStore(self.root / "report.sqlite3", clock=lambda: self.clock().isoformat())
        service = ReportService(
            store,
            submitter,
            self.root / "artifacts",
            clock=self.clock,
            sleep=self.fake_sleep,
            daily_limit=1,
            local_timezone=plus_eight,
        )
        store.set_paused(False)
        submitter.advance_receipt = lambda: SubmissionResult("submitted", receipt_id="FAKE-DAY-1")
        first = self.confirmed_task(service, "AbC123")
        second = self.confirmed_task(service, "XyZ789")

        original_advance = submitter.advance_receipt
        def first_receipt():
            self.clock.advance(120)
            return original_advance()
        submitter.advance_receipt = first_receipt
        first_result = asyncio.run(service.execute_current(first.id))
        first_attempt = store.list_attempts(first.id)[0]
        self.assertEqual(first_result.submitted_at, "2026-11-26T16:01:00+00:00")
        self.assertEqual(store.last_submit_at(), first_attempt["clicked_at"])
        self.assertEqual(first_attempt["clicked_at"], "2026-11-26T15:59:00+00:00")

        receipt_start, receipt_end = service._local_day_bounds(self.clock())
        self.assertEqual(store.successful_between(receipt_start, receipt_end), 1)
        self.assertTrue(store.queue_paused())
        with self.assertRaises(DailyLimitReached):
            asyncio.run(service.execute_current(second.id))
        self.assertEqual(store.get_task(second.id).state, "confirmed")
        self.assertEqual(submitter.clicks, 1)

        self.clock.advance(24 * 60 * 60)
        store.set_paused(False)
        submitter.advance_receipt = lambda: SubmissionResult("submitted", receipt_id="FAKE-DAY-2")
        second_result = asyncio.run(service.execute_current(second.id))
        self.assertEqual(second_result.state, "submitted")
        self.assertEqual(submitter.clicks, 2)

    def test_pre_submit_error_after_click_boundary_is_unknown_and_never_retried(self):
        from weibo_report.core import PreSubmitError

        class MisclassifiedSubmitter:
            def __init__(self):
                self.calls = 0
                self.clicks = 0

            async def submit(self, task, artifact_dir, on_click):
                self.calls += 1
                on_click()
                self.clicks += 1
                raise PreSubmitError("error type must not override the click boundary")

        submitter = MisclassifiedSubmitter()
        store = SQLiteStore(self.root / "report.sqlite3")
        service = ReportService(store, submitter, self.root / "artifacts")
        store.set_paused(False)
        task = self.confirmed_task(service)

        result = asyncio.run(service.execute_current(task.id))

        self.assertEqual(result.state, "unknown")
        self.assertEqual(result.error_code, "post_submit_error")
        self.assertEqual(submitter.calls, 1)
        self.assertEqual(submitter.clicks, 1)
        attempts = store.list_attempts(task.id)
        self.assertEqual(len(attempts), 1)
        self.assertIsNotNone(attempts[0]["clicked_at"])
        self.assertEqual(attempts[0]["outcome"], "unknown")
        with self.assertRaises(InvalidTransition):
            asyncio.run(service.execute_current(task.id))
        self.assertEqual(submitter.calls, 1)

    def test_all_exception_types_after_click_boundary_are_unknown(self):
        for error in (RuntimeError("disconnect"), sqlite3.OperationalError("late write")):
            with self.subTest(error_type=type(error).__name__):
                class FailingSubmitter:
                    def __init__(self):
                        self.calls = 0

                    async def submit(self, task, artifact_dir, on_click):
                        self.calls += 1
                        on_click()
                        raise error

                root = self.root / type(error).__name__
                submitter = FailingSubmitter()
                store = SQLiteStore(root / "report.sqlite3")
                service = ReportService(store, submitter, root / "artifacts")
                store.set_paused(False)
                task = self.confirmed_task(service)

                result = asyncio.run(service.execute_current(task.id))

                self.assertEqual(result.state, "unknown")
                self.assertEqual(result.error_code, "post_submit_error")
                self.assertEqual(submitter.calls, 1)
                attempts = store.list_attempts(task.id)
                self.assertEqual(len(attempts), 1)
                self.assertIsNotNone(attempts[0]["clicked_at"])
                self.assertEqual(attempts[0]["outcome"], "unknown")

    def test_unexpected_pre_click_error_fails_closed_without_retry(self):
        class FailingSubmitter:
            def __init__(self):
                self.calls = 0

            async def submit(self, task, artifact_dir, on_click):
                self.calls += 1
                raise RuntimeError("unexpected before click")

        submitter = FailingSubmitter()
        store = SQLiteStore(self.root / "report.sqlite3")
        service = ReportService(store, submitter, self.root / "artifacts")
        store.set_paused(False)
        task = self.confirmed_task(service)

        result = asyncio.run(service.execute_current(task.id))

        self.assertEqual(result.state, "failed")
        self.assertEqual(result.error_code, "unexpected_error")
        self.assertTrue(store.queue_paused())
        self.assertEqual(submitter.calls, 1)
        attempts = store.list_attempts(task.id)
        self.assertEqual(len(attempts), 1)
        self.assertIsNone(attempts[0]["clicked_at"])
        self.assertEqual(attempts[0]["outcome"], "failed")

    def test_attempt_creation_failure_pauses_without_calling_submitter(self):
        service, store, submitter = self.make_service([
            SubmissionResult("submitted", receipt_id="MUST-NOT-HAPPEN")
        ])
        task = self.confirmed_task(service)
        with patch.object(
            store, "begin_attempt", side_effect=sqlite3.OperationalError("attempt insert failed")
        ):
            result = asyncio.run(service.execute_current(task.id))

        self.assertEqual(result.state, "failed")
        self.assertEqual(result.error_code, "click_audit_error")
        self.assertEqual(submitter.calls, 0)
        self.assertEqual(submitter.clicks, 0)
        self.assertTrue(store.queue_paused())

    def test_recovery_preserves_finished_attempts_and_marks_only_unfinished_unknown(self):
        store = SQLiteStore(self.root / "report.sqlite3")
        service = ReportService(store, FakeSubmitter(), self.root / "artifacts")
        store.set_paused(False)
        task = self.confirmed_task(service)
        store.transition(task.id, "confirmed", "submitting")
        finished_id = store.begin_attempt(task.id)
        store.finish_attempt(
            finished_id, SubmissionResult("failed", error_code="pre_submit_error")
        )
        unfinished_id = store.begin_attempt(task.id)

        store.recover()

        attempts = store.list_attempts(task.id)
        self.assertEqual(attempts[0]["outcome"], "failed")
        self.assertEqual(attempts[0]["error_code"], "pre_submit_error")
        self.assertEqual(attempts[1]["outcome"], "unknown")
        self.assertEqual(attempts[1]["error_code"], "interrupted")
        self.assertIsNotNone(attempts[1]["finished_at"])

    def test_force_kill_after_click_recovers_unknown_without_replay(self):
        db_path = self.root / "crash.sqlite3"
        marker = self.root / "clicked.marker"
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "tests" / "crash_worker.py"), str(db_path), str(marker)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            deadline = time.monotonic() + 15
            while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists(), "worker did not persist the click boundary")
            process.kill()
            process.communicate(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)

        store = SQLiteStore(db_path)
        submitter = FakeSubmitter([])
        restarted = ReportService(store, submitter, self.root / "artifacts")
        task = store.list_tasks()[0]
        self.assertEqual(task.state, "unknown")
        self.assertEqual(task.error_code, "interrupted")
        self.assertTrue(store.queue_paused())
        self.assertEqual(submitter.calls, 0)
        attempts = store.list_attempts(task.id)
        self.assertEqual(len(attempts), 1)
        self.assertIsNotNone(attempts[0]["clicked_at"])
        self.assertEqual(attempts[0]["outcome"], "unknown")
        self.assertEqual(attempts[0]["error_code"], "interrupted")
        self.assertIsNotNone(store.last_submit_at())

    def test_second_process_exits_before_creating_data_or_browser_profile(self):
        from weibo_report.__main__ import DEFAULT_HOST

        def free_port():
            return _free_port(DEFAULT_HOST)

        first_data = self.root / "first-data"
        second_data = self.root / "second-data"
        first_port = free_port()
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "src")
        env["WEIBO_REPORT_DATA_DIR"] = str(first_data)
        env["WEIBO_FIXTURE_BASE_URL"] = f"http://{DEFAULT_HOST}:{first_port}"
        env["WEIBO_HEADLESS"] = "1"
        env["WEIBO_PORT"] = str(first_port)
        env["PYTHONIOENCODING"] = "utf-8"
        first = subprocess.Popen(
            [sys.executable, "-m", "weibo_report"],
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        second = None
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(
                        f"http://{DEFAULT_HOST}:{first_port}/api/health", timeout=0.5
                    ) as response:
                        if response.status == 200:
                            break
                except OSError:
                    if first.poll() is not None:
                        self.fail("first process exited before becoming healthy")
                    time.sleep(0.1)
            else:
                self.fail("first process did not become healthy")

            second_env = env.copy()
            second_env["WEIBO_REPORT_DATA_DIR"] = str(second_data)
            second_env["WEIBO_PORT"] = str(free_port())
            second = subprocess.Popen(
                [sys.executable, "-m", "weibo_report"],
                cwd=ROOT,
                env=second_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                _, stderr = second.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                second.kill()
                second.communicate(timeout=10)
                self.fail("second process started instead of rejecting the existing instance")
            self.assertNotEqual(second.returncode, 0)
            self.assertIn("另一个实例", stderr)
            self.assertFalse(second_data.exists(), "second process created runtime side effects")
        finally:
            if second is not None and second.poll() is None:
                second.kill()
                second.communicate(timeout=10)
            if first.poll() is None:
                first.terminate()
            first.communicate(timeout=10)

    def test_sensitive_error_text_is_redacted(self):
        from weibo_report.app import redact_sensitive

        raw = (
            "Cookie: session=SECRET-COOKIE\n"
            "Authorization: Bearer SECRET-TOKEN\n"
            "password=SECRET-PASSWORD"
        )
        cleaned = redact_sensitive(raw)
        for secret in ("SECRET-COOKIE", "SECRET-TOKEN", "SECRET-PASSWORD"):
            self.assertNotIn(secret, cleaned)
        self.assertIn("[REDACTED]", cleaned)


if __name__ == "__main__":
    unittest.main()
