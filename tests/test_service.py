import asyncio
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from weibo_report.core import (
    DailyLimitReached,
    InvalidTransition,
    MaterialError,
    NoConfirmedTask,
    PreSubmitError,
    QueuePaused,
    RepeatUnlockError,
    ReportService,
    SQLiteStore,
    SubmissionResult,
    canonicalize,
)


class FakeClock:
    def __init__(self):
        self.value = datetime(2026, 11, 26, 8, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


class FakeSubmitter:
    def __init__(self, outcomes):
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


class ReportServiceTest(unittest.TestCase):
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

    def make_service(self, outcomes=(), interval=60, daily_limit=100):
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
            interval_seconds=interval,
            daily_limit=daily_limit,
        )
        store.set_paused(False)
        return service, store, submitter

    def make_service_with_store(self, store):
        submitter = FakeSubmitter([])
        service = ReportService(
            store,
            submitter,
            artifact_dir=self.root / "artifacts",
            clock=self.clock,
            sleep=self.fake_sleep,
        )
        return service, store, submitter

    def confirmed_task(self, service, mid="AbC123"):
        task = service.import_urls([f"https://weibo.com/123/{mid}"])[0]
        service.update_material(
            task.id,
            report_type="不实信息",
            explanation="固定 fixture 说明",
            evidence="本地证据说明",
        )
        task = service.store.get_task(task.id)
        service.confirm(task.id, expected_material_hash=task.material_hash)
        return service.store.get_task(task.id)

    def test_canonicalize_uses_stable_id_and_preserves_original_url(self):
        first = canonicalize("https://weibo.com/123/AbC123?from=feed#comment")
        second = canonicalize("https://m.weibo.cn/status/AbC123")
        self.assertIsNotNone(first)
        self.assertEqual(first.stable_id, "weibo:AbC123")
        self.assertEqual(first.canonical_url, "https://weibo.com/detail/AbC123")
        self.assertEqual(second.stable_id, first.stable_id)

        service, store, _ = self.make_service()
        imported = service.import_urls([
            "https://weibo.com/123/AbC123?from=feed#comment",
            "https://m.weibo.cn/status/AbC123",
        ])
        self.assertEqual(len(imported), 1)
        self.assertEqual(
            imported[0].original_url,
            "https://weibo.com/123/AbC123?from=feed#comment",
        )
        self.assertEqual(len(store.list_tasks()), 1)

    def test_unrecognized_target_cannot_be_confirmed(self):
        invalid = [
            "https://example.com/123/AbC123",
            "https://weibo.com.evil.test/123/AbC123",
            "https://weibo.com/123/not-a-valid-id!",
            "not a url",
        ]
        for url in invalid:
            with self.subTest(url=url):
                self.assertIsNone(canonicalize(url))

        service, _, submitter = self.make_service()
        task = service.import_urls(["https://example.com/123/AbC123"])[0]
        service.update_material(
            task.id, report_type="不实信息", explanation="说明", evidence="证据"
        )
        task = service.store.get_task(task.id)
        with self.assertRaises(MaterialError):
            service.confirm(task.id, expected_material_hash=task.material_hash)
        self.assertEqual(service.store.get_task(task.id).state, "pending_review")
        self.assertEqual(submitter.calls, 0)

    def test_repeat_requires_unlock_new_evidence_link_and_reconfirmation(self):
        service, store, submitter = self.make_service([
            SubmissionResult("submitted", receipt_id="FAKE-OLD")
        ])
        old = self.confirmed_task(service)
        self.assertEqual(self.run_coro(service.execute_current(old.id)).state, "submitted")
        self.assertEqual(service.import_urls([old.original_url])[0].id, old.id)

        with self.assertRaises(RepeatUnlockError):
            service.unlock_repeat(
                old.id,
                report_type=old.report_type,
                explanation=old.explanation,
                evidence="新证据",
                reason="人工复核后再次举报",
                approved=False,
            )
        with self.assertRaises(RepeatUnlockError):
            service.unlock_repeat(
                old.id,
                report_type=old.report_type,
                explanation=old.explanation,
                evidence="  ",
                reason="人工复核后再次举报",
                approved=True,
            )

        new = service.unlock_repeat(
            old.id,
            report_type=old.report_type,
            explanation=old.explanation,
            evidence="新的本地截图",
            reason="人工复核后再次举报",
            approved=True,
        )
        self.assertEqual(new.previous_task_id, old.id)
        self.assertEqual(new.state, "pending_review")
        with self.assertRaises(InvalidTransition):
            self.run_coro(service.execute_current(new.id))
        self.assertEqual(submitter.calls, 1)
        new = store.get_task(new.id)
        service.confirm(new.id, expected_material_hash=new.material_hash)
        self.assertEqual(store.get_task(new.id).state, "confirmed")

    def test_invalid_state_transition_is_rejected(self):
        service, store, _ = self.make_service()
        task = service.import_urls(["https://weibo.com/123/AbC123"])[0]
        with self.assertRaises(InvalidTransition):
            store.transition(task.id, "pending_review", "submitting")
        service.update_material(
            task.id, report_type="类型", explanation="说明", evidence="证据"
        )
        task = store.get_task(task.id)
        service.confirm(task.id, expected_material_hash=task.material_hash)
        store.transition(task.id, "confirmed", "submitting")
        with self.assertRaises(InvalidTransition):
            store.transition(task.id, "confirmed", "submitting")
        self.assertEqual(store.get_task(task.id).state, "submitting")

    def test_pre_submit_network_failure_is_retried_once(self):
        service, store, submitter = self.make_service([
            PreSubmitError("navigation failed"),
            SubmissionResult("submitted", receipt_id="FAKE-RETRY"),
        ])
        task = self.confirmed_task(service)
        result = self.run_coro(service.execute_current(task.id))
        self.assertEqual(result.state, "submitted")
        self.assertEqual(result.receipt_id, "FAKE-RETRY")
        self.assertEqual(submitter.calls, 2)
        self.assertEqual(submitter.clicks, 1)

    def test_second_pre_submit_failure_becomes_failed_without_extra_retry(self):
        service, store, submitter = self.make_service([
            PreSubmitError("first"),
            PreSubmitError("second"),
            SubmissionResult("submitted", receipt_id="MUST-NOT-HAPPEN"),
        ])
        task = self.confirmed_task(service)
        result = self.run_coro(service.execute_current(task.id))
        self.assertEqual(result.state, "failed")
        self.assertEqual(result.error_code, "pre_submit_error")
        self.assertEqual(submitter.calls, 2)
        self.assertEqual(submitter.clicks, 0)
        with self.assertRaises(InvalidTransition):
            self.run_coro(service.execute_current(task.id))
        self.assertEqual(submitter.calls, 2)

    def test_no_receipt_becomes_unknown_and_never_replays(self):
        service, store, submitter = self.make_service([
            SubmissionResult("unknown", error_code="no_receipt"),
            SubmissionResult("submitted", receipt_id="MUST-NOT-HAPPEN"),
        ])
        task = self.confirmed_task(service)
        result = self.run_coro(service.execute_current(task.id))
        self.assertEqual(result.state, "unknown")
        self.assertEqual(result.error_code, "no_receipt")
        self.assertEqual(submitter.clicks, 1)
        with self.assertRaises(InvalidTransition):
            self.run_coro(service.execute_current(task.id))
        self.assertEqual(submitter.calls, 1)

    def test_restart_recovers_submitting_to_unknown_and_pauses_queue(self):
        service, store, submitter = self.make_service()
        interrupted = self.confirmed_task(service, "AbC123")
        other = self.confirmed_task(service, "XyZ789")
        store.transition(interrupted.id, "confirmed", "submitting")

        restarted_store = SQLiteStore(
            self.root / "report.sqlite3", clock=lambda: self.clock().isoformat()
        )
        restarted, _, restarted_submitter = self.make_service_with_store(restarted_store)
        recovered = restarted_store.get_task(interrupted.id)
        self.assertEqual(recovered.state, "unknown")
        self.assertTrue(restarted_store.queue_paused())
        self.assertEqual(restarted_store.get_task(other.id).state, "confirmed")
        with self.assertRaises(QueuePaused):
            self.run_coro(restarted.execute_current(other.id))
        self.assertEqual(restarted_submitter.calls, 0)

    def test_daily_success_limit_stops_queue(self):
        service, store, submitter = self.make_service([
            SubmissionResult("submitted", receipt_id="FAKE-ONE"),
            SubmissionResult("submitted", receipt_id="MUST-NOT-HAPPEN"),
        ], daily_limit=1)
        first = self.confirmed_task(service, "AbC123")
        second = self.confirmed_task(service, "XyZ789")
        self.run_coro(service.execute_current(first.id))
        self.assertTrue(store.queue_paused())
        with self.assertRaises(DailyLimitReached):
            self.run_coro(service.execute_current(second.id))
        self.assertTrue(store.queue_paused())
        self.assertEqual(store.get_task(second.id).state, "confirmed")
        self.assertEqual(submitter.calls, 1)

    def test_submit_interval_uses_injected_clock_and_sleep(self):
        service, _, submitter = self.make_service([
            SubmissionResult("submitted", receipt_id="FAKE-ONE"),
            SubmissionResult("submitted", receipt_id="FAKE-TWO"),
        ])
        first = self.confirmed_task(service, "AbC123")
        second = self.confirmed_task(service, "XyZ789")
        self.run_coro(service.execute_current(first.id))
        self.clock.advance(10)
        self.run_coro(service.execute_current(second.id))
        self.assertEqual(self.sleeps, [50])
        self.assertEqual(submitter.clicks, 2)

    def test_captcha_and_selector_drift_pause_queue(self):
        for error_code in ("captcha", "selector_drift"):
            with self.subTest(error_code=error_code):
                temp = tempfile.TemporaryDirectory()
                old_root = self.root
                self.root = Path(temp.name)
                try:
                    service, store, submitter = self.make_service([
                        SubmissionResult("failed", error_code=error_code, pause=True)
                    ])
                    task = self.confirmed_task(service)
                    result = self.run_coro(service.execute_current(task.id))
                    self.assertEqual(result.state, "failed")
                    self.assertEqual(result.error_code, error_code)
                    self.assertTrue(store.queue_paused())
                    self.assertEqual(submitter.clicks, 0)
                finally:
                    self.root = old_root
                    temp.cleanup()

    @staticmethod
    def run_coro(coro):
        return asyncio.run(coro)



class ImageEvidenceGateTest(unittest.TestCase):
    """A report type that needs an uploaded image cannot confirm on a link."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = SQLiteStore(self.root / "report.sqlite3")
        self.store.set_paused(False)
        self.service = ReportService(
            self.store,
            FakeSubmitter([]),
            artifact_dir=self.root / "artifacts",
        )

    def tearDown(self):
        self.temp.cleanup()

    def queued(self, report_type, evidence):
        task = self.service.import_urls(["https://weibo.com/123/AbC123"])[0]
        self.service.update_material(
            task.id,
            report_type=report_type,
            explanation="说明",
            evidence=evidence,
        )
        return self.store.get_task(task.id)

    def test_a_link_evidence_type_is_ready_with_a_link(self):
        self.service.image_evidence_types = frozenset({"色情低俗/低俗信息"})
        task = self.queued("不实信息/造谣传谣", "https://weibo.com/123/AbC123")
        self.assertIsNone(self.service.material_problem(task))

    def test_an_image_evidence_type_is_blocked_on_a_link(self):
        self.service.image_evidence_types = frozenset({"色情低俗/低俗信息"})
        task = self.queued("色情低俗/低俗信息", "https://weibo.com/123/AbC123")
        self.assertEqual(self.service.material_problem(task), "image_evidence_required")
        with self.assertRaises(MaterialError):
            self.service.confirm(task.id, expected_material_hash=task.material_hash)
        self.assertEqual(self.store.get_task(task.id).state, "pending_review")

    def test_an_image_evidence_type_accepts_a_real_file(self):
        self.service.image_evidence_types = frozenset({"色情低俗/低俗信息"})
        image = self.root / "shot.png"
        image.write_bytes(b"local fixture image")
        task = self.queued("色情低俗/低俗信息", str(image))
        self.assertIsNone(self.service.material_problem(task))
        confirmed = self.service.confirm(task.id, expected_material_hash=task.material_hash)
        self.assertEqual(confirmed.state, "confirmed")

    def test_a_file_that_is_not_an_image_is_not_image_evidence(self):
        self.service.image_evidence_types = frozenset({"色情低俗/低俗信息"})
        other = self.root / "notes.txt"
        other.write_text("not a picture", encoding="utf-8")
        task = self.queued("色情低俗/低俗信息", str(other))
        self.assertEqual(self.service.material_problem(task), "image_evidence_required")

    def test_a_missing_image_path_is_not_evidence(self):
        self.service.image_evidence_types = frozenset({"色情低俗/低俗信息"})
        task = self.queued("色情低俗/低俗信息", str(self.root / "gone.png"))
        self.assertEqual(self.service.material_problem(task), "image_evidence_required")

    def test_the_store_refuses_the_same_task_without_the_service(self):
        """A script that talks to the store directly runs the gate too."""
        self.service.image_evidence_types = frozenset({"色情低俗/低俗信息"})
        task = self.queued("色情低俗/低俗信息", "https://weibo.com/123/AbC123")
        with self.assertRaises(MaterialError):
            self.store.confirm(task.id, expected_material_hash=task.material_hash)
        self.assertEqual(self.store.get_task(task.id).state, "pending_review")

    def test_incomplete_material_is_still_reported_first(self):
        self.service.image_evidence_types = frozenset({"色情低俗/低俗信息"})
        task = self.queued("色情低俗/低俗信息", "")
        self.assertEqual(self.service.material_problem(task), "material_incomplete")


if __name__ == "__main__":
    unittest.main()
