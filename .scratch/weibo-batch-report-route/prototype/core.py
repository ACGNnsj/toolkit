import asyncio
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


class PrototypeError(Exception):
    pass


class MaterialError(PrototypeError):
    pass


class InvalidTransition(PrototypeError):
    pass


class RepeatUnlockError(PrototypeError):
    pass


class QueuePaused(PrototypeError):
    pass


class DailyLimitReached(PrototypeError):
    pass


class NoConfirmedTask(PrototypeError):
    pass


class PreSubmitError(PrototypeError):
    pass


@dataclass(frozen=True)
class CanonicalTarget:
    stable_id: str
    canonical_url: str


@dataclass(frozen=True)
class Task:
    id: int
    original_url: str
    stable_id: str | None
    canonical_url: str | None
    report_type: str
    explanation: str
    evidence: str
    state: str
    previous_task_id: int | None
    receipt_id: str | None
    error_code: str | None
    evidence_image: str | None
    created_at: str
    updated_at: str
    submitted_at: str | None


@dataclass(frozen=True)
class SubmissionResult:
    outcome: str
    receipt_id: str | None = None
    error_code: str | None = None
    pause: bool = False
    evidence_image: str | None = None


def canonicalize(url):
    try:
        parsed = urlsplit(url.strip())
    except (AttributeError, ValueError):
        return None
    if parsed.scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")
    match = None
    if host in {"weibo.com", "www.weibo.com"}:
        match = re.fullmatch(r"/(?:\d+|detail)/([A-Za-z0-9]{6,32})", path)
    elif host == "m.weibo.cn":
        match = re.fullmatch(r"/(?:status|detail)/([A-Za-z0-9]{6,32})", path)
    if not match:
        return None
    mid = match.group(1)
    return CanonicalTarget(f"weibo:{mid}", f"https://weibo.com/detail/{mid}")


def utc_now():
    return datetime.now(timezone.utc)


class SQLiteStore:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connection() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    original_url TEXT NOT NULL,
                    stable_id TEXT,
                    canonical_url TEXT,
                    report_type TEXT NOT NULL DEFAULT '',
                    explanation TEXT NOT NULL DEFAULT '',
                    evidence TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    previous_task_id INTEGER REFERENCES tasks(id),
                    receipt_id TEXT,
                    error_code TEXT,
                    evidence_image TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    submitted_at TEXT
                );
                CREATE INDEX IF NOT EXISTS tasks_stable_id ON tasks(stable_id);
                CREATE TABLE IF NOT EXISTS queue (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    paused INTEGER NOT NULL DEFAULT 0,
                    last_submit_at TEXT
                );
                INSERT OR IGNORE INTO queue(id) VALUES (1);
            """)

    @contextmanager
    def _connection(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _task(row):
        return Task(**dict(row)) if row is not None else None

    def import_task(self, original_url):
        original_url = original_url.strip()
        if not original_url:
            raise MaterialError("empty URL")
        target = canonicalize(original_url)
        with self._lock, self._connection() as conn:
            if target:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE stable_id = ? ORDER BY id LIMIT 1",
                    (target.stable_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE original_url = ? AND stable_id IS NULL",
                    (original_url,),
                ).fetchone()
            if row:
                return self._task(row)
            now = utc_now().isoformat()
            cursor = conn.execute(
                """INSERT INTO tasks(
                    original_url, stable_id, canonical_url, state, created_at, updated_at
                ) VALUES (?, ?, ?, 'pending_review', ?, ?)""",
                (
                    original_url,
                    target.stable_id if target else None,
                    target.canonical_url if target else None,
                    now,
                    now,
                ),
            )
            return self._read_task(conn, cursor.lastrowid)

    def _read_task(self, conn, task_id):
        return self._task(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())

    def get_task(self, task_id):
        with self._connection() as conn:
            task = self._read_task(conn, task_id)
        if task is None:
            raise KeyError(task_id)
        return task

    def list_tasks(self):
        with self._connection() as conn:
            rows = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
        return [self._task(row) for row in rows]

    def update_material(self, task_id, report_type, explanation, evidence):
        task = self.get_task(task_id)
        if task.state != "pending_review":
            raise InvalidTransition("materials are editable only in pending_review")
        with self._connection() as conn:
            conn.execute(
                """UPDATE tasks SET report_type = ?, explanation = ?, evidence = ?, updated_at = ?
                   WHERE id = ?""",
                (report_type.strip(), explanation.strip(), evidence.strip(), utc_now().isoformat(), task_id),
            )
        return self.get_task(task_id)

    def confirm(self, task_id):
        task = self.get_task(task_id)
        if not task.stable_id:
            raise MaterialError("unrecognized Weibo target")
        if not all((task.report_type, task.explanation, task.evidence)):
            raise MaterialError("report type, explanation and evidence are required")
        return self.transition(task_id, "pending_review", "confirmed")

    def transition(self, task_id, expected, new_state, timestamp=None, **fields):
        allowed = {
            ("pending_review", "confirmed"),
            ("confirmed", "submitting"),
            ("submitting", "submitted"),
            ("submitting", "failed"),
            ("submitting", "unknown"),
        }
        if (expected, new_state) not in allowed:
            raise InvalidTransition(f"illegal transition: {expected} -> {new_state}")
        writable = {"receipt_id", "error_code", "evidence_image", "submitted_at"}
        if set(fields) - writable:
            raise ValueError("unsupported task fields")
        assignments = ", ".join(f"{key} = ?" for key in fields)
        if assignments:
            assignments += ", "
        values = list(fields.values())
        with self._lock, self._connection() as conn:
            cursor = conn.execute(
                f"""UPDATE tasks SET {assignments}state = ?, updated_at = ?
                    WHERE id = ? AND state = ?""",
                (*values, new_state, timestamp or utc_now().isoformat(), task_id, expected),
            )
            if cursor.rowcount != 1:
                actual = self._read_task(conn, task_id)
                raise InvalidTransition(
                    f"expected {expected}, found {actual.state if actual else 'missing'}"
                )
            return self._read_task(conn, task_id)

    def unlock_repeat(self, task_id, new_evidence, approved):
        old = self.get_task(task_id)
        if old.state not in {"submitted", "failed", "unknown"}:
            raise RepeatUnlockError("only a terminal task can be unlocked")
        if not approved or not new_evidence.strip():
            raise RepeatUnlockError("new evidence and explicit approval are required")
        now = utc_now().isoformat()
        with self._lock, self._connection() as conn:
            cursor = conn.execute(
                """INSERT INTO tasks(
                    original_url, stable_id, canonical_url, report_type, explanation,
                    evidence, state, previous_task_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending_review', ?, ?, ?)""",
                (
                    old.original_url,
                    old.stable_id,
                    old.canonical_url,
                    old.report_type,
                    old.explanation,
                    new_evidence.strip(),
                    old.id,
                    now,
                    now,
                ),
            )
            return self._read_task(conn, cursor.lastrowid)

    def next_confirmed(self):
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE state = 'confirmed' ORDER BY id LIMIT 1"
            ).fetchone()
        return self._task(row)

    def recover(self):
        with self._lock, self._connection() as conn:
            rows = conn.execute("SELECT id FROM tasks WHERE state = 'submitting'").fetchall()
        for row in rows:
            self.transition(row["id"], "submitting", "unknown", error_code="interrupted")
        if rows:
            self.set_paused(True)
        return len(rows)

    def queue_paused(self):
        with self._connection() as conn:
            row = conn.execute("SELECT paused FROM queue WHERE id = 1").fetchone()
        return bool(row["paused"])

    def set_paused(self, paused):
        with self._connection() as conn:
            conn.execute("UPDATE queue SET paused = ? WHERE id = 1", (int(paused),))

    def record_click(self, timestamp):
        with self._connection() as conn:
            conn.execute("UPDATE queue SET last_submit_at = ? WHERE id = 1", (timestamp,))

    def last_submit_at(self):
        with self._connection() as conn:
            row = conn.execute("SELECT last_submit_at FROM queue WHERE id = 1").fetchone()
        return row["last_submit_at"]

    def successful_on(self, day):
        with self._connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS count FROM tasks WHERE state = 'submitted' AND substr(submitted_at, 1, 10) = ?",
                (day,),
            ).fetchone()
        return row["count"]


class ReportService:
    def __init__(
        self,
        store,
        submitter,
        artifact_dir,
        clock=utc_now,
        sleep=asyncio.sleep,
        interval_seconds=60,
        daily_limit=100,
    ):
        self.store = store
        self.submitter = submitter
        self.artifact_dir = Path(artifact_dir)
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.sleep = sleep
        self.interval_seconds = interval_seconds
        self.daily_limit = daily_limit
        self._worker_lock = asyncio.Lock()
        self.store.recover()

    def import_urls(self, urls):
        imported = []
        for url in urls:
            if not url.strip():
                continue
            task = self.store.import_task(url)
            if all(existing.id != task.id for existing in imported):
                imported.append(task)
        return imported

    def update_material(self, task_id, report_type, explanation, evidence):
        return self.store.update_material(task_id, report_type, explanation, evidence)

    def confirm(self, task_id):
        return self.store.confirm(task_id)

    def unlock_repeat(self, task_id, new_evidence, approved):
        return self.store.unlock_repeat(task_id, new_evidence, approved)

    async def execute_current(self, task_id=None):
        async with self._worker_lock:
            if self.store.queue_paused():
                raise QueuePaused("queue is paused")
            now = self.clock()
            if self.store.successful_on(now.date().isoformat()) >= self.daily_limit:
                self.store.set_paused(True)
                raise DailyLimitReached("daily successful submission limit reached")
            task = self.store.get_task(task_id) if task_id is not None else self.store.next_confirmed()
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
            self.store.transition(
                task.id, "confirmed", "submitting", timestamp=self.clock().isoformat()
            )

            def on_click():
                self.store.record_click(self.clock().isoformat())

            result = None
            for attempt in range(2):
                try:
                    result = await self.submitter.submit(task, self.artifact_dir, on_click)
                    break
                except PreSubmitError:
                    if attempt == 1:
                        result = SubmissionResult("failed", error_code="pre_submit_error")
            assert result is not None
            fields = {
                "receipt_id": result.receipt_id,
                "error_code": result.error_code,
                "evidence_image": result.evidence_image,
                "submitted_at": self.clock().isoformat() if result.outcome == "submitted" else None,
            }
            completed = self.store.transition(
                task.id,
                "submitting",
                result.outcome,
                timestamp=self.clock().isoformat(),
                **fields,
            )
            if result.pause:
                self.store.set_paused(True)
            return completed
