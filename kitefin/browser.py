from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from kitefin.dom import DOMSnapshot, InteractiveElement, distill_html
from kitefin.exceptions import BrowserError
from kitefin.models import BrowserProfile, ProxyConfig
from kitefin.politeness import DomainPolitenessManager
from kitefin.security import SecurityConfig

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def build_matching_user_agent(browser_version: str | None) -> str:
    """Build a standard desktop Chrome User-Agent matching the launched Chromium binary's major version."""
    if not browser_version:
        return DEFAULT_USER_AGENT
    match = re.match(r"(\d+)", browser_version.strip())
    if not match:
        return DEFAULT_USER_AGENT
    major = match.group(1)
    if sys.platform == "darwin":
        platform_part = "Macintosh; Intel Mac OS X 10_15_7"
    elif sys.platform.startswith("linux"):
        platform_part = "X11; Linux x86_64"
    else:
        platform_part = "Windows NT 10.0; Win64; x64"
    return (
        f"Mozilla/5.0 ({platform_part}) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )

STEALTH_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
Object.defineProperty(navigator, 'plugins', {
    get: () => [
        { name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer' },
        { name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai' },
        { name: 'Native Client', filename: 'internal-nacl-plugin' }
    ]
});
window.chrome = window.chrome || { runtime: {} };
const originalQuery = window.navigator.permissions && window.navigator.permissions.query;
if (originalQuery) {
    window.navigator.permissions.query = (parameters) => (
        parameters.name === 'notifications'
            ? Promise.resolve({ state: Notification.permission })
            : originalQuery(parameters)
    );
}
if (typeof WebGLRenderingContext !== 'undefined') {
    const getParameter = WebGLRenderingContext.prototype.getParameter;
    WebGLRenderingContext.prototype.getParameter = function(parameter) {
        if (parameter === 37445) return 'Intel Inc.';
        if (parameter === 37446) return 'Intel Iris OpenGL Engine';
        return getParameter.call(this, parameter);
    };
}
"""


TAG_INTERACTIVE_ELEMENTS_JS = """
() => {
    document.querySelectorAll('[data-kf-id]').forEach(el => el.removeAttribute('data-kf-id'));
    const selector = 'a[href], button, input:not([type="hidden"]), select, textarea, [role="button"], [role="link"], [role="menuitem"], [role="tab"], [onclick]';
    const nodes = document.querySelectorAll(selector);
    let idx = 0;
    for (const el of nodes) {
        if (idx >= 150) break;
        const style = window.getComputedStyle(el);
        if (!style || style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') continue;
        const rect = el.getBoundingClientRect();
        if (rect.width === 0 && rect.height === 0) continue;
        el.setAttribute('data-kf-id', String(idx));
        idx += 1;
    }
    return idx;
}
"""

DISMISS_POPUPS_JS = """
() => {
    const candidates = document.querySelectorAll('button, [role="button"], a');
    const patterns = [
        /^accept all$/i, /^accept cookies$/i, /^agree$/i, /^i agree$/i,
        /^got it$/i, /^allow all$/i, /^dismiss$/i, /^close banner$/i
    ];
    for (const el of candidates) {
        const text = (el.innerText || el.getAttribute('aria-label') || '').trim();
        if (!text || text.length > 30) continue;
        if (patterns.some(re => re.test(text))) {
            const rect = el.getBoundingClientRect();
            if (rect.width > 0 && rect.height > 0) {
                el.click();
                return text;
            }
        }
    }
    return null;
}
"""

BOT_BLOCK_PATTERNS = (
    re.compile(r"just a moment\.\.\.", re.IGNORECASE),
    re.compile(r"checking your browser before accessing", re.IGNORECASE),
    re.compile(r"cf-browser-verification|challenges\.cloudflare\.com|turnstile", re.IGNORECASE),
    re.compile(r"attention required!\s*\|\s*cloudflare", re.IGNORECASE),
    re.compile(r"access denied.*?(akamai|incapsula|imperva|datadome|perimeterx)", re.IGNORECASE | re.DOTALL),
    re.compile(r"verify you are human|bot protection|unusual traffic from your computer", re.IGNORECASE),
)

HEAVY_RESOURCE_TYPES = frozenset({"image", "media", "font"})


def is_bot_blocked(status_code: int | None, html: str) -> bool:
    """Heuristically detect anti-bot interstitials / challenge pages."""
    if status_code in {403, 429, 503}:
        if len(html) < 25_000 and any(pat.search(html) for pat in BOT_BLOCK_PATTERNS):
            return True
    if status_code == 403 and ("access denied" in html.lower() or "forbidden" in html.lower()) and len(html) < 8_000:
        return True
    if len(html) < 25_000 and any(pat.search(html) for pat in BOT_BLOCK_PATTERNS):
        return True
    return False


def find_system_chromium_executable() -> str | None:
    """Locate an installed Chrome/Edge/Chromium executable as a fallback when Playwright binaries are absent."""
    env_override = os.getenv("KITEFIN_BROWSER_EXECUTABLE", "").strip()
    if env_override and Path(env_override).exists():
        return env_override

    candidates: list[str] = []
    if sys.platform == "win32":
        candidates.extend(
            [
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            ]
        )
    elif sys.platform == "darwin":
        candidates.extend(
            [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            ]
        )
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                candidates.append(found)

    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    return None


@dataclass(slots=True)
class PageObservation:
    url: str
    status_code: int | None
    html: str
    snapshot: DOMSnapshot
    screenshot_bytes: bytes | None = None
    bot_blocked: bool = False


class BrowserRuntime(ABC):
    runtime_name: str = "base"
    recorded_video_path: str | None = None

    @abstractmethod
    async def start(self) -> None:
        raise NotImplementedError

    @abstractmethod
    async def close(self) -> None:
        raise NotImplementedError

    @abstractmethod
    async def navigate(self, url: str) -> PageObservation:
        raise NotImplementedError

    @abstractmethod
    async def click(self, element: InteractiveElement | None = None, selector: str | None = None) -> PageObservation:
        raise NotImplementedError

    @abstractmethod
    async def hover(self, element: InteractiveElement | None = None, selector: str | None = None) -> PageObservation:
        raise NotImplementedError

    @abstractmethod
    async def type_text(
        self,
        text: str,
        *,
        element: InteractiveElement | None = None,
        selector: str | None = None,
        submit: bool = False,
    ) -> PageObservation:
        raise NotImplementedError

    @abstractmethod
    async def select_option(
        self,
        value: str,
        *,
        element: InteractiveElement | None = None,
        selector: str | None = None,
    ) -> PageObservation:
        raise NotImplementedError

    @abstractmethod
    async def press_key(self, key: str) -> PageObservation:
        raise NotImplementedError

    @abstractmethod
    async def wait_for_selector(self, selector: str, timeout_ms: int = 10_000) -> PageObservation:
        raise NotImplementedError

    @abstractmethod
    async def scroll(self, direction: str = "down", amount: int = 800) -> PageObservation:
        raise NotImplementedError

    @abstractmethod
    async def scroll_to_load_all(self, *, max_scrolls: int = 8, wait_ms: int = 500) -> PageObservation:
        raise NotImplementedError

    @abstractmethod
    async def go_back(self) -> PageObservation:
        raise NotImplementedError

    @abstractmethod
    async def wait(self, milliseconds: int = 1000) -> PageObservation:
        raise NotImplementedError

    @abstractmethod
    async def observe(self, *, capture_screenshot: bool = False) -> PageObservation:
        raise NotImplementedError


class PlaywrightBrowserRuntime(BrowserRuntime):
    """Production Playwright Chromium runtime with lite/stealth profiles, live DOM tagging, dialogs, popups, and video recording."""

    runtime_name = "playwright"

    def __init__(
        self,
        *,
        browser_profile: BrowserProfile = BrowserProfile.LITE,
        proxy_config: ProxyConfig | None = None,
        security_config: SecurityConfig | None = None,
        politeness: DomainPolitenessManager | None = None,
        respect_robots_txt: bool | None = None,
        min_delay_seconds: float | None = None,
        jitter_seconds: float | None = None,
        headless: bool = True,
        navigation_timeout_ms: int = 30_000,
        storage_state_path: str | None = None,
        executable_path: str | None = None,
        auto_dismiss_popups: bool = True,
        block_heavy_resources: bool = False,
        record_video: bool = False,
        video_dir: str | Path | None = None,
        max_navigation_retries: int = 2,
    ) -> None:
        self.browser_profile = browser_profile
        self.proxy_config = proxy_config
        self.security_config = security_config or SecurityConfig()
        self.politeness = politeness
        self.respect_robots_txt = respect_robots_txt
        self.min_delay_seconds = min_delay_seconds
        self.jitter_seconds = jitter_seconds
        self.headless = headless
        self.navigation_timeout_ms = navigation_timeout_ms
        self.storage_state_path = storage_state_path
        self.executable_path = executable_path
        self.auto_dismiss_popups = auto_dismiss_popups
        self.block_heavy_resources = block_heavy_resources
        self.record_video = record_video
        self._video_dir = Path(video_dir) if video_dir else None
        self.max_navigation_retries = max(0, max_navigation_retries)
        self.recorded_video_path: str | None = None
        self.resolved_user_agent: str = DEFAULT_USER_AGENT
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._last_status_code: int | None = None

    def _attach_page_handlers(self, page: Any) -> None:
        async def _dismiss_dialog(dialog: Any) -> None:
            try:
                await dialog.dismiss()
            except Exception:
                pass

        page.on("dialog", lambda dialog: asyncio.create_task(_dismiss_dialog(dialog)))
        page.set_default_timeout(self.navigation_timeout_ms)

    async def start(self) -> None:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise BrowserError("Playwright is not installed") from exc

        try:
            self._playwright = await async_playwright().start()
            launch_args = ["--no-sandbox", "--disable-dev-shm-usage"]
            if self.browser_profile == BrowserProfile.STEALTH:
                launch_args.extend(
                    [
                        "--disable-blink-features=AutomationControlled",
                        "--disable-features=IsolateOrigins,site-per-process",
                    ]
                )

            launch_kwargs: dict[str, Any] = {"headless": self.headless, "args": launch_args}
            if self.proxy_config and self.proxy_config.enabled and self.proxy_config.url:
                proxy_dict: dict[str, Any] = {"server": self.proxy_config.url}
                if self.proxy_config.username:
                    proxy_dict["username"] = self.proxy_config.username
                if self.proxy_config.password:
                    proxy_dict["password"] = self.proxy_config.password
                launch_kwargs["proxy"] = proxy_dict

            if self.executable_path:
                launch_kwargs["executable_path"] = self.executable_path
                self._browser = await self._playwright.chromium.launch(**launch_kwargs)
            else:
                try:
                    self._browser = await self._playwright.chromium.launch(**launch_kwargs)
                except Exception as bundled_err:
                    system_exe = find_system_chromium_executable()
                    if not system_exe:
                        raise bundled_err
                    logger.debug("Using system Chromium binary at %s", system_exe)
                    launch_kwargs["executable_path"] = system_exe
                    self._browser = await self._playwright.chromium.launch(**launch_kwargs)

            self.resolved_user_agent = build_matching_user_agent(getattr(self._browser, "version", None))
            context_kwargs: dict[str, Any] = {
                "user_agent": self.resolved_user_agent,
                "viewport": {"width": 1366, "height": 900},
                "locale": "en-US",
                "ignore_https_errors": True,
            }
            if self.storage_state_path and Path(self.storage_state_path).exists():
                context_kwargs["storage_state"] = self.storage_state_path

            if self.record_video:
                video_dir = self._video_dir or Path(tempfile.mkdtemp(prefix="kitefin_video_"))
                video_dir.mkdir(parents=True, exist_ok=True)
                context_kwargs["record_video_dir"] = str(video_dir)
                context_kwargs["record_video_size"] = {"width": 1280, "height": 720}

            self._context = await self._browser.new_context(**context_kwargs)

            if self.block_heavy_resources:
                async def _route_filter(route: Any) -> None:
                    if route.request.resource_type in HEAVY_RESOURCE_TYPES:
                        await route.abort()
                    else:
                        await route.continue_()

                await self._context.route("**/*", _route_filter)

            if self.browser_profile == BrowserProfile.STEALTH:
                await self._context.add_init_script(STEALTH_INIT_SCRIPT)
                await self._context.set_extra_http_headers(
                    {
                        "Accept-Language": "en-US,en;q=0.9",
                        "DNT": "1",
                        "Upgrade-Insecure-Requests": "1",
                    }
                )

            def _on_new_page(new_page: Any) -> None:
                self._attach_page_handlers(new_page)
                self._page = new_page

            self._context.on("page", _on_new_page)
            self._page = await self._context.new_page()
            self._attach_page_handlers(self._page)
        except Exception as exc:
            await self.close()
            raise BrowserError(f"Failed to launch Playwright Chromium browser: {exc}") from exc

    async def close(self) -> None:
        video_obj = None
        if self._page is not None and self.record_video:
            try:
                video_obj = self._page.video
            except Exception:
                video_obj = None

        if self._context is not None and self.storage_state_path:
            try:
                Path(self.storage_state_path).parent.mkdir(parents=True, exist_ok=True)
                await self._context.storage_state(path=self.storage_state_path)
            except Exception:
                logger.debug("Failed to persist browser storage state", exc_info=True)
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
        if video_obj is not None:
            try:
                self.recorded_video_path = await video_obj.path()
            except Exception:
                self.recorded_video_path = None
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None

    async def navigate(self, url: str) -> PageObservation:
        if self._page is None:
            raise BrowserError("Browser runtime has not been started")
        self.security_config.validate_url(url)
        if self.politeness is not None:
            await self.politeness.check_and_wait(
                url,
                respect_robots_override=self.respect_robots_txt,
                min_delay_override=self.min_delay_seconds,
                jitter_override=self.jitter_seconds,
            )

        last_exc: Exception | None = None
        for attempt in range(self.max_navigation_retries + 1):
            try:
                response = await self._page.goto(url, wait_until="domcontentloaded", timeout=self.navigation_timeout_ms)
                self._last_status_code = response.status if response is not None else None
                if response is not None and response.status in {429, 503} and self.politeness is not None:
                    retry_header = response.headers.get("retry-after")
                    if retry_header and retry_header.strip().isdigit():
                        self.politeness.record_retry_after(url, float(retry_header.strip()))
                try:
                    await self._page.wait_for_load_state("networkidle", timeout=3_500)
                except Exception:
                    pass
                if self._page.url and self._page.url.startswith(("http://", "https://")):
                    self.security_config.validate_url(self._page.url)
                if self.auto_dismiss_popups:
                    try:
                        await self._page.evaluate(DISMISS_POPUPS_JS)
                    except Exception:
                        pass
                return await self.observe()
            except Exception as exc:
                last_exc = exc
                if attempt < self.max_navigation_retries:
                    await asyncio.sleep(0.4 * (2**attempt))
                    continue
        raise BrowserError(f"Navigation to {url} failed: {last_exc}") from last_exc

    async def click(self, element: InteractiveElement | None = None, selector: str | None = None) -> PageObservation:
        if self._page is None:
            raise BrowserError("Browser runtime has not been started")
        target_selector = selector or (element.selector if element else None)
        if not target_selector:
            if element and element.href:
                return await self.navigate(element.href)
            raise BrowserError("click requires an element or selector")
        pages_before = len(self._context.pages) if self._context else 1
        try:
            await self._page.locator(target_selector).first.click(timeout=10_000)
            await asyncio.sleep(0.2)
            if self._context and len(self._context.pages) > pages_before:
                self._page = self._context.pages[-1]
            try:
                await self._page.wait_for_load_state("domcontentloaded", timeout=4_000)
            except Exception:
                pass
            if self._page.url and self._page.url.startswith(("http://", "https://")):
                self.security_config.validate_url(self._page.url)
        except Exception as exc:
            if element and element.href:
                return await self.navigate(element.href)
            raise BrowserError(f"Click failed for selector '{target_selector}': {exc}") from exc
        return await self.observe()

    async def hover(self, element: InteractiveElement | None = None, selector: str | None = None) -> PageObservation:
        if self._page is None:
            raise BrowserError("Browser runtime has not been started")
        target_selector = selector or (element.selector if element else None)
        if not target_selector:
            raise BrowserError("hover requires an element or selector")
        try:
            await self._page.locator(target_selector).first.hover(timeout=10_000)
            await self._page.wait_for_timeout(200)
        except Exception as exc:
            raise BrowserError(f"Hover failed for selector '{target_selector}': {exc}") from exc
        return await self.observe()

    async def type_text(
        self,
        text: str,
        *,
        element: InteractiveElement | None = None,
        selector: str | None = None,
        submit: bool = False,
    ) -> PageObservation:
        if self._page is None:
            raise BrowserError("Browser runtime has not been started")
        target_selector = selector or (element.selector if element else None)
        if not target_selector:
            raise BrowserError("type_text requires an element or selector")
        try:
            locator = self._page.locator(target_selector).first
            await locator.fill(text, timeout=10_000)
            if submit:
                await locator.press("Enter")
                try:
                    await self._page.wait_for_load_state("domcontentloaded", timeout=4_000)
                except Exception:
                    pass
                await self._page.wait_for_timeout(150)
        except Exception as exc:
            raise BrowserError(f"Typing into '{target_selector}' failed: {exc}") from exc
        return await self.observe()

    async def select_option(
        self,
        value: str,
        *,
        element: InteractiveElement | None = None,
        selector: str | None = None,
    ) -> PageObservation:
        if self._page is None:
            raise BrowserError("Browser runtime has not been started")
        target_selector = selector or (element.selector if element else None)
        if not target_selector:
            raise BrowserError("select_option requires an element or selector")
        try:
            await self._page.locator(target_selector).first.select_option(value, timeout=10_000)
            await self._page.wait_for_timeout(150)
        except Exception as exc:
            raise BrowserError(f"Selecting '{value}' in '{target_selector}' failed: {exc}") from exc
        return await self.observe()

    async def press_key(self, key: str) -> PageObservation:
        if self._page is None:
            raise BrowserError("Browser runtime has not been started")
        try:
            await self._page.keyboard.press(key)
            await self._page.wait_for_timeout(150)
        except Exception as exc:
            raise BrowserError(f"Pressing key '{key}' failed: {exc}") from exc
        return await self.observe()

    async def wait_for_selector(self, selector: str, timeout_ms: int = 10_000) -> PageObservation:
        if self._page is None:
            raise BrowserError("Browser runtime has not been started")
        try:
            await self._page.wait_for_selector(selector, timeout=max(200, min(timeout_ms, 30_000)))
        except Exception as exc:
            raise BrowserError(f"Waiting for selector '{selector}' timed out: {exc}") from exc
        return await self.observe()

    async def scroll(self, direction: str = "down", amount: int = 800) -> PageObservation:
        if self._page is None:
            raise BrowserError("Browser runtime has not been started")
        delta = abs(amount) if direction.lower() != "up" else -abs(amount)
        await self._page.evaluate(f"window.scrollBy(0, {delta})")
        await self._page.wait_for_timeout(300)
        return await self.observe()

    async def scroll_to_load_all(self, *, max_scrolls: int = 8, wait_ms: int = 500) -> PageObservation:
        if self._page is None:
            raise BrowserError("Browser runtime has not been started")
        stagnant = 0
        prev_height = await self._page.evaluate("() => document.body ? document.body.scrollHeight : 0")
        prev_len = await self._page.evaluate("() => document.body ? document.body.innerText.length : 0")
        for _ in range(max(1, min(max_scrolls, 50))):
            await self._page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
            await self._page.wait_for_timeout(max(150, min(wait_ms, 5000)))
            new_height = await self._page.evaluate("() => document.body ? document.body.scrollHeight : 0")
            new_len = await self._page.evaluate("() => document.body ? document.body.innerText.length : 0")
            if new_height <= prev_height and new_len <= prev_len:
                stagnant += 1
                if stagnant >= 2:
                    break
            else:
                stagnant = 0
            prev_height, prev_len = new_height, new_len
        return await self.observe()

    async def go_back(self) -> PageObservation:
        if self._page is None:
            raise BrowserError("Browser runtime has not been started")
        await self._page.go_back(wait_until="domcontentloaded", timeout=self.navigation_timeout_ms)
        return await self.observe()

    async def wait(self, milliseconds: int = 1000) -> PageObservation:
        if self._page is None:
            raise BrowserError("Browser runtime has not been started")
        await self._page.wait_for_timeout(max(50, min(milliseconds, 15_000)))
        return await self.observe()

    async def observe(self, *, capture_screenshot: bool = False) -> PageObservation:
        if self._page is None:
            raise BrowserError("Browser runtime has not been started")
        try:
            await self._page.evaluate(TAG_INTERACTIVE_ELEMENTS_JS)
        except Exception:
            logger.debug("Live DOM element tagging skipped", exc_info=True)
        html = await self._page.content()
        current_url = self._page.url
        snapshot = distill_html(html, current_url)
        screenshot_bytes: bytes | None = None
        if capture_screenshot:
            try:
                screenshot_bytes = await self._page.screenshot(full_page=False, type="png")
            except Exception:
                logger.debug("Screenshot capture failed", exc_info=True)
        return PageObservation(
            url=current_url,
            status_code=self._last_status_code,
            html=html,
            snapshot=snapshot,
            screenshot_bytes=screenshot_bytes,
            bot_blocked=is_bot_blocked(self._last_status_code, html),
        )


class HttpFallbackRuntime(BrowserRuntime):
    """Lightweight async HTTP + BeautifulSoup runtime used when headless Chromium is disabled or unavailable."""

    runtime_name = "http"

    def __init__(
        self,
        *,
        browser_profile: BrowserProfile = BrowserProfile.LITE,
        proxy_config: ProxyConfig | None = None,
        security_config: SecurityConfig | None = None,
        politeness: DomainPolitenessManager | None = None,
        respect_robots_txt: bool | None = None,
        min_delay_seconds: float | None = None,
        jitter_seconds: float | None = None,
        timeout_seconds: float = 30.0,
        max_navigation_retries: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.browser_profile = browser_profile
        self.proxy_config = proxy_config
        self.security_config = security_config or SecurityConfig()
        self.politeness = politeness
        self.respect_robots_txt = respect_robots_txt
        self.min_delay_seconds = min_delay_seconds
        self.jitter_seconds = jitter_seconds
        self.timeout_seconds = timeout_seconds
        self.max_navigation_retries = max(0, max_navigation_retries)
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._history: list[PageObservation] = []
        self._current: PageObservation | None = None

    async def start(self) -> None:
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        if self.browser_profile == BrowserProfile.STEALTH:
            headers.update(
                {
                    "DNT": "1",
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "none",
                    "Upgrade-Insecure-Requests": "1",
                }
            )
        client_kwargs: dict[str, Any] = {
            "follow_redirects": True,
            "timeout": self.timeout_seconds,
            "headers": headers,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        if self.proxy_config and self.proxy_config.enabled and self.proxy_config.url:
            proxy_url = self.proxy_config.url
            if self.proxy_config.username and self.proxy_config.password:
                parsed = urlparse(proxy_url)
                proxy_url = f"{parsed.scheme}://{self.proxy_config.username}:{self.proxy_config.password}@{parsed.netloc}{parsed.path}"
            client_kwargs["proxy"] = proxy_url

        self._client = httpx.AsyncClient(**client_kwargs)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def navigate(self, url: str) -> PageObservation:
        if self._client is None:
            raise BrowserError("HTTP runtime has not been started")
        self.security_config.validate_url(url)
        if self.politeness is not None:
            await self.politeness.check_and_wait(
                url,
                respect_robots_override=self.respect_robots_txt,
                min_delay_override=self.min_delay_seconds,
                jitter_override=self.jitter_seconds,
            )

        response: httpx.Response | None = None
        last_exc: Exception | None = None
        for attempt in range(self.max_navigation_retries + 1):
            try:
                response = await self._client.get(url)
                if response.status_code in {429, 503} and self.politeness is not None:
                    retry_header = response.headers.get("retry-after")
                    if retry_header and retry_header.strip().isdigit():
                        self.politeness.record_retry_after(url, float(retry_header.strip()))
                if response.status_code in {502, 503, 504} and attempt < self.max_navigation_retries:
                    await asyncio.sleep(0.4 * (2**attempt))
                    continue
                if response.status_code >= 400 and not is_bot_blocked(response.status_code, response.text):
                    response.raise_for_status()
                break
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < self.max_navigation_retries:
                    await asyncio.sleep(0.4 * (2**attempt))
                    continue
                raise BrowserError(f"HTTP fetch failed for {url}: {exc}") from exc

        if response is None:
            raise BrowserError(f"HTTP fetch failed for {url}: {last_exc}")

        final_url = str(response.url)
        self.security_config.validate_url(final_url)
        html = response.text
        snapshot = distill_html(html, final_url)
        obs = PageObservation(
            url=final_url,
            status_code=response.status_code,
            html=html,
            snapshot=snapshot,
            bot_blocked=is_bot_blocked(response.status_code, html),
        )
        if self._current is not None:
            self._history.append(self._current)
        self._current = obs
        return obs

    async def click(self, element: InteractiveElement | None = None, selector: str | None = None) -> PageObservation:
        if element and element.href:
            return await self.navigate(element.href)
        if selector and self._current is not None:
            for candidate in self._current.snapshot.elements:
                if candidate.selector == selector and candidate.href:
                    return await self.navigate(candidate.href)
        raise BrowserError("HTTP fallback runtime can only click elements with an href URL")

    async def hover(self, element: InteractiveElement | None = None, selector: str | None = None) -> PageObservation:
        return await self.observe()

    async def type_text(
        self,
        text: str,
        *,
        element: InteractiveElement | None = None,
        selector: str | None = None,
        submit: bool = False,
    ) -> PageObservation:
        if self._current is None:
            raise BrowserError("No active page")
        if submit and self._current.url:
            target = urljoin(self._current.url, f"?q={text}")
            return await self.navigate(target)
        return self._current

    async def select_option(
        self,
        value: str,
        *,
        element: InteractiveElement | None = None,
        selector: str | None = None,
    ) -> PageObservation:
        return await self.observe()

    async def press_key(self, key: str) -> PageObservation:
        return await self.observe()

    async def wait_for_selector(self, selector: str, timeout_ms: int = 10_000) -> PageObservation:
        return await self.observe()

    async def scroll(self, direction: str = "down", amount: int = 800) -> PageObservation:
        return await self.observe()

    async def scroll_to_load_all(self, *, max_scrolls: int = 8, wait_ms: int = 500) -> PageObservation:
        return await self.observe()

    async def go_back(self) -> PageObservation:
        if not self._history:
            if self._current is not None:
                return self._current
            raise BrowserError("No browser history to go back to")
        self._current = self._history.pop()
        return self._current

    async def wait(self, milliseconds: int = 1000) -> PageObservation:
        return await self.observe()

    async def observe(self, *, capture_screenshot: bool = False) -> PageObservation:
        if self._current is None:
            raise BrowserError("No page loaded")
        return self._current


async def create_browser_runtime(
    *,
    use_browser: bool = True,
    browser_profile: BrowserProfile = BrowserProfile.LITE,
    proxy_config: ProxyConfig | None = None,
    security_config: SecurityConfig | None = None,
    politeness: DomainPolitenessManager | None = None,
    respect_robots_txt: bool | None = None,
    min_delay_seconds: float | None = None,
    jitter_seconds: float | None = None,
    headless: bool = True,
    navigation_timeout_ms: int = 30_000,
    storage_state_path: str | None = None,
    executable_path: str | None = None,
    auto_dismiss_popups: bool = True,
    block_heavy_resources: bool = False,
    record_video: bool = False,
    video_dir: str | Path | None = None,
    max_navigation_retries: int = 2,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> BrowserRuntime:
    """Create and start the best available browser runtime (Playwright with graceful HTTP fallback)."""
    if use_browser and http_transport is None:
        pw_runtime = PlaywrightBrowserRuntime(
            browser_profile=browser_profile,
            proxy_config=proxy_config,
            security_config=security_config,
            politeness=politeness,
            respect_robots_txt=respect_robots_txt,
            min_delay_seconds=min_delay_seconds,
            jitter_seconds=jitter_seconds,
            headless=headless,
            navigation_timeout_ms=navigation_timeout_ms,
            storage_state_path=storage_state_path,
            executable_path=executable_path,
            auto_dismiss_popups=auto_dismiss_popups,
            block_heavy_resources=block_heavy_resources,
            record_video=record_video,
            video_dir=video_dir,
            max_navigation_retries=max_navigation_retries,
        )
        try:
            await pw_runtime.start()
            return pw_runtime
        except BrowserError as exc:
            logger.warning("Playwright browser unavailable (%s); falling back to HTTP runtime", exc)

    http_runtime = HttpFallbackRuntime(
        browser_profile=browser_profile,
        proxy_config=proxy_config,
        security_config=security_config,
        politeness=politeness,
        respect_robots_txt=respect_robots_txt,
        min_delay_seconds=min_delay_seconds,
        jitter_seconds=jitter_seconds,
        timeout_seconds=max(5.0, navigation_timeout_ms / 1000.0),
        max_navigation_retries=max_navigation_retries,
        transport=http_transport,
    )
    await http_runtime.start()
    return http_runtime
