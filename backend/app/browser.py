"""Playwright Chromium browser lifecycle, navigation, and generic popup handling."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from types import TracebackType
from urllib.parse import urljoin, urlparse

from playwright.async_api import (
    Browser,
    BrowserContext,
    Locator,
    Page,
    Playwright,
    Response,
    Route,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from .config import validate_http_url

COOKIE_REJECT_OR_ESSENTIAL_SELECTORS: tuple[str, ...] = (
    "#onetrust-reject-all-handler",
    "#CybotCookiebotDialogBodyButtonDecline",
    "[data-testid='uc-deny-all-button']",
    "button:has-text('Reject all')",
    "button:has-text('Reject All')",
    "button:has-text('Reject optional')",
    "button:has-text('Essential only')",
    "button:has-text('Only essential')",
    "button:has-text('Necessary only')",
    "button:has-text('Use necessary cookies only')",
    "button:has-text('Save my preferences')",
    "button:has-text('Confirm my choices')",
    "button:has-text('Save preferences')",
    "button[aria-label*='Reject' i]",
    "button[id*='reject' i][id*='cookie' i]",
)

PROMO_CLOSE_SELECTORS: tuple[str, ...] = (
    "[role='dialog'] button[aria-label*='close' i]",
    "[role='dialog'] button[class*='close' i]",
    "[aria-modal='true'] button[aria-label*='close' i]",
    "[aria-modal='true'] button[class*='close' i]",
    "[class*='modal' i] button[aria-label*='close' i]",
    "[class*='drawer' i] button[aria-label*='close' i]",
    "[class*='drawer' i] button[class*='close' i]",
    "[class*='popup' i] button[aria-label*='close' i]",
    "[class*='popup' i] button[class*='close' i]",
    "[class*='overlay' i] button[aria-label*='close' i]",
    "[class*='offer' i] button[aria-label*='close' i]",
    "[class*='offer' i] button[class*='close' i]",
    "[class*='banner' i] button[aria-label*='close' i]",
)


class BrowserSession:
    """Async context manager managing a Playwright Chromium browser session."""

    def __init__(
        self,
        headless: bool = True,
        viewport_width: int = 1440,
        viewport_height: int = 900,
        allow_private_urls: bool = False,
    ) -> None:
        self.headless = headless
        self.viewport_width = viewport_width
        self.viewport_height = viewport_height
        self.allow_private_urls = allow_private_urls
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self.page: Page | None = None

    async def _launch_browser(self) -> Browser:
        """Launch Playwright Chromium, falling back to installed Chrome/Edge channels if needed."""
        assert self._playwright is not None
        try:
            return await self._playwright.chromium.launch(headless=self.headless)
        except Exception as exc:
            if "Executable doesn't exist" not in str(exc):
                raise
            for channel in ("chrome", "msedge"):
                with suppress(Exception):
                    return await self._playwright.chromium.launch(
                        headless=self.headless,
                        channel=channel,
                    )
            raise

    async def _guard_network_route(self, route: Route) -> None:
        """Validate every outbound browser network request (documents and subresources) against SSRF."""
        req_url = route.request.url
        scheme = req_url.split(":", 1)[0].lower() if ":" in req_url else ""
        if scheme in {"data", "blob", "about"}:
            await route.continue_()
            return
        try:
            await asyncio.to_thread(
                validate_http_url,
                req_url,
                allow_private=self.allow_private_urls,
            )
        except ValueError:
            await route.abort("blockedbyclient")
            return
        await route.continue_()

    async def __aenter__(self) -> BrowserSession:
        self._playwright = await async_playwright().start()
        self._browser = await self._launch_browser()
        self._context = await self._browser.new_context(
            viewport={"width": self.viewport_width, "height": self.viewport_height}
        )
        self.page = await self._context.new_page()
        if not self.allow_private_urls:
            await self.page.route("**/*", self._guard_network_route)
        return self

    async def new_page(self) -> Page:
        """Open an additional tab in the same context, protected by the same SSRF route guard."""
        assert self._context is not None, "BrowserSession must be entered before new_page()."
        extra = await self._context.new_page()
        if not self.allow_private_urls:
            await extra.route("**/*", self._guard_network_route)
        return extra

    @property
    def context(self) -> BrowserContext | None:
        """The underlying browser context (shares cookies with its APIRequestContext)."""
        return self._context

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self.page is not None:
            with suppress(Exception):
                await self.page.close()
        if self._context is not None:
            with suppress(Exception):
                await self._context.close()
        if self._browser is not None:
            with suppress(Exception):
                await self._browser.close()
        if self._playwright is not None:
            with suppress(Exception):
                await self._playwright.stop()


async def navigate_to_url(
    page: Page,
    url: str,
    timeout_ms: int = 30000,
    *,
    allow_private_urls: bool = False,
) -> Response | None:
    """Navigate to a URL and wait for DOM content and best-effort network idle.

    Returns the main document response (callers may ignore it) so HTTP status codes such as
    404/410/5xx can be distinguished from a successful load.
    """
    validate_http_url(url, allow_private=allow_private_urls)
    response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    validate_http_url(page.url, allow_private=allow_private_urls)
    with suppress(PlaywrightTimeoutError):
        await page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 8000))
    return response


async def _click_first_visible(page: Page, selectors: tuple[str, ...]) -> bool:
    """Click the first visible button matching any selector across main page or child frames."""
    targets = [page, *page.frames]
    for target in targets:
        for selector in selectors:
            locator = target.locator(selector).first
            with suppress(Exception):
                if await locator.is_visible(timeout=350):
                    await locator.click(timeout=1000)
                    await page.wait_for_timeout(300)
                    return True
    return False


async def _close_floating_promo_drawer(page: Page) -> bool:
    """Close a fixed/floating promotional overlay using its visible close control."""
    with suppress(Exception):
        closed = await page.evaluate(
            """
            () => {
                const closeRe = /^(close|dismiss|×|✕|✖)$/i;
                const fixedEls = Array.from(document.querySelectorAll('div, aside, section')).filter((el) => {
                    const style = window.getComputedStyle(el);
                    if (style.position !== 'fixed' || style.display === 'none' || style.visibility === 'hidden') {
                        return false;
                    }
                    const rect = el.getBoundingClientRect();
                    return rect.width > 120 && rect.height > 120 && rect.width < window.innerWidth * 0.9;
                });
                for (const container of fixedEls) {
                    const buttons = Array.from(container.querySelectorAll('button, [role="button"]'));
                    for (const btn of buttons) {
                        const aria = (btn.getAttribute('aria-label') || '').trim();
                        const title = (btn.getAttribute('title') || '').trim();
                        const text = (btn.textContent || '').trim();
                        if (/close|dismiss/i.test(aria) || /close|dismiss/i.test(title) || closeRe.test(text)) {
                            const rect = btn.getBoundingClientRect();
                            if (rect.width > 0 && rect.height > 0) {
                                btn.click();
                                return true;
                            }
                        }
                    }
                }
                return false;
            }
            """
        )
        if closed:
            await page.wait_for_timeout(300)
            return True
    return False


async def dismiss_popups(page: Page) -> None:
    """Best-effort dismissal of cookie dialogs (preferring reject/essential) and promo overlays."""
    await _click_first_visible(page, COOKIE_REJECT_OR_ESSENTIAL_SELECTORS)
    if not await _click_first_visible(page, PROMO_CLOSE_SELECTORS):
        await _close_floating_promo_drawer(page)


LOAD_MORE_SELECTORS: tuple[str, ...] = (
    "button:has-text('Load more')",
    "button:has-text('Load More')",
    "button:has-text('Show more')",
    "button:has-text('Show More')",
    "button:has-text('View more')",
    "a[role='button']:has-text('Load more')",
    "a[role='button']:has-text('Show more')",
    "button[aria-label*='load more' i]",
    "button[aria-label*='show more' i]",
)

NEXT_PAGE_SELECTORS: tuple[str, ...] = (
    "a[rel='next']",
    "nav[aria-label*='pagination' i] a:has-text('Next')",
    "nav[aria-label*='pagination' i] button:has-text('Next')",
    "[class*='pagination' i] a:has-text('Next')",
    "[class*='pagination' i] button:has-text('Next')",
    "a[aria-label*='Next page' i]",
    "button[aria-label*='Next page' i]",
    "a:has-text('Next page')",
    "button:has-text('Next page')",
    "a:has-text('Next')",
    "button:has-text('Next')",
)


async def click_load_more_buttons(
    page: Page,
    max_clicks: int = 5,
    wait_ms: int = 1000,
) -> int:
    """Click visible enabled Load More / Show More controls until exhausted or limit reached."""
    clicks = 0
    for _ in range(max_clicks):
        before_sig = await page.evaluate(
            "() => [Math.max(document.body.scrollHeight, document.documentElement.scrollHeight), document.body.innerText.length]"
        )
        clicked = False
        for selector in LOAD_MORE_SELECTORS:
            locator = page.locator(selector).first
            with suppress(Exception):
                if await locator.is_visible(timeout=300) and await locator.is_enabled(timeout=300):
                    await locator.scroll_into_view_if_needed(timeout=1500)
                    await locator.click(timeout=2000)
                    clicked = True
                    break
        if not clicked:
            break

        if wait_ms > 0:
            await page.wait_for_timeout(wait_ms)
        with suppress(PlaywrightTimeoutError):
            await page.wait_for_load_state("networkidle", timeout=4000)

        after_sig = await page.evaluate(
            "() => [Math.max(document.body.scrollHeight, document.documentElement.scrollHeight), document.body.innerText.length]"
        )
        if after_sig[0] <= before_sig[0] and after_sig[1] <= before_sig[1]:
            break
        clicks += 1
    return clicks


async def find_next_page_target(
    page: Page,
    visited_urls: set[str],
    current_page_num: int,
) -> Locator | None:
    """Locate a safe, same-host Next-page or numbered pagination control."""
    base_host = (urlparse(page.url).hostname or "").lower()

    async def _is_valid_candidate(loc: Locator) -> bool:
        with suppress(Exception):
            if not await loc.is_visible(timeout=300) or not await loc.is_enabled(timeout=300):
                return False
            href = await loc.get_attribute("href")
            if href:
                resolved = urljoin(page.url, href)
                parsed = urlparse(resolved)
                if parsed.scheme not in {"http", "https"}:
                    return False
                if (parsed.hostname or "").lower() != base_host:
                    return False
                if resolved in visited_urls:
                    return False
            aria_disabled = await loc.get_attribute("aria-disabled")
            if aria_disabled and aria_disabled.lower() == "true":
                return False
            return True
        return False

    for selector in NEXT_PAGE_SELECTORS:
        locator = page.locator(selector).first
        if await _is_valid_candidate(locator):
            return locator

    next_label = str(current_page_num + 1)
    for container_sel in (
        "nav[aria-label*='pagination' i] a, nav[aria-label*='pagination' i] button",
        "[class*='pagination' i] a, [class*='pagination' i] button",
    ):
        candidates = page.locator(container_sel)
        with suppress(Exception):
            count = min(await candidates.count(), 25)
            for idx in range(count):
                cand = candidates.nth(idx)
                text = (await cand.inner_text(timeout=200)).strip()
                if text == next_label and await _is_valid_candidate(cand):
                    return cand

    return None
