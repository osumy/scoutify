"""Lightweight, low-risk Tehran pilot benchmark for Scoutify.

Tests:
1. Browser engine comparison: `patchright` vs `camoufox` (whichever is installed).
2. Locale comparison: `hl=fa` vs `hl=en` on the same dense Tehran tile.
3. Keyword lift: `کافه` vs `کافه رستوران` vs `کافی شاپ` vs `cafe`.
4. Measures: load time, RPC `tbm=map` interception count, DOM card count,
   unique `fid` count, `Limited View` / consent / `/sorry/index` signals.

Uses conservative delays and immediate circuit-breaking on any block signal.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from urllib.parse import quote_plus

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import CONSENT_COOKIES, PacingConfig
from src.ids import fid_to_cid_and_place_id
from src.parser import extract_rpc_stats_and_places, parse_dom_feed_cards, safe_load_gmaps_json

# Two representative Tehran pilot centers (dense urban cores)
PILOT_CENTERS = {
    "enghelab": (35.7010, 51.3915, 16),  # Enghelab / Valiasr corridor
    "vanak": (35.7575, 51.4100, 16),     # Vanak / Jordan / Valiasr north
}

END_OF_LIST_MARKERS = (
    "you've reached the end of the list",
    "به انتهای لیست رسیدید",
    "به پایان فهرست رسیدید",
    "پایان فهرست",
)


@dataclass
class ProbeResult:
    engine: str
    center_name: str
    lat: float
    lng: float
    zoom: int
    keyword: str
    hl: str
    status: str  # ok | single_place | blocked | error
    elapsed_s: float
    scrolls_done: int
    reached_end: bool
    rpc_responses_seen: int
    rpc_places_count: int
    dom_cards_count: int
    unique_fids: int
    sponsored_count: int
    perm_closed_count: int
    sample_categories: List[str]
    notes: str
    fids: List[str]


async def scroll_feed_safely(page: Any, pacing: PacingConfig) -> tuple[int, bool]:
    """Scrolls `div[role="feed"]` until end marker or 3 static height checks."""
    scrolls = 0
    static_hits = 0
    last_height = -1
    reached_end = False

    try:
        feed = page.locator('div[role="feed"]').first
        await feed.wait_for(state="visible", timeout=12_000)
    except Exception:
        return 0, False

    for _ in range(pacing.max_scrolls_per_cell):
        info = await page.evaluate(
            """() => {
                const feed = document.querySelector('div[role="feed"]');
                if (!feed) return null;
                feed.scrollTop = feed.scrollHeight;
                return {
                    scrollHeight: feed.scrollHeight,
                    textTail: (feed.innerText || '').slice(-400).toLowerCase()
                };
            }"""
        )
        scrolls += 1
        if not info:
            break
        tail = info.get("textTail", "")
        if any(m in tail for m in END_OF_LIST_MARKERS):
            reached_end = True
            break

        h = info.get("scrollHeight", 0)
        if h == last_height:
            static_hits += 1
            if static_hits >= pacing.static_height_stop_count:
                break
        else:
            static_hits = 0
            last_height = h

        await asyncio.sleep(random.uniform(pacing.scroll_delay_min, pacing.scroll_delay_max))

    return scrolls, reached_end


async def extract_dom_cards(page: Any) -> List[Dict[str, Any]]:
    return await page.evaluate(
        """() => {
            const out = [];
            const links = document.querySelectorAll("div[role='feed'] a[href*='/maps/place/']");
            for (const a of links) {
                const card = a.closest("div[role='article']") || a.parentElement?.parentElement || a;
                const txt = (card?.innerText || "").trim();
                const lower = txt.toLowerCase();
                const aria = a.getAttribute("aria-label") || "";
                const href = a.getAttribute("href") || "";
                const isSponsored = lower.includes("sponsored") || txt.includes("تبلیغ") || txt.includes("حمایت");
                const isPermClosed = lower.includes("permanently closed") || txt.includes("بسته شده به صورت دائمی") || txt.includes("دائماً بسته");
                const isTempClosed = lower.includes("temporarily closed") || txt.includes("بسته شده موقتاً") || txt.includes("موقتاً بسته");
                // Pull short category/address snippet from card lines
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


async def run_probe_on_page(
    page: Any,
    engine: str,
    center_name: str,
    lat: float,
    lng: float,
    zoom: int,
    keyword: str,
    hl: str,
    pacing: PacingConfig,
) -> ProbeResult:
    t0 = time.perf_counter()
    rpc_responses_seen = 0
    rpc_places: List[Dict[str, Any]] = []
    block_reason: Optional[str] = None
    pending_tasks: Set[asyncio.Task] = set()

    async def handle_response(resp: Any) -> None:
        nonlocal rpc_responses_seen, block_reason
        url = resp.url
        if "google.com/sorry" in url:
            block_reason = "redirect_sorry"
            return
        if resp.status in (429, 503) and "google.com" in url:
            block_reason = f"http_{resp.status}"
            return
        if "tbm=map" in url or "/maps/rpc/" in url or "/search?tbm=map" in url:
            if resp.status == 200:
                rpc_responses_seen += 1
                try:
                    body = await resp.text()
                    data = safe_load_gmaps_json(body, pacing.max_rpc_payload_bytes)
                    if data is not None:
                        rpc_places.extend(extract_rpc_stats_and_places(data))
                except Exception:
                    pass

    def on_response(resp: Any) -> None:
        t = asyncio.create_task(handle_response(resp))
        pending_tasks.add(t)
        t.add_done_callback(pending_tasks.discard)

    page.on("response", on_response)
    notes = ""
    scrolls = 0
    reached_end = False
    dom_cards: List[Dict[str, Any]] = []
    status = "ok"

    try:
        search_url = f"https://www.google.com/maps/search/{quote_plus(keyword)}/@{lat},{lng},{zoom}z?hl={hl}"
        await page.goto(search_url, wait_until="domcontentloaded", timeout=pacing.page_timeout_ms)
        await asyncio.sleep(2.5)

        cur_url = page.url
        if "google.com/sorry" in cur_url:
            block_reason = "redirect_sorry"
        elif "consent.google." in cur_url:
            notes = f"consent_redirect:{cur_url[:60]}"
            try:
                btn = page.locator("form[action*='consent'] button, button:has-text('Accept all'), button:has-text('قبول همه')").first
                if await btn.count() > 0:
                    await btn.click(timeout=4000)
                    await asyncio.sleep(2.5)
            except Exception:
                pass

        if block_reason:
            status = "blocked"
            notes = block_reason
        elif "/maps/place/" in page.url:
            status = "single_place"
            notes = "redirected_to_single_place"
        else:
            scrolls, reached_end = await scroll_feed_safely(page, pacing)
            dom_raw = await extract_dom_cards(page)
            dom_cards = parse_dom_feed_cards(dom_raw)

        if pending_tasks:
            await asyncio.wait(list(pending_tasks), timeout=2.5)

        # Also check for visible CAPTCHA iframe
        has_captcha = await page.locator("iframe[src*='recaptcha']").count()
        if has_captcha > 0:
            status = "blocked"
            notes = "captcha_iframe"
    except Exception as exc:
        status = "error"
        notes = f"{type(exc).__name__}: {str(exc)[:140]}"
    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass

    fid_set: Set[str] = set()
    cats: Dict[str, int] = {}
    sponsored = 0
    perm_closed = 0

    for c in dom_cards:
        if c.get("is_sponsored"):
            sponsored += 1
        if c.get("is_perm_closed"):
            perm_closed += 1
        if c.get("fid"):
            fid_set.add(c["fid"])
        if c.get("category"):
            cats[c["category"]] = cats.get(c["category"], 0) + 1

    for r in rpc_places:
        if r.get("fid"):
            fid_set.add(r["fid"])
        if r.get("category"):
            cats[r["category"]] = cats.get(r["category"], 0) + 1

    top_cats = [k for k, _ in sorted(cats.items(), key=lambda kv: kv[1], reverse=True)[:5]]

    # Sanity-check offline ID derivation on first fid
    if fid_set and not notes:
        sample_fid = next(iter(fid_set))
        cid, pid = fid_to_cid_and_place_id(sample_fid)
        notes = f"sample_id_ok={bool(cid and pid)}"

    elapsed = round(time.perf_counter() - t0, 2)
    return ProbeResult(
        engine=engine,
        center_name=center_name,
        lat=lat,
        lng=lng,
        zoom=zoom,
        keyword=keyword,
        hl=hl,
        status=status,
        elapsed_s=elapsed,
        scrolls_done=scrolls,
        reached_end=reached_end,
        rpc_responses_seen=rpc_responses_seen,
        rpc_places_count=len(rpc_places),
        dom_cards_count=len(dom_cards),
        unique_fids=len(fid_set),
        sponsored_count=sponsored,
        perm_closed_count=perm_closed,
        sample_categories=top_cats,
        notes=notes,
        fids=sorted(fid_set),
    )


async def run_engine(engine: str, probes: List[tuple], pacing: PacingConfig) -> List[ProbeResult]:
    results: List[ProbeResult] = []
    if engine == "patchright":
        from patchright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            ctx = await browser.new_context(
                viewport={"width": pacing.viewport_width, "height": pacing.viewport_height},
                timezone_id="Asia/Tehran",
            )
            await ctx.add_cookies(CONSENT_COOKIES)
            page = await ctx.new_page()
            await page.route(
                "**/*",
                lambda r: r.abort() if r.request.resource_type in pacing.blocked_resource_types else r.continue_(),
            )

            for idx, (cname, lat, lng, zoom, kw, hl) in enumerate(probes):
                print(f"[{engine}] ({idx+1}/{len(probes)}) {cname} z={zoom} kw='{kw}' hl={hl} ...")
                res = await run_probe_on_page(page, engine, cname, lat, lng, zoom, kw, hl, pacing)
                print(
                    f"   -> status={res.status} time={res.elapsed_s}s scrolls={res.scrolls_done} "
                    f"dom={res.dom_cards_count} rpc={res.rpc_places_count} uniq_fids={res.unique_fids} "
                    f"end={res.reached_end} notes={res.notes}"
                )
                results.append(res)
                if res.status == "blocked":
                    print(f"[{engine}] CIRCUIT BREAKER TRIPPED ({res.notes}) — stopping engine.")
                    break
                if idx + 1 < len(probes):
                    await asyncio.sleep(random.uniform(pacing.cell_delay_min, pacing.cell_delay_max))

            await browser.close()
    elif engine == "camoufox":
        from camoufox.async_api import AsyncCamoufox

        async with AsyncCamoufox(headless=True) as browser:
            ctx = await browser.new_context(
                viewport={"width": pacing.viewport_width, "height": pacing.viewport_height},
                timezone_id="Asia/Tehran",
            )
            await ctx.add_cookies(CONSENT_COOKIES)
            page = await ctx.new_page()
            await page.route(
                "**/*",
                lambda r: r.abort() if r.request.resource_type in pacing.blocked_resource_types else r.continue_(),
            )

            for idx, (cname, lat, lng, zoom, kw, hl) in enumerate(probes):
                print(f"[{engine}] ({idx+1}/{len(probes)}) {cname} z={zoom} kw='{kw}' hl={hl} ...")
                res = await run_probe_on_page(page, engine, cname, lat, lng, zoom, kw, hl, pacing)
                print(
                    f"   -> status={res.status} time={res.elapsed_s}s scrolls={res.scrolls_done} "
                    f"dom={res.dom_cards_count} rpc={res.rpc_places_count} uniq_fids={res.unique_fids} "
                    f"end={res.reached_end} notes={res.notes}"
                )
                results.append(res)
                if res.status == "blocked":
                    print(f"[{engine}] CIRCUIT BREAKER TRIPPED ({res.notes}) — stopping engine.")
                    break
                if idx + 1 < len(probes):
                    await asyncio.sleep(random.uniform(pacing.cell_delay_min, pacing.cell_delay_max))
    else:
        raise ValueError(f"Unknown engine: {engine}")

    return results


async def main_async(args: argparse.Namespace) -> None:
    pacing = PacingConfig(
        cell_delay_min=args.delay_min,
        cell_delay_max=args.delay_max,
        max_scrolls_per_cell=args.max_scrolls,
    )

    eng_lat, eng_lng, eng_z = PILOT_CENTERS["enghelab"]
    van_lat, van_lng, van_z = PILOT_CENTERS["vanak"]

    # Minimal, low-risk matrix: compare hl=fa vs hl=en + keyword lift on Enghelab + 1 sanity check on Vanak
    probes = [
        ("enghelab", eng_lat, eng_lng, eng_z, "کافه", "fa"),
        ("enghelab", eng_lat, eng_lng, eng_z, "کافه", "en"),
        ("enghelab", eng_lat, eng_lng, eng_z, "کافه رستوران", "fa"),
        ("enghelab", eng_lat, eng_lng, eng_z, "کافی شاپ", "fa"),
        ("enghelab", eng_lat, eng_lng, eng_z, "cafe", "en"),
        ("vanak", van_lat, van_lng, van_z, "کافه", "fa"),
    ]
    if args.quick:
        probes = [
            ("enghelab", eng_lat, eng_lng, eng_z, "کافه", "fa"),
            ("enghelab", eng_lat, eng_lng, eng_z, "کافه", "en"),
        ]

    all_results: List[ProbeResult] = []
    for eng in args.engines:
        try:
            res = await run_engine(eng, probes, pacing)
            all_results.extend(res)
        except ImportError as exc:
            print(f"[{eng}] SKIPPED (not installed): {exc}")
        except Exception as exc:
            print(f"[{eng}] FAILED: {type(exc).__name__}: {exc}")

    # Compute keyword lift & locale overlap summary
    summary: Dict[str, Any] = {"probes_run": len(all_results)}
    by_engine: Dict[str, List[ProbeResult]] = {}
    for r in all_results:
        by_engine.setdefault(r.engine, []).append(r)

    for eng, rlist in by_engine.items():
        union_fids: Set[str] = set()
        per_kw: Dict[str, Set[str]] = {}
        for r in rlist:
            s = set(r.fids)
            key = f"{r.center_name}:{r.keyword}:{r.hl}"
            per_kw[key] = s
            union_fids |= s
        # Lift vs baseline enghelab:کافه:fa
        base = per_kw.get("enghelab:کافه:fa", set())
        lift = {k: len(v - base) for k, v in per_kw.items() if k != "enghelab:کافه:fa"}
        summary[eng] = {
            "total_unique_fids": len(union_fids),
            "per_probe_count": {k: len(v) for k, v in per_kw.items()},
            "new_fids_vs_enghelab_cafe_fa": lift,
            "overlap_fa_vs_en_enghelab": len(base & per_kw.get("enghelab:کافه:en", set())),
        }

    out_dir = PROJECT_ROOT / "pilot_results"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"pilot_{int(time.time())}.json"
    out_file.write_text(
        json.dumps(
            {
                "summary": summary,
                "results": [asdict(r) for r in all_results],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print("\n=== SUMMARY ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"Saved: {out_file}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Scoutify Tehran pilot comparison")
    parser.add_argument("--engines", nargs="+", default=["patchright"], choices=["patchright", "camoufox"])
    parser.add_argument("--quick", action="store_true", help="Run only 2 probes (hl=fa vs hl=en on Enghelab)")
    parser.add_argument("--delay-min", type=float, default=5.0)
    parser.add_argument("--delay-max", type=float, default=8.0)
    parser.add_argument("--max-scrolls", type=int, default=14)
    args = parser.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
