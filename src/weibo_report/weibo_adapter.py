"""Real-site Weibo complaint adapter driven through the desktop complaint form.

The adapter opens https://service.account.weibo.com/reportspam directly with the
status id taken from the user supplied post URL, selects the complaint reason
chain, fills the visible explanation field, uploads evidence when the selected
reason requires it and finally clicks the submit control.

It follows the ReportService submit contract: on_click() must be committed
before the click invocation, and any failure after that point is reported as
unknown so the report is never replayed automatically.
"""

import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

from .core import DomainError, PreSubmitError, SubmissionResult, canonicalize, redact_sensitive

REAL_REPORT_BASE = "https://service.account.weibo.com"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
ALLOWED_HOST_SUFFIXES = ("weibo.com", "weibo.cn", "sinajs.cn", "sinaimg.cn")
CLASS_SELECTOR = "li[node-type=classNode]"
TAG_SELECTOR = "li[node-type=tagNode]"
TEXTAREA_SELECTOR = "textarea[node-type=textEl]"
SUBMIT_SELECTOR = "a.mod-btn[node-type=subBtn]"
REAL_AUTH_VALUE_SELECTOR = "input[node-type=userRealAuthVal]"
CONTINUE_SELECTOR = "[node-type=continueReportBtn] button"
CAPTCHA_SELECTORS = (
    "#captcha",
    "#waf_captcha",
    "#captcha_box",
    "#waf_captcha_box",
    ".verify-wrap",
    ".nc-container",
    "#nc_1_wrapper",
    ".g-recaptcha",
)
MAX_EXPLANATION_LENGTH = 140
B62_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
SELF_REPORT_MARKER = "无法投诉自己"
# A target the platform already restricted still opens a complaint page, but
# the page is a status notice instead of the form: there is nothing left to
# submit, so the run must stop instead of reporting selector drift.
RESTRICTED_MARKER = "该内容已被限制展示"
# Refusal notices are short standalone blocks. Matching the marker against
# the whole page would also hit the reported post body, so a target that
# merely quotes the wording would be misread as a refusal.
NOTICE_MAX_LENGTH = 60
NOTICE_JS = r"""() => {
  const panels = Array.from(document.querySelectorAll('.mod-warp'));
  const roots = panels.length ? panels : [document.body];
  const out = [];
  for (const root of roots) {
    const nodes = root.querySelectorAll("p, span, div, h1, h2, h3, h4, li");
    for (const node of nodes) {
      if (node.children.length) continue;
      const text = (node.textContent || "").replace(/\s+/g, " ").trim();
      if (text) out.push(text);
    }
  }
  return out;
}"""


class Halted(Exception):
    """Carries a terminal SubmissionResult for a detected page level fault."""

    def __init__(self, result):
        super().__init__(result.error_code or "halted")
        self.result = result


def parse_report_chain(report_type: str) -> list[str]:
    """Split the operator supplied reason chain into 一级类型/具体原因[/说明]."""
    parts = [part.strip() for part in str(report_type or "").split("/") if part.strip()]
    if len(parts) < 2:
        raise PreSubmitError("举报类型需写成 一级类型/具体原因")
    if len(parts) > 3:
        raise PreSubmitError("举报类型最多三级：一级类型/具体原因/说明")
    return parts


def status_id_of(url: str) -> str:
    """Return the stable status id used as the complaint rid."""
    target = canonicalize(url)
    if target is None:
        raise PreSubmitError("无法从链接识别微博目标")
    return target.stable_id.split(":", 1)[1]


def mid_from_mblogid(mblogid: str) -> str | None:
    """Convert the base62 mblogid from a post URL into the numeric mid the form uses."""
    if not mblogid or any(ch not in B62_ALPHABET for ch in mblogid):
        return None

    def decode(chunk):
        value = 0
        for ch in chunk:
            value = value * 62 + B62_ALPHABET.index(ch)
        return value

    groups = []
    rest = mblogid
    while len(rest) > 4:
        groups.insert(0, rest[-4:])
        rest = rest[:-4]
    groups.insert(0, rest)
    return str(decode(groups[0])) + "".join(
        str(decode(group)).rjust(7, "0") for group in groups[1:]
    )


def author_uid_of(url: str) -> str | None:
    """Return the author uid when the operator supplied a /<uid>/<mblogid> post URL."""
    try:
        parsed = urlsplit(str(url).strip())
    except ValueError:
        return None
    if (parsed.hostname or "").lower() not in {"weibo.com", "www.weibo.com"}:
        return None
    match = re.fullmatch(r"/(\d{5,20})/[A-Za-z0-9]{6,32}/?", parsed.path or "")
    return match.group(1) if match else None


class WeiboAdapter:
    """Drives the real Weibo complaint form for one task at a time."""

    def __init__(
        self,
        base_url=REAL_REPORT_BASE,
        profile_dir=None,
        cookies_path=None,
        headless=False,
        executable_path=None,
        submit_enabled=False,
        receipt_timeout_ms=15000,
        action_timeout_ms=8000,
        extra_query=None,
    ):
        parsed = urlsplit(str(base_url))
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("report base URL must be an http(s) URL")
        if parsed.username or parsed.password:
            raise ValueError("report base URL must not carry credentials")
        self.base_url = str(base_url).rstrip("/")
        self.loopback_only = parsed.hostname in LOOPBACK_HOSTS
        self.profile_dir = Path(profile_dir) if profile_dir else Path("data/chromium-profile")
        self.cookies_path = Path(cookies_path) if cookies_path else None
        self.headless = headless
        self.executable_path = executable_path
        self.submit_enabled = bool(submit_enabled)
        self.receipt_timeout_ms = receipt_timeout_ms
        self.action_timeout_ms = action_timeout_ms
        self.extra_query = dict(extra_query or {})
        self.call_count = 0
        self.click_count = 0
        self.dialog_count = 0
        self.blocked_hosts = []
        # Set when the notice probe could not read the page at all: the
        # refusal check then degrades to selector drift, and the evidence
        # image label says so instead of hiding the failed read.
        self.notice_error = ""
        self._playwright = None
        self._context = None
        self._page = None

    @property
    def submission_allowed(self) -> bool:
        return self.submit_enabled

    @property
    def real_submission_enabled(self) -> bool:
        return self.submit_enabled

    def _host_allowed(self, host: str) -> bool:
        if self.loopback_only:
            return host in LOOPBACK_HOSTS
        return any(
            host == suffix or host.endswith("." + suffix) for suffix in ALLOWED_HOST_SUFFIXES
        )

    async def _network_guard(self, route):
        parsed = urlsplit(route.request.url)
        if parsed.scheme in {"about", "blob", "data", "chrome"} or self._host_allowed(
            parsed.hostname or ""
        ):
            await route.continue_()
        else:
            self.blocked_hosts.append(parsed.hostname or "")
            await route.abort()

    async def _apply_cookies(self):
        if self.cookies_path is None or not self.cookies_path.is_file():
            return 0
        raw = json.loads(self.cookies_path.read_text(encoding="utf-8"))
        items = raw if isinstance(raw, list) else raw.get("cookies", [])
        cookies = []
        for item in items:
            domain = str(item.get("domain") or "")
            if domain and not self._host_allowed(domain.lstrip(".")):
                continue
            cookie = {
                "name": item["name"],
                "value": item["value"],
                "domain": domain,
                "path": item.get("path") or "/",
            }
            expires = item.get("expires")
            if isinstance(expires, (int, float)) and expires > 0:
                cookie["expires"] = expires
            if item.get("httpOnly"):
                cookie["httpOnly"] = True
            if item.get("secure"):
                cookie["secure"] = True
            same_site = item.get("sameSite")
            if same_site in {"Strict", "Lax", "None"}:
                cookie["sameSite"] = same_site
            cookies.append(cookie)
        if cookies:
            await self._context.add_cookies(cookies)
        return len(cookies)

    async def _on_dialog(self, dialog):
        self.dialog_count += 1
        try:
            await dialog.accept()
        except PlaywrightError:
            pass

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
                "viewport": {"width": 1280, "height": 900},
                "service_workers": "block",
            }
            if self.executable_path:
                kwargs["executable_path"] = self.executable_path
            try:
                self._context = await self._playwright.chromium.launch_persistent_context(**kwargs)
                await self._context.route("**/*", self._network_guard)
                self._context.set_default_timeout(self.action_timeout_ms)
                await self._apply_cookies()
            except Exception:
                await self.close()
                raise
        self._page = (
            self._context.pages[0] if self._context.pages else await self._context.new_page()
        )
        self._page.on("dialog", self._on_dialog)
        return self._page

    async def _capture(self, page, task, artifact_dir, label):
        directory = Path(artifact_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "task-{0}-{1}.png".format(task.id, label)
        try:
            await page.screenshot(path=str(path), full_page=True)
            return path.relative_to(directory).as_posix()
        except PlaywrightError:
            return None

    async def _select_class(self, page, title):
        items = page.locator(CLASS_SELECTOR)
        total = await items.count()
        if total == 0:
            raise Halted(
                SubmissionResult("failed", error_code="selector_drift", pause=True)
            )
        for index in range(total):
            item = items.nth(index)
            item_title = (await item.get_attribute("title") or "").strip()
            item_text = (await item.text_content() or "").strip()
            if item_title == title or item_text == title or title in item_text:
                await item.click()
                return item
        raise PreSubmitError("未找到一级举报类型：{0}".format(title))

    async def _select_tag(self, page, class_id, title):
        # A page with no specific reasons at all is form drift, not a bad
        # task: stop and pause instead of degrading to a retryable
        # pre-submit error that would mask a broken selector.
        items = page.locator(TAG_SELECTOR)
        total = await items.count()
        if total == 0:
            raise Halted(
                SubmissionResult("failed", error_code="selector_drift", pause=True)
            )
        for index in range(total):
            item = items.nth(index)
            if (await item.get_attribute("parent_class_id") or "") != class_id:
                continue
            item_text = (await item.text_content() or "").strip()
            if item_text == title or title in item_text:
                await item.click()
                return item
        raise PreSubmitError("未找到具体原因：{0}".format(title))

    async def _second_stage_shown(self, page):
        """True when the reason selection already opened the second stage.

        The real form has two shapes: some reasons open the second stage on
        their own (the submit control is already visible and no continue
        control is offered), others need the 继续投诉 control first.
        """
        for selector in (TEXTAREA_SELECTOR, SUBMIT_SELECTOR):
            locator = page.locator(selector)
            if await locator.count() and await locator.first.is_visible():
                return True
        return False

    async def _expand_form(self, page, task, artifact_dir):
        """Open the second stage of the real form.

        The second stage is the only place the explanation field and the submit
        control become usable. Some reasons open it on their own, so the
        continue control is only required while the second stage is not shown
        yet: a missing or inert continue button is then a form fault, and the
        run stops before clicking submit instead of guessing another control.
        """
        if await self._second_stage_shown(page):
            return
        button = page.locator(CONTINUE_SELECTOR)
        if await button.count() != 1 or not await button.first.is_visible():
            image = await self._capture(page, task, artifact_dir, "selector-drift")
            raise Halted(
                SubmissionResult(
                    "failed", error_code="selector_drift", pause=True, evidence_image=image
                )
            )
        await button.first.click()
        # Reasons with toggleeditor=0 never show the explanation box, so the
        # submit control becoming visible is the other valid expansion signal.
        deadline = time.monotonic() + self.action_timeout_ms / 1000
        while time.monotonic() < deadline:
            if await self._second_stage_shown(page):
                return
            await page.wait_for_timeout(150)
        image = await self._capture(page, task, artifact_dir, "selector-drift")
        raise Halted(
            SubmissionResult(
                "failed", error_code="selector_drift", pause=True, evidence_image=image
            )
        )

    async def _ensure_explanation_box(self, page):
        textarea = page.locator(TEXTAREA_SELECTOR)
        if await textarea.count() == 0:
            return False
        return await textarea.is_visible()

    async def _handle_real_auth(self, page, task, artifact_dir):
        field = page.locator(REAL_AUTH_VALUE_SELECTOR)
        if await field.count() != 1:
            raise PreSubmitError("未找到实名认证状态字段")
        value = (await field.input_value() or "").strip()
        if value not in {"", "0"}:
            return
        button = page.locator("a[node-type=isUserRealAuthNodeButtonEl]")
        if await button.count() and await button.is_visible():
            await button.click()
        deadline = time.monotonic() + self.action_timeout_ms / 1000
        while time.monotonic() < deadline:
            value = (await field.input_value() or "").strip()
            if value not in {"", "0"}:
                return
            await page.wait_for_timeout(250)
        image = await self._capture(page, task, artifact_dir, "real-auth-required")
        raise Halted(
            SubmissionResult(
                "failed", error_code="real_auth_required", pause=True, evidence_image=image
            )
        )

    async def _handle_evidence(self, page, task, tag_node):
        uploader = await tag_node.get_attribute("images-uploader")
        needs_url = await tag_node.get_attribute("is_evidence_url")
        evidence = str(task.evidence or "").strip()
        if uploader == "1" and needs_url == "1":
            raise PreSubmitError("该举报原因同时需要证据文件与来源链接，当前只支持单一证据字段")
        if uploader == "1":
            path = Path(evidence)
            if not evidence or not path.is_file():
                raise PreSubmitError("该举报原因需要上传证据图片文件")
            control = page.locator("#file")
            if await control.count() != 1:
                raise PreSubmitError("未找到证据上传控件")
            await control.set_input_files(str(path))
        elif needs_url == "1":
            if not re.match(r"^https?://", evidence):
                raise PreSubmitError("该举报原因需要填写参考来源链接")
            field = page.locator("#originalUrlTextEl")
            if await field.count() != 1:
                raise PreSubmitError("未找到参考来源链接输入框")
            await field.fill(evidence, force=True)

    async def _wait_submit_ready(self, page, task, artifact_dir):
        buttons = page.locator(SUBMIT_SELECTOR)
        deadline = time.monotonic() + self.action_timeout_ms / 1000
        while time.monotonic() < deadline:
            total = await buttons.count()
            for index in range(total):
                button = buttons.nth(index)
                action_type = await button.get_attribute("action-type")
                if action_type == "submit" and await button.is_visible():
                    return button
            await page.wait_for_timeout(200)
        image = await self._capture(page, task, artifact_dir, "selector-drift")
        raise Halted(
            SubmissionResult(
                "failed", error_code="selector_drift", pause=True, evidence_image=image
            )
        )

    async def _notice_texts(self, page):
        """The short standalone lines the page shows instead of the form."""
        try:
            texts = await page.evaluate(NOTICE_JS)
        except PlaywrightError as error:
            self.notice_error = str(error)
            return []
        self.notice_error = ""
        # Length alone would drop a real refusal whose notice and its long
        # explanation share one block, so a block that opens with a marker
        # is kept whatever its length; only unrelated long bodies are cut.
        return [
            str(text)
            for text in texts or []
            if len(str(text)) <= NOTICE_MAX_LENGTH
            or str(text).startswith((SELF_REPORT_MARKER, RESTRICTED_MARKER))
        ]

    @staticmethod
    def _notice_code(notices):
        for marker_text, code in (
            (SELF_REPORT_MARKER, "self_report"),
            (RESTRICTED_MARKER, "already_restricted"),
        ):
            if any(marker_text in text for text in notices):
                return code
        return None

    async def _assert_not_self_report(self, page, task, artifact_dir):
        """Stop when the page has no form because of the target itself.

        Two page states replace the form: the operator pointed the tool at their
        own post, and the platform already restricted the post after earlier
        complaints. Both are facts about the target, not selector drift, so they
        stop the queue with their own error code.
        """
        # The form settles it: a refusal page never renders the reason list,
        # so a rendered form means the page is submittable no matter what the
        # post body quotes. Only a page without the form is read as a refusal.
        # Wait out the whole window instead of stopping at the first notice:
        # a refusal notice can render before the reason list, and a post that
        # quotes the wording would then be read as a refusal.
        deadline = time.monotonic() + min(3.0, self.action_timeout_ms / 1000)
        while time.monotonic() < deadline:
            if await page.locator(CLASS_SELECTOR).count():
                return
            await page.wait_for_timeout(150)
        if await page.locator(CLASS_SELECTOR).count():
            return
        code = self._notice_code(await self._notice_texts(page))
        if code:
            image = await self._capture(page, task, artifact_dir, code.replace("_", "-"))
            raise Halted(
                SubmissionResult(
                    "failed", error_code=code, pause=True, evidence_image=image
                )
            )

    async def _assert_target_identity(self, page, task, artifact_dir, rid):
        """Verify the hidden form state still points at the requested post."""
        field = page.locator("#extra_data")
        if await field.count() != 1:
            image = await self._capture(page, task, artifact_dir, "login-expired")
            raise Halted(
                SubmissionResult(
                    "failed", error_code="login_expired", pause=True, evidence_image=image
                )
            )
        raw = (await field.first.get_attribute("value") or "").strip()
        params = dict(parse_qsl(raw))
        # Link shape decides the encoding: a /detail/<mid> or m.weibo.cn/status/<mid>
        # link already carries the numeric mid the form expects, while a base62
        # mblogid needs converting. A purely numeric mblogid would be read as a
        # mid here, which fails closed as target_mismatch rather than mis-clicking.
        expected_mid = rid if rid.isdigit() else mid_from_mblogid(rid)
        mismatch = []
        if expected_mid and params.get("rid") != expected_mid:
            mismatch.append("rid")
        author = author_uid_of(task.original_url)
        if author and params.get("r_uid") != author:
            # A missing r_uid cannot confirm the author, so it fails closed too.
            mismatch.append("r_uid")
        if mismatch:
            image = await self._capture(page, task, artifact_dir, "target-mismatch")
            raise Halted(
                SubmissionResult(
                    "failed", error_code="target_mismatch", pause=True, evidence_image=image
                )
            )
        return params

    async def _prepare(self, task, artifact_dir):
        page = await self._ensure_page()
        rid = status_id_of(task.original_url)
        query = {"rid": rid, "type": "1"}
        query.update(self.extra_query)
        url = "{0}/reportspam?{1}".format(
            self.base_url,
            "&".join("{0}={1}".format(key, value) for key, value in query.items()),
        )
        await page.goto(url, wait_until="domcontentloaded")
        # The platform renders a refusal page instead of the form when the
        # operator points the tool at their own post.
        await self._assert_not_self_report(page, task, artifact_dir)
        try:
            await page.locator(CLASS_SELECTOR).first.wait_for(
                state="attached", timeout=self.action_timeout_ms
            )
        except PlaywrightTimeoutError:
            # A failed notice read would otherwise look like plain drift.
            tag = "selector-drift" if not self.notice_error else "selector-drift-notice-unreadable"
            image = await self._capture(page, task, artifact_dir, tag)
            raise Halted(
                SubmissionResult(
                    "failed", error_code="selector_drift", pause=True, evidence_image=image
                )
            )

        extra = await self._assert_target_identity(page, task, artifact_dir, rid)

        for selector in CAPTCHA_SELECTORS:
            marker = page.locator(selector)
            if await marker.count() and await marker.is_visible():
                image = await self._capture(page, task, artifact_dir, "captcha")
                raise Halted(
                    SubmissionResult(
                        "failed", error_code="captcha", pause=True, evidence_image=image
                    )
                )

        chain = parse_report_chain(task.report_type)
        class_node = await self._select_class(page, chain[0])
        class_id = await class_node.get_attribute("class_id")
        tag_node = await self._select_tag(page, class_id, chain[1])
        tag_id = await tag_node.get_attribute("tag_id")
        tag_tip = (await tag_node.get_attribute("tip_str") or "")
        if len(chain) == 3 and chain[2] not in tag_tip:
            raise PreSubmitError("具体原因说明与页面不一致")

        # Tag presence is re-checked after selection: a tag list that
        # vanished mid-flow is drift, and downstream steps must not run.
        if await page.locator(TAG_SELECTOR).count() == 0:
            raise Halted(
                SubmissionResult("failed", error_code="selector_drift", pause=True)
            )
        needs_explanation = (await tag_node.get_attribute("toggleeditor")) != "0"
        await self._expand_form(page, task, artifact_dir)
        if needs_explanation:
            if not await self._ensure_explanation_box(page):
                # The reason needs the box but the page never rendered it: treat
                # it as a form fault and pause instead of a retryable pre-submit error.
                image = await self._capture(page, task, artifact_dir, "selector-drift")
                raise Halted(
                    SubmissionResult(
                        "failed", error_code="selector_drift", pause=True, evidence_image=image
                    )
                )
            explanation = str(task.explanation or "").strip()
            if not explanation:
                raise PreSubmitError("说明不能为空")
            if len(explanation) > MAX_EXPLANATION_LENGTH:
                raise PreSubmitError("说明不能超过 {0} 字".format(MAX_EXPLANATION_LENGTH))
            placeholder = (
                await page.locator(TEXTAREA_SELECTOR).first.get_attribute("placeholder") or ""
            ).strip()
            if placeholder and explanation == placeholder:
                raise PreSubmitError("说明不能与页面提示语相同")
            await page.locator(TEXTAREA_SELECTOR).fill(explanation)

        chk = page.locator("input[name=chk]")
        if await chk.count():
            if not await chk.first.is_checked():
                await chk.first.check(force=True)

        if (await tag_node.get_attribute("is_user_real_auth")) == "1":
            await self._handle_real_auth(page, task, artifact_dir)
        await self._handle_evidence(page, task, tag_node)
        button = await self._wait_submit_ready(page, task, artifact_dir)
        info = {
            "rid": rid,
            "mid": extra.get("rid"),
            "r_uid": extra.get("r_uid"),
            "class_id": class_id,
            "class_title": chain[0],
            "tag_id": tag_id,
            "tag_title": chain[1],
            "tag_tip": tag_tip,
            "url": page.url,
        }
        return page, button, info

    async def prepare(self, task, artifact_dir):
        """Fill the complaint form without clicking submit (read-only probe)."""
        try:
            page, _button, info = await self._prepare(task, artifact_dir)
        except Halted as halted:
            return {"halted": halted.result.error_code, "result": halted.result.outcome}
        image = await self._capture(page, task, artifact_dir, "prepared")
        info["evidence_image"] = image
        return info

    async def submit(self, task, artifact_dir, on_click):
        self.call_count += 1
        clicked = False
        page = None
        try:
            page, button, _info = await self._prepare(task, artifact_dir)

            # Commit clicked_at first; only a successful callback permits the click.
            on_click()
            clicked = True
            self.click_count += 1
            await button.click(no_wait_after=True)

            try:
                await page.wait_for_url(
                    lambda url: urlsplit(url).path.rstrip("/").endswith("/success"),
                    timeout=self.receipt_timeout_ms,
                )
            except PlaywrightTimeoutError:
                image = await self._capture(page, task, artifact_dir, "no-receipt")
                return SubmissionResult("unknown", error_code="no_receipt", evidence_image=image)

            receipt = page.url
            params = dict(parse_qsl(urlsplit(receipt).query))
            if not all(params.get(key) for key in ("type", "from", "cat")):
                image = await self._capture(page, task, artifact_dir, "no-receipt")
                return SubmissionResult("unknown", error_code="no_receipt", evidence_image=image)
            image = await self._capture(page, task, artifact_dir, "submitted")
            return SubmissionResult("submitted", receipt_id=receipt, evidence_image=image)
        except Halted as halted:
            return halted.result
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