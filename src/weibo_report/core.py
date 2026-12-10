import asyncio
import hashlib
import inspect
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .evidence_fetch import default_fetch, download_evidence_image
from .ocr import assess_ocr, run_ocr
from .planner import propose_ocr


@dataclass(frozen=True)
class CanonicalTarget:
    stable_id: str
    canonical_url: str


def canonicalize(url: str) -> CanonicalTarget | None:
    try:
        parsed = urlsplit(url.strip())
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in {None, 80, 443}
        ):
            return None
        host = parsed.hostname
    except (UnicodeError, ValueError):
        return None

    path = parsed.path.rstrip("/")
    if host in {"weibo.com", "www.weibo.com"}:
        match = re.fullmatch(r"/(?:\d+|detail)/([A-Za-z0-9]{6,32})", path)
    elif host == "m.weibo.cn":
        match = re.fullmatch(r"/(?:status|detail)/([A-Za-z0-9]{6,32})", path)
    else:
        return None
    if match is None:
        return None

    status_id = match.group(1)
    return CanonicalTarget(
        stable_id=f"weibo:{status_id}",
        canonical_url=f"https://weibo.com/detail/{status_id}",
    )


class DomainError(Exception):
    pass


class QueuePaused(DomainError):
    pass


class DailyLimitReached(DomainError):
    pass


class NoConfirmedTask(DomainError):
    pass


class PreSubmitError(DomainError):
    pass


class MaterialError(DomainError):
    pass


class InvalidTransition(DomainError):
    pass


class RepeatUnlockError(DomainError):
    pass


# Report types marked image_evidence upload this file as a picture, so the
# evidence has to be a file the form can accept.
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
# The real complaint form only documents GIF/JPG/PNG, so a webp that passes
# the local check would still fail at the upload. Fixture mode keeps webp so
# the local loop stays cheap.
REAL_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}
# The one gate every confirm path runs, and the message each problem gets.
MATERIAL_MESSAGES = {
    "material_incomplete": "report_type, explanation and evidence are required",
    "image_evidence_required": "该举报原因需要上传证据图片文件，当前证据只是链接或文件不是图片",
}


def material_problem(
    task, image_evidence_types=frozenset(), image_suffixes=IMAGE_SUFFIXES
) -> str | None:
    """Name what still blocks confirmation, or None when it is ready."""
    if not all([task.report_type, task.explanation, task.evidence]):
        return "material_incomplete"
    if task.report_type in image_evidence_types:
        evidence = str(task.evidence or "").strip()
        path = Path(evidence)
        # The form uploads this file as a picture, so any existing file is
        # not enough: a wrong type would only fail later at the upload.
        if not evidence or not path.is_file() or path.suffix.lower() not in image_suffixes:
            return "image_evidence_required"
    return None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def redact_sensitive(value):
    cleaned = str(value)
    for pattern in (
        r"(?i)(cookie\s*:\s*)[^\r\n]+",
        r"(?i)(authorization\s*:\s*)[^\r\n]+",
        r"(?i)(password\s*=\s*)[^\s&]+",
    ):
        cleaned = re.sub(pattern, lambda match: match.group(1) + "[REDACTED]", cleaned)
    return cleaned


def material_hash(report_type: str, explanation: str, evidence: str) -> str:
    payload = json.dumps(
        [report_type, explanation, evidence],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class Task:
    id: int
    original_url: str
    stable_id: str | None
    canonical_url: str | None
    report_type: str
    explanation: str
    evidence: str
    material_hash: str
    state: str
    previous_task_id: int | None
    unlock_reason: str | None
    receipt_id: str | None
    error_code: str | None
    evidence_image: str | None
    unknown_reviewed_at: str | None
    created_at: str
    updated_at: str
    submitted_at: str | None
    dismiss_reason: str | None = None
    source_uid: str | None = None
    published_at: str | None = None
    source_text: str | None = None
    repost_of: str | None = None
    proposal_confidence: str | None = None
    proposal_notes: str | None = None
    target_id: int | None = None
    archived_at: str | None = None


@dataclass(frozen=True)
class SubmissionResult:
    outcome: str
    receipt_id: str | None = None
    error_code: str | None = None
    pause: bool = False
    evidence_image: str | None = None


SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    original_url TEXT NOT NULL,
    stable_id TEXT,
    canonical_url TEXT,
    report_type TEXT NOT NULL DEFAULT '',
    explanation TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    material_hash TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN (
        'pending_review', 'confirmed', 'submitting',
        'submitted', 'failed', 'unknown'
    )),
    previous_task_id INTEGER REFERENCES tasks(id),
    unlock_reason TEXT,
    receipt_id TEXT,
    error_code TEXT,
    evidence_image TEXT,
    unknown_reviewed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    submitted_at TEXT
);
CREATE INDEX IF NOT EXISTS tasks_state_idx ON tasks(state);
CREATE INDEX IF NOT EXISTS tasks_stable_id_idx ON tasks(stable_id);
CREATE UNIQUE INDEX IF NOT EXISTS tasks_previous_unique_idx ON tasks(previous_task_id) WHERE previous_task_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS submission_attempts (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    attempt_no INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    clicked_at TEXT,
    finished_at TEXT,
    outcome TEXT,
    error_code TEXT,
    evidence_path TEXT,
    UNIQUE(task_id, attempt_no)
);
CREATE INDEX IF NOT EXISTS attempts_task_idx ON submission_attempts(task_id);
CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    paused INTEGER NOT NULL DEFAULT 0,
    last_submit_at TEXT
);
INSERT OR IGNORE INTO queue(id, paused) VALUES(1, 0);
CREATE TABLE IF NOT EXISTS task_events (
    id INTEGER PRIMARY KEY,
    task_id INTEGER REFERENCES tasks(id),
    event_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_task_idx ON task_events(task_id);
CREATE TRIGGER IF NOT EXISTS task_events_no_update
BEFORE UPDATE ON task_events
BEGIN
    SELECT RAISE(ABORT, 'task_events are append-only');
END;
CREATE TRIGGER IF NOT EXISTS task_events_no_delete
BEFORE DELETE ON task_events
BEGIN
    SELECT RAISE(ABORT, 'task_events are append-only');
END;
"""

# Version 2 adds the account collection columns. They stay on the task row so a
# captured post and the material proposed for it are reviewed together.
SCHEMA_V2 = """
ALTER TABLE tasks ADD COLUMN source_uid TEXT;
ALTER TABLE tasks ADD COLUMN published_at TEXT;
ALTER TABLE tasks ADD COLUMN source_text TEXT;
ALTER TABLE tasks ADD COLUMN repost_of TEXT;
ALTER TABLE tasks ADD COLUMN proposal_confidence TEXT;
ALTER TABLE tasks ADD COLUMN proposal_notes TEXT;
"""

# Version 3 adds the "dismissed" state: the operator can mark a task as not
# worth reporting and the reason stays on the row. SQLite cannot change a
# CHECK constraint in place, so the table is rebuilt once.
TASKS_V3 = """
CREATE TABLE tasks_v3 (
    id INTEGER PRIMARY KEY,
    original_url TEXT NOT NULL,
    stable_id TEXT,
    canonical_url TEXT,
    report_type TEXT NOT NULL DEFAULT '',
    explanation TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    material_hash TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN (
        'pending_review', 'confirmed', 'submitting',
        'submitted', 'failed', 'unknown', 'dismissed'
    )),
    previous_task_id INTEGER REFERENCES tasks(id),
    unlock_reason TEXT,
    receipt_id TEXT,
    error_code TEXT,
    evidence_image TEXT,
    unknown_reviewed_at TEXT,
    dismiss_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    submitted_at TEXT,
    source_uid TEXT,
    published_at TEXT,
    source_text TEXT,
    repost_of TEXT,
    proposal_confidence TEXT,
    proposal_notes TEXT
);
"""

# Version 4 adds the multi-target registry. Tasks keep the target they were
# collected for; manual imports stay with the fallback target (id 1). The
# queue gate stays global because risk control counts the login account,
# not the collected target.
SCHEMA_V4 = """
CREATE TABLE IF NOT EXISTS targets (
    id INTEGER PRIMARY KEY,
    uid TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    days INTEGER NOT NULL DEFAULT 90,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
INSERT OR IGNORE INTO targets(id, uid, label, days, enabled, created_at)
VALUES(1, '', '未登记', 90, 1, '');
CREATE INDEX IF NOT EXISTS targets_enabled_idx ON targets(enabled);
ALTER TABLE tasks ADD COLUMN target_id INTEGER REFERENCES targets(id);
UPDATE tasks SET target_id = 1 WHERE target_id IS NULL;
CREATE INDEX IF NOT EXISTS tasks_target_idx ON tasks(target_id);
CREATE INDEX IF NOT EXISTS tasks_target_stable_idx ON tasks(target_id, stable_id);
"""

# Version 5 adds a soft fold: archived_at stamps a finished task so the
# queue can hide it without deleting the row or touching the state machine.
# Only terminal rows may carry the stamp; the reason lives in task_events.
SCHEMA_V5 = """
ALTER TABLE tasks ADD COLUMN archived_at TEXT;
CREATE INDEX IF NOT EXISTS tasks_archived_idx ON tasks(archived_at);
"""

# Version 6 adds the login-session registry: one operator identity per
# slot, each with its own browser profile and cookies file. Slot 1 keeps
# the pre-v6 paths, so an existing login survives the upgrade untouched.
# The queue gate stays global (see v4): switching slots never changes
# the pause, interval or daily-limit semantics.
SCHEMA_V6 = """
CREATE TABLE IF NOT EXISTS login_sessions (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    is_active INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);
INSERT OR IGNORE INTO login_sessions(id, key, label, enabled, is_active, created_at)
VALUES(1, 'default', '默认登录态', 1, 1, '');
CREATE INDEX IF NOT EXISTS login_sessions_active_idx ON login_sessions(is_active);
"""


class SQLiteStore:
    def __init__(self, db_path, clock=utc_now):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.RLock()
        # Report types whose real form only accepts an uploaded image. Kept
        # on the store so every confirm path is gated, not just HTTP.
        self.image_evidence_types = frozenset()
        self.image_suffixes = IMAGE_SUFFIXES
        self.migrate()

    @contextmanager
    def _connection(self, *, immediate=False):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def migrate(self):
        with self._lock:
            with self._connection(immediate=True) as conn:
                self._apply(conn, SCHEMA_V1)
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES(1, ?)",
                    (self.clock(),),
                )
                applied = {
                    row[0]
                    for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
                }
                if 2 not in applied:
                    self._apply(conn, SCHEMA_V2)
                    conn.execute(
                        "INSERT INTO schema_migrations(version, applied_at) VALUES(2, ?)",
                        (self.clock(),),
                    )
                # v4 must run after the v3 rebuild: it adds target_id to the
                # rebuilt table, so it cannot go before _migrate_v3.
                need_v4 = 4 not in applied
                # v5 only adds a nullable stamp, so it runs in this same
                # transaction right after v4 settles.
                need_v5 = 5 not in applied
                # v6 only creates its own table, so it settles here too.
                need_v6 = 6 not in applied
            if 3 not in applied:
                self._migrate_v3()
            with self._lock:
                with self._connection(immediate=True) as conn:
                    applied_now = {
                        row[0]
                        for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
                    }
                    if need_v4 and 4 not in applied_now:
                        self._apply(conn, SCHEMA_V4)
                        conn.execute(
                            "INSERT INTO schema_migrations(version, applied_at) VALUES(4, ?)",
                            (self.clock(),),
                        )
                    if need_v5 and 5 not in applied_now:
                        self._apply(conn, SCHEMA_V5)
                        conn.execute(
                            "INSERT INTO schema_migrations(version, applied_at) VALUES(5, ?)",
                            (self.clock(),),
                        )
                    if need_v6 and 6 not in applied_now:
                        self._apply(conn, SCHEMA_V6)
                        conn.execute(
                            "INSERT INTO schema_migrations(version, applied_at) VALUES(6, ?)",
                            (self.clock(),),
                        )

    def _migrate_v3(self) -> None:
        """Rebuild the tasks table so the state CHECK accepts 'dismissed'.

        The rebuild drops the parent table, so foreign keys are switched off
        for the transaction. The pragma is a no-op inside a transaction, so
        this needs its own connection.
        """
        conn = sqlite3.connect(self.db_path, timeout=10)
        try:
            conn.isolation_level = None
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("BEGIN IMMEDIATE")
            columns = [
                row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
            ]
            conn.execute("DROP TABLE IF EXISTS tasks_v3")
            self._apply(conn, TASKS_V3)
            conn.execute(
                "INSERT INTO tasks_v3 ({0}) SELECT {1}, NULL FROM tasks".format(
                    ", ".join(columns + ["dismiss_reason"]), ", ".join(columns)
                )
            )
            conn.execute("DROP TABLE tasks")
            conn.execute("ALTER TABLE tasks_v3 RENAME TO tasks")
            conn.execute("CREATE INDEX IF NOT EXISTS tasks_state_idx ON tasks(state)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS tasks_stable_id_idx ON tasks(stable_id)"
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS tasks_previous_unique_idx "
                "ON tasks(previous_task_id) WHERE previous_task_id IS NOT NULL"
            )
            conn.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES(3, ?)",
                (self.clock(),),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            try:
                conn.execute("PRAGMA foreign_keys = ON")
            except sqlite3.Error:
                pass
            conn.close()

    @staticmethod
    def _apply(conn, script: str) -> None:
        statement = ""
        for line in script.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                conn.execute(statement)
                statement = ""
        if statement.strip():
            raise RuntimeError("incomplete schema statement")

    @staticmethod
    def _get(conn, task_id: int) -> Task:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise DomainError(f"task not found: {task_id}")
        return Task(**dict(row))

    def _event(self, conn, task_id, event_type: str, details=None):
        conn.execute(
            "INSERT INTO task_events(task_id, event_type, created_at, details_json) VALUES(?, ?, ?, ?)",
            (
                task_id,
                event_type,
                self.clock(),
                json.dumps(details or {}, ensure_ascii=False, sort_keys=True),
            ),
        )

    def import_task(
        self,
        original_url: str,
        *,
        report_type: str = "",
        explanation: str = "",
        evidence: str = "",
    ) -> Task:
        original_url = original_url.strip()
        if not original_url:
            raise MaterialError("original_url is required")
        report_type = report_type.strip()
        explanation = explanation.strip()
        evidence = evidence.strip()
        target = canonicalize(original_url)
        with self._lock, self._connection(immediate=True) as conn:
            if target:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE stable_id = ? ORDER BY id DESC LIMIT 1",
                    (target.stable_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE original_url = ? ORDER BY id DESC LIMIT 1",
                    (original_url,),
                ).fetchone()
            if row is not None:
                return Task(**dict(row))

            now = self.clock()
            cursor = conn.execute(
                """INSERT INTO tasks(
                    original_url, stable_id, canonical_url, report_type,
                    explanation, evidence, material_hash, state, created_at, updated_at, target_id
                ) VALUES(?, ?, ?, ?, ?, ?, ?, 'pending_review', ?, ?, ?)""",
                (
                    original_url,
                    target.stable_id if target else None,
                    target.canonical_url if target else None,
                    report_type,
                    explanation,
                    evidence,
                    material_hash(report_type, explanation, evidence),
                    now,
                    now,
                    1,
                ),
            )
            task_id = cursor.lastrowid
            self._event(conn, task_id, "imported")
            return self._get(conn, task_id)

    def get_task(self, task_id: int) -> Task:
        with self._connection() as conn:
            return self._get(conn, task_id)

    def import_collected(
        self,
        original_url: str,
        *,
        report_type: str = "",
        explanation: str = "",
        evidence: str = "",
        source_uid: str | None = None,
        published_at: str | None = None,
        source_text: str | None = None,
        repost_of: str | None = None,
        proposal_confidence: str | None = None,
        proposal_notes: str | None = None,
        target_id: int | None = None,
    ) -> Task:
        """Insert one collected post as a review task, deduplicating by status id."""
        original_url = original_url.strip()
        if not original_url:
            raise MaterialError("original_url is required")
        report_type = report_type.strip()
        explanation = explanation.strip()
        evidence = evidence.strip()
        target = canonicalize(original_url)
        if target is None:
            raise MaterialError("collected post URL is not a weibo post")
        with self._lock, self._connection(immediate=True) as conn:
            if target_id is None:
                target_id = self._resolve_target_id_locked(conn, str(source_uid or ""), None)
            row = conn.execute(
                "SELECT * FROM tasks WHERE target_id = ? AND stable_id = ? ORDER BY id DESC LIMIT 1",
                (target_id, target.stable_id),
            ).fetchone()
            if row is not None:
                return Task(**dict(row))

            now = self.clock()
            cursor = conn.execute(
                """INSERT INTO tasks(
                    original_url, stable_id, canonical_url, report_type,
                    explanation, evidence, material_hash, state, created_at, updated_at,
                    source_uid, published_at, source_text, repost_of, target_id,
                    proposal_confidence, proposal_notes
                ) VALUES(?, ?, ?, ?, ?, ?, ?, 'pending_review', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    original_url,
                    target.stable_id,
                    target.canonical_url,
                    report_type,
                    explanation,
                    evidence,
                    material_hash(report_type, explanation, evidence),
                    now,
                    now,
                    source_uid,
                    published_at,
                    source_text,
                    repost_of,
                    target_id,
                    proposal_confidence,
                    proposal_notes,
                ),
            )
            task_id = cursor.lastrowid
            self._event(
                conn,
                task_id,
                "collected",
                {"source_uid": source_uid, "published_at": published_at},
            )
            return self._get(conn, task_id)

    def material_edited(self, task_id: int) -> bool:
        """True when a human already saved this task's material."""
        with self._connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM task_events WHERE task_id = ? AND event_type = 'material_updated' LIMIT 1",
                (task_id,),
            ).fetchone()
            return row is not None

    def update_proposal(
        self,
        task_id: int,
        *,
        report_type: str,
        explanation: str,
        proposal_confidence: str | None,
        proposal_notes: str | None,
    ) -> Task:
        """Replace a pending task's drafted reason; the evidence stays as it is."""
        with self._lock, self._connection() as conn:
            task = self._get(conn, task_id)
            if task.state != "pending_review":
                raise MaterialError("a proposal can only change in pending_review")
            report_type = (report_type or "").strip()
            explanation = (explanation or "").strip()
            digest = material_hash(report_type, explanation, task.evidence)
            conn.execute(
                """UPDATE tasks SET report_type = ?, explanation = ?,
                   proposal_confidence = ?, proposal_notes = ?, material_hash = ?,
                   updated_at = ?
                   WHERE id = ? AND state = 'pending_review'""",
                (
                    report_type,
                    explanation,
                    proposal_confidence,
                    proposal_notes,
                    digest,
                    self.clock(),
                    task_id,
                ),
            )
            self._event(
                conn,
                task_id,
                "redrafted",
                {"report_type": report_type, "proposal_confidence": proposal_confidence},
            )
            return self._get(conn, task_id)

    def export_snapshot(self) -> dict:
        """Read-only full ledger export: four tables plus queue, no writes."""
        with self._connection() as conn:
            tasks = [dict(r) for r in conn.execute("SELECT * FROM tasks ORDER BY id")]
            attempts = [
                dict(r)
                for r in conn.execute("SELECT * FROM submission_attempts ORDER BY id")
            ]
            events = [
                {**dict(r), "details": json.loads(r["details_json"])}
                for r in conn.execute("SELECT * FROM task_events ORDER BY id")
            ]
            for event in events:
                event.pop("details_json", None)
            login_sessions = [
                {**dict(r), **self._login_session_paths(r)}
                for r in conn.execute(
                    "SELECT * FROM login_sessions ORDER BY id"
                ).fetchall()
            ]
            queue_row = conn.execute(
                "SELECT paused, last_submit_at FROM queue WHERE id = 1"
            ).fetchone()
            schema_version = conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()[0]
        return {
            "schema_version": int(schema_version),
            "exported_at": self.clock(),
            "tasks": tasks,
            "submission_attempts": attempts,
            "task_events": events,
            "queue": {
                "paused": bool(queue_row[0]) if queue_row else False,
                "last_submit_at": queue_row[1] if queue_row else None,
            },
            "login_sessions": login_sessions,
        }


    # --- login-session registry (v6) ---
    LOGIN_SESSION_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

    def _login_session_paths(self, row) -> dict:
        key = row["key"]
        if key == "default":
            return {
                "chromium": "chromium-profile",
                "collector": "collector-profile",
                "cookies": "session/weibo-cookies.json",
            }
        return {
            "chromium": f"chromium-profile-{key}",
            "collector": f"collector-profile-{key}",
            "cookies": f"session/weibo-cookies-{key}.json",
        }

    def login_session_paths(self, session_id: int) -> dict:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT key FROM login_sessions WHERE id = ?", (session_id,)
            ).fetchone()
        if row is None:
            raise DomainError(f"login session not found: {session_id}")
        return self._login_session_paths(row)

    def list_login_sessions(self) -> list[dict]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM login_sessions ORDER BY id"
            ).fetchall()
            return [{**dict(row), **self._login_session_paths(row)} for row in rows]

    def active_login_session(self) -> dict:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM login_sessions WHERE is_active = 1 ORDER BY id LIMIT 1"
            ).fetchone()
        if row is None:
            raise DomainError("no active login session")
        return {**dict(row), **self._login_session_paths(row)}

    def register_login_session(self, key: str, label: str = "") -> dict:
        key = str(key or "").strip()
        if not self.LOGIN_SESSION_KEY_RE.fullmatch(key):
            raise MaterialError("login session key must match [a-z0-9][a-z0-9_-]{0,31}")
        with self._lock, self._connection(immediate=True) as conn:
            row = conn.execute(
                "SELECT * FROM login_sessions WHERE key = ?", (key,)
            ).fetchone()
            if row is not None:
                return {**dict(row), **self._login_session_paths(row)}
            conn.execute(
                "INSERT INTO login_sessions(key, label, enabled, is_active, created_at) VALUES(?, ?, 1, 0, ?)",
                (key, str(label or ""), self.clock()),
            )
            sid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            row = conn.execute(
                "SELECT * FROM login_sessions WHERE id = ?", (sid,)
            ).fetchone()
        return {**dict(row), **self._login_session_paths(row)}

    def switch_login_session(self, session_id: int, note: str) -> dict:
        note = (note or "").strip()
        if not note:
            raise MaterialError("a login session switch reason is required")
        with self._lock, self._connection(immediate=True) as conn:
            row = conn.execute(
                "SELECT * FROM login_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if row is None:
                raise DomainError(f"login session not found: {session_id}")
            if not row["enabled"]:
                raise InvalidTransition("login session is disabled")
            blocking = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE state IN ('confirmed', 'submitting')"
            ).fetchone()[0]
            if blocking:
                raise InvalidTransition(
                    "login session cannot switch while confirmed or submitting tasks exist"
                )
            conn.execute("UPDATE login_sessions SET is_active = 0")
            now = self.clock()
            conn.execute(
                "UPDATE login_sessions SET is_active = 1, last_used_at = ? WHERE id = ?",
                (now, session_id),
            )
            self._event(conn, None, "login_session_switched", {
                "login_session_id": session_id,
                "key": row["key"],
                "note": note,
            })
            row = conn.execute(
                "SELECT * FROM login_sessions WHERE id = ?", (session_id,)
            ).fetchone()
        return {**dict(row), **self._login_session_paths(row)}
    def list_tasks(self) -> list[Task]:
        with self._connection() as conn:
            rows = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
            return [Task(**dict(row)) for row in rows]

    # --- multi-target registry (v4) ---
    def _resolve_target_id_locked(self, conn, uid: str, days) -> int:
        """Return the target id for uid, creating the row when unseen.

        uid must already be validated by the caller (collector.resolve_uid).
        An empty uid maps to the fallback target 1 and never creates a row.
        """
        uid = str(uid or "").strip()
        if not uid:
            return 1
        row = conn.execute(
            "SELECT id FROM targets WHERE uid = ?", (uid,)
        ).fetchone()
        if row is not None:
            return int(row[0])
        conn.execute(
            "INSERT INTO targets(uid, label, days, enabled, created_at) VALUES(?, '', ?, 1, ?)",
            (uid, int(days) if days else 90, self.clock()),
        )
        return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

    def list_targets(self) -> list[dict]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT t.id, t.uid, t.label, t.days, t.enabled, t.created_at, "
                "(SELECT COUNT(*) FROM tasks k WHERE k.target_id = t.id) AS task_count "
                "FROM targets t ORDER BY t.id"
            ).fetchall()
            return [dict(row) for row in rows]

    def target_id_for(self, uid: str, days: int = 90) -> int:
        """Register (or look up) a collection target and return its id."""
        with self._lock, self._connection(immediate=True) as conn:
            return self._resolve_target_id_locked(conn, str(uid or ""), days)

    def register_target(self, uid: str, days: int = 90, label: str = "") -> dict:
        uid = str(uid or "").strip()
        if not uid:
            raise MaterialError("target uid is required")
        with self._lock, self._connection(immediate=True) as conn:
            row = conn.execute(
                "SELECT id, uid, label, days, enabled, created_at FROM targets WHERE uid = ?",
                (uid,),
            ).fetchone()
            if row is not None:
                return dict(row)
            conn.execute(
                "INSERT INTO targets(uid, label, days, enabled, created_at) VALUES(?, ?, ?, 1, ?)",
                (uid, str(label or ""), int(days), self.clock()),
            )
            tid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        return self.list_targets()[[t["id"] for t in self.list_targets()].index(tid)]

    def update_material(
        self,
        task_id: int,
        *,
        report_type: str | None = None,
        explanation: str | None = None,
        evidence: str | None = None,
    ) -> Task:
        with self._lock, self._connection() as conn:
            task = self._get(conn, task_id)
            if task.state != "pending_review":
                raise MaterialError("material can only change in pending_review")
            values = {
                "report_type": task.report_type if report_type is None else report_type.strip(),
                "explanation": task.explanation if explanation is None else explanation.strip(),
                "evidence": task.evidence if evidence is None else evidence.strip(),
            }
            digest = material_hash(**values)
            if digest == task.material_hash:
                return task
            cursor = conn.execute(
                """UPDATE tasks SET report_type = ?, explanation = ?, evidence = ?,
                   material_hash = ?, updated_at = ?
                   WHERE id = ? AND state = 'pending_review' AND material_hash = ?""",
                (*values.values(), digest, self.clock(), task_id, task.material_hash),
            )
            if cursor.rowcount != 1:
                current = self._get(conn, task_id)
                if current.state != "pending_review":
                    raise MaterialError("material can only change in pending_review")
                raise DomainError("material changed concurrently")
            self._event(conn, task_id, "material_updated", {"material_hash": digest})
            return self._get(conn, task_id)

    def list_events(self, task_id: int | None = None) -> list[dict]:
        with self._connection() as conn:
            if task_id is None:
                rows = conn.execute("SELECT * FROM task_events ORDER BY id").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM task_events WHERE task_id = ? ORDER BY id",
                    (task_id,),
                ).fetchall()
        return [
            {
                "id": row["id"],
                "task_id": row["task_id"],
                "event_type": row["event_type"],
                "created_at": row["created_at"],
                "details": json.loads(row["details_json"]),
            }
            for row in rows
        ]

    def _change_state(
        self,
        conn,
        task: Task,
        new_state: str,
        *,
        expected_material_hash=None,
        **fields,
    ) -> Task:
        legal = {
            ("pending_review", "confirmed"),
            ("confirmed", "submitting"),
            ("submitting", "submitted"),
            ("submitting", "failed"),
            ("submitting", "unknown"),
            # A failure that never reached the click is a local problem
            # (missing browser, dead page), not a complaint the platform
            # saw. Returning it to review costs the operator a fresh
            # confirmation, so nothing is bypassed.
            ("failed", "pending_review"),
            # A reviewed task can be called off as not worth reporting, and
            # a call-off can be undone: both moves are the operator's.
            ("pending_review", "dismissed"),
            ("dismissed", "pending_review"),
        }
        if (task.state, new_state) not in legal:
            raise InvalidTransition(f"{task.state} -> {new_state} is not allowed")
        if (task.state, new_state) == ("pending_review", "confirmed"):
            if not task.stable_id:
                raise MaterialError("a reliable stable_id is required")
            problem = material_problem(
                task, self.image_evidence_types, self.image_suffixes
            )
            if problem:
                raise MaterialError(MATERIAL_MESSAGES[problem])
            if expected_material_hash != task.material_hash:
                raise MaterialError("confirmation must reference the reviewed material_hash")
        if (task.state, new_state) == ("failed", "pending_review"):
            clicked = conn.execute(
                "SELECT 1 FROM submission_attempts"
                " WHERE task_id = ? AND clicked_at IS NOT NULL LIMIT 1",
                (task.id,),
            ).fetchone()
            if clicked is not None:
                raise InvalidTransition(
                    "a task that was already clicked cannot return to review"
                )
        if (task.state, new_state) == ("confirmed", "submitting"):
            paused = bool(conn.execute("SELECT paused FROM queue WHERE id = 1").fetchone()[0])
            if paused:
                raise InvalidTransition("queue is paused")
        receipt_id = str(fields.get("receipt_id") or "").strip()
        error_code = str(fields.get("error_code") or "").strip()
        if new_state == "submitted":
            if not receipt_id:
                raise MaterialError("submitted requires a receipt_id")
            if error_code:
                raise MaterialError("submitted cannot carry an error_code")
        elif new_state in {"failed", "unknown"}:
            if receipt_id:
                raise MaterialError("failed/unknown cannot carry a receipt_id")
        elif receipt_id or error_code:
            raise MaterialError("receipt_id/error_code are only valid at a terminal transition")

        allowed = {"receipt_id", "error_code", "evidence_image", "dismiss_reason"}
        unknown_fields = set(fields) - allowed
        if unknown_fields:
            raise DomainError(f"unsupported result fields: {sorted(unknown_fields)}")
        now = self.clock()
        assignments = ["state = ?", "updated_at = ?"]
        values = [new_state, now]
        for name, value in fields.items():
            assignments.append(f"{name} = ?")
            values.append(value.strip() if isinstance(value, str) else value)
        if new_state == "submitted":
            assignments.append("submitted_at = ?")
            values.append(now)
        values.extend([task.id, task.state])
        conditions = ["id = ?", "state = ?"]
        if (task.state, new_state) == ("pending_review", "confirmed"):
            conditions.append("material_hash = ?")
            values.append(task.material_hash)
        if (task.state, new_state) == ("confirmed", "submitting"):
            conditions.append("EXISTS (SELECT 1 FROM queue WHERE id = 1 AND paused = 0)")
        cursor = conn.execute(
            f"UPDATE tasks SET {', '.join(assignments)} WHERE {' AND '.join(conditions)}",
            values,
        )
        if cursor.rowcount != 1:
            current = self._get(conn, task.id)
            if current.material_hash != task.material_hash:
                raise MaterialError("material changed before confirmation")
            if (task.state, new_state) == ("confirmed", "submitting"):
                paused = bool(
                    conn.execute("SELECT paused FROM queue WHERE id = 1").fetchone()[0]
                )
                if paused:
                    raise InvalidTransition("queue is paused")
            raise InvalidTransition("task state changed concurrently")
        self._event(
            conn,
            task.id,
            "state_changed",
            {"from": task.state, "to": new_state},
        )
        return self._get(conn, task.id)

    def confirm(self, task_id: int, *, expected_material_hash: str) -> Task:
        with self._lock, self._connection() as conn:
            task = self._get(conn, task_id)
            if task.state != "pending_review":
                raise InvalidTransition("only pending_review can be confirmed")
            return self._change_state(
                conn,
                task,
                "confirmed",
                expected_material_hash=expected_material_hash,
            )

    def transition(
        self,
        task_id: int,
        expected_state: str,
        new_state: str,
        *,
        expected_material_hash=None,
        **fields,
    ) -> Task:
        with self._lock, self._connection() as conn:
            task = self._get(conn, task_id)
            if task.state != expected_state:
                raise InvalidTransition(
                    f"expected {expected_state}, actual state is {task.state}"
                )
            return self._change_state(
                conn,
                task,
                new_state,
                expected_material_hash=expected_material_hash,
                **fields,
            )

    def _set_paused(self, conn, paused: bool, reason: str = "") -> bool:
        current = bool(conn.execute("SELECT paused FROM queue WHERE id = 1").fetchone()[0])
        if current == paused:
            return current
        conn.execute("UPDATE queue SET paused = ? WHERE id = 1", (int(paused),))
        self._event(
            conn,
            None,
            "queue_paused" if paused else "queue_resumed",
            {"reason": reason.strip()} if reason.strip() else {},
        )
        return paused

    def set_paused(self, paused: bool, reason: str = "") -> bool:
        with self._lock, self._connection() as conn:
            return self._set_paused(conn, paused, reason)

    def queue_paused(self) -> bool:
        with self._connection() as conn:
            return bool(conn.execute("SELECT paused FROM queue WHERE id = 1").fetchone()[0])

    def begin_attempt(self, task_id: int) -> int:
        with self._lock, self._connection(immediate=True) as conn:
            attempt_no = conn.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) + 1 "
                "FROM submission_attempts WHERE task_id = ?",
                (task_id,),
            ).fetchone()[0]
            cursor = conn.execute(
                "INSERT INTO submission_attempts(task_id, attempt_no, started_at) "
                "VALUES(?, ?, ?)",
                (task_id, attempt_no, self.clock()),
            )
            return cursor.lastrowid

    def record_click(self, attempt_id: int, timestamp: str) -> None:
        # Dedicated transaction: return means clicked_at is durable before browser click.
        with self._lock, self._connection(immediate=True) as conn:
            cursor = conn.execute(
                "UPDATE submission_attempts SET clicked_at = ? WHERE id = ?",
                (timestamp, attempt_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("unknown submission attempt")
            conn.execute(
                "UPDATE queue SET last_submit_at = ? WHERE id = 1", (timestamp,)
            )

    def finish_attempt(self, attempt_id: int, result: SubmissionResult) -> None:
        with self._lock, self._connection() as conn:
            conn.execute(
                "UPDATE submission_attempts SET finished_at = ?, outcome = ?, "
                "error_code = ?, evidence_path = ? WHERE id = ?",
                (
                    self.clock(),
                    result.outcome,
                    result.error_code,
                    result.evidence_image,
                    attempt_id,
                ),
            )

    def list_attempts(self, task_id: int) -> list[dict]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM submission_attempts WHERE task_id = ? ORDER BY attempt_no",
                (task_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def last_submit_at(self) -> str | None:
        with self._connection() as conn:
            return conn.execute(
                "SELECT last_submit_at FROM queue WHERE id = 1"
            ).fetchone()[0]

    def successful_between(self, start_at: str, end_at: str) -> int:
        with self._connection() as conn:
            return conn.execute(
                """SELECT COUNT(*) FROM tasks
                   WHERE state = 'submitted'
                   AND julianday(submitted_at) >= julianday(?)
                   AND julianday(submitted_at) < julianday(?)""",
                (start_at, end_at),
            ).fetchone()[0]

    def next_confirmed(self) -> Task | None:
        with self._connection() as conn:
            paused = bool(conn.execute("SELECT paused FROM queue WHERE id = 1").fetchone()[0])
            if paused:
                return None
            row = conn.execute(
                "SELECT * FROM tasks WHERE state = 'confirmed' ORDER BY id LIMIT 1"
            ).fetchone()
            return Task(**dict(row)) if row is not None else None

    def recover(self) -> int:
        with self._lock, self._connection(immediate=True) as conn:
            ids = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM tasks WHERE state = 'submitting' ORDER BY id"
                ).fetchall()
            ]
            for task_id in ids:
                task = self._get(conn, task_id)
                self._change_state(conn, task, "unknown", error_code="interrupted")
            recovered_at = self.clock()
            conn.execute(
                "UPDATE submission_attempts SET finished_at = ?, outcome = 'unknown', "
                "error_code = 'interrupted' WHERE finished_at IS NULL",
                (recovered_at,),
            )
            self._set_paused(conn, True, "startup recovery requires explicit resume")
            return len(ids)

    def review_unknown(self, task_id: int, note: str) -> Task:
        note = note.strip()
        if not note:
            raise MaterialError("a manual review note is required")
        with self._lock, self._connection() as conn:
            task = self._get(conn, task_id)
            if task.state != "unknown" or task.unknown_reviewed_at is not None:
                raise InvalidTransition("task requires exactly one unknown review")
            now = self.clock()
            conn.execute(
                "UPDATE tasks SET unknown_reviewed_at = ?, updated_at = ? WHERE id = ?",
                (now, now, task_id),
            )
            self._event(conn, task_id, "unknown_reviewed", {"note": note})
            return self._get(conn, task_id)

    def reopen_failed(self, task_id: int, note: str) -> Task:
        """Send a task that never clicked back to review, with a reason."""
        note = (note or "").strip()
        if not note:
            raise MaterialError("a reopen note is required")
        with self._lock, self._connection() as conn:
            task = self._get(conn, task_id)
            if task.state != "failed":
                raise InvalidTransition("only a failed task can be reopened")
            previous = task.error_code
            self._change_state(conn, task, "pending_review")
            # The stale failure code would read as a result of the new attempt.
            conn.execute(
                "UPDATE tasks SET error_code = NULL WHERE id = ?", (task_id,)
            )
            self._event(conn, task_id, "reopened", {"note": note, "was": previous})
            return self._get(conn, task_id)

    def dismiss(self, task_id: int, note: str) -> Task:
        """Call a reviewed task off as not worth reporting, with a reason."""
        note = (note or "").strip()
        if not note:
            raise MaterialError("a dismiss reason is required")
        with self._lock, self._connection() as conn:
            task = self._get(conn, task_id)
            if task.state != "pending_review":
                raise InvalidTransition("only a pending task can be dismissed")
            self._change_state(conn, task, "dismissed", dismiss_reason=note)
            self._event(conn, task_id, "dismissed", {"note": note})
            return self._get(conn, task_id)

    def reopen_dismissed(self, task_id: int, note: str) -> Task:
        """Send a called-off task back to review; the reason stays in the log."""
        note = (note or "").strip()
        if not note:
            raise MaterialError("a reopen note is required")
        with self._lock, self._connection() as conn:
            task = self._get(conn, task_id)
            if task.state != "dismissed":
                raise InvalidTransition("only a dismissed task can be reopened")
            self._change_state(conn, task, "pending_review", dismiss_reason=None)
            self._event(conn, task_id, "reopened_from_dismissed", {"note": note})
            return self._get(conn, task_id)

    ARCHIVABLE_STATES = frozenset({"submitted", "failed", "unknown", "dismissed"})

    def archive(self, task_id: int, note: str) -> Task:
        """Stamp a finished task as folded away; the row and state stay."""
        note = (note or "").strip()
        if not note:
            raise MaterialError("an archive reason is required")
        with self._lock, self._connection() as conn:
            task = self._get(conn, task_id)
            if task.state not in self.ARCHIVABLE_STATES:
                raise InvalidTransition("only a finished task can be archived")
            if task.archived_at:
                raise InvalidTransition("task is already archived")
            now = self.clock()
            conn.execute(
                "UPDATE tasks SET archived_at = ?, updated_at = ? WHERE id = ?",
                (now, now, task_id),
            )
            self._event(conn, task_id, "archived", {"note": note})
            return self._get(conn, task_id)

    def unarchive(self, task_id: int, note: str) -> Task:
        """Clear the fold stamp so a finished task is visible again."""
        note = (note or "").strip()
        if not note:
            raise MaterialError("an unarchive reason is required")
        with self._lock, self._connection() as conn:
            task = self._get(conn, task_id)
            if not task.archived_at:
                raise InvalidTransition("task is not archived")
            now = self.clock()
            conn.execute(
                "UPDATE tasks SET archived_at = NULL, updated_at = ? WHERE id = ?",
                (now, task_id),
            )
            self._event(conn, task_id, "unarchived", {"note": note})
            return self._get(conn, task_id)

    def archive_many(self, task_ids, note: str) -> dict:
        """Archive rows independently so one bad id never sinks the batch."""
        note = (note or "").strip()
        if not note:
            return {
                "archived": [],
                "skipped": [
                    {"task_id": task_id, "reason": "archive_reason_required"}
                    for task_id in task_ids
                ],
            }
        archived = []
        skipped = []
        for task_id in task_ids:
            try:
                archived.append(self.archive(task_id, note))
            except DomainError as error:
                if str(error) == f"task not found: {task_id}":
                    reason = "not_found"
                elif str(error) == "only a finished task can be archived":
                    reason = "not_terminal"
                else:
                    reason = str(error)
                skipped.append({"task_id": task_id, "reason": reason})
        return {"archived": archived, "skipped": skipped}


    def unlock_repeat(
        self,
        task_id: int,
        *,
        report_type: str,
        explanation: str,
        evidence: str,
        approved: bool,
        reason: str,
    ) -> Task:
        if approved is not True:
            raise RepeatUnlockError("explicit human approval is required")
        reason = (reason or "").strip()
        if not reason:
            raise RepeatUnlockError("an unlock reason is required")
        report_type = report_type.strip()
        explanation = explanation.strip()
        evidence = evidence.strip()
        if not evidence:
            raise RepeatUnlockError("new evidence is required")
        digest = material_hash(report_type, explanation, evidence)

        with self._lock, self._connection(immediate=True) as conn:
            old = self._get(conn, task_id)
            if old.state not in {"submitted", "failed", "unknown"}:
                raise RepeatUnlockError("only a terminal task can be unlocked")
            if old.state == "unknown" and old.unknown_reviewed_at is None:
                raise RepeatUnlockError("unknown outcome requires manual review first")
            existing = conn.execute(
                "SELECT id FROM tasks WHERE previous_task_id = ? LIMIT 1",
                (task_id,),
            ).fetchone()
            if existing is not None:
                raise RepeatUnlockError("this task has already been unlocked")
            history = conn.execute(
                """WITH RECURSIVE ancestors(
                    id, evidence, material_hash, previous_task_id
                ) AS (
                    SELECT id, evidence, material_hash, previous_task_id
                    FROM tasks WHERE id = ?
                    UNION
                    SELECT t.id, t.evidence, t.material_hash, t.previous_task_id
                    FROM tasks t
                    JOIN ancestors a ON t.id = a.previous_task_id
                )
                SELECT evidence, material_hash FROM ancestors""",
                (task_id,),
            ).fetchall()
            if any(evidence == row["evidence"] for row in history):
                raise RepeatUnlockError("repeat evidence must be new across the task chain")
            if any(digest == row["material_hash"] for row in history):
                raise RepeatUnlockError("repeat material must be new across the task chain")

            now = self.clock()
            try:
                cursor = conn.execute(
                    """INSERT INTO tasks(
                        original_url, stable_id, canonical_url, report_type,
                        explanation, evidence, material_hash, state, previous_task_id,
                        unlock_reason, created_at, updated_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, 'pending_review', ?, ?, ?, ?)""",
                    (
                        old.original_url,
                        old.stable_id,
                        old.canonical_url,
                        report_type,
                        explanation,
                        evidence,
                        digest,
                        old.id,
                        reason,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                if "tasks.previous_task_id" in str(exc):
                    raise RepeatUnlockError("this task has already been unlocked") from exc
                raise
            new_id = cursor.lastrowid
            self._event(
                conn,
                old.id,
                "repeat_unlocked",
                {"new_task_id": new_id, "reason": reason, "approved": approved},
            )
            self._event(
                conn,
                new_id,
                "repeat_created",
                {"previous_task_id": old.id, "material_hash": digest},
            )
            return self._get(conn, new_id)


def _datetime_utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _proposal_notes(proposal) -> str | None:
    """Render one auditable note line for the proposal."""
    if proposal is None:
        return None
    parts = []
    rule_key = str(getattr(proposal, "rule_key", "") or "")
    matched = tuple(getattr(proposal, "matched", ()) or ())
    if rule_key:
        parts.append("规则=" + rule_key)
    if matched:
        parts.append("命中=" + "、".join(matched))
    parts.extend(str(note) for note in (getattr(proposal, "notes", ()) or ()))
    return "；".join(parts) or None


class ReportService:
    def __init__(
        self,
        store: SQLiteStore,
        submitter,
        artifact_dir,
        *,
        clock=_datetime_utc_now,
        sleep=asyncio.sleep,
        interval_seconds=60,
        daily_limit=100,
        local_timezone=None,
    ):
        self.store = store
        self.submitter = submitter
        self.artifact_dir = Path(artifact_dir)
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.sleep = sleep
        self.interval_seconds = interval_seconds
        self.daily_limit = daily_limit
        self.local_timezone = local_timezone or datetime.now().astimezone().tzinfo
        self._worker_lock = asyncio.Lock()
        self.store.recover()

    @property
    def image_evidence_types(self):
        """The gate lives on the store, so a script bypassing this class is gated too."""
        return self.store.image_evidence_types

    @image_evidence_types.setter
    def image_evidence_types(self, types):
        self.store.image_evidence_types = frozenset(types)

    @property
    def image_suffixes(self):
        return self.store.image_suffixes

    @image_suffixes.setter
    def image_suffixes(self, suffixes):
        self.store.image_suffixes = frozenset(suffixes)

    def material_problem(self, task: Task) -> str | None:
        """Name what still blocks confirmation, or None when it is ready."""
        return material_problem(
            task, self.store.image_evidence_types, self.store.image_suffixes
        )

    def _local_day_bounds(self, moment: datetime) -> tuple[str, str]:
        local = moment.astimezone(self.local_timezone)
        start = datetime.combine(
            local.date(), datetime.min.time(), tzinfo=self.local_timezone
        )
        return start.isoformat(), (start + timedelta(days=1)).isoformat()

    def import_urls(self, urls) -> list[Task]:
        if isinstance(urls, str):
            urls = urls.splitlines()
        imported = []
        for url in urls:
            if not url.strip():
                continue
            task = self.store.import_task(url)
            if all(existing.id != task.id for existing in imported):
                imported.append(task)
        return imported

    async def redraft(
        self, task_ids, *, planner_propose
    ) -> tuple[list[Task], list[dict]]:
        """Run the drafter again over queued posts, leaving evidence alone.

        A task the operator has already saved is off limits: that save means
        a human decided what this complaint should say, and a model must not
        overwrite it. Submitted tasks are never touched either.
        """
        redrafted: list[Task] = []
        skipped: list[dict] = []
        for task_id in task_ids:
            try:
                task = self.store.get_task(task_id)
            except DomainError:
                skipped.append({"task_id": task_id, "reason": "not_found"})
                continue
            if task.state != "pending_review":
                skipped.append({"task_id": task_id, "reason": task.state})
                continue
            if not (task.source_text or "").strip():
                skipped.append({"task_id": task_id, "reason": "no_source_text"})
                continue
            if self.store.material_edited(task_id):
                skipped.append({"task_id": task_id, "reason": "edited_by_operator"})
                continue
            proposal = planner_propose(task.source_text, repost_of=task.repost_of)
            if inspect.isawaitable(proposal):
                proposal = await proposal
            redrafted.append(
                self.store.update_proposal(
                    task_id,
                    report_type=proposal.report_type,
                    explanation=proposal.explanation,
                    proposal_confidence=proposal.confidence,
                    proposal_notes=_proposal_notes(proposal),
                )
            )
        return redrafted, skipped

    async def collect_account(
        self,
        account: str,
        *,
        collector,
        planner_propose=None,
        days: int = 90,
        ocr_runner=None,  # callable -> result dict; None means the real 3.14 subprocess
        evidence_fetch=None,  # callable(url)->bytes; None means the urllib download
    ) -> list[Task]:
        """Collect one account's posts inside the window and queue them for review."""
        posts = await collector.collect(account, days=days)
        target_id = self.store.target_id_for(str(account or ""), days)
        tasks = []
        for post in posts:
            proposal = None
            evidence = post.url
            ocr_notes = None
            ocr_matched = False
            # Image posts: fetch the first picture and let the dual-engine OCR
            # judge the words inside it. Any failure (download refused, OCR
            # missing, no keyword hit) only marks the task manual-review; it
            # never aborts the rest of the account. Text posts keep the
            # original proposal path untouched.
            if getattr(post, "pics", ()):
                try:
                    rel_path = download_evidence_image(
                        evidence_fetch if evidence_fetch is not None else default_fetch,
                        post.pics[0],
                        self.artifact_dir,
                        post.status_id,
                        allowed_suffixes=self.store.image_suffixes,
                    )
                    target = self.artifact_dir / rel_path
                    # Keep the evidence as an absolute path inside the artifact
                    # dir so confirmation and the upload see the same file.
                    if target.is_file() and target.resolve().is_relative_to(
                        self.artifact_dir.resolve()
                    ):
                        evidence = str(target)
                    if ocr_runner is not None:
                        result = await asyncio.to_thread(
                            run_ocr, target, runner=ocr_runner
                        )
                    else:
                        result = await asyncio.to_thread(run_ocr, target)
                    rules = getattr(planner_propose, "rules", None)
                    proposal = propose_ocr(assess_ocr(result), rules)
                    if not proposal.report_type:
                        ocr_notes = proposal.notes
                        proposal = None
                    else:
                        ocr_matched = True
                except Exception as error:
                    ocr_notes = ("待看图：{0}".format(error),)
            if proposal is None and planner_propose is not None:
                proposal = planner_propose(post.text, repost_of=post.repost_of)
                # A model-backed drafter does network IO, so it hands back an
                # awaitable instead of blocking the event loop for the whole
                # account; the keyword scorer still returns a plain Proposal.
                if inspect.isawaitable(proposal):
                    proposal = await proposal
                if ocr_notes:
                    notes = tuple(getattr(proposal, "notes", ()) or ()) + tuple(ocr_notes)
                    proposal = type(proposal)(
                        proposal.report_type,
                        proposal.explanation,
                        "low"
                        if (proposal.report_type or proposal.confidence == "none")
                        else proposal.confidence,
                        proposal.matched,
                        notes,
                        proposal.rule_key,
                    )
            task = self.store.import_collected(
                post.url,
                report_type=proposal.report_type if proposal else "",
                explanation=proposal.explanation if proposal else "",
                # The complaint is about this post, so its own URL is the
                # reference source; reasons that need an image file still have
                # to be replaced by the operator before confirmation.
                # A fetched picture becomes the evidence only when the OCR
                # proposal actually matched; a link-type reason never
                # receives a file by mistake, and a miss keeps the post URL.
                evidence=evidence if ocr_matched else post.url,
                source_uid=getattr(post, "author_uid", None) or None,
                published_at=post.published_at,
                source_text=post.text,
                repost_of=post.repost_of,
                target_id=target_id,
                proposal_confidence=proposal.confidence if proposal else None,
                proposal_notes=_proposal_notes(proposal),
            )
            tasks.append(task)
        return tasks

    def update_material(
        self, task_id: int, report_type="", explanation="", evidence=""
    ) -> Task:
        return self.store.update_material(
            task_id,
            report_type=report_type,
            explanation=explanation,
            evidence=evidence,
        )

    def confirm(self, task_id: int, *, expected_material_hash: str) -> Task:
        problem = self.material_problem(self.store.get_task(task_id))
        if problem == "material_incomplete":
            raise MaterialError("report_type, explanation and evidence are required")
        if problem == "image_evidence_required":
            raise MaterialError("该举报原因需要上传证据图片文件，当前证据只是链接或文件不存在")
        return self.store.confirm(
            task_id, expected_material_hash=expected_material_hash
        )

    def reopen_failed(self, task_id: int, note: str = "") -> Task:
        """Return a never-clicked failure to review; confirmation is redone."""
        return self.store.reopen_failed(task_id, note)

    def dismiss(self, task_id: int, note: str = "") -> Task:
        """Mark a reviewed task as not worth reporting; it is never submitted."""
        return self.store.dismiss(task_id, note)

    def reopen_dismissed(self, task_id: int, note: str = "") -> Task:
        """Undo a call-off so the task is reviewed again."""
        return self.store.reopen_dismissed(task_id, note)

    def archive(self, task_id: int, note: str = "") -> Task:
        """Fold a finished task out of the active queue; the row stays."""
        return self.store.archive(task_id, note)

    def unarchive(self, task_id: int, note: str = "") -> Task:
        """Bring a folded task back into the active queue."""
        return self.store.unarchive(task_id, note)

    def archive_many(self, task_ids, note: str = "") -> dict:
        """Fold several finished tasks at once, skipping the rest."""
        return self.store.archive_many(task_ids, note)

    def unlock_repeat(
        self,
        task_id: int,
        *,
        report_type: str,
        explanation: str,
        evidence: str,
        reason: str,
        approved: bool,
    ) -> Task:
        return self.store.unlock_repeat(
            task_id,
            report_type=report_type,
            explanation=explanation,
            evidence=evidence,
            reason=reason,
            approved=approved,
        )

    async def execute_current(self, task_id: int | None = None) -> Task:
        async with self._worker_lock:
            now = self.clock()
            start_at, end_at = self._local_day_bounds(now)
            if self.store.successful_between(start_at, end_at) >= self.daily_limit:
                self.store.set_paused(True, "daily_limit")
                raise DailyLimitReached("daily successful submission limit reached")
            if self.store.queue_paused():
                raise QueuePaused("queue is paused")
            task = (
                self.store.get_task(task_id)
                if task_id is not None
                else self.store.next_confirmed()
            )
            if task is None:
                raise NoConfirmedTask("no confirmed task")
            if task.state != "confirmed":
                raise InvalidTransition(f"task {task.id} is {task.state}, not confirmed")
            last_submit = self.store.last_submit_at()
            if last_submit:
                elapsed = (now - datetime.fromisoformat(last_submit)).total_seconds()
                remaining = self.interval_seconds - elapsed
                if remaining > 0:
                    await self.sleep(remaining)
            self.store.transition(task.id, "confirmed", "submitting")

            result = None
            for attempt in range(2):
                attempt_id = None
                clicked_at = None

                def record_click():
                    nonlocal clicked_at
                    timestamp = self.clock().isoformat()
                    self.store.record_click(attempt_id, timestamp)
                    clicked_at = timestamp

                try:
                    attempt_id = self.store.begin_attempt(task.id)
                    result = await self.submitter.submit(
                        task, self.artifact_dir, record_click
                    )
                    break
                except PreSubmitError:
                    if clicked_at is not None:
                        result = SubmissionResult(
                            "unknown", error_code="post_submit_error"
                        )
                        break
                    if attempt == 0:
                        self.store.finish_attempt(
                            attempt_id,
                            SubmissionResult("failed", error_code="pre_submit_error"),
                        )
                    else:
                        result = SubmissionResult(
                            "failed", error_code="pre_submit_error"
                        )
                except sqlite3.Error:
                    result = (
                        SubmissionResult("unknown", error_code="post_submit_error")
                        if clicked_at is not None
                        else SubmissionResult(
                            "failed", error_code="click_audit_error", pause=True
                        )
                    )
                    break
                except Exception:
                    result = (
                        SubmissionResult("unknown", error_code="post_submit_error")
                        if clicked_at is not None
                        else SubmissionResult(
                            "failed", error_code="unexpected_error", pause=True
                        )
                    )
                    break
            assert result is not None
            if attempt_id is not None:
                self.store.finish_attempt(attempt_id, result)
            completed = self.store.transition(
                task.id,
                "submitting",
                result.outcome,
                receipt_id=result.receipt_id,
                error_code=result.error_code,
                evidence_image=result.evidence_image,
            )
            if result.pause:
                self.store.set_paused(True, result.error_code or "submission result")
            if result.outcome == "submitted":
                receipt_start, receipt_end = self._local_day_bounds(self.clock())
                if (
                    self.store.successful_between(receipt_start, receipt_end)
                    >= self.daily_limit
                ):
                    self.store.set_paused(True, "daily_limit")
            return completed

    async def run_confirmed(self, *, limit: int = 50) -> list[Task]:
        """Submit confirmed tasks one by one until the queue stops on its own.

        Every task still goes through execute_current, so the interval, the daily
        limit, the clicked_at boundary and each pause condition keep applying.
        A pause or any outcome other than submitted ends the run instead of
        skipping ahead to the next task.
        """
        results = []
        for _ in range(limit):
            if self.store.queue_paused() or self.store.next_confirmed() is None:
                break
            try:
                task = await self.execute_current()
            except (QueuePaused, DailyLimitReached, NoConfirmedTask):
                break
            results.append(task)
            if task.state != "submitted":
                break
        return results
