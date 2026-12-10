import csv
import json
import os
import re
import shutil
import sqlite3
import sys
import uuid
from datetime import datetime
from contextlib import asynccontextmanager
from dataclasses import asdict
from io import StringIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from playwright.async_api import (
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from .core import (
    IMAGE_SUFFIXES,
    REAL_IMAGE_SUFFIXES,
    DomainError,
    PreSubmitError,
    ReportService,
    SQLiteStore,
    SubmissionResult,
    redact_sensitive,
)
from .browser import ensure_temp_dir, resolve_executable
from .collector import WeiboCollector, resolve_uid
from .llm import load_config as load_llm_config
from .planner import build_planner, image_evidence_types, load_rules
from .weibo_adapter import REAL_REPORT_BASE, WeiboAdapter

STATIC = Path(__file__).resolve().with_name("static")
MAX_EVIDENCE_BYTES = 10 * 1024 * 1024
PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def default_data_dir() -> Path:
    """env override, else frozen %LOCALAPPDATA%/WeiboBatchReport, else PROJECT_ROOT/data."""
    configured = os.environ.get("WEIBO_REPORT_DATA_DIR")
    if configured:
        return Path(configured)
    if _is_frozen():
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            return Path(local) / "WeiboBatchReport"
        return Path.home() / "AppData" / "Local" / "WeiboBatchReport"
    return PROJECT_ROOT / "data"


def _check_db(path: Path):
    """Return (fk_rows, integrity, task_count) or None when unreadable."""
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return None
    try:
        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            integrity = row[0] if row else None
        except sqlite3.Error:
            integrity = None
        try:
            count = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        except sqlite3.Error:
            count = None
        return (fk, integrity, count)
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def migrate_legacy_data(new_root: Path) -> None:
    """Copy exe-sibling data/report.sqlite3 into an empty frozen root once.

    ponytail: whole-db copy only; never merge into a non-empty new root.
    On any check failure the copy is removed and the legacy file is kept.
    """
    if not _is_frozen():
        return
    new_root = Path(new_root)
    new_db = new_root / "report.sqlite3"
    if new_db.exists():
        return
    exe = getattr(sys, "executable", "") or ""
    if not exe:
        return
    legacy_db = Path(exe).parent / "data" / "report.sqlite3"
    if not legacy_db.is_file():
        return
    try:
        if legacy_db.resolve() == new_db.resolve():
            return
    except OSError:
        pass
    new_root.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(legacy_db, new_db)
    except OSError as error:
        print(f"[weibo-report] legacy data migration failed, kept at {legacy_db}: {error}")
        return
    old = _check_db(legacy_db)
    new = _check_db(new_db)
    ok = (
        old is not None and new is not None
        and old[0] == [] and new[0] == []
        and old[1] == "ok" and new[1] == "ok"
        and old[2] is not None and old[2] == new[2]
    )
    if not ok:
        try:
            new_db.unlink()
        except OSError:
            pass
        print(f"[weibo-report] legacy data migration failed integrity check, kept original at {legacy_db}")
        return
    print(f"[weibo-report] migrated legacy data {legacy_db} -> {new_db} ({old[2]} tasks)")

SCENARIOS = {
    "success",
    "pre-submit-failure",
    "no-receipt",
    "captcha",
    "login-expired",
    "selector-drift",
    "no-tags",
    "unclickable",
}
URL_HEADERS = {"url", "original_url", "链接", "微博链接"}


def configured_timezone():
    value = os.environ.get("WEIBO_TIMEZONE")
    if not value:
        return None
    try:
        return datetime.strptime(value, "%z").tzinfo
    except ValueError as error:
        raise ValueError("WEIBO_TIMEZONE must be a UTC offset such as +08:00") from error


def required_object(body):
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="request body must be a JSON object")
    return body


def required_task_id(body):
    value = required_object(body).get("task_id")
    if type(value) is not int or value <= 0:
        raise HTTPException(status_code=400, detail="task_id must be a positive integer")
    return value


def required_positive_int(body, field):
    value = required_object(body).get(field)
    if type(value) is not int or value <= 0:
        raise HTTPException(status_code=400, detail=f"{field} must be a positive integer")
    return value


def parse_urls(value):
    if isinstance(value, list):
        if not all(isinstance(item, str) for item in value):
            raise DomainError("URL list entries must be strings")
        return value
    if not isinstance(value, str):
        raise DomainError("urls must be text or a string list")
    rows = list(csv.reader(StringIO(value)))
    if not rows:
        return []
    first = next((index for index, row in enumerate(rows) if any(cell.strip() for cell in row)), None)
    if first is None:
        return []
    header = [cell.strip().lstrip("\ufeff").lower() for cell in rows[first]]
    url_index = next((index for index, cell in enumerate(header) if cell in URL_HEADERS), None)
    start = first + 1 if url_index is not None else first
    url_index = url_index or 0
    return [row[url_index].strip() for row in rows[start:] if len(row) > url_index and row[url_index].strip()]


class SessionOwner:
    """The sole owner of one persistent, fixture-only Chromium session."""

    def __init__(
        self,
        fixture_base_url,
        profile_dir,
        headless=False,
        executable_path=None,
        receipt_timeout_ms=5000,
    ):
        parsed = urlsplit(fixture_base_url)
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.hostname not in LOOPBACK_HOSTS
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("fixture base URL must be loopback HTTP(S)")
        self.fixture_base_url = fixture_base_url.rstrip("/")
        self.profile_dir = Path(profile_dir)
        self.headless = headless
        self.executable_path = executable_path
        self.receipt_timeout_ms = receipt_timeout_ms
        self.call_count = 0
        self.click_count = 0
        self.blocked_urls = []
        self._pre_submit_failures = set()
        self._playwright = None
        self._context = None
        self._page = None

    async def _network_guard(self, route):
        url = route.request.url
        parsed = urlsplit(url)
        if parsed.scheme in {"about", "blob", "data"} or parsed.hostname in LOOPBACK_HOSTS:
            await route.continue_()
        else:
            self.blocked_urls.append(url)
            await route.abort()

    async def _ensure_page(self):
        if self._page is not None and not self._page.is_closed():
            return self._page
        if self._context is None:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            if self._playwright is None:
                self._playwright = await async_playwright().start()
            kwargs = {
                "user_data_dir": str(self.profile_dir),
                "headless": self.headless,
                "viewport": {"width": 1100, "height": 800},
                "service_workers": "block",
            }
            if self.executable_path:
                kwargs["executable_path"] = self.executable_path
            try:
                self._context = await self._playwright.chromium.launch_persistent_context(**kwargs)
                await self._context.route("**/*", self._network_guard)
                self._context.set_default_timeout(5000)
            except Exception:
                await self.close()
                raise
        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()
        return self._page

    async def _capture(self, page, task, artifact_dir, label):
        directory = Path(artifact_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"task-{task.id}-{label}.png"
        try:
            await page.screenshot(path=str(path), full_page=True)
            return path.relative_to(directory).as_posix()
        except PlaywrightError:
            return None

    async def submit(self, task, artifact_dir, on_click):
        self.call_count += 1
        clicked = False
        page = None
        try:
            page = await self._ensure_page()
            scenario = parse_qs(urlsplit(task.original_url).query).get("fixture", ["success"])[0]
            if scenario not in SCENARIOS:
                raise PreSubmitError("unknown local fixture scenario")
            if scenario == "pre-submit-failure" and task.id not in self._pre_submit_failures:
                self._pre_submit_failures.add(task.id)
                raise PreSubmitError("fixture navigation failed before submission")

            await page.goto(f"{self.fixture_base_url}/fixture/{scenario}", wait_until="load")
            await page.locator("#fixture-type").fill(task.report_type)
            await page.locator("#fixture-explanation").fill(task.explanation)
            await page.locator("#fixture-evidence").fill(task.evidence)

            for selector, code in (
                ("#captcha", "captcha"),
                ("#login-expired", "login_expired"),
                ("#error-banner", "abnormal_response"),
            ):
                marker = page.locator(selector)
                if await marker.count() and await marker.is_visible():
                    image = await self._capture(page, task, artifact_dir, code)
                    return SubmissionResult("failed", error_code=code, pause=True, evidence_image=image)

            button = page.locator("#submit-report")
            if (
                await button.count() != 1
                or not await button.is_visible()
                or not await button.is_enabled()
            ):
                image = await self._capture(page, task, artifact_dir, "selector-drift")
                return SubmissionResult(
                    "failed", error_code="selector_drift", pause=True, evidence_image=image
                )

            # Commit clicked_at first; only a successful callback permits the click invocation.
            on_click()
            clicked = True
            self.click_count += 1
            await button.click(no_wait_after=True)
            try:
                await page.locator("#receipt").wait_for(
                    state="visible", timeout=self.receipt_timeout_ms
                )
            except PlaywrightTimeoutError:
                image = await self._capture(page, task, artifact_dir, "no-receipt")
                return SubmissionResult("unknown", error_code="no_receipt", evidence_image=image)

            receipt = (await page.locator("#receipt").inner_text()).strip()
            if not receipt:
                image = await self._capture(page, task, artifact_dir, "empty-receipt")
                return SubmissionResult("unknown", error_code="no_receipt", evidence_image=image)
            image = await self._capture(page, task, artifact_dir, "submitted")
            return SubmissionResult("submitted", receipt_id=receipt, evidence_image=image)
        except PlaywrightError as error:
            if clicked:
                image = await self._capture(page, task, artifact_dir, "post-submit-error")
                return SubmissionResult(
                    "unknown", error_code="post_submit_error", evidence_image=image
                )
            raise PreSubmitError(redact_sensitive(str(error))) from error

    async def close(self):
        if self._context is not None:
            await self._context.close()
            self._context = None
            self._page = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None


def create_app(service=None, owner=None, collector=None):
    data_dir = default_data_dir()
    migrate_legacy_data(data_dir)
    rules_path = os.environ.get("WEIBO_RULES_PATH")
    if service is None:
        # Resolve the browser once: Playwright's own default build can be absent
        # after a dependency bump while an older one still works.
        executable = resolve_executable(os.environ.get("WEIBO_CHROMIUM_EXECUTABLE"))
        # A locked-down temp directory fails the launch before any click, so
        # point it at a folder this user can always write to.
        ensure_temp_dir(data_dir)
        store = SQLiteStore(data_dir / "report.sqlite3")
        if os.environ.get("WEIBO_MODE") == "real":
            active = store.active_login_session()
            owner = WeiboAdapter(
                base_url=os.environ.get("WEIBO_REPORT_BASE", REAL_REPORT_BASE),
                profile_dir=data_dir / active["chromium"],
                cookies_path=data_dir / active["cookies"],
                headless=os.environ.get("WEIBO_HEADLESS") == "1",
                executable_path=executable,
                submit_enabled=os.environ.get("WEIBO_REAL_SUBMIT") == "1",
            )
            collector = WeiboCollector(
                profile_dir=data_dir / active["collector"],
                cookies_path=data_dir / active["cookies"],
                headless=os.environ.get("WEIBO_HEADLESS") == "1",
                executable_path=executable,
            )
        else:
            owner = SessionOwner(
                fixture_base_url=os.environ.get("WEIBO_FIXTURE_BASE_URL", "http://127.0.0.1:8000"),
                profile_dir=data_dir / "chromium-profile",
                headless=os.environ.get("WEIBO_HEADLESS") == "1",
                executable_path=executable,
            )
        service = ReportService(
            store,
            owner,
            artifact_dir=data_dir / "artifacts",
            local_timezone=configured_timezone(),
        )
    # Real-site guards must follow the actual submitter, including when a caller
    # injects its own service (tests, probe tooling).
    submitter = owner if owner is not None else service.submitter
    real_mode = isinstance(submitter, WeiboAdapter)
    # Which report types need an uploaded image is decided by the same rule
    # table the drafter uses, so tasks queued by an earlier run are still
    # gated after a restart. A broken file is reported by /api/collect.
    try:
        service.image_evidence_types = image_evidence_types(load_rules(rules_path))
    except (KeyError, TypeError, ValueError):
        service.image_evidence_types = frozenset()
    # The real form documents GIF/JPG/PNG only, so a webp is refused before
    # confirmation instead of failing at the upload with material "ready".
    if real_mode:
        service.image_suffixes = REAL_IMAGE_SUFFIXES

    @asynccontextmanager
    async def lifespan(_):
        yield
        if owner is not None:
            await owner.close()
        if collector is not None:
            await collector.close()

    app = FastAPI(
        title="微博批量举报",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    def state():
        return {
            "tasks": [asdict(task) for task in service.store.list_tasks()],
            "targets": service.store.list_targets(),
            "login_sessions": service.store.list_login_sessions(),
            "active_login_session": service.store.active_login_session(),
            "paused": service.store.queue_paused(),
            "last_submit_at": service.store.last_submit_at(),
            "interval_seconds": service.interval_seconds,
            "daily_limit": service.daily_limit,
            "mode": "real" if real_mode else "fixture",
            "real_submission_enabled": bool(getattr(submitter, "real_submission_enabled", False)),
            # The file picker follows the active gate so a webp picked in
            # real mode fails at upload instead of reading as ready.
            "image_suffixes": sorted(service.image_suffixes),
        }

    # Switching login identity happens at runtime: close the open
    # browser contexts first (both holders are lazy and reopen on the
    # new paths), flip the active slot in the store, then rebind the
    # holders. The route holds the worker lock so a switch can never
    # land between a task's confirm and its click.
    import asyncio as _asyncio
    _switch_lock = _asyncio.Lock()

    async def _rebind_after_switch(active):
        nonlocal owner, collector
        candidates = [h for h in (owner, collector, service.submitter) if h is not None]
        seen_holders = []
        for holder in candidates:
            if holder in seen_holders:
                continue
            seen_holders.append(holder)
            if hasattr(holder, "close"):
                await holder.close()
        for holder in seen_holders:
            if isinstance(holder, WeiboAdapter):
                holder.profile_dir = data_dir / active["chromium"]
                holder.cookies_path = data_dir / active["cookies"]
            elif isinstance(holder, WeiboCollector):
                holder.profile_dir = data_dir / active["collector"]
                holder.cookies_path = data_dir / active["cookies"]
            elif hasattr(holder, "profile_dir") and hasattr(holder, "cookies_path"):
                # A test double may carry the same path attributes; rebind
                # what it exposes so the switch is observable there too.
                holder.profile_dir = (data_dir / active["collector"] if holder is collector else data_dir / active["chromium"])
                holder.cookies_path = data_dir / active["cookies"]

    @app.exception_handler(DomainError)
    async def domain_error(_, error):
        return JSONResponse(status_code=409, content={"detail": redact_sensitive(str(error))})

    @app.get("/api/health")
    async def health():
        return {
            "status": "ok",
            "mode": "real" if real_mode else "fixture",
            "real_submission_enabled": bool(getattr(submitter, "real_submission_enabled", False)),
        }

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/fixture/{scenario}", response_class=HTMLResponse)
    async def fixture(scenario):
        if scenario not in SCENARIOS:
            raise HTTPException(status_code=404, detail="unknown fixture")
        return FileResponse(STATIC / "fixture.html")

    def _rules():
        try:
            return load_rules(rules_path)
        except (KeyError, TypeError, ValueError) as error:
            raise DomainError("规则文件无法解析：{0}".format(error)) from error

    def _drafter(rules, default_type=""):
        # The model is optional and read per request, so adding a key or
        # switching it off needs no restart; with no key configured the
        # keyword scorer drafts exactly as before.
        try:
            config = load_llm_config(
                os.environ.get("WEIBO_LLM_CONFIG") or data_dir / "llm.json"
            )
        except ValueError as error:
            raise DomainError("模型配置无法解析：{0}".format(error)) from error
        return build_planner(rules, config, default_type=default_type)

    TASK_CSV_COLUMNS = [
        "id", "original_url", "stable_id", "canonical_url", "report_type",
        "explanation", "evidence", "material_hash", "state", "target_id",
        "source_uid", "published_at", "source_text", "repost_of",
        "proposal_confidence", "proposal_notes", "previous_task_id",
        "unlock_reason", "receipt_id", "error_code", "evidence_image",
        "dismiss_reason", "unknown_reviewed_at", "submitted_at", "archived_at",
        "created_at", "updated_at",
    ]

    @app.get("/api/export.json")
    async def export_json():
        snapshot = service.store.export_snapshot()
        return JSONResponse(content=snapshot)

    @app.get("/api/export.csv")
    async def export_csv():
        snapshot = service.store.export_snapshot()
        buffer = StringIO()
        writer = csv.DictWriter(buffer, fieldnames=TASK_CSV_COLUMNS)
        writer.writeheader()
        for row in snapshot["tasks"]:
            writer.writerow({k: row.get(k, "") for k in TASK_CSV_COLUMNS})
        text = buffer.getvalue()
        return JSONResponse(content={"csv": text})

    @app.get("/api/state")
    async def get_state():
        return state()

    @app.post("/api/import")
    async def import_urls(body=Body(...)):
        body = required_object(body)
        tasks = service.import_urls(parse_urls(body.get("urls", "")))
        return {"tasks": [asdict(task) for task in tasks]}

    @app.post("/api/login-sessions")
    async def register_login(body=Body(...)):
        body = required_object(body)
        if not real_mode:
            raise DomainError("登录态切换只在真实模式可用：请设置 WEIBO_MODE=real 后重启")
        async with _switch_lock:
            session = service.store.register_login_session(
                str(body.get("key", "")), label=str(body.get("label", ""))
            )
        return session

    @app.post("/api/login-session-switch")
    async def switch_login(body=Body(...)):
        if not real_mode:
            raise DomainError("登录态切换只在真实模式可用：请设置 WEIBO_MODE=real 后重启")
        async with _switch_lock:
            active = service.store.switch_login_session(
                required_positive_int(body, "login_session_id"),
                note=str(body.get("note", "")),
            )
            await _rebind_after_switch(active)
        return state()
    @app.post("/api/collect")
    async def collect(body=Body(...)):
        body = required_object(body)
        if collector is None:
            raise DomainError("抓取只在真实模式可用：请设置 WEIBO_MODE=real 后重启")
        if _switch_lock.locked():
            raise DomainError("正在切换登录态，请稍后再抓取")
        account = str(body.get("account", "")).strip()
        try:
            resolve_uid(account)
        except ValueError as error:
            raise DomainError(str(error)) from error
        days = body.get("days", 90)
        if type(days) is not int or not 1 <= days <= 365:
            raise DomainError("days must be an integer between 1 and 365")
        default_type = str(
            body.get("default_type") or os.environ.get("WEIBO_DEFAULT_REPORT_TYPE", "")
        ).strip()
        if default_type and "/" not in default_type:
            raise DomainError("default_type 需写成 一级类型/具体原因")
        rules = _rules()
        # The same rules decide which report types need an uploaded image,
        # so the confirmation gate cannot drift from the drafter.
        service.image_evidence_types = image_evidence_types(rules)
        drafter = _drafter(rules, default_type)
        tasks = await service.collect_account(
            account, collector=collector, planner_propose=drafter, days=days
        )
        payload = {
            "tasks": [asdict(task) for task in tasks],
            "drafter": drafter.summary(),
        }
        note = str(getattr(collector, "coverage_note", "") or "")
        if note:
            payload["coverage_note"] = note
        return payload

    @app.post("/api/redraft")
    async def redraft(body=Body(...)):
        """Ask the drafter again about posts already queued for review."""
        body = required_object(body)
        raw_ids = body.get("task_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise DomainError("task_ids must be a non-empty list")
        if any(type(value) is not int or value <= 0 for value in raw_ids):
            raise DomainError("task_ids must contain positive integers")
        rules = _rules()
        service.image_evidence_types = image_evidence_types(rules)
        drafter = _drafter(rules)
        redrafted, skipped = await service.redraft(
            raw_ids, planner_propose=drafter
        )
        return {
            "redrafted": [asdict(task) for task in redrafted],
            "skipped": skipped,
            "drafter": drafter.summary(),
        }

    @app.post("/api/material")
    async def material(body=Body(...)):
        task = service.update_material(
            required_task_id(body),
            report_type=str(body.get("report_type", "")),
            explanation=str(body.get("explanation", "")),
            evidence=str(body.get("evidence", "")),
        )
        return asdict(task)

    @app.post("/api/evidence-file")
    async def evidence_file(request: Request, name: str = ""):
        """Copy an uploaded image into the artifact store and return its path.

        A browser never reveals the local path of a picked file, so the few
        report types that only accept an uploaded image need this hop before
        their evidence can point at a real picture.
        """
        suffix = Path(str(name)).suffix.lower()
        if suffix not in service.image_suffixes:
            allowed = "/".join(sorted(s.lstrip(".") for s in service.image_suffixes))
            raise DomainError("证据图片只接受 " + allowed)
        payload = await request.body()
        if not payload:
            raise DomainError("证据图片为空")
        if len(payload) > MAX_EVIDENCE_BYTES:
            raise DomainError("证据图片超过 10 MB")
        folder = service.artifact_dir / "evidence"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / (uuid.uuid4().hex + suffix)
        target.write_bytes(payload)
        return {"evidence": str(target)}

    @app.post("/api/confirm")
    async def confirm(body=Body(...)):
        task = service.confirm(
            required_task_id(body),
            expected_material_hash=str(body.get("expected_material_hash", "")),
        )
        return asdict(task)

    @app.post("/api/confirm-batch")
    async def confirm_batch(body=Body(...)):
        """Confirm the exact tasks the operator reviewed in the summary list."""
        body = required_object(body)
        raw_ids = body.get("task_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise DomainError("task_ids must be a non-empty list")
        if any(type(value) is not int or value <= 0 for value in raw_ids):
            raise DomainError("task_ids must contain positive integers")
        confirmed = []
        skipped = []
        for task_id in raw_ids:
            try:
                task = service.store.get_task(task_id)
            except DomainError:
                skipped.append({"task_id": task_id, "reason": "not_found"})
                continue
            if task.state != "pending_review":
                skipped.append({"task_id": task_id, "reason": task.state})
                continue
            problem = service.material_problem(task)
            if problem:
                skipped.append({"task_id": task_id, "reason": problem})
                continue
            if task.proposal_confidence == "default":
                # A default fallback reason was never matched to the post,
                # so it has to be reviewed one by one instead of riding
                # along with a batch.
                skipped.append({"task_id": task_id, "reason": "default_proposal"})
                continue
            if "待看图" in (task.proposal_notes or ""):
                # OCR evidence the machine could not certify: the operator
                # has to look at the picture before this can ride a batch.
                skipped.append({"task_id": task_id, "reason": "needs_manual_review"})
                continue
            confirmed.append(
                asdict(
                    service.confirm(
                        task_id, expected_material_hash=task.material_hash
                    )
                )
            )
        return {"confirmed": confirmed, "skipped": skipped}

    @app.post("/api/execute")
    async def execute(body=Body(...)):
        if real_mode and not getattr(submitter, "submission_allowed", False):
            raise DomainError("真实提交未启用：请设置 WEIBO_REAL_SUBMIT=1 后重启")
        task = await service.execute_current(required_task_id(body))
        return asdict(task)

    @app.post("/api/run")
    async def run_confirmed(body=Body(...)):
        """Submit every confirmed task one at a time, stopping on the first stop."""
        body = required_object(body)
        if real_mode and not getattr(submitter, "submission_allowed", False):
            raise DomainError("真实提交未启用：请设置 WEIBO_REAL_SUBMIT=1 后重启")
        limit = body.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= 200:
            raise DomainError("limit must be an integer between 1 and 200")
        tasks = await service.run_confirmed(limit=limit)
        return {"tasks": [asdict(task) for task in tasks]}

    @app.post("/api/pause")
    async def pause(body=Body(...)):
        body = required_object(body)
        paused = body.get("paused", True)
        if not isinstance(paused, bool):
            raise DomainError("paused must be a boolean")
        service.store.set_paused(paused)
        return state()

    @app.post("/api/unknown/review")
    async def review_unknown(body=Body(...)):
        task = service.store.review_unknown(
            required_task_id(body), note=str(body.get("note", ""))
        )
        return asdict(task)

    @app.post("/api/reopen")
    async def reopen(body=Body(...)):
        """Undo a pre-click failure so the operator can retry after a fix."""
        body = required_object(body)
        note = str(body.get("note") or "").strip() or "本地预提交失败（未点击），修复后退回待审"
        return asdict(service.reopen_failed(required_task_id(body), note))

    @app.post("/api/dismiss")
    async def dismiss(body=Body(...)):
        """Call a reviewed task off as not worth reporting, with a reason."""
        return asdict(
            service.dismiss(required_task_id(body), note=str(body.get("note", "")))
        )

    @app.post("/api/dismiss-batch")
    async def dismiss_batch(body=Body(...)):
        """Call off several reviewed tasks at once with one shared reason."""
        body = required_object(body)
        raw_ids = body.get("task_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise DomainError("task_ids must be a non-empty list")
        if any(type(value) is not int or value <= 0 for value in raw_ids):
            raise DomainError("task_ids must contain positive integers")
        note = str(body.get("note", ""))
        dismissed = []
        skipped = []
        for task_id in raw_ids:
            try:
                dismissed.append(asdict(service.dismiss(task_id, note=note)))
            except DomainError as error:
                skipped.append({"task_id": task_id, "reason": str(error)})
        return {"dismissed": dismissed, "skipped": skipped}

    @app.post("/api/reopen-dismissed")
    async def reopen_dismissed(body=Body(...)):
        """Undo a call-off so the task is reviewed again."""
        return asdict(
            service.reopen_dismissed(
                required_task_id(body), note=str(body.get("note", ""))
            )
        )


    @app.post("/api/archive")
    async def archive(body=Body(...)):
        """Fold a finished task out of the active queue, with a reason."""
        return asdict(
            service.archive(required_task_id(body), note=str(body.get("note", "")))
        )

    @app.post("/api/archive-batch")
    async def archive_batch(body=Body(...)):
        """Fold several finished tasks at once with one shared reason."""
        body = required_object(body)
        raw_ids = body.get("task_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise DomainError("task_ids must be a non-empty list")
        if any(type(value) is not int or value <= 0 for value in raw_ids):
            raise DomainError("task_ids must contain positive integers")
        result = service.archive_many(raw_ids, note=str(body.get("note", "")))
        return {
            "archived": [asdict(task) for task in result["archived"]],
            "skipped": result["skipped"],
        }

    @app.post("/api/unarchive")
    async def unarchive(body=Body(...)):
        """Bring a folded task back into the active queue, with a reason."""
        return asdict(
            service.unarchive(required_task_id(body), note=str(body.get("note", "")))
        )

    @app.post("/api/unlock")
    async def unlock(body=Body(...)):
        task = service.unlock_repeat(
            required_task_id(body),
            report_type=str(body.get("report_type", "")),
            explanation=str(body.get("explanation", "")),
            evidence=str(body.get("evidence", "")),
            reason=str(body.get("reason", "")),
            approved=body.get("approved") is True,
        )
        return asdict(task)

    @app.get("/api/collected-image/{task_id}")
    async def collected_image(task_id: int):
        """Serve the fetched picture an image post was judged on, read-only.

        This is the manual-review picture behind the OCR notes; it is never
        the submission receipt, which keeps its own endpoint below.
        """
        task = service.store.get_task(task_id)
        evidence = str(task.evidence or "").strip()
        if not evidence:
            raise HTTPException(status_code=404, detail="evidence not found")
        path = Path(evidence)
        if not path.is_absolute():
            path = service.artifact_dir / path
        resolved = path.resolve()
        if not resolved.is_relative_to(service.artifact_dir.resolve()) or not resolved.is_file():
            raise HTTPException(status_code=404, detail="evidence not found")
        return FileResponse(resolved)

    @app.get("/api/evidence/{task_id}")
    async def evidence(task_id: int):
        task = service.store.get_task(task_id)
        if not task.evidence_image:
            raise HTTPException(status_code=404, detail="evidence not found")
        path = (service.artifact_dir / task.evidence_image).resolve()
        if not path.is_relative_to(service.artifact_dir.resolve()) or not path.is_file():
            raise HTTPException(status_code=404, detail="evidence not found")
        return FileResponse(path)

    return app
