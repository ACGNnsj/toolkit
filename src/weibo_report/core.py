import hashlib
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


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


class MaterialError(DomainError):
    pass


class InvalidTransition(DomainError):
    pass


class RepeatUnlockError(DomainError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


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
CREATE INDEX IF NOT EXISTS tasks_previous_idx ON tasks(previous_task_id);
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


class SQLiteStore:
    def __init__(self, db_path, clock=utc_now):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.RLock()
        self.migrate()

    @contextmanager
    def _connection(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def migrate(self):
        with self._lock, self._connection() as conn:
            conn.executescript(SCHEMA_V1)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES(1, ?)",
                (self.clock(),),
            )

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
        with self._lock, self._connection() as conn:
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
                    explanation, evidence, material_hash, state, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, 'pending_review', ?, ?)""",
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
                ),
            )
            task_id = cursor.lastrowid
            self._event(conn, task_id, "imported")
            return self._get(conn, task_id)

    def get_task(self, task_id: int) -> Task:
        with self._connection() as conn:
            return self._get(conn, task_id)

    def list_tasks(self) -> list[Task]:
        with self._connection() as conn:
            rows = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
            return [Task(**dict(row)) for row in rows]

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
            conn.execute(
                """UPDATE tasks SET report_type = ?, explanation = ?, evidence = ?,
                   material_hash = ?, updated_at = ? WHERE id = ?""",
                (*values.values(), digest, self.clock(), task_id),
            )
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

    def _change_state(self, conn, task: Task, new_state: str, **fields) -> Task:
        legal = {
            ("pending_review", "confirmed"),
            ("confirmed", "submitting"),
            ("submitting", "submitted"),
            ("submitting", "failed"),
            ("submitting", "unknown"),
        }
        if (task.state, new_state) not in legal:
            raise InvalidTransition(f"{task.state} -> {new_state} is not allowed")
        if (task.state, new_state) == ("pending_review", "confirmed"):
            if not task.stable_id:
                raise MaterialError("a reliable stable_id is required")
            if not all([task.report_type, task.explanation, task.evidence]):
                raise MaterialError("report_type, explanation and evidence are required")
        if (task.state, new_state) == ("confirmed", "submitting"):
            paused = bool(conn.execute("SELECT paused FROM queue WHERE id = 1").fetchone()[0])
            if paused:
                raise InvalidTransition("queue is paused")
        if new_state == "submitted" and not str(fields.get("receipt_id") or "").strip():
            raise MaterialError("submitted requires a receipt_id")

        allowed = {"receipt_id", "error_code", "evidence_image"}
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
        cursor = conn.execute(
            f"UPDATE tasks SET {', '.join(assignments)} WHERE id = ? AND state = ?",
            values,
        )
        if cursor.rowcount != 1:
            raise InvalidTransition("task state changed concurrently")
        self._event(
            conn,
            task.id,
            "state_changed",
            {"from": task.state, "to": new_state},
        )
        return self._get(conn, task.id)

    def confirm(self, task_id: int) -> Task:
        with self._lock, self._connection() as conn:
            task = self._get(conn, task_id)
            if task.state != "pending_review":
                raise InvalidTransition("only pending_review can be confirmed")
            return self._change_state(conn, task, "confirmed")

    def transition(self, task_id: int, expected_state: str, new_state: str, **fields) -> Task:
        with self._lock, self._connection() as conn:
            task = self._get(conn, task_id)
            if task.state != expected_state:
                raise InvalidTransition(
                    f"expected {expected_state}, actual state is {task.state}"
                )
            return self._change_state(conn, task, new_state, **fields)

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
        with self._lock, self._connection() as conn:
            ids = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM tasks WHERE state = 'submitting' ORDER BY id"
                ).fetchall()
            ]
            for task_id in ids:
                task = self._get(conn, task_id)
                self._change_state(conn, task, "unknown", error_code="interrupted")
            if ids:
                self._set_paused(conn, True, "interrupted submissions require review")
            return len(ids)

    def review_unknown(self, task_id: int, note: str) -> Task:
        if not note.strip():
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
            self._event(conn, task_id, "unknown_reviewed")
            return self._get(conn, task_id)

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

        with self._lock, self._connection() as conn:
            old = self._get(conn, task_id)
            if old.state not in {"submitted", "failed", "unknown"}:
                raise RepeatUnlockError("only a terminal task can be unlocked")
            if old.state == "unknown" and old.unknown_reviewed_at is None:
                raise RepeatUnlockError("unknown outcome requires manual review first")
            if evidence == old.evidence:
                raise RepeatUnlockError("repeat evidence must differ from the old task")
            existing = conn.execute(
                "SELECT id FROM tasks WHERE previous_task_id = ? LIMIT 1",
                (task_id,),
            ).fetchone()
            if existing is not None:
                raise RepeatUnlockError("this task has already been unlocked")
            if digest == old.material_hash:
                raise RepeatUnlockError("repeat material must differ from the old task")

            now = self.clock()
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
            new_id = cursor.lastrowid
            self._event(conn, old.id, "repeat_unlocked", {"new_task_id": new_id})
            self._event(
                conn,
                new_id,
                "repeat_created",
                {"previous_task_id": old.id, "material_hash": digest},
            )
            return self._get(conn, new_id)
