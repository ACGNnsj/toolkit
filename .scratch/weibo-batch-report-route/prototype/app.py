import os
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import Body, FastAPI
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from playwright.async_api import (
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from core import PrototypeError, ReportService, SQLiteStore, SubmissionResult, PreSubmitError


ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
SCENARIOS = {"success", "pre-submit-failure", "no-receipt", "captcha", "selector-drift"}


class SessionOwner:
    """The only owner of the visible, persistent fixture browser session."""

    def __init__(
        self,
        fixture_base_url,
        profile_dir,
        headless=False,
        executable_path=None,
        receipt_timeout_ms=5000,
    ):
        if (urlsplit(fixture_base_url).hostname or "") not in LOOPBACK_HOSTS:
            raise ValueError("fixture base URL must be loopback")
        self.fixture_base_url = fixture_base_url.rstrip("/")
        self.profile_dir = Path(profile_dir)
        self.headless = headless
        self.executable_path = executable_path
        self.receipt_timeout_ms = receipt_timeout_ms
        self.call_count = 0
        self.click_count = 0
        self.blocked_urls = []
        self._playwright = None
        self._context = None
        self._page = None

    async def _network_guard(self, route):
        url = route.request.url
        parsed = urlsplit(url)
        if parsed.scheme in {"about", "blob", "data"} or (parsed.hostname or "") in LOOPBACK_HOSTS:
            await route.continue_()
        else:
            self.blocked_urls.append(url)
            await route.abort()

    async def _ensure_page(self):
        if self._page is not None and not self._page.is_closed():
            return self._page
        if self._context is None:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self._playwright = await async_playwright().start()
            kwargs = {
                "user_data_dir": str(self.profile_dir),
                "headless": self.headless,
                "viewport": {"width": 1100, "height": 800},
                "service_workers": "block",
            }
            if self.executable_path:
                kwargs["executable_path"] = self.executable_path
            self._context = await self._playwright.chromium.launch_persistent_context(**kwargs)
            await self._context.route("**/*", self._network_guard)
            self._context.set_default_timeout(5000)
        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()
        return self._page

    async def _capture(self, page, task, artifact_dir, label):
        path = Path(artifact_dir) / f"task-{task.id}-{label}.png"
        try:
            await page.screenshot(path=str(path), full_page=True)
            return str(path)
        except PlaywrightError:
            return None

    async def submit(self, task, artifact_dir, on_click):
        self.call_count += 1
        page = await self._ensure_page()
        scenario = parse_qs(urlsplit(task.original_url).query).get("fixture", ["success"])[0]
        if scenario not in SCENARIOS:
            raise PreSubmitError("unknown local fixture scenario")
        if scenario == "pre-submit-failure" and self.call_count == 1:
            raise PreSubmitError("fixture navigation failed before submission")

        clicked = False
        try:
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

            if await page.locator("#submit-report").count() != 1:
                image = await self._capture(page, task, artifact_dir, "selector-drift")
                return SubmissionResult(
                    "failed", error_code="selector_drift", pause=True, evidence_image=image
                )

            await page.locator("#submit-report").click()
            clicked = True
            self.click_count += 1
            on_click()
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
            raise PreSubmitError(str(error)) from error

    async def close(self):
        if self._context is not None:
            await self._context.close()
            self._context = None
            self._page = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None


def create_app(service, owner):
    @asynccontextmanager
    async def lifespan(_):
        yield
        await owner.close()

    app = FastAPI(title="单条举报闭环原型", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    def state():
        return {
            "tasks": [asdict(task) for task in service.store.list_tasks()],
            "paused": service.store.queue_paused(),
            "last_submit_at": service.store.last_submit_at(),
            "interval_seconds": service.interval_seconds,
            "daily_limit": service.daily_limit,
        }

    @app.exception_handler(PrototypeError)
    async def prototype_error(_, error):
        return JSONResponse(status_code=409, content={"detail": str(error)})

    @app.exception_handler(KeyError)
    async def missing_task(_, error):
        return JSONResponse(status_code=404, content={"detail": f"missing task: {error}"})

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/fixture/{scenario}", response_class=HTMLResponse)
    async def fixture(scenario):
        if scenario not in SCENARIOS:
            return HTMLResponse("unknown fixture", status_code=404)
        return HTMLResponse((STATIC / "fixture.html").read_text(encoding="utf-8"))

    @app.get("/api/state")
    async def get_state():
        return state()

    @app.post("/api/import")
    async def import_urls(body=Body(...)):
        urls = body.get("urls", "")
        if isinstance(urls, str):
            urls = urls.splitlines()
        tasks = service.import_urls(urls)
        return {"tasks": [asdict(task) for task in tasks]}

    @app.post("/api/material")
    async def material(body=Body(...)):
        task = service.update_material(
            int(body["task_id"]),
            str(body.get("report_type", "")),
            str(body.get("explanation", "")),
            str(body.get("evidence", "")),
        )
        return asdict(task)

    @app.post("/api/confirm")
    async def confirm(body=Body(...)):
        return asdict(service.confirm(int(body["task_id"])))

    @app.post("/api/execute")
    async def execute(body=Body(...)):
        task = await service.execute_current(int(body["task_id"]))
        return asdict(task)

    @app.post("/api/pause")
    async def pause(body=Body(...)):
        service.store.set_paused(bool(body.get("paused", True)))
        return state()

    @app.post("/api/unlock")
    async def unlock(body=Body(...)):
        task = service.unlock_repeat(
            int(body["task_id"]),
            str(body.get("new_evidence", "")),
            bool(body.get("approved", False)),
        )
        return asdict(task)

    return app


def create_default_app():
    data_dir = Path(os.environ.get("PROTOTYPE_DATA_DIR", ROOT / ".artifacts"))
    owner = SessionOwner(
        fixture_base_url=os.environ.get("PROTOTYPE_FIXTURE_BASE_URL", "http://127.0.0.1:8000"),
        profile_dir=data_dir / "chromium-profile",
        headless=False,
        executable_path=os.environ.get("PROTOTYPE_CHROMIUM_EXECUTABLE"),
    )
    store = SQLiteStore(data_dir / "prototype.sqlite3")
    service = ReportService(store, owner, artifact_dir=data_dir / "evidence")
    return create_app(service, owner)


app = create_default_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=False)
