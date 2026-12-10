import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from weibo_report.core import (
    InvalidTransition,
    MaterialError,
    RepeatUnlockError,
    SQLiteStore,
    canonicalize,
)


@contextmanager
def delayed_select(needle, after_fetch=None):
    real_connect = sqlite3.connect
    fired = False

    class DelayedCursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def fetchone(self, *args):
            nonlocal fired
            row = self.cursor.fetchone(*args)
            if after_fetch is not None and not fired:
                fired = True
                after_fetch()
            else:
                time.sleep(0.1)
            return row

        def __getattr__(self, name):
            return getattr(self.cursor, name)

    class DelayedConnection:
        def __init__(self, conn):
            object.__setattr__(self, "conn", conn)

        def __setattr__(self, name, value):
            setattr(self.conn, name, value)

        def __getattr__(self, name):
            return getattr(self.conn, name)

        def execute(self, sql, *args):
            cursor = self.conn.execute(sql, *args)
            if needle in sql:
                return DelayedCursor(cursor)
            return cursor

    with patch(
        "weibo_report.core.sqlite3.connect",
        side_effect=lambda *args, **kwargs: DelayedConnection(
            real_connect(*args, **kwargs)
        ),
    ):
        yield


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
                [(1,), (2,), (3,), (4,), (5,), (6,)],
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



    def test_failed_migration_rolls_back_every_new_schema_object(self):
        broken = Path(self.temp_dir.name) / "broken.sqlite3"
        with closing(sqlite3.connect(broken)) as conn:
            conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY)")
            conn.commit()

        with self.assertRaises(sqlite3.OperationalError):
            SQLiteStore(broken)

        with closing(sqlite3.connect(broken)) as conn:
            names = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        self.assertEqual(names, {"tasks"})

    def test_concurrent_imports_share_one_task(self):
        other = SQLiteStore(self.db_path)
        start = threading.Barrier(2)
        real_connect = sqlite3.connect
        url = "https://weibo.com/detail/Concurrent1"

        class DelayedCursor:
            def __init__(self, cursor):
                self.cursor = cursor

            def fetchone(self, *args):
                row = self.cursor.fetchone(*args)
                time.sleep(0.1)
                return row

            def __getattr__(self, name):
                return getattr(self.cursor, name)

        class DelayedConnection:
            def __init__(self, conn):
                object.__setattr__(self, "conn", conn)

            def __setattr__(self, name, value):
                setattr(self.conn, name, value)

            def __getattr__(self, name):
                return getattr(self.conn, name)

            def execute(self, sql, *args):
                cursor = self.conn.execute(sql, *args)
                if "FROM tasks WHERE stable_id = ?" in sql:
                    return DelayedCursor(cursor)
                return cursor

        def import_from(store):
            start.wait(timeout=5)
            return store.import_task(url).id

        with patch(
            "weibo_report.core.sqlite3.connect",
            side_effect=lambda *args, **kwargs: DelayedConnection(
                real_connect(*args, **kwargs)
            ),
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [
                    pool.submit(import_from, store)
                    for store in (self.store, other)
                ]
                task_ids = [future.result(timeout=15) for future in futures]

        self.assertEqual(task_ids[0], task_ids[1])
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_cross_store_confirmation_blocks_a_stale_material_update(self):
        other = SQLiteStore(self.db_path)
        task = self.import_task()
        original_get = self.store._get
        interleaved = False

        def get_then_confirm(conn, task_id):
            nonlocal interleaved
            current = original_get(conn, task_id)
            if not interleaved:
                interleaved = True
                other.confirm(task_id, expected_material_hash=task.material_hash)
            return current

        with patch.object(self.store, "_get", side_effect=get_then_confirm):
            with self.assertRaises(MaterialError):
                self.store.update_material(task.id, explanation="stale overwrite")

        current = self.store.get_task(task.id)
        self.assertEqual(current.state, "confirmed")
        self.assertEqual(current.explanation, "initial explanation")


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
        task = self.store.confirm(task.id, expected_material_hash=task.material_hash)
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
            self.store.confirm(unrecognized.id, expected_material_hash=unrecognized.material_hash)
        with self.assertRaises(MaterialError):
            self.store.transition(
                unrecognized.id,
                "pending_review",
                "confirmed",
                expected_material_hash=unrecognized.material_hash,
            )

        incomplete = self.store.import_task(
            "https://weibo.com/detail/Incomplete1",
            report_type="spam",
        )
        with self.assertRaises(MaterialError):
            self.store.confirm(incomplete.id, expected_material_hash=incomplete.material_hash)

        complete = self.task_in_state("pending_review")
        confirmed = self.store.confirm(complete.id, expected_material_hash=complete.material_hash)
        self.assertEqual(confirmed.state, "confirmed")
        with self.assertRaises(MaterialError):
            self.store.update_material(confirmed.id, explanation="too late")

    def test_dismiss_requires_reason_and_can_reopen(self):
        task = self.import_task()
        with self.assertRaises(MaterialError):
            self.store.dismiss(task.id, "")
        dismissed = self.store.dismiss(task.id, "只是转发媒体新闻，无可投诉内容")
        self.assertEqual(dismissed.state, "dismissed")
        self.assertEqual(dismissed.dismiss_reason, "只是转发媒体新闻，无可投诉内容")
        with self.assertRaises(InvalidTransition):
            self.store.confirm(
                task.id, expected_material_hash=dismissed.material_hash
            )
        reopened = self.store.reopen_dismissed(task.id, "重新核对后恢复待审")
        self.assertEqual(reopened.state, "pending_review")
        self.assertIsNone(reopened.dismiss_reason)

    def test_archive_is_a_soft_terminal_fold_only(self):
        # Archiving only stamps a finished row; it never deletes the row,
        # never changes state, and never lets a live task vanish from work.
        pending = self.task_in_state("pending_review")
        with self.assertRaises(InvalidTransition):
            self.store.archive(pending.id, "归档理由")
        self.assertIsNone(self.store.get_task(pending.id).archived_at)
        confirmed = self.task_in_state("confirmed")
        with self.assertRaises(InvalidTransition):
            self.store.archive(confirmed.id, "归档理由")
        submitted = self.task_in_state("submitted")
        archived = self.store.archive(submitted.id, "  本轮已结清  ")
        self.assertEqual(archived.state, "submitted")
        self.assertTrue(archived.archived_at)
        with self.assertRaises(InvalidTransition):
            self.store.archive(submitted.id, "重复归档")
        restored = self.store.unarchive(submitted.id, "需要复查回执")
        self.assertIsNone(restored.archived_at)
        self.assertEqual(restored.state, "submitted")
        with self.assertRaises(InvalidTransition):
            self.store.unarchive(submitted.id, "重复取消")
        with self.assertRaises(MaterialError):
            self.store.archive(self.task_in_state("failed").id, "   ")
        events = [row["event_type"] for row in self.store.list_events(submitted.id)]
        self.assertIn("archived", events)
        self.assertIn("unarchived", events)

    def test_archive_batch_skips_live_and_unknown_rows(self):
        done = self.task_in_state("submitted")
        called_off = self.task_in_state("pending_review")
        called_off = self.store.dismiss(called_off.id, "只是转发媒体新闻，无可投诉内容")
        live = self.task_in_state("pending_review")
        result = self.store.archive_many([done.id, called_off.id, live.id, 999999], "结清")
        self.assertEqual([row.id for row in result["archived"]], [done.id, called_off.id])
        self.assertEqual(
            {row["task_id"]: row["reason"] for row in result["skipped"]},
            {live.id: "not_terminal", 999999: "not_found"},
        )
        self.assertTrue(all(row.archived_at for row in result["archived"]))
        self.assertIsNone(self.store.get_task(live.id).archived_at)

    def test_login_session_register_switch_and_gate(self):
        # The active slot is whichever row carries the active flag;
        # a freshly migrated ledger always opens on slot 1 (default).
        active = self.store.active_login_session()
        self.assertEqual(active["key"], "default")
        self.assertEqual(active["id"], 1)
        self.assertEqual(self.store.login_session_paths(1), {
            "chromium": "chromium-profile",
            "collector": "collector-profile",
            "cookies": "session/weibo-cookies.json",
        })

        second = self.store.register_login_session("work", label="工作号")
        self.assertEqual(second["key"], "work")
        self.assertEqual(second["label"], "工作号")
        self.assertEqual(second["enabled"], 1)
        self.assertEqual(self.store.register_login_session("work", label="改名") ,
                         {**second, "label": "工作号"})
        self.assertEqual(self.store.login_session_paths(second["id"]), {
            "chromium": "chromium-profile-work",
            "collector": "collector-profile-work",
            "cookies": "session/weibo-cookies-work.json",
        })
        with self.assertRaises(MaterialError):
            self.store.register_login_session(" ../evil ", label="x")
        with self.assertRaises(MaterialError):
            self.store.register_login_session("Bad Key", label="x")
        with self.assertRaises(MaterialError):
            self.store.switch_login_session(second["id"], "  ")
        switched = self.store.switch_login_session(second["id"], "换到工作号重抓")
        self.assertEqual(switched["key"], "work")
        self.assertEqual(self.store.active_login_session()["id"], second["id"])
        self.assertTrue(switched["last_used_at"])
        switched_back = self.store.switch_login_session(1, "回默认号")
        self.assertEqual(switched_back["key"], "default")
        confirmed = self.task_in_state("confirmed")
        with self.assertRaises(InvalidTransition):
            self.store.switch_login_session(second["id"], "队列里还有已确认任务")
        self.assertEqual(self.store.active_login_session()["id"], 1)

    def test_confirmation_is_bound_to_the_reviewed_material(self):
        task = self.import_task()
        changed = self.store.update_material(task.id, explanation="version 2")

        with self.assertRaises(MaterialError):
            self.store.confirm(task.id, expected_material_hash=task.material_hash)
        with self.assertRaises(MaterialError):
            self.store.transition(
                task.id,
                "pending_review",
                "confirmed",
                expected_material_hash=task.material_hash,
            )
        self.assertEqual(self.store.get_task(task.id).state, "pending_review")
        confirmed = self.store.confirm(
            task.id,
            expected_material_hash=changed.material_hash,
        )
        self.assertEqual(confirmed.state, "confirmed")

    def test_cross_store_material_change_invalidates_an_inflight_confirmation(self):
        other = SQLiteStore(self.db_path)
        task = self.import_task()
        original_get = self.store._get
        interleaved = False

        def get_then_change(conn, task_id):
            nonlocal interleaved
            current = original_get(conn, task_id)
            if not interleaved:
                interleaved = True
                other.update_material(task_id, explanation="version 2")
            return current

        with patch.object(self.store, "_get", side_effect=get_then_change):
            with self.assertRaises(MaterialError):
                self.store.confirm(task.id, expected_material_hash=task.material_hash)

        current = self.store.get_task(task.id)
        self.assertEqual(current.state, "pending_review")
        self.assertEqual(current.explanation, "version 2")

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
            # A failure that never clicked may go back to review; the
            # clicked-at guard lives in SQLiteStore._change_state.
            ("failed", "pending_review"),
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

    def test_pause_during_transition_cannot_be_bypassed(self):
        other = SQLiteStore(self.db_path)
        task = self.task_in_state("confirmed")

        with delayed_select(
            "SELECT paused FROM queue WHERE id = 1",
            after_fetch=lambda: other.set_paused(True, "human pause"),
        ):
            with self.assertRaises(InvalidTransition):
                self.store.transition(task.id, "confirmed", "submitting")

        self.assertEqual(self.store.get_task(task.id).state, "confirmed")
        self.assertTrue(self.store.queue_paused())

    def test_result_fields_cannot_contradict_the_destination_state(self):
        pending = self.task_in_state("pending_review")
        with self.assertRaises(MaterialError):
            self.store.transition(
                pending.id,
                "pending_review",
                "confirmed",
                expected_material_hash=pending.material_hash,
                receipt_id="premature-receipt",
            )

        confirmed = self.task_in_state("confirmed")
        with self.assertRaises(MaterialError):
            self.store.transition(
                confirmed.id,
                "confirmed",
                "submitting",
                error_code="premature-error",
            )

        for destination, fields in [
            ("failed", {"receipt_id": "not-a-failure-receipt"}),
            ("unknown", {"receipt_id": "unknown-cannot-have-receipt"}),
            ("submitted", {"receipt_id": "receipt-1", "error_code": "failed"}),
        ]:
            with self.subTest(destination=destination):
                task = self.task_in_state("submitting")
                with self.assertRaises(MaterialError):
                    self.store.transition(task.id, "submitting", destination, **fields)
                self.assertEqual(self.store.get_task(task.id).state, "submitting")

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
        review_events = [
            event
            for event in self.store.list_events(recovered.id)
            if event["event_type"] == "unknown_reviewed"
        ]
        self.assertEqual(
            review_events[0]["details"]["note"],
            "checked the site manually",
        )

        self.store.set_paused(False, "recovery reviewed")
        self.assertEqual(self.store.next_confirmed().id, confirmed.id)
        with self.assertRaises(InvalidTransition):
            self.store.review_unknown(confirmed.id, "not unknown")

    def test_empty_startup_recovery_still_pauses_the_queue(self):
        self.assertFalse(self.store.queue_paused())
        self.assertEqual(self.store.recover(), 0)
        self.assertTrue(self.store.queue_paused())
        self.assertIsNone(self.store.next_confirmed())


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
        unlock_events = [
            event for event in self.store.list_events(old.id)
            if event["event_type"] == "repeat_unlocked"
        ]
        self.assertEqual(unlock_events[0]["details"]["reason"], new.unlock_reason)
        self.assertIs(unlock_events[0]["details"]["approved"], True)
        self.assertIn(
            "repeat_created",
            [event["event_type"] for event in self.store.list_events(new.id)],
        )

        self.assertEqual(
            self.store.confirm(new.id, expected_material_hash=new.material_hash).state,
            "confirmed",
        )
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

    def test_repeat_evidence_must_be_new_across_the_whole_chain(self):
        first = self.task_in_state("submitted")
        second = self.store.unlock_repeat(
            first.id,
            **self.repeat_kwargs(evidence="second evidence"),
        )
        second = self.store.confirm(
            second.id,
            expected_material_hash=second.material_hash,
        )
        second = self.store.transition(second.id, "confirmed", "submitting")
        second = self.store.transition(
            second.id,
            "submitting",
            "submitted",
            receipt_id="receipt-2",
        )

        with self.assertRaises(RepeatUnlockError):
            self.store.unlock_repeat(
                second.id,
                **self.repeat_kwargs(evidence="complete evidence"),
            )
        third = self.store.unlock_repeat(
            second.id,
            **self.repeat_kwargs(evidence="third evidence"),
        )
        self.assertEqual(third.previous_task_id, second.id)

    def test_concurrent_repeat_unlock_creates_only_one_child(self):
        other = SQLiteStore(self.db_path)
        old = self.task_in_state("submitted")
        start = threading.Barrier(2)

        def unlock_from(store):
            start.wait(timeout=5)
            try:
                return store.unlock_repeat(old.id, **self.repeat_kwargs()).id
            except RepeatUnlockError:
                return None

        with delayed_select("FROM tasks WHERE previous_task_id = ?"):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [
                    pool.submit(unlock_from, store)
                    for store in (self.store, other)
                ]
                child_ids = [future.result(timeout=15) for future in futures]

        self.assertEqual(sum(child_id is not None for child_id in child_ids), 1)
        children = [
            task for task in self.store.list_tasks()
            if task.previous_task_id == old.id
        ]
        self.assertEqual(len(children), 1)


if __name__ == "__main__":
    unittest.main()
