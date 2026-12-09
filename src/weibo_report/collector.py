"""Collect one Weibo account's posts inside the complaint window.

The collector only reads the account timeline: it never opens the complaint
form and never clicks anything. Every post it returns still has to pass the
operator's confirmation before the queue can submit it.
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from .core import DomainError

BEIJING = timezone(timedelta(hours=8))
# Absolute card titles only. Relative wording ("2 小时前") and year-less
# "12-5 22:51" stay unparsed: filling in the missing parts would be a guess,
# and the window filter has to stay exact.
DATETIME_FORMATS = (
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y-%m-%d",
    "%Y/%m/%d",
)
UID_RE = re.compile(r"^\d{5,20}$")
POST_PATH_RE = re.compile(r"^/(\d{5,20})/([A-Za-z0-9]{6,32})/?$")
STATUS_PATH_RE = re.compile(r"^/(?:status|detail)/([A-Za-z0-9]{6,32})/?$")
PROFILE_PATH_RE = re.compile(r"^/u/(\d{5,20})/?$")
PROFILE_HOSTS = {"weibo.com", "www.weibo.com", "m.weibo.cn"}
POST_HOSTS = {"weibo.com", "www.weibo.com"}
# A card also links to other sites; only weibo links may become a post.
LINK_HOSTS = PROFILE_HOSTS
COOKIE_SUFFIXES = ("weibo.com", "weibo.cn")
DEFAULT_DAYS = 90

EXTRACT_JS = """() => Array.from(document.querySelectorAll('article')).map(card => ({
  times: Array.from(card.querySelectorAll('a[title]')).map(node => node.getAttribute('title') || ''),
  links: Array.from(card.querySelectorAll('a[href]')).map(node => node.getAttribute('href') || ''),
  pics: Array.from(card.querySelectorAll('img')).map(node => node.currentSrc || node.src || ''),
  text: card.innerText || ''
}))"""


@dataclass(frozen=True)
class CollectedPost:
    url: str
    status_id: str
    published_at: str
    text: str
    repost_of: str | None
    author_uid: str = ""
    pics: tuple = ()


def resolve_uid(account: str) -> str:
    """Accept a bare uid or a profile URL and return the numeric uid."""
    value = str(account or "").strip()
    if UID_RE.match(value):
        return value
    if not value:
        raise ValueError("account is required")
    try:
        parsed = urlsplit(value if "://" in value else "https://" + value)
    except ValueError as error:
        raise ValueError("account is not a uid or weibo profile URL") from error
    if (parsed.hostname or "").lower() not in PROFILE_HOSTS:
        raise ValueError("account must be a weibo.com profile URL")
    match = re.match(r"^/(?:u/)?(\d{5,20})/?$", parsed.path or "")
    if match is None:
        raise ValueError("account must be a weibo.com profile URL")
    return match.group(1)


def _absolute(href: str) -> str:
    if href.startswith("//"):
        return "https:" + href
    if href.startswith("/"):
        return "https://weibo.com" + href
    return href


def _allowed_links(card):
    """Yield the (host, path) pairs of the card links that point at weibo."""
    for raw in card.get("links", []) or []:
        href = _absolute(str(raw or "").strip())
        if not href:
            continue
        try:
            parts = urlsplit(href)
        except ValueError:
            continue
        host = (parts.hostname or "").lower()
        if host not in LINK_HOSTS:
            continue
        yield host, parts.path or ""


def _post_link_ids(card):
    """Return the status ids a card links to, used to spot timeline growth."""
    ids = set()
    for host, path in _allowed_links(card):
        if host in POST_HOSTS:
            match = POST_PATH_RE.match(path)
            if match:
                ids.add(match.group(2))
        else:
            match = STATUS_PATH_RE.match(path)
            if match:
                ids.add(match.group(1))
    return ids


def parse_published(value: str) -> str | None:
    """Turn the card's title timestamp into an ISO string in Beijing time."""
    text = " ".join(str(value or "").split())
    if not text:
        return None
    for pattern in DATETIME_FORMATS:
        try:
            moment = datetime.strptime(text, pattern)
        except ValueError:
            continue
        return moment.replace(tzinfo=BEIJING).isoformat()
    return None


def parse_cards(cards, uid: str) -> list[CollectedPost]:
    """Parse raw card dictionaries into posts owned by ``uid``."""
    posts = []
    seen = set()
    for card in cards or []:
        published_at = None
        for candidate in card.get("times", []):
            published_at = parse_published(candidate)
            if published_at:
                break
        if published_at is None:
            continue
        links = list(_allowed_links(card))
        # The card author link names who posted it. A mobile status link
        # carries no uid of its own, so this link decides whose post it is.
        author_uid = None
        for host, path in links:
            profile = PROFILE_PATH_RE.match(path)
            if profile:
                author_uid = profile.group(1)
                break
        own = None
        repost_of = None
        for host, path in links:
            if host in POST_HOSTS:
                match = POST_PATH_RE.match(path)
                if match is None:
                    continue
                link_uid, status_id = match.group(1), match.group(2)
                url = "https://{0}{1}".format(host, path)
                if link_uid == uid:
                    if own is None:
                        own = (url, status_id)
                elif repost_of is None:
                    repost_of = url
                continue
            match = STATUS_PATH_RE.match(path)
            if match is None:
                continue
            status_id = match.group(1)
            url = "https://{0}{1}".format(host, path)
            if author_uid == uid:
                if own is None:
                    own = (url, status_id)
            elif author_uid is not None and repost_of is None:
                repost_of = url
        if own is None:
            continue
        own_url, status_id = own
        if own_url in seen:
            continue
        seen.add(own_url)
        # Only the first distinct image survives: a 9-grid post carries the
        # same src repeated per cell, and OCR later only ever looks at the
        # one image we download anyway.
        pics = []
        for raw in card.get("pics", []) or []:
            url = _absolute(str(raw or "").strip())
            if url and url.startswith("https://") and url not in pics:
                pics.append(url)
        posts.append(
            CollectedPost(
                url=own_url,
                status_id=status_id,
                published_at=published_at,
                text=" ".join(str(card.get("text") or "").split()),
                repost_of=repost_of,
                author_uid=uid,
                pics=tuple(pics[:1]),
            )
        )
    return posts


def within_window(post: CollectedPost, now: datetime, days: int = DEFAULT_DAYS) -> bool:
    """True when the post is still inside the complaint window."""
    # The window starts at the beginning of the boundary day, so the whole
    # boundary day is inside the window.
    cutoff = (now.astimezone(BEIJING) - timedelta(days=days)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    published = datetime.fromisoformat(post.published_at)
    return published >= cutoff


def load_cookies(path):
    """Read the saved login cookies, keeping only weibo hosts."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else raw.get("cookies", [])
    cookies = []
    for item in items:
        domain = str(item.get("domain") or "").lstrip(".")
        if not any(domain == s or domain.endswith("." + s) for s in COOKIE_SUFFIXES):
            continue
        cookie = {
            "name": item["name"],
            "value": item["value"],
            "domain": item.get("domain") or ".weibo.com",
            "path": item.get("path") or "/",
        }
        expires = item.get("expires")
        if isinstance(expires, (int, float)) and expires > 0:
            cookie["expires"] = expires
        cookies.append(cookie)
    return cookies


class WeiboCollector:
    """Scrolls one account timeline and returns the posts inside the window."""

    def __init__(
        self,
        profile_dir=None,
        cookies_path=None,
        headless=True,
        executable_path=None,
        scroll_pause_ms=1500,
        action_timeout_ms=20000,
    ):
        self.profile_dir = Path(profile_dir) if profile_dir else Path("data/chromium-profile")
        self.cookies_path = Path(cookies_path) if cookies_path else None
        self.headless = headless
        self.executable_path = executable_path
        self.scroll_pause_ms = scroll_pause_ms
        self.action_timeout_ms = action_timeout_ms
        self.coverage_note = ""
        self._playwright = None
        self._context = None
        self._page = None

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
                "viewport": {"width": 1400, "height": 950},
                "service_workers": "block",
            }
            if self.executable_path:
                kwargs["executable_path"] = self.executable_path
            try:
                self._context = await self._playwright.chromium.launch_persistent_context(**kwargs)
                self._context.set_default_timeout(self.action_timeout_ms)
                if self.cookies_path is not None and self.cookies_path.is_file():
                    cookies = load_cookies(self.cookies_path)
                    if cookies:
                        await self._context.add_cookies(cookies)
            except Exception:
                await self.close()
                raise
        self._page = (
            self._context.pages[0] if self._context.pages else await self._context.new_page()
        )
        return self._page

    async def _visible_cards(self, page):
        return await page.evaluate(EXTRACT_JS)

    @staticmethod
    def _scroll_budget(days: int) -> int:
        """Scroll budget for the window: a 90 day window needs about 40 screens.

        A wider window has to scroll further; the cap keeps a stuck timeline
        from scrolling forever, and running out of budget is reported.
        """
        return max(40, min(400, 40 * days // DEFAULT_DAYS))

    def _assert_weibo_page(self, page):
        """Stop unless the navigation actually landed on a weibo host.

        A redirect to a login host or to anywhere else would otherwise let
        the timeline reader parse whatever page it was sent to and queue
        those cards as this account's posts.
        """
        landed = urlsplit(str(getattr(page, "url", "") or ""))
        host = (landed.hostname or "").lower()
        if host in PROFILE_HOSTS:
            return
        raise DomainError(
            "抓取被导航到非微博站点（{0}），已停止；请检查网络与登录状态".format(
                host or "未知"
            )
        )

    async def collect(
        self,
        account: str,
        *,
        days: int = DEFAULT_DAYS,
        now: datetime | None = None,
        max_scrolls: int | None = None,
    ) -> list[CollectedPost]:
        uid = resolve_uid(account)
        if max_scrolls is None:
            max_scrolls = self._scroll_budget(days)
        moment = now or datetime.now(timezone.utc)
        page = await self._ensure_page()
        await page.goto("https://weibo.com/u/{0}".format(uid), wait_until="domcontentloaded")
        self._assert_weibo_page(page)
        await page.wait_for_timeout(self.scroll_pause_ms)
        collected: dict[str, CollectedPost] = {}
        seen_ids: set[str] = set()
        idle = 0
        self.coverage_note = ""
        for _ in range(max_scrolls):
            cards = await self._visible_cards(page)
            # Growth is measured on the rendered card links, not on the
            # parsed posts, so cards without a usable timestamp still count.
            fresh = set()
            for card in cards:
                ids = _post_link_ids(card)
                fresh |= ids - seen_ids
                seen_ids |= ids
            for post in parse_cards(cards, uid):
                collected.setdefault(post.status_id, post)
            if collected:
                oldest = min(p.published_at for p in collected.values())
                if not within_window(
                    CollectedPost("", "", oldest, "", None), moment, days
                ):
                    break
            if not fresh:
                idle += 1
                if idle >= 3:
                    break
            else:
                idle = 0
            await page.mouse.wheel(0, 4000)
            await page.wait_for_timeout(self.scroll_pause_ms)
        else:
            # The scroll budget ran out before the timeline reached the
            # window edge, so the operator has to know the window is only
            # partly covered.
            self.coverage_note = "已达到最大滚动次数（{0}），抓取窗口未覆盖完整".format(
                max_scrolls
            )
        return [post for post in collected.values() if within_window(post, moment, days)]

    async def close(self):
        if self._context is not None:
            await self._context.close()
            self._context = None
            self._page = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None
