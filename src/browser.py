"""Browser engine adapter for Scoutify (default: `patchright`, optional: `camoufox`).

Handles every documented Google Maps feed trap cleanly:
- Sponsored / ad listings flagged separately (`is_sponsored = 1`).
- Single-result redirects (`/maps/place/...`) handled without feed timeout.
- Localized Persian/English end-of-list markers + 3 static scrollHeight checks.
- RPC interception (`tbm=map`, `/maps/rpc/`) as primary source, DOM as complement.
- Do NOT blanket-block `font` or `image` (only `media`).
- Strict Circuit Breaker on 429/503, `/sorry/index`, CAPTCHA iframe, consent loops.
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set
from urllib.parse import quote_plus

from loguru import logger

from config import CONSENT_COOKIES, PacingConfig
from src.ids import extract_coords_from_url, extract_place_identifiers
from src.parser import extract_rpc_stats_and_places, parse_dom_feed_cards, safe_load_gmaps_json

END_OF_LIST_MARKERS = (
    "you've reached the end of the list",
    "به انتهای لیست رسیدید",
    "به پایان فهرست رسیدید",
    "پایان فهرست",
)


@dataclass
class CellScanResult:
    status: str  # ok | single_place | blocked | error
    places: List[Dict[str, Any]] = field(default_factory=list)
    raw_count: int = 0
    organic_count: int = 0
    in_bounds_count: int = 0
    reached_end: bool = False
    limited_view: bool = False
    rpc_responses: int = 0
    parse_errors: int = 0
    error: Optional[str] = None


def merge_rpc_and_dom(
    rpc_places: List[Dict[str, Any]],
    dom_places: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Merges RPC + DOM captures keyed by `fid` / `place_id`.

    Organic-wins rule: if ANY DOM card for a venue is explicitly organic
    (`is_sponsored == 0`), the venue is treated as organic even if it also ran a
    sponsored ad at the top of the same feed.
    """
    merged: Dict[str, Dict[str, Any]] = {}
    dom_seen_organic: Set[str] = set()
    dom_seen_sponsored: Set[str] = set()

    def _key(p: Dict[str, Any]) -> str:
        fid = (p.get("fid") or "").lower()
        if fid:
            return fid
        pid = p.get("place_id") or ""
        if pid:
            return pid
        t = (p.get("title") or "").strip().lower()
        lat = f"{p.get('lat', 0):.5f}" if p.get("lat") is not None else "0"
        lng = f"{p.get('lng', 0):.5f}" if p.get("lng") is not None else "0"
        return f"fallback:{t}:{lat}:{lng}"

    for src_name, src in (("rpc", rpc_places), ("dom", dom_places)):
        for p in src:
            k = _key(p)
            if src_name == "dom":
                if p.get("is_sponsored"):
                    dom_seen_sponsored.add(k)
                else:
                    dom_seen_organic.add(k)

            if k not in merged:
                merged[k] = dict(p)
            else:
                cur = merged[k]
                for field_name in ("fid", "cid", "place_id", "kgmid", "title", "category", "address_snippet", "google_maps_url"):
                    if not cur.get(field_name) and p.get(field_name):
                        cur[field_name] = p[field_name]
                if (cur.get("lat") is None or cur.get("coord_source") == "viewport") and p.get("lat") is not None and p.get("coord_source") != "viewport":
                    cur["lat"], cur["lng"] = p["lat"], p["lng"]
                    cur["coord_source"] = p.get("coord_source", "pin")
                if p.get("rating") is not None:
                    cur["rating"] = p["rating"]
                if p.get("reviews_count") is not None:
                    cur["reviews_count"] = p["reviews_count"]
                cur["is_perm_closed"] = max(int(cur.get("is_perm_closed") or 0), int(p.get("is_perm_closed") or 0))
                cur["is_temp_closed"] = max(int(cur.get("is_temp_closed") or 0), int(p.get("is_temp_closed") or 0))

    for k, cur in merged.items():
        if k in dom_seen_organic:
            cur["is_sponsored"] = 0
        elif k in dom_seen_sponsored:
            cur["is_sponsored"] = 1
        else:
            cur["is_sponsored"] = int(cur.get("is_sponsored") or 0)

    return list(merged.values())


class ScoutBrowser:
    def __init__(self, engine: str = "patchright", pacing: Optional[PacingConfig] = None, headless: bool = True):
        self.engine = engine
        self.pacing = pacing or PacingConfig()
        self.headless = headless
        self._driver: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self.cells_in_context = 0
        self.cells_in_browser = 0

    async def start(self) -> None:
        logger.info(f"Launching browser engine='{self.engine}' (headless={self.headless})")
        if self.engine == "patchright":
            from patchright.async_api import async_playwright

            self._driver = await async_playwright().start()
            self._browser = await self._driver.chromium.launch(
                headless=self.headless,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
        elif self.engine == "camoufox":
            from camoufox.async_api import AsyncCamoufox

            self._driver = AsyncCamoufox(headless=self.headless)
            self._browser = await self._driver.__aenter__()
        else:
            raise ValueError(f"Unsupported engine: {self.engine}")

        self.cells_in_browser = 0
        await self.recycle_context()

    async def recycle_context(self) -> None:
        if self._context:
            try:
                await self._context.close()
            except Exception:
                pass
        self._context = await self._browser.new_context(
            viewport={"width": self.pacing.viewport_width, "height": self.pacing.viewport_height},
            timezone_id="Asia/Tehran",
        )
        await self._context.add_cookies(CONSENT_COOKIES)
        self._page = await self._context.new_page()
        await self._page.route(
            "**/*",
            lambda r: r.abort() if r.request.resource_type in self.pacing.blocked_resource_types else r.continue_(),
        )
        self.cells_in_context = 0

    async def ensure_healthy(self) -> None:
        if self.cells_in_browser >= self.pacing.recycle_browser_every:
            logger.info("Recycling browser process to prevent RAM growth...")
            await self.close()
            await self.start()
        elif self.cells_in_context >= self.pacing.recycle_context_every:
            logger.info("Recycling browser context...")
            await self.recycle_context()

    async def close(self) -> None:
        if self._context:
            try:
                await self._context.close()
            except Exception:
                pass
            self._context = None
        if self.engine == "patchright":
            if self._browser:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            if self._driver:
                try:
                    await self._driver.stop()
                except Exception:
                    pass
                self._driver = None
        elif self.engine == "camoufox" and self._driver:
            try:
                await self._driver.__aexit__(None, None, None)
            except Exception:
                pass
            self._driver = None
            self._browser = None

    async def _extract_dom_cards(self) -> List[Dict[str, Any]]:
        return await self._page.evaluate(
            """() => {
                const out = [];
                const links = document.querySelectorAll("div[role='feed'] a[href*='/maps/place/']");
                for (const a of links) {
                    const card = a.closest("div[role='article']") || a.parentElement?.parentElement || a;
                    const txt = (card?.innerText || "").trim();
                    const lower = txt.toLowerCase();
                    const aria = a.getAttribute("aria-label") || "";
                    const href = a.getAttribute("href") || "";
                    const hasAdBadge = Boolean(
                        card?.querySelector("[aria-label*='Sponsored'], [aria-label*='تبلیغ'], span.jHLihd")
                    );
                    const topBadgeText = (card?.querySelector("h1, h2, h3, .qBF1Pd, span")?.innerText || "").trim().toLowerCase();
                    const isSponsored =
                        hasAdBadge ||
                        topBadgeText === "sponsored" ||
                        topBadgeText === "ad" ||
                        topBadgeText === "تبلیغ" ||
                        topBadgeText === "آگهی";
                    const isPermClosed = lower.includes("permanently closed") || txt.includes("بسته شده به صورت دائمی") || txt.includes("دائماً بسته");
                    const isTempClosed = lower.includes("temporarily closed") || txt.includes("بسته شده موقتاً") || txt.includes("موقتاً بسته");
                    const lines = txt.split("\\n").map(s => s.trim()).filter(Boolean);
                    let category = null;
                    let address = null;
                    for (const ln of lines) {
                        if (ln.includes("·")) {
                            const parts = ln.split("·").map(s => s.trim()).filter(Boolean);
                            if (!category && parts.length >= 1) category = parts[0];
                            if (!address && parts.length >= 2) address = parts[parts.length - 1];
                            break;
                        }
                    }
                    out.push({
                        title: aria || lines[0] || "",
                        href,
                        category,
                        address,
                        is_sponsored: isSponsored,
                        is_perm_closed: isPermClosed,
                        is_temp_closed: isTempClosed,
                    });
                }
                return out;
            }"""
        )

    async def scan_cell(self, cell: Dict[str, Any], max_scrolls: int = 24) -> CellScanResult:
        await self.ensure_healthy()
        page = self._page

        rpc_places: List[Dict[str, Any]] = []
        rpc_responses = 0
        pagination_rpc_count = 0
        parse_errors = 0
        block_reason: Optional[str] = None
        pending_tasks: Set[asyncio.Task] = set()

        async def handle_response(resp: Any) -> None:
            nonlocal rpc_responses, pagination_rpc_count, parse_errors, block_reason
            url = resp.url
            if "google.com/sorry" in url:
                block_reason = "redirect_sorry"
                return
            if resp.status in (429, 503) and "google.com" in url:
                block_reason = f"http_{resp.status}"
                return
            if ("tbm=map" in url or "/maps/rpc/" in url) and resp.status == 200:
                is_feed_rpc = "tbm=map" in url
                rpc_responses += 1
                try:
                    cl_header = resp.headers.get("content-length")
                    if cl_header and cl_header.isdigit() and int(cl_header) > self.pacing.max_rpc_payload_bytes:
                        return
                    body = await resp.text()
                    if not body or not body.strip():
                        return
                    data = safe_load_gmaps_json(body, self.pacing.max_rpc_payload_bytes)
                    if data is None:
                        if is_feed_rpc:
                            parse_errors += 1
                    else:
                        extracted = extract_rpc_stats_and_places(data)
                        if extracted:
                            pagination_rpc_count += 1
                            rpc_places.extend(extracted)
                except Exception:
                    if is_feed_rpc:
                        parse_errors += 1

        def on_response(resp: Any) -> None:
            t = asyncio.create_task(handle_response(resp))
            pending_tasks.add(t)
            t.add_done_callback(pending_tasks.discard)

        page.on("response", on_response)
        reached_end = False
        limited_view = False
        dom_places: List[Dict[str, Any]] = []
        status = "ok"
        error_msg: Optional[str] = None

        try:
            hl_safe = quote_plus(str(cell["hl"]) if cell.get("hl") in ("fa", "en") else "fa")
            lat_f = float(cell["center_lat"])
            lng_f = float(cell["center_lng"])
            zoom_i = int(cell["zoom"])
            search_url = (
                f"https://www.google.com/maps/search/{quote_plus(str(cell['keyword']))}"
                f"/@{lat_f},{lng_f},{zoom_i}z?hl={hl_safe}"
            )
            await page.goto(search_url, wait_until="domcontentloaded", timeout=self.pacing.page_timeout_ms)
            if block_reason:
                status = "blocked"
                error_msg = block_reason
                raise RuntimeError(block_reason)
            await asyncio.sleep(2.5)

            # Consent redirect handling (with loop cap)
            redirects = 0
            while "consent.google." in page.url and redirects < self.pacing.consent_redirect_limit:
                redirects += 1
                try:
                    btn = page.locator("form[action*='consent'] button, button:has-text('Accept all'), button:has-text('قبول همه')").first
                    if await btn.count() > 0:
                        await btn.click(timeout=4000)
                        await asyncio.sleep(2.5)
                    else:
                        break
                except Exception:
                    break

            if "consent.google." in page.url:
                block_reason = "consent_redirect_loop"
            elif "google.com/sorry" in page.url:
                block_reason = "redirect_sorry"

            if block_reason:
                status = "blocked"
                error_msg = block_reason
            elif "/maps/place/" in page.url:
                # Single-result direct redirect trap
                status = "single_place"
                ids = extract_place_identifiers(page.url)
                lat, lng = extract_coords_from_url(page.url)
                title = await page.evaluate("() => (document.querySelector('h1')?.innerText || '').trim()")
                dom_places = [{
                    **ids,
                    "title": title or None,
                    "lat": lat,
                    "lng": lng,
                    "google_maps_url": page.url,
                    "is_sponsored": 0,
                    "source": "single_place",
                }]
            else:
                feed_found = False
                try:
                    await page.locator('div[role="feed"]').first.wait_for(state="visible", timeout=12_000)
                    feed_found = True
                except Exception:
                    feed_found = False

                if not feed_found:
                    body_head = (await page.evaluate("() => (document.body?.innerText || '').slice(0, 1200).toLowerCase()"))
                    no_res = any(k in body_head for k in ("can't find", "no results", "نتیجه‌ای یافت نشد", "هیچ نتیجه‌ای"))
                    if not no_res and not rpc_places:
                        status = "error"
                        error_msg = "feed_not_loaded"
                else:
                    last_height = -1
                    last_pg_rpc = -1
                    static_hits = 0

                    for _ in range(max_scrolls):
                        if block_reason:
                            break
                        info = await page.evaluate(
                            """() => {
                                const feed = document.querySelector('div[role="feed"]');
                                if (!feed) return null;
                                feed.scrollTop = feed.scrollHeight;
                                return {
                                    scrollHeight: feed.scrollHeight,
                                    textTail: (feed.innerText || '').slice(-450).toLowerCase()
                                };
                            }"""
                        )
                        if not info:
                            break
                        tail = info.get("textTail", "")
                        if any(m in tail for m in END_OF_LIST_MARKERS):
                            reached_end = True
                            break

                        # Wait BEFORE checking static stall so newly triggered RPC batches can land
                        wait_s = random.uniform(self.pacing.scroll_delay_min, self.pacing.scroll_delay_max)
                        if static_hits > 0:
                            wait_s += 1.0
                        await asyncio.sleep(wait_s)

                        h = await page.evaluate(
                            "() => document.querySelector('div[role=\"feed\"]')?.scrollHeight || 0"
                        )
                        if h == last_height and pagination_rpc_count == last_pg_rpc:
                            static_hits += 1
                            if static_hits >= self.pacing.static_height_stop_count:
                                break
                        else:
                            static_hits = 0
                            last_height = h
                            last_pg_rpc = pagination_rpc_count

                    dom_raw = await self._extract_dom_cards()
                    dom_places = parse_dom_feed_cards(dom_raw)

            if await page.locator("iframe[src*='recaptcha']").count() > 0:
                status = "blocked"
                error_msg = "captcha_iframe"
            elif block_reason:
                status = "blocked"
                error_msg = block_reason

            # Check for silent Limited View text marker
            body_text = await page.evaluate("() => (document.body?.innerText || '').slice(0, 4000).toLowerCase()")
            if "limited view" in body_text or "نمای محدود" in body_text:
                limited_view = True

        except Exception as exc:
            if status != "blocked":
                status = "error"
                error_msg = f"{type(exc).__name__}: {str(exc)[:180]}"
        finally:
            try:
                page.remove_listener("response", on_response)
            except Exception:
                pass
            if pending_tasks:
                done, pending = await asyncio.wait(list(pending_tasks), timeout=2.5)
                for t in pending:
                    t.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            self.cells_in_context += 1
            self.cells_in_browser += 1

        merged = merge_rpc_and_dom(rpc_places, dom_places)
        organic = [p for p in merged if not p.get("is_sponsored")]
        lat_min, lat_max = float(cell["lat_min"]), float(cell["lat_max"])
        lng_min, lng_max = float(cell["lng_min"]), float(cell["lng_max"])
        in_bounds = [
            p for p in organic
            if p.get("lat") is not None
            and p.get("lng") is not None
            and p.get("coord_source") != "viewport"
            and lat_min <= float(p["lat"]) <= lat_max
            and lng_min <= float(p["lng"]) <= lng_max
        ]

        return CellScanResult(
            status=status,
            places=merged,
            raw_count=len(merged),
            organic_count=len(organic),
            in_bounds_count=len(in_bounds),
            reached_end=reached_end,
            limited_view=limited_view,
            rpc_responses=rpc_responses,
            parse_errors=parse_errors,
            error=error_msg,
        )
