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
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set
from urllib.parse import quote_plus

from loguru import logger

from config import CONSENT_COOKIES, PacingConfig
from src.ids import extract_coords_from_url, extract_place_identifiers, fid_to_cid_and_place_id, has_pin_coords, place_url
from src.eligibility import usable_discovery
from src.normalizer import normalize_phone, normalize_text
from src.parser import detect_closure_flags, extract_rpc_stats_and_places, parse_dom_feed_cards, safe_load_gmaps_json

END_OF_LIST_MARKERS = (
    "you've reached the end of the list",
    "به انتهای لیست رسیدید",
    "به پایان فهرست رسیدید",
    "پایان فهرست",
    "به انتهای فهرست رسیدید",
    "به پایان لیست رسیدید",
    "به انتهای فهرست رسیده اید",
    "به انتهای لیست رسیده اید",
)


def at_feed_end(tail: str) -> bool:
    normalized = normalize_text(tail, remove_stop_words=False)
    return any(normalize_text(m, remove_stop_words=False) in normalized for m in END_OF_LIST_MARKERS)


def has_limited_view(text: str) -> bool:
    normalized = normalize_text(text, remove_stop_words=False)
    return "limited view" in normalized or "نمای محدود" in normalized


def explains_sign_in(text: str) -> bool:
    explanation = normalize_text(text, remove_stop_words=False)
    return (
        any(term in explanation for term in ("sign in", "ورود به سیستم", "وارد شوید"))
        and any(term in explanation for term in ("reviews", "photos", "عکس", "مرورها"))
    )

# Shared multi-signal DOM card extractor (used by both ScoutBrowser and run_pilot.py).
# Deliberately checks badge text ONLY on non-title elements so venues whose names
# contain words like "Ad" or "تبلیغ" are not misclassified as sponsored ads.
DOM_CARD_EXTRACT_JS = """() => {
    const out = [];
    const adLabels = new Set([
        "sponsored", "ad", "ads",
        "تبلیغ", "تبلیغات", "آگهی", "اگهی",
        "حمایت شده", "مورد حمایت مالی", "حمایت مالی",
    ]);
    const normLabel = (s) => (s || "")
        .toLowerCase()
        .replace(/[\\u200c\\u200b-\\u200f\\u0640\\u064b-\\u065f]/g, " ")
        .replace(/ي/g, "ی")
        .replace(/ك/g, "ک")
        .replace(/[آأإ]/g, "ا")
        .replace(/\\s+/g, " ")
        .trim();

    const links = document.querySelectorAll("div[role='feed'] a[href*='/maps/place/']");
    for (const a of links) {
        const card = a.closest("div[role='article']") || a.parentElement?.parentElement || a;
        const txt = (card?.innerText || "").trim();
        const aria = a.getAttribute("aria-label") || "";
        const href = a.getAttribute("href") || "";
        const titleEl = card?.querySelector(".qBF1Pd, h1, h2, h3");
        const titleNorm = normLabel(aria || titleEl?.innerText || "");

        // Signal 1: Explicit ad attributes / tracking links / known badge class
        const hasAdAttrOrLink = Boolean(
            card?.querySelector(
                "[data-ad], [data-is-ad='true'], a[href*='/aclk'], a[href*='adurl='], " +
                "[aria-label='Sponsored' i], [aria-label='تبلیغ'], [aria-label='آگهی'], " +
                "[aria-label='حمایت مالی'], span.jHLihd"
            )
        );

        // Signal 2: Exact normalized label on any badge/span/div outside the title element
        let hasExactAdBadgeText = false;
        if (!hasAdAttrOrLink && card) {
            const candidates = card.querySelectorAll("span, div[role='note'], div[aria-label], b, strong, small");
            for (const el of candidates) {
                if (titleEl && (el === titleEl || titleEl.contains(el) || el.contains(titleEl))) continue;
                const elText = normLabel(el.innerText);
                if (elText && elText.length <= 24 && adLabels.has(elText) && elText !== titleNorm) {
                    hasExactAdBadgeText = true;
                    break;
                }
                const elAria = normLabel(el.getAttribute("aria-label"));
                if (elAria && adLabels.has(elAria)) {
                    hasExactAdBadgeText = true;
                    break;
                }
            }
        }

        // Signal 3: First standalone short line in card text (before title) matches ad badge
        const lines = txt.split("\\n").map(s => s.trim()).filter(Boolean);
        const firstLineNorm = lines.length > 0 ? normLabel(lines[0]) : "";
        const hasTopLineBadge = lines.length > 1 && adLabels.has(firstLineNorm) && firstLineNorm !== titleNorm;

        // Signal 4: Card-level aria-label marker
        const cardAriaNorm = normLabel(card?.getAttribute?.("aria-label"));
        const hasCardAriaAd = Boolean(
            cardAriaNorm && cardAriaNorm !== titleNorm && (
                cardAriaNorm.includes("sponsored") ||
                cardAriaNorm.includes("تبلیغ") ||
                cardAriaNorm.includes("اگهی")
            )
        );

        const isSponsored = hasAdAttrOrLink || hasExactAdBadgeText || hasTopLineBadge || hasCardAriaAd;
        const lower = txt.toLowerCase();
        const isPermClosed = lower.includes("permanently closed") || txt.includes("بسته شده به صورت دائمی") || txt.includes("دائماً بسته");
        const isTempClosed = lower.includes("temporarily closed") || txt.includes("بسته شده موقتاً") || txt.includes("موقتاً بسته");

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
            title: aria || titleEl?.innerText?.trim() || (hasTopLineBadge ? lines[1] : lines[0]) || "",
            href,
            phone: card?.querySelector("a[href^='tel:']")?.getAttribute("href") ||
                card?.querySelector("[data-item-id^='phone:tel:']")?.getAttribute("data-item-id"),
            category,
            address,
            raw_text: txt.slice(0, 600),
            is_sponsored: isSponsored,
            is_perm_closed: isPermClosed,
            is_temp_closed: isTempClosed,
        });
    }
    return out;
}"""


@dataclass
class CellScanResult:
    status: str  # ok | single_place | no_results | blocked | error
    places: List[Dict[str, Any]] = field(default_factory=list)
    raw_count: int = 0
    organic_count: int = 0
    in_bounds_count: int = 0
    reached_end: bool = False
    limited_view: bool = False
    rpc_responses: int = 0
    rpc_places_count: int = 0
    dom_cards_count: int = 0
    scrolls_done: int = 0
    parse_errors: int = 0
    error: Optional[str] = None

    @property
    def usable_count(self) -> int:
        return sum(usable_discovery(p) for p in self.places)

    @property
    def unrecovered_parse_errors(self) -> int:
        """Tolerate a partial RPC failure only when the complete feed is independently visible."""
        if (self.parse_errors == 1 and self.status == "ok" and not self.error and self.reached_end
                and 0 < self.rpc_places_count <= self.dom_cards_count
                and self.dom_cards_count == self.raw_count == self.usable_count):
            return 0
        return self.parse_errors


def _norm_merge_title(title: Optional[str]) -> str:
    return " ".join((title or "").strip().lower().split())


def _approx_close(lat1: Optional[float], lng1: Optional[float], lat2: Optional[float], lng2: Optional[float]) -> bool:
    """Rough ~45m proximity check used solely for linking ID-less DOM cards to RPC entries."""
    if None in (lat1, lng1, lat2, lng2):
        return False
    return abs(float(lat1) - float(lat2)) <= 0.0004 and abs(float(lng1) - float(lng2)) <= 0.0005


def merge_rpc_and_dom(
    rpc_places: List[Dict[str, Any]],
    dom_places: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Merges RPC + DOM captures keyed by `fid`, `place_id`, or close title+coord alias.

    Organic-wins rule: if ANY DOM card for a venue is explicitly organic
    (`is_sponsored == 0`), the venue is treated as organic even if it also ran a
    sponsored ad at the top of the same feed.
    """
    merged: Dict[str, Dict[str, Any]] = {}
    fid_to_key: Dict[str, str] = {}
    pid_to_key: Dict[str, str] = {}
    cid_to_key: Dict[str, str] = {}
    title_to_keys: Dict[str, List[str]] = {}
    dom_seen_organic: Set[str] = set()
    dom_seen_sponsored: Set[str] = set()

    def _register_aliases(k: str, p: Dict[str, Any]) -> None:
        fid = (p.get("fid") or "").lower()
        pid = p.get("place_id") or ""
        ntitle = _norm_merge_title(p.get("title"))
        if fid:
            fid_to_key[fid] = k
            derived_cid, derived_pid = fid_to_cid_and_place_id(fid)
            if derived_cid:
                cid_to_key[derived_cid] = k
            if derived_pid:
                pid_to_key[derived_pid] = k
        if pid:
            pid_to_key[pid] = k
        if p.get("cid"):
            cid_to_key[str(p["cid"])] = k
        if ntitle:
            keys = title_to_keys.setdefault(ntitle, [])
            if k not in keys:
                keys.append(k)

    def _resolve_key(p: Dict[str, Any]) -> str:
        fid = (p.get("fid") or "").lower()
        pid = p.get("place_id") or ""
        ntitle = _norm_merge_title(p.get("title"))
        if fid and fid in fid_to_key:
            return fid_to_key[fid]
        if fid:
            derived_cid, derived_pid = fid_to_cid_and_place_id(fid)
            if derived_cid and derived_cid in cid_to_key:
                return cid_to_key[derived_cid]
            if derived_pid and derived_pid in pid_to_key:
                return pid_to_key[derived_pid]
        if pid and pid in pid_to_key:
            return pid_to_key[pid]
        if p.get("cid") and str(p["cid"]) in cid_to_key:
            return cid_to_key[str(p["cid"])]
        # Secondary fallback: same normalized title within ~45m (only when at least one side lacks fid)
        if ntitle and ntitle in title_to_keys and p.get("lat") is not None and p.get("lng") is not None:
            for existing_k in title_to_keys[ntitle]:
                cur = merged[existing_k]
                cur_fid = (cur.get("fid") or "").lower()
                if pid and cur.get("place_id") and pid != cur["place_id"]:
                    continue
                if "viewport" in (cur.get("coord_source"), p.get("coord_source")):
                    continue
                if (not fid or not cur_fid) and _approx_close(cur.get("lat"), cur.get("lng"), p.get("lat"), p.get("lng")):
                    return existing_k
        if fid:
            return fid
        if pid:
            return pid
        lat = f"{p.get('lat', 0):.5f}" if p.get("lat") is not None else "0"
        lng = f"{p.get('lng', 0):.5f}" if p.get("lng") is not None else "0"
        return f"fallback:{ntitle}:{lat}:{lng}"

    for src_name, src in (("rpc", rpc_places), ("dom", dom_places)):
        for p in src:
            k = _resolve_key(p)
            if src_name == "dom":
                if p.get("is_sponsored"):
                    dom_seen_sponsored.add(k)
                else:
                    dom_seen_organic.add(k)

            if k not in merged:
                merged[k] = dict(p)
            else:
                cur = merged[k]
                for field_name in ("fid", "cid", "place_id", "kgmid", "title", "category", "address_snippet", "google_maps_url", "phone_norm"):
                    if not cur.get(field_name) and p.get(field_name):
                        cur[field_name] = p[field_name]
                if (
                    (cur.get("lat") is None or cur.get("coord_source") == "viewport")
                    and p.get("lat") is not None
                    and p.get("coord_source") != "viewport"
                ):
                    cur["lat"], cur["lng"] = p["lat"], p["lng"]
                    cur["coord_source"] = p.get("coord_source", "pin")
                if p.get("rating") is not None:
                    cur["rating"] = p["rating"]
                if p.get("reviews_count") is not None:
                    cur["reviews_count"] = p["reviews_count"]
                cur["is_perm_closed"] = max(int(cur.get("is_perm_closed") or 0), int(p.get("is_perm_closed") or 0))
                cur["is_temp_closed"] = max(int(cur.get("is_temp_closed") or 0), int(p.get("is_temp_closed") or 0))
            _register_aliases(k, merged[k])

    for k, cur in merged.items():
        cur["organic_verified"] = k in dom_seen_organic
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
        return await self._page.evaluate(DOM_CARD_EXTRACT_JS)

    async def inspect_limited_notice(self) -> str:
        """Read the pilot notice after the scan, without signing in."""
        try:
            notice = self._page.get_by_text(re.compile("limited view|نمای محدود", re.I)).first
            more = notice.get_by_role("button", name=re.compile("^(See more|Learn more|بیشتر دیدن)$", re.I))
            if await more.count() != 1:
                return "unknown"
            await more.click(timeout=3000)
            dialogs = self._page.locator('[role="dialog"]')
            for _ in range(12):
                if any(explains_sign_in(text) for text in await dialogs.all_inner_texts()):
                    return "sign_in_for_more_features"
                await asyncio.sleep(0.25)
        except Exception as exc:
            logger.debug(f"Limited view explanation unavailable: {type(exc).__name__}")
        return "unknown"

    async def scan_cell(self, cell: Dict[str, Any], max_scrolls: Optional[int] = None) -> CellScanResult:
        await self.ensure_healthy()
        page = self._page
        effective_max_scrolls = self.pacing.max_scrolls_per_cell if max_scrolls is None else max_scrolls

        rpc_places: List[Dict[str, Any]] = []
        rpc_responses = 0
        pagination_rpc_count = 0
        decoded_feed_responses = 0
        parse_errors = 0
        block_reason: Optional[str] = None
        pending_tasks: Set[asyncio.Task] = set()

        async def handle_response(resp: Any) -> None:
            nonlocal rpc_responses, pagination_rpc_count, parse_errors, block_reason, decoded_feed_responses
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
                        if is_feed_rpc:
                            parse_errors += 1
                        return
                    body = await resp.text()
                    if not body or not body.strip():
                        if is_feed_rpc:
                            parse_errors += 1
                        return
                    data = safe_load_gmaps_json(body, self.pacing.max_rpc_payload_bytes)
                    if data is None:
                        if is_feed_rpc:
                            parse_errors += 1
                    else:
                        extracted = extract_rpc_stats_and_places(data)
                        if is_feed_rpc:
                            decoded_feed_responses += 1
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
        scrolls_done = 0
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
                phone = await page.evaluate("""() => document.querySelector("[data-item-id^='phone:tel:']")?.getAttribute("data-item-id")""")
                reached_end = bool(title)
                coord_source = "pin" if has_pin_coords(page.url) else ("viewport" if lat is not None else "none")
                dom_places = [{
                    **ids,
                    "title": title or None,
                    "phone_norm": normalize_phone(phone),
                    "lat": lat,
                    "lng": lng,
                    "coord_source": coord_source,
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
                    if no_res and not rpc_places:
                        status = "no_results"
                        reached_end = True
                    elif not rpc_places:
                        status = "error"
                        error_msg = "feed_not_loaded"
                    else:
                        error_msg = "dom_unavailable"
                else:
                    # Capture initial DOM cards (including top sponsored listings) BEFORE scrolling
                    # so virtualized feeds cannot drop their ad badges off-screen.
                    dom_places.extend(parse_dom_feed_cards(await self._extract_dom_cards()))

                    last_height = -1
                    last_pg_rpc = -1
                    static_hits = 0

                    for _ in range(effective_max_scrolls):
                        if block_reason:
                            break
                        scrolls_done += 1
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
                        if has_limited_view(tail):
                            limited_view = True
                        if at_feed_end(tail):
                            reached_end = True
                            break

                        # Wait BEFORE checking static stall so newly triggered RPC batches can land
                        wait_s = random.uniform(self.pacing.scroll_delay_min, self.pacing.scroll_delay_max)
                        if static_hits > 0:
                            wait_s += 1.0
                        await asyncio.sleep(wait_s)

                        # Incremental snapshot so mid-feed ad/organic badges are retained
                        dom_places.extend(parse_dom_feed_cards(await self._extract_dom_cards()))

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

                    dom_places.extend(parse_dom_feed_cards(await self._extract_dom_cards()))

                    if not reached_end:
                        tail = await page.evaluate("""() => document.querySelector('div[role="feed"]')?.innerText.slice(-450) || ''""")
                        reached_end = at_feed_end(tail)

            if await page.locator("iframe[src*='recaptcha']").count() > 0:
                status = "blocked"
                error_msg = "captcha_iframe"
            elif block_reason:
                status = "blocked"
                error_msg = block_reason

            # Check for silent Limited View text marker
            body_text = await page.evaluate("() => document.body?.innerText || ''")
            limited_view = limited_view or has_limited_view(body_text)
            if status == "single_place":
                perm, temp = detect_closure_flags(body_text[:1200])
                dom_places[0].update(is_perm_closed=perm, is_temp_closed=temp)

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
                    parse_errors += 1
                    await asyncio.gather(*pending, return_exceptions=True)
            self.cells_in_context += 1
            self.cells_in_browser += 1

        if block_reason:
            status, error_msg = "blocked", block_reason
        if not dom_places and rpc_places and status in ("ok", "no_results"):
            status, error_msg = "ok", "dom_unavailable"
        if status == "ok" and decoded_feed_responses and not rpc_places and dom_places:
            # Valid JSON without any recognizable records may be a changed RPC schema.
            parse_errors += 1
        merged = merge_rpc_and_dom(rpc_places, dom_places)
        for place in merged:
            place["google_maps_url"] = place_url(place)
        organic = [p for p in merged if p["organic_verified"]]
        lat_min, lat_max = float(cell["lat_min"]), float(cell["lat_max"])
        lng_min, lng_max = float(cell["lng_min"]), float(cell["lng_max"])
        in_bounds = [
            p for p in organic
            if usable_discovery(p)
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
            rpc_places_count=len(rpc_places),
            dom_cards_count=len(merge_rpc_and_dom([], dom_places)),
            scrolls_done=scrolls_done,
            parse_errors=parse_errors,
            error=error_msg,
        )
