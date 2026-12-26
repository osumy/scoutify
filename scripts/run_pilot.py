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
from typing import Any, Dict, List, Set

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import PacingConfig
from src.browser import ScoutBrowser
from src.grid import meters_to_lat_lng_delta

# Two representative Tehran pilot centers (dense urban cores)
PILOT_CENTERS = {
    "enghelab": (35.7010, 51.3915, 16),  # Enghelab / Valiasr corridor
    "vanak": (35.7575, 51.4100, 16),     # Vanak / Jordan / Valiasr north
}


@dataclass
class ProbeResult:
    engine: str
    center_name: str
    lat: float
    lng: float
    zoom: int
    keyword: str
    hl: str
    status: str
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
    limited_notice: str | None
    fields_present: Dict[str, int]
    verified_in_bounds: int
    usable_count: int


async def run_engine(engine: str, probes: List[tuple], pacing: PacingConfig) -> List[ProbeResult]:
    """Exercise the production scanner so the pilot sees the same blocks and ad flags."""
    results = []
    empty_streak = 0
    parse_streak = 0
    browser = ScoutBrowser(engine=engine, pacing=pacing)
    try:
        await browser.start()
        for idx, (center, lat, lng, zoom, keyword, hl) in enumerate(probes):
            if idx:
                await asyncio.sleep(random.uniform(pacing.cell_delay_min, pacing.cell_delay_max))
            print(f"[{engine}] {center} z={zoom} kw={keyword} hl={hl}")
            scale = 2 ** (15 - zoom)
            dy, _ = meters_to_lat_lng_delta(1450 * scale, lat)
            _, dx = meters_to_lat_lng_delta(1600 * scale, lat)
            start = time.perf_counter()
            scan = await browser.scan_cell(dict(
                center_lat=lat, center_lng=lng, zoom=zoom, keyword=keyword, hl=hl,
                lat_min=lat-dy, lat_max=lat+dy, lng_min=lng-dx, lng_max=lng+dx,
            ))
            status = scan.status
            notice = None
            if scan.limited_view and status not in ("blocked", "error"):
                notice = await browser.inspect_limited_notice()
            usable = scan.usable_count
            errors = scan.unrecovered_parse_errors
            if status in ("ok", "single_place") and (scan.error or errors or not scan.reached_end or not usable):
                status = "incomplete"
            fids = sorted({p["fid"] for p in scan.places if p.get("fid")})
            results.append(ProbeResult(
                engine=engine, center_name=center, lat=lat, lng=lng, zoom=zoom,
                keyword=keyword, hl=hl, status=status, elapsed_s=round(time.perf_counter() - start, 2),
                scrolls_done=scan.scrolls_done, reached_end=scan.reached_end,
                rpc_responses_seen=scan.rpc_responses, rpc_places_count=scan.rpc_places_count,
                dom_cards_count=scan.dom_cards_count, unique_fids=len(fids), fids=fids,
                sponsored_count=sum(bool(p.get("is_sponsored")) for p in scan.places),
                perm_closed_count=sum(bool(p.get("is_perm_closed")) for p in scan.places),
                sample_categories=sorted({p["category"] for p in scan.places if p.get("category")})[:5],
                notes=scan.error or f"parse_errors={scan.parse_errors}",
                limited_notice=notice,
                verified_in_bounds=scan.in_bounds_count,
                usable_count=usable,
                fields_present={
                    key: sum(p.get(key) is not None and p.get(key) != "" for p in scan.places)
                    for key in ("title", "category", "lat", "lng", "google_maps_url", "phone_norm", "rating", "reviews_count")
                },
            ))
            print(f"  {status} usable={usable} limited={scan.limited_view} end={scan.reached_end}")
            empty_streak = empty_streak + 1 if not usable and (scan.status in ("ok", "single_place") or scan.limited_view) else 0
            parse_streak = parse_streak + errors if errors else 0
            if (scan.status == "blocked" or empty_streak >= pacing.empty_feeds_trip_limit
                    or parse_streak >= pacing.parse_errors_trip_limit):
                break
    finally:
        await browser.close()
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
    complete = (len(all_results) == len(args.engines) * len(probes)
                and all(r.status in ("ok", "single_place") for r in all_results))
    summary: Dict[str, Any] = {"probes_run": len(all_results), "complete": complete}
    by_engine: Dict[str, List[ProbeResult]] = {}
    for r in all_results:
        by_engine.setdefault(r.engine, []).append(r)

    for eng, rlist in by_engine.items():
        union_fids: Set[str] = set()
        per_kw: Dict[str, Set[str]] = {}
        for r in rlist:
            if r.status not in ("ok", "single_place"):
                continue
            s = set(r.fids)
            key = f"{r.center_name}:{r.keyword}:{r.hl}"
            per_kw[key] = s
            union_fids |= s
        # Lift vs baseline enghelab:کافه:fa
        base = per_kw.get("enghelab:کافه:fa", set())
        lift = {k: len(v - base) for k, v in per_kw.items() if base and k != "enghelab:کافه:fa"}
        summary[eng] = {
            "statuses": [r.status for r in rlist],
            "limited_notices": [r.limited_notice for r in rlist if r.limited_notice],
            "observed_unique_fids": len({fid for r in rlist for fid in r.fids}),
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
    if not complete:
        raise SystemExit(2)


def main() -> None:
    parser = argparse.ArgumentParser(description="Scoutify Tehran pilot comparison")
    parser.add_argument("--engines", nargs="+", default=["patchright"], choices=["patchright", "camoufox"])
    parser.add_argument("--quick", action="store_true", help="Run only 2 probes (hl=fa vs hl=en on Enghelab)")
    parser.add_argument("--delay-min", type=float, default=5.0)
    parser.add_argument("--delay-max", type=float, default=8.0)
    parser.add_argument("--max-scrolls", type=int, default=PacingConfig().max_scrolls_per_cell)
    args = parser.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
