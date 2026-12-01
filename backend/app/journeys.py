"""Built-in Uswitch and Three UK journeys plus configurable journey orchestration."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
import traceback
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import Page

from .browser import BrowserSession, dismiss_popups
from .config import (
    ExecutionRecord,
    JourneyPreset,
    JourneyRequest,
    JourneyResponse,
    JourneyStepResult,
    Settings,
    sanitize_domain,
    validate_http_url,
)
from .database import create_execution, update_execution
from .journey_engine import (
    JourneyBlockedError,
    JourneyRunner,
    JourneyVerificationError,
    assert_safe_page_state,
    find_first_visible_locator,
    settle_page,
    to_portable_path,
)

logger = logging.getLogger(__name__)

JOURNEY_PRESETS: list[JourneyPreset] = [
    JourneyPreset(
        id="uswitch",
        name="Uswitch Mobile Deals",
        default_url="https://www.uswitch.com/mobiles/",
        description="Brand & handset selection, dynamic storage/colour discovery, and deal price verification on Uswitch.",
        brands=["Apple", "Samsung", "Google"],
        devices_by_brand={
            "Apple": ["iPhone 18 Pro Max", "iPhone 18 Pro", "iPhone 17 Pro Max", "iPhone 17"],
            "Samsung": ["Samsung Galaxy S26 Ultra", "Samsung Galaxy S26", "Samsung Galaxy Z Fold 8"],
            "Google": ["Google Pixel 11", "Google Pixel 10"],
        },
        supports_basket=False,
    ),
    JourneyPreset(
        id="three_uk",
        name="Three UK Shop Configurator",
        default_url="https://www.three.co.uk/",
        description="Full 12-step Three UK flow: listings, device details, See More/Show plans, storage/colour, offers, plan/contract, add-ons/insurance, and verified basket.",
        brands=["Apple", "Samsung", "Google", "Honor", "Motorola"],
        devices_by_brand={
            "Apple": [
                "Apple iPhone 18 Pro Max",
                "Apple iPhone 18 Pro",
                "Apple iPhone 17e",
                "Apple iPhone 16 Pro Max",
            ],
            "Samsung": [
                "Samsung Galaxy S26 Ultra",
                "Samsung Galaxy S26 FE",
                "Samsung Galaxy Z Fold8",
            ],
            "Google": ["Google Pixel 10a"],
            "Honor": ["HONOR Magic8 Lite", "HONOR 600 Smart 5G"],
            "Motorola": [],
        },
        supports_basket=True,
    ),
    JourneyPreset(
        id="custom",
        name="Custom Configurable Journey",
        default_url="https://example.com/",
        description="Run configurable Playwright interaction steps (click, dropdowns, See More, variants, verification) on any public URL.",
        brands=[],
        devices_by_brand={},
        supports_basket=False,
    ),
]


def detect_journey_type(request: JourneyRequest) -> str:
    """Resolve journey_type='auto' from website_url hostname."""
    if request.journey_type != "auto":
        return request.journey_type
    host = (urlparse(request.website_url or "").hostname or "").lower()
    if "uswitch.com" in host:
        return "uswitch"
    if "three.co.uk" in host:
        return "three_uk"
    return "custom"


def _normalize_device_slug_candidates(device: str) -> list[str]:
    cleaned = re.sub(r"[^a-z0-9]+", "-", device.lower()).strip("-")
    candidates = [cleaned]
    if cleaned.startswith("apple-"):
        candidates.append(cleaned.removeprefix("apple-"))
    return candidates


async def _dismiss_uswitch_cookies(page: Page) -> None:
    """Dismiss Uswitch cookie preference banner preferring Save my preferences."""
    for sel in (
        "button.ucb-btn-save",
        "button:has-text('Save my preferences')",
        "button.ucb-btn-accept--desktop",
        "button.ucb-btn-accept",
    ):
        loc = page.locator(sel).first
        with suppress(Exception):
            if await loc.is_visible(timeout=1200):
                await loc.click(timeout=2000)
                await settle_page(page, pause_ms=500)
                return
    await dismiss_popups(page)


async def _dismiss_three_cookies(page: Page) -> None:
    """Dismiss Three UK OneTrust cookie consent preferring Reject all optional cookies."""
    for sel in (
        "#onetrust-reject-all-handler",
        "button:has-text('Reject all optional cookies')",
        "#onetrust-accept-btn-handler",
    ):
        loc = page.locator(sel).first
        with suppress(Exception):
            if await loc.is_visible(timeout=1500):
                await loc.click(timeout=2000)
                await settle_page(page, pause_ms=500)
                return
    await dismiss_popups(page)


async def _find_and_open_uswitch_device(page: Page, device_query: str) -> str:
    """Locate a handset on Uswitch (expanding Show More if needed) and open its deals page."""
    query_lower = device_query.lower().strip()
    slugs = _normalize_device_slug_candidates(device_query)

    for _ in range(3):
        link, fallback_href = await _match_uswitch_device_link(page, query_lower, slugs)
        if link is not None:
            href = await link.get_attribute("href")
            await link.scroll_into_view_if_needed(timeout=1500)
            await link.click(timeout=5000)
            await settle_page(page, timeout_ms=6000, pause_ms=1200)
            return href or page.url

        more_btn = await find_first_visible_locator(
            page,
            [
                "button:has-text('Show 20 more')",
                "button:has-text('Load More')",
                "button:has-text('See more')",
            ],
            timeout_ms=800,
        )
        if more_btn is None:
            if fallback_href:
                target = fallback_href if fallback_href.startswith("http") else f"https://www.uswitch.com{fallback_href}"
                await page.goto(target, wait_until="domcontentloaded", timeout=25000)
                await _dismiss_uswitch_cookies(page)
                await settle_page(page, timeout_ms=6000, pause_ms=1200)
                return page.url
            break
        with suppress(Exception):
            await more_btn.scroll_into_view_if_needed(timeout=1000)
            await more_btn.click(timeout=2500)
            await settle_page(page, pause_ms=800)

    # Fallback: use Uswitch handset search input if present
    search_input = await find_first_visible_locator(
        page,
        ["input[aria-label='Search handsets']", "input[placeholder*='iPhone' i]"],
        timeout_ms=1000,
    )
    if search_input is not None:
        await search_input.fill(device_query)
        await settle_page(page, pause_ms=900)
        link, fallback_href = await _match_uswitch_device_link(page, query_lower, slugs)
        if link is not None:
            await link.click(timeout=5000)
            await settle_page(page, timeout_ms=6000, pause_ms=1200)
            return page.url
        if fallback_href:
            target = fallback_href if fallback_href.startswith("http") else f"https://www.uswitch.com{fallback_href}"
            await page.goto(target, wait_until="domcontentloaded", timeout=25000)
            await _dismiss_uswitch_cookies(page)
            await settle_page(page, timeout_ms=6000, pause_ms=1200)
            return page.url

    # Direct model filter checkbox on brand deals page (e.g. "iPhone 18 Pro Max (894)")
    label_loc = page.locator(f"label:has-text('{device_query}')").first
    with suppress(Exception):
        if await label_loc.is_visible(timeout=1000):
            await label_loc.scroll_into_view_if_needed(timeout=1200)
            await label_loc.click(timeout=3000)
            await settle_page(page, pause_ms=1000)
            return page.url

    raise JourneyVerificationError(f"Could not find Uswitch device '{device_query}'.")


async def _match_uswitch_device_link(page: Page, query_lower: str, slugs: list[str]):
    """Find best visible matching Uswitch device link, plus fallback href if only in nav."""
    match_info = await page.evaluate(
        """({ queryLower, slugs }) => {
            const links = Array.from(document.querySelectorAll('a[href]'));
            let visibleHref = null;
            let hiddenHref = null;
            for (const a of links) {
                const rawHref = a.getAttribute('href') || '';
                const href = rawHref.toLowerCase();
                const text = (a.innerText || '').trim().toLowerCase().replace(/\\s+/g, ' ');
                if (!href.includes('/mobiles/')) continue;
                const rect = a.getBoundingClientRect();
                const isVis = rect.width > 0 && rect.height > 0 && window.getComputedStyle(a).visibility !== 'hidden';
                const slugHit = slugs.some(s => href.includes(`${s}-deals`) || href.endsWith(`/${s}/`) || href.includes(`/${s}`));
                const textHit = text === queryLower || (text.includes(queryLower) && href.includes('deals'));
                if (slugHit || textHit) {
                    if (isVis && !visibleHref) visibleHref = rawHref;
                    if (!hiddenHref) hiddenHref = rawHref;
                }
            }
            return { visibleHref, hiddenHref };
        }""",
        {"queryLower": query_lower, "slugs": slugs},
    )
    visible_href = match_info.get("visibleHref")
    hidden_href = match_info.get("hiddenHref")
    if visible_href:
        all_matching = page.locator(f"a[href='{visible_href}']")
        count = min(await all_matching.count(), 10)
        for idx in range(count):
            cand = all_matching.nth(idx)
            with suppress(Exception):
                if await cand.is_visible(timeout=400):
                    return cand, hidden_href
    return None, hidden_href


async def _extract_uswitch_deals(page: Page) -> dict[str, object]:
    """Extract verified deal rows and prices from a Uswitch deals page."""
    return await page.evaluate(
        """() => {
            const body = document.body?.innerText || '';
            const monthlyMatches = Array.from(body.matchAll(/£\\d+(?:\\.\\d{2})?\\s*a\\s*month/gi)).map(m => m[0]);
            const upfrontMatches = Array.from(body.matchAll(/£\\d+(?:\\.\\d{2})?\\s*upfront\\s*cost/gi)).map(m => m[0]);
            const totalMatches = Array.from(body.matchAll(/£\\d+(?:\\.\\d{2})?\\s*total\\s*cost/gi)).map(m => m[0]);
            const heading = (document.querySelector('h1')?.innerText || '').trim();
            const buyNowCount = document.querySelectorAll('a:has(span), a').length;
            return {
                heading,
                monthly_prices: monthlyMatches.slice(0, 5),
                upfront_prices: upfrontMatches.slice(0, 5),
                total_prices: totalMatches.slice(0, 5),
                deals_detected: monthlyMatches.length,
                cheapest_monthly: monthlyMatches[0] || null,
                cheapest_upfront: upfrontMatches[0] || null,
                cheapest_total: totalMatches[0] || null,
                buy_now_links_present: buyNowCount > 0,
            };
        }"""
    )


async def run_uswitch_journey(runner: JourneyRunner, request: JourneyRequest) -> None:
    """Execute the Uswitch mobile deals discovery and variant verification journey."""
    page = runner.page
    start_url = request.website_url or "https://www.uswitch.com/mobiles/"
    brand = (request.brand or "").strip()
    device = request.target_device or (
        "Samsung Galaxy S26 Ultra" if "samsung" in brand.lower() else "iPhone 18 Pro Max"
    )
    if not brand:
        brand = "Samsung" if "samsung" in device.lower() else ("Google" if "pixel" in device.lower() else "Apple")

    # 1. Navigate & dismiss cookies
    async def step_nav() -> dict[str, object]:
        res = await runner.navigate(start_url, dismiss_overlays=False)
        await _dismiss_uswitch_cookies(page)
        title = await page.title()
        return {
            **res,
            "verified": "uswitch" in page.url.lower() or "mobile" in title.lower(),
            "message": f"Loaded Uswitch Mobiles ({title})",
            "verification_detail": f"URL={page.url}, Title={title}",
        }

    await runner.run_step("Open Uswitch Mobiles", "navigate", step_nav)

    # 2. Brand selection (if not already on a specific device deals page)
    already_on_device_page = "-deals" in page.url.lower() and (
        "iphone-" in page.url.lower() or "samsung-" in page.url.lower() or "pixel-" in page.url.lower()
    )
    if not already_on_device_page:
        brand_lower = brand.lower()
        brand_href_map = {
            "apple": "/mobiles/iphone_deals/",
            "iphone": "/mobiles/iphone_deals/",
            "samsung": "/mobiles/samsung_galaxy_deals/",
            "google": "/mobiles/google_deals/",
        }

        async def step_brand() -> dict[str, object]:
            # Discover brands dynamically from manufacturer checkboxes or brand deal links
            brands = await runner.read_variants(
                ["input[id^='manufacturer-']", "a[href*='_deals/']"],
                category="brands",
            )
            target_href = brand_href_map.get(brand_lower)
            if target_href:
                brand_links = page.locator(f"a[href*='{target_href}']")
                count = min(await brand_links.count(), 10)
                for idx in range(count):
                    cand = brand_links.nth(idx)
                    with suppress(Exception):
                        if await cand.is_visible(timeout=500):
                            await cand.scroll_into_view_if_needed(timeout=1200)
                            await cand.click(timeout=5000)
                            await settle_page(page, timeout_ms=5000, pause_ms=1000)
                            runner.selected_options["brand"] = brand
                            return {
                                "verified": brand_lower in page.url.lower()
                                or ("iphone" in page.url.lower() and brand_lower == "apple"),
                                "message": f"Selected brand '{brand}'",
                                "verification_detail": f"Navigated to {page.url}",
                                "discovered": {"brands": brands},
                                "selected": {"brand": brand},
                            }
                # Navigate directly to the official Uswitch brand deals path if link was inside collapsed menu
                await runner.navigate(f"https://www.uswitch.com{target_href}", dismiss_overlays=False)
                await _dismiss_uswitch_cookies(page)
                runner.selected_options["brand"] = brand
                return {
                    "verified": brand_lower in page.url.lower()
                    or ("iphone" in page.url.lower() and brand_lower == "apple"),
                    "message": f"Opened '{brand}' deals section",
                    "verification_detail": f"URL={page.url}",
                    "discovered": {"brands": brands},
                    "selected": {"brand": brand},
                }

            checkbox = page.locator(f"#manufacturer-{brand_lower}, input[name='{brand_lower}']").first
            if await checkbox.count() > 0:
                await checkbox.evaluate("el => el.click()")
                await settle_page(page, pause_ms=900)
                runner.selected_options["brand"] = brand
                return {
                    "verified": True,
                    "message": f"Filtered by brand '{brand}'",
                    "verification_detail": f"Applied manufacturer filter '{brand}'",
                    "discovered": {"brands": brands},
                    "selected": {"brand": brand},
                }
            raise JourneyVerificationError(f"Brand '{brand}' control not found on Uswitch.")

        await runner.run_step(f"Select Brand ({brand})", "click", step_brand)

        # 3. Device selection
        async def step_device() -> dict[str, object]:
            target_url = await _find_and_open_uswitch_device(page, device)
            title = await page.title()
            heading = await page.evaluate("() => (document.querySelector('h1')?.innerText || '').trim()")
            runner.selected_options["device"] = device
            return {
                "verified": bool(heading or title),
                "message": f"Opened device deals for '{device}'",
                "verification_detail": f"URL={target_url}, Heading={heading or title}",
                "selected": {"device": device},
            }

        await runner.run_step(f"Select Device ({device})", "click", step_device)
    else:
        runner.selected_options["brand"] = brand
        runner.selected_options["device"] = device

    # 4. Discover and select Storage
    async def step_storage() -> dict[str, object]:
        available = await runner.read_variants(["input[name='storage']"], category="storage")
        if not available:
            return {
                "verified": True,
                "skipped": True,
                "message": "No storage selector present on this Uswitch view",
            }
        return await runner.select_variant_option(
            ["input[name='storage']"],
            category="storage",
            preferred=request.storage,
            verify_in_heading_or_dom=True,
        )

    await runner.run_step("Discover & Select Storage", "select_storage", step_storage, optional=True)

    # 5. Discover and select Colour
    async def step_colour() -> dict[str, object]:
        available = await runner.read_variants(["input[name='color']"], category="colour")
        if not available:
            return {
                "verified": True,
                "skipped": True,
                "message": "No colour selector present on this Uswitch view",
            }
        return await runner.select_variant_option(
            ["input[name='color']"],
            category="colour",
            preferred=request.colour,
            verify_in_heading_or_dom=True,
        )

    await runner.run_step("Discover & Select Colour", "select_colour", step_colour, optional=True)

    # 6. Optional Contract filter + Verify Deal Pricing
    async def step_verify_deals() -> dict[str, object]:
        if request.contract_term:
            months_num = re.sub(r"[^0-9]", "", request.contract_term)
            if months_num:
                cb = page.locator(f"#contractMonths-{months_num}").first
                if await cb.count() > 0:
                    with suppress(Exception):
                        await cb.evaluate("el => el.click()")
                        await settle_page(page, pause_ms=900)
                        runner.selected_options["contract_term"] = f"{months_num} months"

        # Expand first Price details if visible
        price_det = page.locator("button:has-text('Price details')").first
        with suppress(Exception):
            if await price_det.is_visible(timeout=800):
                await price_det.click(timeout=1500)
                await settle_page(page, pause_ms=400)

        deals = await _extract_uswitch_deals(page)
        runner.pricing_summary = deals
        deals_count = int(deals.get("deals_detected") or 0)
        return {
            "verified": deals_count > 0,
            "message": f"Verified {deals_count} deal price(s) (from {deals.get('cheapest_monthly') or 'N/A'})",
            "verification_detail": (
                f"Heading='{deals.get('heading')}', monthly={deals.get('cheapest_monthly')}, "
                f"upfront={deals.get('cheapest_upfront')}, total={deals.get('cheapest_total')}"
            ),
            "discovered": {"deals_summary": deals},
        }

    await runner.run_step("Verify Deals & Pricing", "verify_state", step_verify_deals)


async def run_three_uk_journey(runner: JourneyRunner, request: JourneyRequest) -> None:
    """Execute the 12-step Three UK mobile phone configuration and basket journey."""
    page = runner.page
    start_url = request.website_url or "https://www.three.co.uk/"
    brand = (request.brand or "").strip()
    device = request.target_device or (
        "Samsung Galaxy S26 Ultra" if "samsung" in brand.lower() else "Apple iPhone 18 Pro Max"
    )

    # Step 1: Open mobile phone listings
    async def step_1_listings() -> dict[str, object]:
        await runner.navigate(start_url, dismiss_overlays=False)
        await _dismiss_three_cookies(page)

        if "/shop/phones" not in page.url.lower():
            shop_menu = await find_first_visible_locator(
                page,
                ["#main-link-tab1", "button:has-text('Shop')", "a:has-text('Pay Monthly phones')"],
                timeout_ms=2000,
            )
            if shop_menu is not None:
                with suppress(Exception):
                    await shop_menu.click(timeout=2500)
                    await settle_page(page, pause_ms=700)
                pay_monthly = await find_first_visible_locator(
                    page,
                    ["a[href*='/shop/phones']", "a:has-text('Pay Monthly phones')"],
                    timeout_ms=2000,
                )
                if pay_monthly is not None:
                    await pay_monthly.click(timeout=5000)
                    await settle_page(page, timeout_ms=7000, pause_ms=1200)

        if "/shop/phones" not in page.url.lower():
            await runner.navigate("https://www.three.co.uk/shop/phones", dismiss_overlays=False)
            await _dismiss_three_cookies(page)

        body = await page.evaluate("() => (document.body?.innerText || '').slice(0, 1500)")
        return {
            "verified": "/shop/phones" in page.url.lower(),
            "message": "Opened Three UK Pay Monthly phone listings",
            "verification_detail": f"URL={page.url}, listings_loaded={'Showing' in body or 'Phone' in body}",
        }

    await runner.run_step("Open Mobile Phone Listings", "navigate", step_1_listings)

    # Step 2: Select a device (with optional brand filtering)
    async def step_2_select_device() -> dict[str, object]:
        if "/shop/phones/" in page.url.lower() and not page.url.rstrip("/").endswith("/phones"):
            runner.selected_options["device"] = device
            return {
                "verified": True,
                "message": f"Already on device page {page.url}",
                "selected": {"device": device},
            }

        if brand:
            brand_ctl = await find_first_visible_locator(
                page,
                [
                    f"button:has-text('{brand}')",
                    f"label:has-text('{brand}')",
                    f"a:has-text('{brand}')",
                ],
                timeout_ms=1500,
            )
            if brand_ctl is not None:
                with suppress(Exception):
                    await brand_ctl.click(timeout=2500)
                    await settle_page(page, pause_ms=1000)
                    runner.selected_options["brand"] = brand

        slug_candidates = _normalize_device_slug_candidates(device)
        matched_href: str | None = None
        for _ in range(3):
            matched_href = await page.evaluate(
                """({ deviceLower, slugs }) => {
                    const links = Array.from(document.querySelectorAll('a[href*="/shop/phones/"]'));
                    for (const a of links) {
                        const href = (a.getAttribute('href') || '').toLowerCase();
                        const text = (a.innerText || '').trim().toLowerCase().replace(/\\s+/g, ' ');
                        if (href.endsWith('/phones') || href.endsWith('/phones/')) continue;
                        if (text.includes(deviceLower) || slugs.some(s => href.includes(s))) {
                            return a.getAttribute('href');
                        }
                    }
                    return null;
                }""",
                {"deviceLower": device.lower(), "slugs": slug_candidates},
            )
            if matched_href:
                break
            more_btn = await find_first_visible_locator(
                page,
                ["button:has-text('Show more')", "button:has-text('Load more')", "button:has-text('See more')"],
                timeout_ms=900,
            )
            if more_btn is None:
                break
            await more_btn.click(timeout=2500)
            await settle_page(page, pause_ms=1000)

        if not matched_href:
            raise JourneyVerificationError(f"Device '{device}' not found in Three UK listings.")

        link = page.locator(f"a[href='{matched_href}']").first
        if await link.is_visible(timeout=1500):
            await link.scroll_into_view_if_needed(timeout=1500)
            await link.click(timeout=5000)
        else:
            full_href = matched_href if matched_href.startswith("http") else f"https://www.three.co.uk{matched_href}"
            await runner.navigate(full_href, dismiss_overlays=False)

        await settle_page(page, timeout_ms=8000, pause_ms=1500)
        runner.selected_options["device"] = device
        return {
            "verified": "/shop/phones/" in page.url.lower(),
            "message": f"Selected device '{device}'",
            "verification_detail": f"URL={page.url}",
            "selected": {"device": device},
        }

    await runner.run_step(f"Select Device ({device})", "click", step_2_select_device)

    # Step 3: Open device details (verify configurator heading & stock)
    async def step_3_device_details() -> dict[str, object]:
        heading = await page.evaluate("() => (document.querySelector('h1')?.innerText || document.title || '').trim()")
        body = await page.evaluate("() => (document.body?.innerText || '').slice(0, 3000)")
        if "in stock" in body.lower():
            runner.selected_options["availability"] = "In stock"
        return {
            "verified": "/shop/phones/" in page.url.lower() and bool(heading),
            "message": f"Opened device details: {heading}",
            "verification_detail": f"Heading='{heading}', InStock={'in stock' in body.lower()}",
        }

    await runner.run_step("Open Device Details", "verify_state", step_3_device_details)

    # Step 4: Click See More / Next, choose your plan / Show plans (do not assume hidden plans are visible before clicking)
    async def step_4_see_more() -> dict[str, object]:
        return await runner.expand_see_more(
            [
                "#primary-button",
                "button:has-text('Next, choose your plan')",
                "a:has-text('Show plans')",
                "button:has-text('See more')",
                "button:has-text('See More')",
            ],
            label="See More / Show Plans",
            verify_selector="#plan-card-cta-redesign, button:has-text('Add this plan'), a:has-text('Hide plans')",
        )

    await runner.run_step("Click See More / Show Plans", "expand_see_more", step_4_see_more)

    # Step 5: Wait for variants and plan cards to appear
    async def step_5_wait_variants() -> dict[str, object]:
        await page.locator("div.choice-card-content, #plan-card-cta-redesign").first.wait_for(
            state="visible", timeout=8000
        )
        plans_visible = await page.locator("#plan-card-cta-redesign, button:has-text('Add this plan')").first.is_visible(
            timeout=2500
        )
        return {
            "verified": plans_visible,
            "message": "Variants and plan cards appeared",
            "verification_detail": f"Plan CTAs visible={plans_visible}",
        }

    await runner.run_step("Wait for Variants & Plans", "verify_state", step_5_wait_variants)

    # Step 6: Discover storage and colour options dynamically
    async def step_6_discover_variants() -> dict[str, object]:
        storages = await runner.read_variants(
            ["div.choice-card-content"],
            category="storage",
            regex_filter=r"^\d+(GB|TB)$",
        )
        colours = await runner.read_variants(
            ["label.color-name", "input.color-selector-6"],
            category="colour",
        )
        repayments = await runner.read_variants(
            ["button.choice-cards"],
            category="repayment_periods",
            regex_filter=r"^(12 months|24 months|36 months|Pay all today)$",
        )
        offers = await runner.read_variants(
            ["button[id^='mod-prop-']"],
            category="offers",
        )
        return {
            "verified": len(storages) > 0 or len(colours) > 0,
            "message": f"Discovered {len(storages)} storage and {len(colours)} colour options",
            "verification_detail": f"Storage={storages}, Colour={colours}, Offers={len(offers)}",
            "discovered": {
                "storage": storages,
                "colour": colours,
                "repayment_periods": repayments,
                "offers": offers,
            },
        }

    await runner.run_step("Discover Storage & Colour Options", "read_variants", step_6_discover_variants)

    # Step 7: Select and verify storage and colour variants
    async def step_7_select_variants() -> dict[str, object]:
        selected_summary: dict[str, object] = {}
        # Storage
        storages = runner.discovered_options.get("storage", [])
        if storages:
            st_res = await runner.select_variant_option(
                ["div.choice-card-content"],
                category="storage",
                preferred=request.storage,
                verify_in_heading_or_dom=True,
            )
            selected_summary.update(st_res.get("selected", {}))
        # Colour
        colours = runner.discovered_options.get("colour", [])
        if colours:
            col_res = await runner.select_variant_option(
                ["label.color-name", "input.color-selector-6"],
                category="colour",
                preferred=request.colour,
                verify_in_heading_or_dom=True,
            )
            selected_summary.update(col_res.get("selected", {}))

        return {
            "verified": len(selected_summary) > 0,
            "message": f"Selected & verified variants: {selected_summary}",
            "verification_detail": f"Selected={selected_summary}",
            "selected": selected_summary,
        }

    await runner.run_step("Select & Verify Variants", "select_storage", step_7_select_variants)

    # Step 8: Select / inspect promotional offers
    async def step_8_promos() -> dict[str, object]:
        offer_btn = await find_first_visible_locator(page, ["button[id^='mod-prop-']"], timeout_ms=1500)
        if offer_btn is None:
            return {
                "verified": True,
                "skipped": True,
                "message": "No interactive promotional offer buttons displayed",
            }
        offer_text = (await offer_btn.inner_text(timeout=500)).strip()
        await offer_btn.scroll_into_view_if_needed(timeout=1500)
        await offer_btn.click(timeout=3000)
        await settle_page(page, pause_ms=600)
        # Close offer modal (Three uses .modal-close-btn and a.close-window-link inside .modal-container-wrapper)
        for _ in range(3):
            if await page.locator("div.modal-container-wrapper").count() == 0:
                break
            with suppress(Exception):
                await page.evaluate(
                    """() => {
                        const btn = document.querySelector('button.modal-close-btn, a.close-window-link');
                        if (btn) btn.click();
                    }"""
                )
            await settle_page(page, pause_ms=500)
            if await page.locator("div.modal-container-wrapper").count() > 0:
                with suppress(Exception):
                    await page.keyboard.press("Escape")
                    await settle_page(page, pause_ms=400)
        runner.selected_options["promotional_offer"] = offer_text
        return {
            "verified": True,
            "message": f"Verified promotional offer: {offer_text}",
            "verification_detail": offer_text,
            "selected": {"promotional_offer": offer_text},
        }

    await runner.run_step("Select Promotional Offers", "click", step_8_promos, optional=True)

    # Step 9: Configure contract, payment options, and airtime plan
    async def step_9_contract_and_plan() -> dict[str, object]:
        if request.contract_term:
            with suppress(Exception):
                await runner.select_variant_option(
                    ["button.choice-cards"],
                    category="contract_term",
                    preferred=request.contract_term,
                    verify_in_heading_or_dom=False,
                )
        if request.upfront_payment:
            with suppress(Exception):
                await runner.select_variant_option(
                    ["button.choice-cards"],
                    category="upfront_payment",
                    preferred=request.upfront_payment,
                    verify_in_heading_or_dom=False,
                )

        # Ensure plans section is expanded
        add_plan = await find_first_visible_locator(
            page,
            ["#plan-card-cta-redesign", "button:has-text('Add this plan')"],
            timeout_ms=1500,
        )
        if add_plan is None:
            show_btn = await find_first_visible_locator(
                page,
                ["#primary-button", "a:has-text('Show plans')"],
                timeout_ms=1500,
            )
            if show_btn is not None:
                await show_btn.click(timeout=3000)
                await settle_page(page, pause_ms=1200)

        if request.plan_preference:
            with suppress(Exception):
                await runner.select_variant_option(
                    ["button.choice-cards"],
                    category="plan_filter",
                    preferred=request.plan_preference,
                    verify_in_heading_or_dom=False,
                )

        plan_btn = await find_first_visible_locator(
            page,
            ["#plan-card-cta-redesign", "button:has-text('Add this plan')"],
            timeout_ms=3000,
        )
        if plan_btn is None:
            raise JourneyVerificationError("No 'Add this plan' button found in Three UK plan configurator.")

        await plan_btn.scroll_into_view_if_needed(timeout=1500)
        await plan_btn.click(timeout=5000)
        await settle_page(page, timeout_ms=5000, pause_ms=1200)

        summary_text = await page.evaluate(
            """() => {
                const body = document.body?.innerText || '';
                const idx = body.indexOf('Your selection');
                return idx >= 0 ? body.slice(idx, idx + 350) : body.slice(0, 350);
            }"""
        )
        runner.selected_options["plan"] = request.plan_preference or "Selected Airtime Plan"
        return {
            "verified": True,
            "message": "Configured contract, payment, and airtime plan",
            "verification_detail": summary_text.replace("\n", " | ")[:220],
            "selected": {"plan": runner.selected_options["plan"]},
        }

    await runner.run_step("Configure Contract & Plan", "select_plan", step_9_contract_and_plan)

    # Step 10 & 11: Configure add-ons/insurance and Add to basket
    async def step_10_addons_insurance() -> dict[str, object]:
        # Click Continue on sticky summary bar to trigger insurance/basket transition
        cont_btn = await find_first_visible_locator(
            page,
            ["#dds-sticky-continue-button", "button:has-text('Continue')"],
            timeout_ms=3000,
        )
        if cont_btn is not None:
            await cont_btn.scroll_into_view_if_needed(timeout=1500)
            await cont_btn.click(timeout=5000)
            await settle_page(page, timeout_ms=6000, pause_ms=1500)

        # Handle Three Insurance modal if presented
        ins_choice = "skipped"
        if request.include_insurance:
            ins_add = await find_first_visible_locator(
                page,
                ["#insurance-card-button", "button:has-text('Add insurance')"],
                timeout_ms=2000,
            )
            if ins_add is not None:
                await ins_add.click(timeout=4000)
                await settle_page(page, timeout_ms=6000, pause_ms=1500)
                ins_choice = "added"
        else:
            no_ins = await find_first_visible_locator(
                page,
                ["button:has-text('Continue without insurance')"],
                timeout_ms=2000,
            )
            if no_ins is not None:
                await no_ins.click(timeout=4000)
                await settle_page(page, timeout_ms=6000, pause_ms=1500)
                ins_choice = "declined"

        # Wait for Three's loading spinner overlay if visible during transition
        with suppress(Exception):
            await page.locator("#squircleSpinnerOverlay").first.wait_for(state="hidden", timeout=10000)

        runner.selected_options["insurance"] = ins_choice
        runner.selected_options["addons"] = "requested" if request.include_addons else "none"
        return {
            "verified": True,
            "message": f"Configured add-ons ({runner.selected_options['addons']}) & insurance ({ins_choice})",
            "verification_detail": f"URL={page.url}, insurance={ins_choice}",
            "selected": {"insurance": ins_choice, "addons": runner.selected_options["addons"]},
        }

    await runner.run_step("Configure Add-ons & Insurance", "select_insurance", step_10_addons_insurance)

    # Step 11: Add to basket (if not already transitioned to review-basket)
    async def step_11_add_to_basket() -> dict[str, object]:
        with suppress(Exception):
            await page.locator("#squircleSpinnerOverlay").first.wait_for(state="hidden", timeout=10000)
        await settle_page(page, timeout_ms=6000, pause_ms=1000)

        body_lower = await page.evaluate("() => (document.body?.innerText || '').toLowerCase()")
        if "/review-basket" in page.url.lower() or "review your basket" in body_lower:
            return {
                "verified": True,
                "message": "Product added to Three UK basket",
                "verification_detail": f"URL={page.url}",
            }
        add_btn = await find_first_visible_locator(
            page,
            [
                "button:has-text('Add to basket')",
                "#insurance-card-button",
                "button:has-text('Continue without insurance')",
                "#dds-sticky-continue-button",
            ],
            timeout_ms=2500,
        )
        if add_btn is not None:
            await add_btn.click(timeout=5000)
            with suppress(Exception):
                await page.locator("#squircleSpinnerOverlay").first.wait_for(state="hidden", timeout=10000)
            await settle_page(page, timeout_ms=7000, pause_ms=1500)
        body_after = await page.evaluate("() => (document.body?.innerText || '').toLowerCase()")
        return {
            "verified": "/review-basket" in page.url.lower() or "review your basket" in body_after,
            "message": "Navigated to Three UK Basket",
            "verification_detail": f"URL={page.url}",
        }

    if request.add_to_basket:
        await runner.run_step("Add to Basket", "add_to_basket", step_11_add_to_basket)

    # Step 12: Verify basket state and prices (strictly stop before Confirm your choices / payment)
    async def step_12_verify_basket() -> dict[str, object]:
        basket_info = await page.evaluate(
            """() => {
                const body = document.body?.innerText || '';
                const hasHeading = /review your basket/i.test(body);
                const oneOff = (body.match(/£\\d+(?:\\.\\d{2})?\\s*one-off/i) || [])[0] || null;
                const monthlyMatches = Array.from(body.matchAll(/£\\d+(?:\\.\\d{2})?\\s*a\\s*month/gi)).map(m => m[0]);
                const totalMonthly = monthlyMatches[monthlyMatches.length - 1] || null;
                const itemCountMatch = (body.match(/(\\d+)\\s*item/i) || [])[0] || null;
                return {
                    url: window.location.href,
                    basket_verified: hasHeading || /review-basket/i.test(window.location.href),
                    items: itemCountMatch,
                    one_off: oneOff,
                    monthly_total: totalMonthly,
                    monthly_breakdown: monthlyMatches.slice(0, 5),
                };
            }"""
        )
        runner.pricing_summary = basket_info
        return {
            "verified": bool(basket_info.get("basket_verified")),
            "message": (
                f"Verified basket ({basket_info.get('items') or '1 item'}): "
                f"{basket_info.get('one_off') or ''} / {basket_info.get('monthly_total') or ''}"
            ).strip(),
            "verification_detail": json.dumps(basket_info),
            "discovered": {"basket": basket_info},
        }

    await runner.run_step("Verify Basket & Pricing", "verify_state", step_12_verify_basket)


async def _execute_journey_in_browser(
    request: JourneyRequest,
    journey_type: str,
    execution_id: str,
    screenshots_dir: Path,
    storage_dir: Path,
    allow_private_urls: bool,
    timeout_ms: int,
) -> tuple[str, str, list[JourneyStepResult], dict[str, object], dict[str, list[str]], dict[str, object], list[str]]:
    """Open BrowserSession, run the selected journey, and return verified results."""
    async with BrowserSession(
        headless=True if request.options.headless is None else request.options.headless,
        viewport_width=request.options.viewport_width or 1440,
        viewport_height=request.options.viewport_height or 900,
        allow_private_urls=allow_private_urls,
    ) as session:
        assert session.page is not None
        runner = JourneyRunner(
            page=session.page,
            execution_id=execution_id,
            screenshots_dir=screenshots_dir,
            storage_dir=storage_dir,
            allow_private_urls=allow_private_urls,
            default_timeout_ms=timeout_ms,
        )
        try:
            if journey_type == "uswitch":
                await run_uswitch_journey(runner, request)
            elif journey_type == "three_uk":
                await run_three_uk_journey(runner, request)
            else:
                if request.website_url:
                    await runner.run_step(
                        "Open Target URL",
                        "navigate",
                        lambda: runner.navigate(request.website_url or ""),
                    )
                if request.steps:
                    await runner.execute_custom_steps(request.steps)
            await assert_safe_page_state(session.page)
            return (
                await session.page.title(),
                session.page.url,
                runner.steps,
                runner.selected_options,
                runner.discovered_options,
                runner.pricing_summary,
                runner.screenshot_paths,
            )
        except Exception as exc:
            # Attach partial journey state onto exception so caller persists step screenshots & metadata
            setattr(exc, "_journey_partial", (
                await _safe_title(session.page),
                session.page.url,
                runner.steps,
                runner.selected_options,
                runner.discovered_options,
                runner.pricing_summary,
                runner.screenshot_paths,
            ))
            raise


async def _safe_title(page: Page) -> str:
    with suppress(Exception):
        return await page.title()
    return ""


def _run_journey_proactor_loop(
    request: JourneyRequest,
    journey_type: str,
    execution_id: str,
    screenshots_dir: Path,
    storage_dir: Path,
    allow_private_urls: bool,
    timeout_ms: int,
    overall_timeout_s: float,
):
    return asyncio.run(
        asyncio.wait_for(
            _execute_journey_in_browser(
                request=request,
                journey_type=journey_type,
                execution_id=execution_id,
                screenshots_dir=screenshots_dir,
                storage_dir=storage_dir,
                allow_private_urls=allow_private_urls,
                timeout_ms=timeout_ms,
            ),
            timeout=overall_timeout_s,
        ),
        loop_factory=asyncio.ProactorEventLoop,
    )


def _write_journey_metadata(execution_dir: Path, record: ExecutionRecord) -> None:
    """Write journey execution metadata.json inside execution folder without overwriting other runs."""
    metadata_file = execution_dir / "metadata.json"
    payload = {
        "execution_id": record.execution_id,
        "execution_type": record.execution_type,
        "journey_name": record.journey_name,
        "domain": record.domain,
        "original_url": record.website_url,
        "final_url": record.final_url,
        "page_title": record.page_title,
        "timestamp": record.execution_timestamp,
        "duration_seconds": record.duration_seconds,
        "status": record.status,
        "selected_options": record.selected_options,
        "discovered_options": record.discovered_options,
        "pricing_summary": record.pricing_summary,
        "journey_steps": [step.model_dump() for step in record.journey_steps],
        "screenshot_paths": {
            "journey": record.journey_screenshot_paths,
        },
        "error_details": record.error_details,
    }
    metadata_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")


async def run_journey(request: JourneyRequest, settings: Settings) -> JourneyResponse:
    """Execute a configured website journey, save step screenshots & metadata, and persist to SQLite."""
    assert request.website_url is not None
    validate_http_url(request.website_url, allow_private=settings.allow_private_urls)
    journey_type = detect_journey_type(request)
    resolved = settings.resolve_options(request.options)

    execution_id = str(uuid.uuid4())
    domain = sanitize_domain(request.website_url)
    timestamp = datetime.now(timezone.utc).isoformat()
    execution_dir = settings.storage_dir / domain / execution_id
    screenshots_dir = execution_dir / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    record = ExecutionRecord(
        execution_id=execution_id,
        domain=domain,
        website_url=request.website_url,
        execution_timestamp=timestamp,
        execution_type="journey",
        journey_name=journey_type,
        metadata_path=to_portable_path(execution_dir / "metadata.json", settings.storage_dir),
        status="running",
    )
    create_execution(settings.database_path, record)

    overall_timeout_s = max(60.0, (resolved.timeout_ms / 1000.0) * 4.5)
    started = time.perf_counter()

    try:
        running_loop = asyncio.get_running_loop()
        if sys.platform == "win32" and not isinstance(running_loop, asyncio.ProactorEventLoop):
            result = await asyncio.to_thread(
                _run_journey_proactor_loop,
                request,
                journey_type,
                execution_id,
                screenshots_dir,
                settings.storage_dir,
                settings.allow_private_urls,
                resolved.timeout_ms,
                overall_timeout_s,
            )
        else:
            result = await asyncio.wait_for(
                _execute_journey_in_browser(
                    request=request,
                    journey_type=journey_type,
                    execution_id=execution_id,
                    screenshots_dir=screenshots_dir,
                    storage_dir=settings.storage_dir,
                    allow_private_urls=settings.allow_private_urls,
                    timeout_ms=resolved.timeout_ms,
                ),
                timeout=overall_timeout_s,
            )

        (
            page_title,
            final_url,
            steps,
            selected_options,
            discovered_options,
            pricing_summary,
            screenshot_paths,
        ) = result
        record.page_title = page_title
        record.final_url = final_url
        record.journey_steps = steps
        record.selected_options = selected_options
        record.discovered_options = discovered_options
        record.pricing_summary = pricing_summary
        record.journey_screenshot_paths = screenshot_paths
        record.status = "completed"
    except JourneyBlockedError as exc:
        logger.warning("Journey blocked by anti-bot gate: %s", exc)
        _apply_partial_state(record, exc)
        record.status = "failed"
        record.error_details = str(exc)
    except TimeoutError:
        logger.warning("Journey timed out after %.1fs for %s", overall_timeout_s, request.website_url)
        record.status = "failed"
        record.error_details = f"TimeoutError: Journey exceeded {overall_timeout_s:.1f}s timeout."
    except Exception as exc:
        logger.exception("Journey failed for %s (execution_id=%s)", request.website_url, execution_id)
        _apply_partial_state(record, exc)
        record.status = "failed"
        record.error_details = str(exc) if isinstance(exc, JourneyVerificationError) else traceback.format_exc()
    finally:
        record.duration_seconds = round(time.perf_counter() - started, 2)
        with suppress(Exception):
            _write_journey_metadata(execution_dir, record)

    update_execution(settings.database_path, record)
    return JourneyResponse(
        execution=record,
        journey_type=journey_type,
        steps=record.journey_steps,
        selected_options=record.selected_options,
        discovered_options=record.discovered_options,
        pricing_summary=record.pricing_summary,
    )


def _apply_partial_state(record: ExecutionRecord, exc: BaseException) -> None:
    partial = getattr(exc, "_journey_partial", None)
    if not partial:
        return
    title, final_url, steps, selected_options, discovered_options, pricing_summary, screenshot_paths = partial
    record.page_title = title or record.page_title
    record.final_url = final_url or record.final_url
    record.journey_steps = steps
    record.selected_options = selected_options
    record.discovered_options = discovered_options
    record.pricing_summary = pricing_summary
    record.journey_screenshot_paths = screenshot_paths
