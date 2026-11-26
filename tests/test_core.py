import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from weibo_report.core import (
    InvalidTransition,
    MaterialError,
    RepeatUnlockError,
    SQLiteStore,
    canonicalize,
)


class CanonicalizeTest(unittest.TestCase):
    def test_supported_url_forms_share_one_stable_identity(self):
        urls = [
            "https://weibo.com/1234567890/AbC123xyz?from=share",
            "https://www.weibo.com/1234567890/AbC123xyz#comment",
            "https://weibo.com/detail/AbC123xyz?spm=tracking",
            "https://m.weibo.cn/status/AbC123xyz?jumpfrom=share",
            "https://m.weibo.cn/detail/AbC123xyz/",
        ]

        for url in urls:
            with self.subTest(url=url):
                target = canonicalize(url)
                self.assertIsNotNone(target)
                self.assertEqual(target.stable_id, "weibo:AbC123xyz")
                self.assertEqual(
                    target.canonical_url,
                    "https://weibo.com/detail/AbC123xyz",
                )

    def test_rejects_urls_without_a_reliable_weibo_status_id(self):
        urls = [
            "",
            "not a URL",
            "ftp://weibo.com/detail/AbC123xyz",
            "https://weibo.com/1234567890",
            "https://weibo.com/u/1234567890",
            "https://weibo.com/detail/short",
            "https://m.weibo.cn/profile/AbC123xyz",
            "https://example.com/detail/AbC123xyz",
            "https://weibo.com.evil.example/detail/AbC123xyz",
        ]

        for url in urls:
            with self.subTest(url=url):
                self.assertIsNone(canonicalize(url))


class StoreTestMixin:
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "reports.sqlite3"
        self.store = SQLiteStore(self.db_path)
        self.unique_sequence = 0

    def tearDown(self):
        self.temp_dir.cleanup()

    def import_task(self, url="https://weibo.com/1234567890/AbC123xyz?from=share"):
        return self.store.import_task(
            url,
            report_type="spam",
            explanation="initial explanation",
            evidence="evidence-1",
        )

    def test_migration_is_idempotent_and_reopen_preserves_data(self):
        task = self.import_task()
        self.store.migrate()
        self.store.migrate()
        reopened = SQLiteStore(self.db_path)

        self.assertEqual(reopened.get_task(task.id).original_url, task.original_url)
        with closing(sqlite3.connect(self.db_path)) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertTrue(
                {
                    "schema_migrations",
                    "tasks",
                    "submission_attempts",
                    "queue",
                    "task_events",
                }.issubset(tables)
            )
            self.assertEqual(
                conn.execute("SELECT version FROM schema_migrations").fetchall(),
                [(1,)],
            )
            self.assertEqual(
                conn.execute("SELECT paused FROM queue WHERE id = 1").fetchone(),
                (0,),
            )
            attempt_columns = {
                row[1]
                for row in conn.execute("PRAGMA table_info(submission_attempts)")
            }
            self.assertIn("clicked_at", attempt_columns)

    def test_import_preserves_original_and_deduplicates_url_variants(self):
        task = self.import_task()
        duplicate = self.store.import_task(
            "https://m.weibo.cn/detail/AbC123xyz?jumpfrom=share",
            report_type="different",
            explanation="must not replace the original",
            evidence="different-evidence",
        )

        self.assertEqual(duplicate.id, task.id)
        self.assertEqual(len(self.store.list_tasks()), 1)
        self.assertEqual(task.original_url, "https://weibo.com/1234567890/AbC123xyz?from=share")
        self.assertEqual(task.stable_id, "weibo:AbC123xyz")
        self.assertEqual(task.canonical_url, "https://weibo.com/detail/AbC123xyz")
        self.assertEqual(task.state, "pending_review")
        self.assertEqual(len(self.store.list_events(task.id)), 1)

    def test_unrecognized_url_has_no_stable_identity(self):
        first = self.import_task("https://example.com/detail/AbC123xyz?one=1")
        duplicate = self.store.import_task(
            "https://example.com/detail/AbC123xyz?one=1",
            report_type="spam",
            explanation="different",
            evidence="different",
        )

        self.assertEqual(first.id, duplicate.id)
        self.assertIsNone(first.stable_id)
        self.assertIsNone(first.canonical_url)

    def test_material_hash_tracks_changes_without_auditing_raw_material(self):
        task = self.import_task()
        unchanged = self.store.update_material(task.id, explanation="initial explanation")
        changed = self.store.update_material(task.id, explanation="changed explanation")

        self.assertEqual(unchanged.material_hash, task.material_hash)
        self.assertNotEqual(changed.material_hash, task.material_hash)
        self.assertRegex(changed.material_hash, r"^[0-9a-f]{64}$")
        audit = json.dumps(self.store.list_events(task.id), ensure_ascii=False)
        self.assertNotIn("initial explanation", audit)
        self.assertNotIn("changed explanation", audit)
        self.assertNotIn("evidence-1", audit)

    def test_attempt_foreign_keys_and_append_only_events_are_enforced(self):
        task = self.import_task()
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO submission_attempts(task_id, attempt_no, started_at) VALUES(999, 1, 'now')"
                )
            event_id = conn.execute(
                "SELECT id FROM task_events WHERE task_id = ?",
                (task.id,),
            ).fetchone()[0]
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE task_events SET event_type = 'rewritten' WHERE id = ?",
                    (event_id,),
                )



class StoreTest(StoreTestMixin, unittest.TestCase):
    pass


class StateMachineTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "reports.sqlite3"
        self.store = SQLiteStore(self.db_path)
        self.unique_sequence = 0

    def tearDown(self):
        self.temp_dir.cleanup()

    def import_task(self, url="https://weibo.com/1234567890/AbC123xyz?from=share"):
        return self.store.import_task(
            url,
            report_type="spam",
            explanation="initial explanation",
            evidence="evidence-1",
        )

    def task_in_state(self, state):
        self.unique_sequence += 1
        task = self.store.import_task(
            f"https://weibo.com/1234567890/AbC{self.unique_sequence:06d}",
            report_type="spam",
            explanation="complete explanation",
            evidence="complete evidence",
        )
        if state == "pending_review":
            return task
        task = self.store.confirm(task.id)
        if state == "confirmed":
            return task
        task = self.store.transition(task.id, "confirmed", "submitting")
        if state == "submitting":
            return task
        fields = {"receipt_id": "receipt-1"} if state == "submitted" else {}
        return self.store.transition(task.id, "submitting", state, **fields)

    def test_confirm_requires_identity_and_complete_material(self):
        unrecognized = self.import_task("https://example.com/detail/AbC123xyz?unique=confirm")
        with self.assertRaises(MaterialError):
            self.store.confirm(unrecognized.id)
        with self.assertRaises(MaterialError):
            self.store.transition(unrecognized.id, "pending_review", "confirmed")

        incomplete = self.store.import_task(
            "https://weibo.com/detail/Incomplete1",
            report_type="spam",
        )
        with self.assertRaises(MaterialError):
            self.store.confirm(incomplete.id)

        complete = self.task_in_state("pending_review")
        confirmed = self.store.confirm(complete.id)
        self.assertEqual(confirmed.state, "confirmed")
        with self.assertRaises(MaterialError):
            self.store.update_material(confirmed.id, explanation="too late")

    def test_every_legal_transition(self):
        submitted = self.task_in_state("submitted")
        self.assertEqual(submitted.state, "submitted")
        self.assertEqual(submitted.receipt_id, "receipt-1")
        self.assertIsNotNone(submitted.submitted_at)
        self.assertEqual(self.task_in_state("failed").state, "failed")
        self.assertEqual(self.task_in_state("unknown").state, "unknown")

    def test_every_illegal_transition_is_rejected(self):
        states = [
            "pending_review",
            "confirmed",
            "submitting",
            "submitted",
            "failed",
            "unknown",
        ]
        legal = {
            ("pending_review", "confirmed"),
            ("confirmed", "submitting"),
            ("submitting", "submitted"),
            ("submitting", "failed"),
            ("submitting", "unknown"),
        }
        for source in states:
            for destination in states:
                if (source, destination) in legal:
                    continue
                with self.subTest(source=source, destination=destination):
                    task = self.task_in_state(source)
                    fields = {"receipt_id": "receipt-1"} if destination == "submitted" else {}
                    with self.assertRaises(InvalidTransition):
                        self.store.transition(task.id, source, destination, **fields)

    def test_submitted_requires_a_receipt_and_stale_source_is_rejected(self):
        submitting = self.task_in_state("submitting")
        with self.assertRaises(MaterialError):
            self.store.transition(submitting.id, "submitting", "submitted")
        self.assertEqual(self.store.get_task(submitting.id).state, "submitting")
        with self.assertRaises(InvalidTransition):
            self.store.transition(submitting.id, "confirmed", "submitting")

    def test_queue_pause_resume_and_terminal_tasks_are_not_replayed(self):
        failed = self.task_in_state("failed")
        unknown = self.task_in_state("unknown")
        confirmed = self.task_in_state("confirmed")

        self.assertEqual(self.store.next_confirmed().id, confirmed.id)
        self.assertTrue(self.store.set_paused(True, "captcha"))
        self.assertIsNone(self.store.next_confirmed())
        with self.assertRaises(InvalidTransition):
            self.store.transition(confirmed.id, "confirmed", "submitting")
        self.assertFalse(self.store.set_paused(False, "human resolved"))
        self.assertEqual(self.store.next_confirmed().id, confirmed.id)
        self.assertEqual(self.store.get_task(failed.id).state, "failed")
        self.assertEqual(self.store.get_task(unknown.id).state, "unknown")

    def test_recovery_pauses_and_unknown_requires_explicit_review(self):
        submitting = self.task_in_state("submitting")
        confirmed = self.task_in_state("confirmed")

        self.assertEqual(self.store.recover(), 1)
        recovered = self.store.get_task(submitting.id)
        self.assertEqual(recovered.state, "unknown")
        self.assertEqual(recovered.error_code, "interrupted")
        self.assertIsNone(recovered.unknown_reviewed_at)
        self.assertTrue(self.store.queue_paused())
        self.assertIsNone(self.store.next_confirmed())
        self.assertEqual(self.store.recover(), 0)

        with self.assertRaises(InvalidTransition):
            self.store.transition(recovered.id, "unknown", "confirmed")
        with self.assertRaises(MaterialError):
            self.store.review_unknown(recovered.id, " ")
        reviewed = self.store.review_unknown(recovered.id, "checked the site manually")
        self.assertIsNotNone(reviewed.unknown_reviewed_at)
        self.assertEqual(reviewed.state, "unknown")

        self.store.set_paused(False, "recovery reviewed")
        self.assertEqual(self.store.next_confirmed().id, confirmed.id)
        with self.assertRaises(InvalidTransition):
            self.store.review_unknown(confirmed.id, "not unknown")


    def repeat_kwargs(self, **overrides):
        values = {
            "report_type": "spam",
            "explanation": "complete explanation",
            "evidence": "new evidence",
            "approved": True,
            "reason": "new material justifies another report",
        }
        values.update(overrides)
        return values

    def test_terminal_duplicate_import_does_not_unlock_repeat(self):
        old = self.task_in_state("submitted")
        duplicate = self.store.import_task(
            "https://m.weibo.cn/detail/" + old.stable_id.split(":")[1],
            report_type="spam",
            explanation="different",
            evidence="different",
        )

        self.assertEqual(duplicate.id, old.id)
        self.assertEqual(duplicate.state, "submitted")
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_repeat_unlock_rejects_invalid_requests(self):
        old = self.task_in_state("submitted")
        invalid = [
            {"approved": False},
            {"approved": 1},
            {"reason": " "},
            {"evidence": " "},
            {"evidence": "complete evidence"},
            {"evidence": "complete evidence", "explanation": "changed only"},
        ]
        for overrides in invalid:
            with self.subTest(overrides=overrides):
                with self.assertRaises(RepeatUnlockError):
                    self.store.unlock_repeat(old.id, **self.repeat_kwargs(**overrides))

        pending = self.task_in_state("pending_review")
        with self.assertRaises(RepeatUnlockError):
            self.store.unlock_repeat(pending.id, **self.repeat_kwargs())

        unknown = self.task_in_state("unknown")
        with self.assertRaises(RepeatUnlockError):
            self.store.unlock_repeat(unknown.id, **self.repeat_kwargs())

    def test_repeat_unlock_creates_linked_pending_task_and_requires_reconfirmation(self):
        old = self.task_in_state("submitted")
        new = self.store.unlock_repeat(old.id, **self.repeat_kwargs())

        self.assertEqual(new.previous_task_id, old.id)
        self.assertEqual(new.unlock_reason, "new material justifies another report")
        self.assertEqual(new.state, "pending_review")
        self.assertEqual(new.stable_id, old.stable_id)
        self.assertNotEqual(new.material_hash, old.material_hash)
        self.assertIsNone(self.store.next_confirmed())
        self.assertIn(
            "repeat_unlocked",
            [event["event_type"] for event in self.store.list_events(old.id)],
        )
        self.assertIn(
            "repeat_created",
            [event["event_type"] for event in self.store.list_events(new.id)],
        )

        self.assertEqual(self.store.confirm(new.id).state, "confirmed")
        duplicate = self.store.import_task(old.original_url)
        self.assertEqual(duplicate.id, new.id)

    def test_failed_and_reviewed_unknown_can_unlock_with_new_material(self):
        failed = self.task_in_state("failed")
        from_failed = self.store.unlock_repeat(failed.id, **self.repeat_kwargs())
        self.assertEqual(from_failed.previous_task_id, failed.id)

        unknown = self.task_in_state("unknown")
        self.store.review_unknown(unknown.id, "manual outcome check complete")
        from_unknown = self.store.unlock_repeat(unknown.id, **self.repeat_kwargs())
        self.assertEqual(from_unknown.previous_task_id, unknown.id)
        self.assertEqual(self.store.get_task(unknown.id).state, "unknown")

    def test_same_old_task_cannot_be_unlocked_twice(self):
        old = self.task_in_state("submitted")
        self.store.unlock_repeat(old.id, **self.repeat_kwargs())
        with self.assertRaises(RepeatUnlockError):
            self.store.unlock_repeat(
                old.id,
                **self.repeat_kwargs(evidence="another new evidence"),
            )


if __name__ == "__main__":
    unittest.main()
