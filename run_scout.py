"""Main CLI runner for Scoutify Level-1 Tehran Google Maps discovery."""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from pathlib import Path

from loguru import logger

from config import (
    KEYWORDS_WAVE_1,
    KEYWORDS_WAVE_2,
    KEYWORDS_WAVE_3,
    MAX_CELL_ATTEMPTS,
    MAX_ZOOM,
    OVERLAP_RATIO,
    PacingConfig,
    SCOUTIFY_DB_PATH,
    SPLIT_IN_BOUNDS_CAP,
    START_ZOOM,
    TEHRAN_BBOX,
)
from src.browser import ScoutBrowser
from src.db import ScoutifyDB
from src.grid import generate_initial_grid, split_cell_quadtree


def init_waves(db: ScoutifyDB, waves: list[int], use_polygon: bool = True) -> None:
    wave_defs = {
        1: [(kw, "fa") for kw in KEYWORDS_WAVE_1],
        2: [(kw, "fa") for kw in KEYWORDS_WAVE_2],
        3: [(kw, "en") for kw in KEYWORDS_WAVE_3],
    }
    total_added = 0
    for w in waves:
        for kw, hl in wave_defs.get(w, []):
            cells = generate_initial_grid(
                TEHRAN_BBOX,
                keyword=kw,
                hl=hl,
                wave=w,
                zoom=START_ZOOM,
                overlap_ratio=OVERLAP_RATIO,
                use_tehran_polygon=use_polygon,
            )
            added = db.seed_cells(cells)
            total_added += added
            logger.info(f"Wave {w} kw='{kw}' hl={hl}: generated {len(cells)} cells ({added} newly inserted)")
    logger.info(f"Total new cells added: {total_added}")


async def run_scout(args: argparse.Namespace) -> None:
    db = ScoutifyDB(args.db)
    pacing = PacingConfig(
        cell_delay_min=args.delay_min,
        cell_delay_max=args.delay_max,
    )

    if args.init_grid:
        init_waves(db, args.waves, use_polygon=not args.no_polygon)

    if args.stats or args.dry_run:
        print(json.dumps(db.get_stats(), ensure_ascii=False, indent=2))
        db.close()
        return

    if not db.fetch_pending_cells(limit=1, wave=args.wave, max_attempts=MAX_CELL_ATTEMPTS):
        logger.info("No pending cells to process.")
        db.close()
        return

    logger.info(f"Starting scan (limit={args.limit}) with engine='{args.engine}' ...")
    browser = ScoutBrowser(engine=args.engine, pacing=pacing, headless=not args.headful)
    await browser.start()

    processed = 0
    consecutive_empty = 0
    consecutive_parse_errors = 0

    try:
        while processed < args.limit:
            batch = db.fetch_pending_cells(limit=1, wave=args.wave, max_attempts=MAX_CELL_ATTEMPTS)
            if not batch:
                logger.info("All pending cells finished!")
                break

            cell = batch[0]
            cid = cell["cell_id"]
            logger.info(
                f"[{processed + 1}/{args.limit}] Scanning {cid} "
                f"(kw='{cell['keyword']}', hl={cell['hl']}, z={cell['zoom']}, d={cell['depth']}, attempt={int(cell['attempts']) + 1})"
            )

            res = await browser.scan_cell(cell, max_scrolls=args.max_scrolls)

            if res.status == "blocked":
                logger.error(f"CIRCUIT BREAKER TRIPPED on {cid}: {res.error} — stopping cleanly.")
                db.update_cell_status(
                    cid,
                    "retry_later",
                    error=res.error,
                    limited_view=res.limited_view,
                    increment_attempts=False,
                )
                break

            if res.status == "error":
                logger.warning(f"Error on {cid}: {res.error}")
                new_status = "failed" if (int(cell["attempts"]) + 1) >= MAX_CELL_ATTEMPTS else "retry_later"
                db.update_cell_status(cid, new_status, error=res.error)
            else:
                new_cnt = db.upsert_places(res.places, cid, cell["keyword"], cell["hl"])

                # Adaptive Quadtree split ONLY on ORGANIC in-bounds saturation!
                # Sparse cells often suffer Google viewport bleed (e.g., 2 in-bounds / 120 total organic)
                # and must NOT split unnecessarily.
                hit_cap = res.in_bounds_count >= SPLIT_IN_BOUNDS_CAP
                can_split = int(cell["zoom"]) < MAX_ZOOM and hit_cap

                if can_split:
                    children = split_cell_quadtree(
                        cell, max_zoom=MAX_ZOOM, overlap_ratio=OVERLAP_RATIO, clip_bbox=TEHRAN_BBOX
                    )
                    added_children = db.seed_cells(children)
                    db.update_cell_status(
                        cid,
                        "split",
                        raw_count=res.raw_count,
                        organic_count=res.organic_count,
                        in_bounds_count=res.in_bounds_count,
                        unique_new_count=new_cnt,
                        hit_cap=True,
                        limited_view=res.limited_view,
                        reached_end=res.reached_end,
                    )
                    logger.info(
                        f"   -> SPLIT ({res.in_bounds_count} in-bounds / {res.organic_count} organic / {new_cnt} new) "
                        f"into {added_children} child cells"
                    )
                else:
                    final_status = "capped_max_zoom" if hit_cap else "done"
                    if final_status == "capped_max_zoom":
                        logger.warning(
                            f"   -> CAPPED AT MAX_ZOOM={MAX_ZOOM} ({res.in_bounds_count} in-bounds / {res.organic_count} organic)"
                        )
                    db.update_cell_status(
                        cid,
                        final_status,
                        raw_count=res.raw_count,
                        organic_count=res.organic_count,
                        in_bounds_count=res.in_bounds_count,
                        unique_new_count=new_cnt,
                        hit_cap=hit_cap,
                        limited_view=res.limited_view,
                        reached_end=res.reached_end,
                    )
                    logger.info(
                        f"   -> {final_status.upper()} ({res.status}) raw={res.raw_count} organic={res.organic_count} "
                        f"in_bounds={res.in_bounds_count} new={new_cnt} end={res.reached_end} limited={res.limited_view}"
                    )

                # Track anomalies for circuit breaker
                if res.organic_count == 0 and res.status == "ok":
                    consecutive_empty += 1
                else:
                    consecutive_empty = 0

                if res.parse_errors > 0 and res.organic_count == 0:
                    consecutive_parse_errors += res.parse_errors
                else:
                    consecutive_parse_errors = 0

                if consecutive_empty >= pacing.empty_feeds_trip_limit:
                    logger.warning(f"Paused: {consecutive_empty} consecutive empty feeds (possible silent throttling).")
                    break
                if consecutive_parse_errors >= pacing.parse_errors_trip_limit:
                    logger.warning(f"Paused: {consecutive_parse_errors} parse errors (possible RPC schema drift).")
                    break

            processed += 1
            if processed < args.limit:
                if processed % pacing.batch_cooldown_every == 0:
                    logger.info(f"Batch cooldown: sleeping {pacing.batch_cooldown_seconds:.0f}s...")
                    await asyncio.sleep(pacing.batch_cooldown_seconds)
                else:
                    await asyncio.sleep(random.uniform(pacing.cell_delay_min, pacing.cell_delay_max))
    finally:
        await browser.close()
        print(json.dumps(db.get_stats(), ensure_ascii=False, indent=2))
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Scoutify Level-1 Tehran Google Maps discovery runner")
    parser.add_argument("--db", type=Path, default=SCOUTIFY_DB_PATH)
    parser.add_argument("--init-grid", action="store_true", help="Populate initial Tehran quadtree grid cells")
    parser.add_argument("--waves", nargs="+", type=int, default=[1], help="Which keyword waves to initialize (1, 2, 3)")
    parser.add_argument("--wave", type=int, default=None, help="Scan only this wave")
    parser.add_argument("--no-polygon", action="store_true", help="Use full rectangle instead of Tehran polygon mask")
    parser.add_argument("--engine", default="patchright", choices=["patchright", "camoufox"])
    parser.add_argument("--limit", type=int, default=10, help="Max cells to scan in this run")
    parser.add_argument("--max-scrolls", type=int, default=24)
    parser.add_argument("--delay-min", type=float, default=5.0)
    parser.add_argument("--delay-max", type=float, default=9.0)
    parser.add_argument("--headful", action="store_true")
    parser.add_argument("--stats", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    asyncio.run(run_scout(args))


if __name__ == "__main__":
    main()
