"""Reusable Playwright interaction engine for multi-step website journeys."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Literal

from playwright.async_api import Locator, Page, TimeoutError as PlaywrightTimeoutError

from .browser import dismiss_popups, navigate_to_url
from .config import JourneyStepResult, JourneyStepSpec

ANTI_BOT_INDICATORS: tuple[str, ...] = (
    "verify you are human",
    "checking your browser before accessing",
    "attention required! | cloudflare",
    "cf-turnstile",
    "g-recaptcha",
    "hcaptcha",
    "please complete the security check",
)

FORBIDDEN_ACTION_KEYWORDS: tuple[str, ...] = (
    "confirm your choices",
    "place order",
    "complete order",
    "pay now",
    "submit payment",
    "authorise payment",
    "authorize payment",
    "buy and pay",
    "confirm and pay",
)


class JourneyBlockedError(RuntimeError):
    """Raised when a target site presents a CAPTCHA or anti-bot gate."""


class JourneyVerificationError(RuntimeError):
    """Raised when an interaction fails to produce the expected verified page state."""


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return slug[:40] or "step"


def to_portable_path(file_path: Path, storage_dir: Path) -> str:
    """Convert a local artifact path into a portable relative POSIX path."""
    try:
        return file_path.relative_to(storage_dir.parent).as_posix()
    except ValueError:
        try:
            return file_path.relative_to(storage_dir).as_posix()
        except ValueError:
            return file_path.as_posix()


def assert_safe_action_text(label: str) -> None:
    """Block irreversible checkout/payment submission actions."""
    lowered = label.strip().lower()
    for forbidden in FORBIDDEN_ACTION_KEYWORDS:
        if forbidden in lowered:
            raise JourneyVerificationError(
                f"Blocked irreversible checkout/payment action: '{label}'."
            )


async def assert_safe_page_state(page: Page) -> None:
    """Detect CAPTCHA or Cloudflare gates and fail immediately without bypassing."""
    title = ""
    body_text = ""
    with suppress(Exception):
        title = (await page.title()).lower()
    with suppress(Exception):
        body_text = (await page.evaluate("() => (document.body?.innerText || '').slice(0, 2500)")).lower()

    combined = f"{title}\n{body_text}"
    for marker in ANTI_BOT_INDICATORS:
        if marker in combined:
            raise JourneyBlockedError(
                f"Blocked by anti-bot / human-verification gate ('{marker}') at {page.url}."
            )

    challenge_frame = page.locator(
        "iframe[src*='recaptcha' i], iframe[src*='hcaptcha' i], iframe[src*='turnstile' i], #cf-challenge-running"
    ).first
    with suppress(Exception):
        if await challenge_frame.is_visible(timeout=300):
            raise JourneyBlockedError(
                f"Blocked by visible CAPTCHA / challenge widget at {page.url}."
            )


async def settle_page(page: Page, timeout_ms: int = 4000, pause_ms: int = 500) -> None:
    """Wait briefly for network/DOM updates after an interaction."""
    if pause_ms > 0:
        await page.wait_for_timeout(pause_ms)
    with suppress(PlaywrightTimeoutError):
        await page.wait_for_load_state("networkidle", timeout=timeout_ms)


async def find_first_visible_locator(
    page: Page,
    selectors: list[str] | tuple[str, ...],
    timeout_ms: int = 1200,
) -> Locator | None:
    """Return the first visible locator matching any selector in order."""
    for selector in selectors:
        loc = page.locator(selector).first
        with suppress(Exception):
            if await loc.is_visible(timeout=timeout_ms):
                return loc
    return None


class JourneyRunner:
    """Stateful Playwright journey runner with step verification and screenshot capture."""

    def __init__(
        self,
        page: Page,
        execution_id: str,
        screenshots_dir: Path,
        storage_dir: Path,
        *,
        allow_private_urls: bool = False,
        default_timeout_ms: int = 15000,
    ) -> None:
        self.page = page
        self.execution_id = execution_id
        self.screenshots_dir = screenshots_dir
        self.storage_dir = storage_dir
        self.allow_private_urls = allow_private_urls
        self.default_timeout_ms = default_timeout_ms
        self.steps: list[JourneyStepResult] = []
        self.screenshot_paths: list[str] = []
        self.selected_options: dict[str, object] = {}
        self.discovered_options: dict[str, list[str]] = {}
        self.pricing_summary: dict[str, object] = {}

    async def capture_step_screenshot(self, step_index: int, step_name: str) -> tuple[str, str]:
        """Save a PNG screenshot for the current journey step and return (relative_path, api_url)."""
        filename = f"step_{step_index:03d}_{_slugify(step_name)}.png"
        target = self.screenshots_dir / filename
        await self.page.screenshot(path=str(target), full_page=False)
        rel_path = to_portable_path(target, self.storage_dir)
        self.screenshot_paths.append(rel_path)
        api_url = f"/api/executions/{self.execution_id}/screenshots/{filename}"
        return rel_path, api_url

    async def run_step(
        self,
        step_name: str,
        action: str,
        fn: Callable[[], Awaitable[dict[str, object]]],
        *,
        optional: bool = False,
        capture_screenshot: bool = True,
    ) -> JourneyStepResult:
        """Execute a single journey step, verify its outcome, and record screenshot + metadata."""
        step_index = len(self.steps) + 1
        started = time.perf_counter()
        status: Literal["completed", "skipped", "failed"] = "completed"
        message = ""
        verified = False
        verification_detail = ""
        discovered: dict[str, object] = {}
        selected: dict[str, object] = {}

        try:
            await assert_safe_page_state(self.page)
            outcome = await fn()
            await assert_safe_page_state(self.page)
            verified = bool(outcome.get("verified", True))
            message = str(outcome.get("message") or f"{step_name} completed")
            verification_detail = str(outcome.get("verification_detail") or message)
            if isinstance(outcome.get("discovered"), dict):
                discovered = outcome["discovered"]
            if isinstance(outcome.get("selected"), dict):
                selected = outcome["selected"]
            if outcome.get("skipped"):
                status = "skipped"
            elif not verified:
                raise JourneyVerificationError(verification_detail or f"Verification failed for {step_name}")
        except JourneyBlockedError:
            raise
        except Exception as exc:
            if optional:
                status = "skipped"
                verified = False
                message = f"Optional step skipped: {exc}"
                verification_detail = message
            else:
                status = "failed"
                verified = False
                message = str(exc)
                verification_detail = message
                rel_path: str | None = None
                api_url: str | None = None
                if capture_screenshot:
                    with suppress(Exception):
                        rel_path, api_url = await self.capture_step_screenshot(step_index, f"{step_name}_failed")
                result = JourneyStepResult(
                    step_index=step_index,
                    step_name=step_name,
                    action=action,
                    status=status,
                    message=message,
                    url=self.page.url,
                    verified=verified,
                    verification_detail=verification_detail,
                    screenshot_path=rel_path,
                    screenshot_url=api_url,
                    discovered=discovered,
                    selected=selected,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
                self.steps.append(result)
                raise

        rel_path = None
        api_url = None
        if capture_screenshot:
            rel_path, api_url = await self.capture_step_screenshot(step_index, step_name)

        result = JourneyStepResult(
            step_index=step_index,
            step_name=step_name,
            action=action,
            status=status,
            message=message,
            url=self.page.url,
            verified=verified,
            verification_detail=verification_detail,
            screenshot_path=rel_path,
            screenshot_url=api_url,
            discovered=discovered,
            selected=selected,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
        self.steps.append(result)
        return result

    async def navigate(self, url: str, *, dismiss_overlays: bool = True) -> dict[str, object]:
        """Navigate to a URL, dismiss cookie/promo overlays, and verify title/URL."""
        await navigate_to_url(
            self.page,
            url,
            timeout_ms=max(self.default_timeout_ms, 25000),
            allow_private_urls=self.allow_private_urls,
        )
        if dismiss_overlays:
            await dismiss_popups(self.page)
        await settle_page(self.page, timeout_ms=4000, pause_ms=600)
        title = await self.page.title()
        return {
            "verified": bool(self.page.url.startswith("http")),
            "message": f"Loaded {self.page.url}",
            "verification_detail": f"URL={self.page.url}, Title={title}",
        }

    async def click_and_verify(
        self,
        selectors: list[str] | tuple[str, ...],
        *,
        label: str,
        verify_selector: str | None = None,
        verify_text: str | None = None,
        expect_url_change: bool = False,
        timeout_ms: int = 4000,
    ) -> dict[str, object]:
        """Click the first visible control matching selectors and verify resulting state."""
        assert_safe_action_text(label)
        locator = await find_first_visible_locator(self.page, selectors, timeout_ms=timeout_ms)
        if locator is None:
            raise JourneyVerificationError(f"Could not find visible control for '{label}'.")

        clicked_text = ""
        with suppress(Exception):
            clicked_text = (await locator.inner_text(timeout=500)).strip()
        assert_safe_action_text(clicked_text or label)

        before_url = self.page.url
        before_sig = await self.page.evaluate(
            "() => `${document.title}|${(document.body?.innerText || '').length}`"
        )
        await locator.scroll_into_view_if_needed(timeout=2000)
        await locator.click(timeout=5000)
        await settle_page(self.page, timeout_ms=5000, pause_ms=900)

        verified = True
        detail_parts: list[str] = []
        if expect_url_change and self.page.url == before_url:
            verified = False
            detail_parts.append(f"Expected URL change from {before_url}, stayed on {self.page.url}")
        if verify_selector:
            vis = False
            with suppress(Exception):
                vis = await self.page.locator(verify_selector).first.is_visible(timeout=3000)
            if not vis:
                verified = False
                detail_parts.append(f"Expected selector '{verify_selector}' not visible")
            else:
                detail_parts.append(f"Verified selector '{verify_selector}' visible")
        if verify_text:
            body = await self.page.evaluate("() => document.body?.innerText || ''")
            if verify_text.lower() not in body.lower():
                verified = False
                detail_parts.append(f"Expected text '{verify_text}' not found")
            else:
                detail_parts.append(f"Verified text '{verify_text}' present")

        if not verify_selector and not verify_text and not expect_url_change:
            after_sig = await self.page.evaluate(
                "() => `${document.title}|${(document.body?.innerText || '').length}`"
            )
            detail_parts.append(
                f"Clicked '{clicked_text or label}' (URL={self.page.url}, changed={self.page.url != before_url or after_sig != before_sig})"
            )

        return {
            "verified": verified,
            "message": f"Clicked '{clicked_text or label}'",
            "verification_detail": "; ".join(detail_parts),
            "selected": {"clicked": clicked_text or label},
        }

    async def open_menu_or_dropdown(
        self,
        trigger_selectors: list[str] | tuple[str, ...],
        option_value: str | None = None,
        *,
        label: str = "Menu/Dropdown",
    ) -> dict[str, object]:
        """Open a menu or <select>/custom dropdown and optionally select an option."""
        trigger = await find_first_visible_locator(self.page, trigger_selectors, timeout_ms=2500)
        if trigger is None:
            raise JourneyVerificationError(f"Dropdown/menu trigger not found for '{label}'.")

        tag_name = await trigger.evaluate("el => el.tagName.toLowerCase()")
        if tag_name == "select":
            options = await trigger.evaluate(
                "el => Array.from(el.options).map(o => ({ value: o.value, label: (o.textContent || '').trim() }))"
            )
            if option_value:
                matched = next(
                    (
                        o
                        for o in options
                        if option_value.lower() in o["label"].lower()
                        or option_value.lower() == o["value"].lower()
                    ),
                    None,
                )
                if not matched:
                    raise JourneyVerificationError(
                        f"Option '{option_value}' not found in '{label}' dropdown."
                    )
                await trigger.select_option(value=matched["value"])
                await settle_page(self.page, pause_ms=500)
                selected_val = await trigger.input_value()
                return {
                    "verified": selected_val == matched["value"],
                    "message": f"Selected '{matched['label']}' from {label}",
                    "verification_detail": f"Selected value={selected_val}",
                    "discovered": {"options": [o["label"] for o in options]},
                    "selected": {label: matched["label"]},
                }
            return {
                "verified": len(options) > 0,
                "message": f"Inspected {len(options)} options in {label}",
                "discovered": {"options": [o["label"] for o in options]},
            }

        await trigger.scroll_into_view_if_needed(timeout=1500)
        await trigger.click(timeout=3000)
        await settle_page(self.page, pause_ms=600)

        if option_value:
            opt_selectors = [
                f"[role='menuitem']:has-text('{option_value}')",
                f"[role='option']:has-text('{option_value}')",
                f"a:has-text('{option_value}')",
                f"button:has-text('{option_value}')",
                f"li:has-text('{option_value}')",
            ]
            opt_loc = await find_first_visible_locator(self.page, opt_selectors, timeout_ms=2000)
            if opt_loc is None:
                raise JourneyVerificationError(
                    f"Menu option '{option_value}' not visible after opening '{label}'."
                )
            assert_safe_action_text(option_value)
            await opt_loc.click(timeout=3000)
            await settle_page(self.page, pause_ms=800)
            return {
                "verified": True,
                "message": f"Opened '{label}' and selected '{option_value}'",
                "verification_detail": f"URL={self.page.url}",
                "selected": {label: option_value},
            }

        expanded = await trigger.get_attribute("aria-expanded")
        return {
            "verified": True,
            "message": f"Opened '{label}' (aria-expanded={expanded})",
            "verification_detail": f"aria-expanded={expanded}, URL={self.page.url}",
        }

    async def expand_see_more(
        self,
        selectors: list[str] | tuple[str, ...],
        *,
        label: str = "Expand See More",
        verify_selector: str | None = None,
    ) -> dict[str, object]:
        """Click a 'See More' / 'Show plans' / 'Show more' toggle and verify newly revealed DOM."""
        before_height: int = await self.page.evaluate(
            "() => Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)"
        )
        before_text_len: int = await self.page.evaluate(
            "() => (document.body?.innerText || '').length"
        )
        loc = await find_first_visible_locator(self.page, selectors, timeout_ms=2500)
        if loc is None:
            raise JourneyVerificationError(f"Expansion control '{label}' not visible.")

        btn_text = ""
        with suppress(Exception):
            btn_text = (await loc.inner_text(timeout=500)).strip()
        await loc.scroll_into_view_if_needed(timeout=1500)
        await loc.click(timeout=5000)
        await settle_page(self.page, timeout_ms=5000, pause_ms=1000)

        after_height: int = await self.page.evaluate(
            "() => Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)"
        )
        after_text_len: int = await self.page.evaluate(
            "() => (document.body?.innerText || '').length"
        )
        verified = (after_height > before_height) or (after_text_len > before_text_len)
        if verify_selector:
            vis = False
            with suppress(Exception):
                vis = await self.page.locator(verify_selector).first.is_visible(timeout=4000)
            verified = vis
        return {
            "verified": verified,
            "message": f"Expanded '{btn_text or label}'",
            "verification_detail": (
                f"Height {before_height}->{after_height}, text {before_text_len}->{after_text_len}"
            ),
        }

    async def read_variants(
        self,
        selectors: list[str] | tuple[str, ...],
        *,
        category: str,
        regex_filter: str | None = None,
    ) -> list[str]:
        """Dynamically discover visible options matching selectors and optional regex."""
        found: list[str] = []
        seen: set[str] = set()
        pattern = re.compile(regex_filter, re.IGNORECASE) if regex_filter else None
        for selector in selectors:
            items = await self.page.evaluate(
                """(sel) => {
                    return Array.from(document.querySelectorAll(sel))
                        .filter(el => {
                            const rect = el.getBoundingClientRect();
                            const style = window.getComputedStyle(el);
                            if (style.display === 'none' || style.visibility === 'hidden') return false;
                            if (rect.width === 0 && rect.height === 0 && el.tagName !== 'INPUT') return false;
                            if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
                            return true;
                        })
                        .map(el => {
                            const labelText = el.tagName === 'INPUT' ? (el.closest('label')?.innerText || '') : '';
                            return (el.getAttribute('aria-label') || el.innerText || labelText || el.value || '').trim().replace(/\\s+/g, ' ');
                        })
                        .filter(Boolean);
                }""",
                selector,
            )
            for item in items:
                if pattern and not pattern.search(item):
                    continue
                norm = item.strip()
                key = norm.lower()
                if norm and key not in seen:
                    seen.add(key)
                    found.append(norm)
        if found:
            self.discovered_options[category] = found
        return found

    async def select_variant_option(
        self,
        selectors: list[str] | tuple[str, ...],
        *,
        category: str,
        preferred: str | None = None,
        verify_in_heading_or_dom: bool = True,
    ) -> dict[str, object]:
        """Discover available options for a variant category, select target (or first), and verify."""
        available = await self.read_variants(selectors, category=category)
        if not available:
            raise JourneyVerificationError(f"No available {category} options discovered on page.")

        chosen = available[0]
        if preferred:
            pref_lower = preferred.strip().lower()
            exact = next((opt for opt in available if opt.lower() == pref_lower), None)
            partial = next((opt for opt in available if pref_lower in opt.lower()), None)
            chosen = exact or partial or available[0]

        clicked = False
        for selector in selectors:
            candidates = self.page.locator(selector)
            count = min(await candidates.count(), 30)
            for idx in range(count):
                cand = candidates.nth(idx)
                with suppress(Exception):
                    txt = await cand.evaluate(
                        """el => {
                            const labelText = el.tagName === 'INPUT' ? (el.closest('label')?.innerText || '') : '';
                            return (el.getAttribute('aria-label') || el.innerText || labelText || el.value || '').trim().replace(/\\s+/g, ' ');
                        }"""
                    )
                    if chosen.lower() == txt.lower() or chosen.lower() in txt.lower():
                        if await cand.is_visible(timeout=400):
                            await cand.scroll_into_view_if_needed(timeout=1500)
                            await cand.click(timeout=3000)
                            clicked = True
                            break
                        # Hidden radio paired with <label>
                        tag = await cand.evaluate("el => el.tagName.toLowerCase()")
                        if tag == "input":
                            await cand.evaluate("el => el.click()")
                            clicked = True
                            break
            if clicked:
                break

        if not clicked:
            raise JourneyVerificationError(f"Failed to click {category} option '{chosen}'.")

        await settle_page(self.page, timeout_ms=4000, pause_ms=900)
        verified = True
        detail = f"Selected {category}='{chosen}'"
        if verify_in_heading_or_dom:
            snapshot = await self.page.evaluate(
                "() => `${document.title} ${(document.querySelector('h1')?.innerText || '')} ${(document.body?.innerText || '').slice(0, 2500)}`"
            )
            if chosen.lower() not in snapshot.lower():
                verified = False
                detail = f"Clicked {category}='{chosen}', but '{chosen}' not reflected in updated page state"
            else:
                detail = f"Verified {category}='{chosen}' reflected on page"

        self.selected_options[category] = chosen
        return {
            "verified": verified,
            "message": f"Selected {category}: {chosen}",
            "verification_detail": detail,
            "discovered": {category: available},
            "selected": {category: chosen},
        }

    async def execute_custom_steps(self, steps: list[JourneyStepSpec]) -> None:
        """Execute a configurable list of JourneyStepSpec definitions."""
        for spec in steps:
            if spec.action == "navigate":
                target_url = spec.value or spec.selector or self.page.url
                await self.run_step(
                    spec.label,
                    spec.action,
                    lambda u=target_url: self.navigate(u),
                    optional=spec.optional,
                    capture_screenshot=spec.capture_screenshot,
                )
            elif spec.action == "wait":
                ms = int(spec.value) if spec.value and spec.value.isdigit() else 1000
                await self.run_step(
                    spec.label,
                    spec.action,
                    lambda d=ms: self._wait_step(d),
                    optional=spec.optional,
                    capture_screenshot=spec.capture_screenshot,
                )
            elif spec.action in {"open_menu", "select_dropdown"}:
                sels = [s.strip() for s in (spec.selector or "").split("||") if s.strip()]
                await self.run_step(
                    spec.label,
                    spec.action,
                    lambda s=sels, v=spec.value, lbl=spec.label: self.open_menu_or_dropdown(
                        s, v, label=lbl
                    ),
                    optional=spec.optional,
                    capture_screenshot=spec.capture_screenshot,
                )
            elif spec.action == "expand_see_more":
                sels = [s.strip() for s in (spec.selector or "").split("||") if s.strip()] or [
                    "button:has-text('See more')",
                    "button:has-text('See More')",
                    "button:has-text('Show plans')",
                    "a:has-text('Show plans')",
                    "button:has-text('Show more')",
                ]
                await self.run_step(
                    spec.label,
                    spec.action,
                    lambda s=sels, lbl=spec.label, vs=spec.verify_selector: self.expand_see_more(
                        s, label=lbl, verify_selector=vs
                    ),
                    optional=spec.optional,
                    capture_screenshot=spec.capture_screenshot,
                )
            elif spec.action == "read_variants":
                sels = [s.strip() for s in (spec.selector or "").split("||") if s.strip()]
                cat = spec.value or spec.label
                await self.run_step(
                    spec.label,
                    spec.action,
                    lambda s=sels, c=cat: self._read_variants_step(s, c),
                    optional=spec.optional,
                    capture_screenshot=spec.capture_screenshot,
                )
            elif spec.action in {"select_storage", "select_colour", "select_plan", "select_addon", "select_insurance"}:
                sels = [s.strip() for s in (spec.selector or "").split("||") if s.strip()]
                cat = spec.action.replace("select_", "")
                await self.run_step(
                    spec.label,
                    spec.action,
                    lambda s=sels, c=cat, v=spec.value: self.select_variant_option(
                        s, category=c, preferred=v
                    ),
                    optional=spec.optional,
                    capture_screenshot=spec.capture_screenshot,
                )
            elif spec.action == "verify_state":
                await self.run_step(
                    spec.label,
                    spec.action,
                    lambda vs=spec.verify_selector, vt=spec.verify_text: self._verify_state_step(
                        vs, vt
                    ),
                    optional=spec.optional,
                    capture_screenshot=spec.capture_screenshot,
                )
            else:
                # click or add_to_basket
                sels = [s.strip() for s in (spec.selector or "").split("||") if s.strip()]
                await self.run_step(
                    spec.label,
                    spec.action,
                    lambda s=sels, sp=spec: self.click_and_verify(
                        s,
                        label=sp.label,
                        verify_selector=sp.verify_selector,
                        verify_text=sp.verify_text,
                        timeout_ms=sp.timeout_ms,
                    ),
                    optional=spec.optional,
                    capture_screenshot=spec.capture_screenshot,
                )

    async def _wait_step(self, ms: int) -> dict[str, object]:
        await asyncio.sleep(max(0.05, min(ms, 15000) / 1000.0))
        return {"verified": True, "message": f"Waited {ms}ms", "verification_detail": f"URL={self.page.url}"}

    async def _read_variants_step(self, selectors: list[str], category: str) -> dict[str, object]:
        options = await self.read_variants(selectors, category=category)
        return {
            "verified": len(options) > 0,
            "message": f"Discovered {len(options)} {category} option(s)",
            "verification_detail": ", ".join(options[:10]),
            "discovered": {category: options},
        }

    async def _verify_state_step(
        self,
        verify_selector: str | None,
        verify_text: str | None,
    ) -> dict[str, object]:
        checks: list[str] = []
        ok = True
        if verify_selector:
            vis = False
            with suppress(Exception):
                vis = await self.page.locator(verify_selector).first.is_visible(timeout=3000)
            ok = ok and vis
            checks.append(f"selector '{verify_selector}' visible={vis}")
        if verify_text:
            body = await self.page.evaluate("() => document.body?.innerText || ''")
            present = verify_text.lower() in body.lower()
            ok = ok and present
            checks.append(f"text '{verify_text}' present={present}")
        if not verify_selector and not verify_text:
            title = await self.page.title()
            ok = bool(title or self.page.url)
            checks.append(f"title='{title}', url='{self.page.url}'")
        return {
            "verified": ok,
            "message": "Verified page state",
            "verification_detail": "; ".join(checks),
        }
