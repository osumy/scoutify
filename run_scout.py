"""Main CLI runner for Scoutify Level-1 Tehran Google Maps discovery."""

from __future__ import annotations

import argparse
import asyncio
import json
import random
from contextlib import closing
from pathlib import Path

from loguru import logger

from config import (
    KEYWORDS_WAVE_1,
    KEYWORDS_WAVE_2,
    KEYWORDS_WAVE_3,
    LOGS_DIR,
    MAX_CELL_ATTEMPTS,
    MAX_ZOOM,
    OVERLAP_RATIO,
    PacingConfig,
    SCOUTIFY_DB_PATH,
    SEED_DB_PATH,
    FEED_CAP_NEAR,
    SPLIT_MIN_LOCAL,
    SPLIT_IN_BOUNDS_CAP,
    START_ZOOM,
    TEHRAN_BBOX,
)
from src.browser import CellScanResult, ScoutBrowser
from src.seeds import count_in_cell, load_density_points
from src.db import ScoutifyDB
from src.grid import generate_initial_grid, split_cell_quadtree


def setup_logging() -> int:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    return logger.add(
        LOGS_DIR / "scoutify_{time:YYYY-MM-DD}.log",
        rotation="10 MB",
        retention="14 days",
        encoding="utf-8",
        enqueue=True,
    )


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


def decide_cell(cell: dict, res: CellScanResult, known: int) -> tuple[str, str | None]:
    """Split high-density partial feeds, retry other uncertain results with a hard limit."""
    retry = "failed" if cell.get("attempts", 0) + 1 >= MAX_CELL_ATTEMPTS else "retry_later"
    if res.status in ("blocked", "error"):
        return retry, res.error or res.status
    if res.error:
        return retry, res.error
    if res.unrecovered_parse_errors:
        return retry, "parse_errors"
    if res.status == "no_results" and not known and not res.limited_view:
        return "done", None
    if not res.organic_count:
        return retry, "empty_feed"
    if not res.usable_count:
        return retry, "missing_discovery_fields"
    dense = (
        res.in_bounds_count >= SPLIT_IN_BOUNDS_CAP
        or known >= SPLIT_IN_BOUNDS_CAP
        or (res.organic_count >= FEED_CAP_NEAR and res.in_bounds_count >= SPLIT_MIN_LOCAL)
        or (not res.reached_end and res.in_bounds_count >= SPLIT_MIN_LOCAL
            and res.organic_count >= SPLIT_IN_BOUNDS_CAP)
    )
    if dense:
        return ("split" if cell["zoom"] < MAX_ZOOM else "capped_max_zoom"), None
    if not res.reached_end:
        if res.raw_count >= FEED_CAP_NEAR or (res.raw_count >= 100 and cell.get("attempts", 0) >= 1):
            return "done", "feed_cap_reached"
        return retry, "incomplete_scroll"
    return "done", None


def save_scan(db: ScoutifyDB, cell: dict, res: CellScanResult, known: int) -> str:
    status, reason = decide_cell(cell, res, known)
    cid = cell["cell_id"]
    children = []
    if status == "split":
        children = split_cell_quadtree(cell, max_zoom=MAX_ZOOM, overlap_ratio=OVERLAP_RATIO, clip_bbox=TEHRAN_BBOX)
        if not children:
            status, reason = "failed", "no_child_coverage"
    with db.con:
        new_count = 0
        if res.status not in ("blocked", "error"):
            new_count = db.upsert_places(res.places, cid, cell["keyword"], cell["hl"], commit=False)
        if children:
            db.seed_cells(children, commit=False)
        db.update_cell_status(
            cid, status, raw_count=res.raw_count, organic_count=res.organic_count,
            in_bounds_count=res.in_bounds_count, unique_new_count=new_count,
            hit_cap=status in ("split", "capped_max_zoom"), limited_view=res.limited_view,
            reached_end=res.reached_end, error=reason, commit=False,
        )
    logger.info(f"{cid}: {status} local={res.in_bounds_count} organic={res.organic_count} "
                f"usable={res.usable_count} limited={res.limited_view} known={known} "
                f"new={new_count} end={res.reached_end} parse_errors={res.parse_errors} reason={reason}")
    return status


async def run_scout(args: argparse.Namespace) -> None:
    sink = setup_logging()
    try:
        with closing(ScoutifyDB(args.db)) as db:
            await process_queue(args, db)
    finally:
        logger.remove(sink)


async def process_queue(args: argparse.Namespace, db: ScoutifyDB) -> None:
    pacing = PacingConfig(
        cell_delay_min=args.delay_min,
        cell_delay_max=args.delay_max,
        max_scrolls_per_cell=args.max_scrolls,
    )

    if args.init_grid:
        init_waves(db, args.waves, use_polygon=not args.no_polygon)

    for mode, flag in (
        ("failed", args.retry_failed),
        ("incomplete", args.retry_incomplete),
        ("limited", args.retry_limited),
    ):
        if flag:
            reset_cnt = db.reset_cells_for_retry(mode)
            logger.info(f"Reset {reset_cnt} '{mode}' cells back to pending.")

    if args.stats or args.dry_run:
        print(json.dumps(db.get_stats(), ensure_ascii=False, indent=2))
        return

    if not db.fetch_pending_cells(limit=1, wave=args.wave, max_attempts=MAX_CELL_ATTEMPTS):
        logger.info("No pending cells to process.")
        return

    logger.info(f"Starting scan (limit={args.limit}, max_scrolls={pacing.max_scrolls_per_cell}) with engine='{args.engine}' ...")
    browser = ScoutBrowser(engine=args.engine, pacing=pacing, headless=not args.headful)
    points = load_density_points(args.seed_db)

    processed = 0
    consecutive_empty = 0
    consecutive_parse_errors = 0

    try:
        await browser.start()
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

            res = await browser.scan_cell(cell, max_scrolls=pacing.max_scrolls_per_cell)

            save_scan(db, cell, res, count_in_cell(points, cell))
            no_leads = not res.usable_count and (res.status in ("ok", "single_place") or res.limited_view)
            consecutive_empty = consecutive_empty + 1 if no_leads else 0
            errors = res.unrecovered_parse_errors
            consecutive_parse_errors = consecutive_parse_errors + errors if errors else 0
            if (res.status == "blocked"
                    or consecutive_empty >= pacing.empty_feeds_trip_limit
                    or consecutive_parse_errors >= pacing.parse_errors_trip_limit):
                reason = res.error or ("missing_discovery_fields" if no_leads else res.status)
                logger.warning(f"Scan paused at {cid}: {reason}, "
                               f"no usable leads={consecutive_empty}, "
                               f"parse errors={consecutive_parse_errors}")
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


def main() -> None:
    default_pacing = PacingConfig()
    parser = argparse.ArgumentParser(description="Scoutify Level-1 Tehran Google Maps discovery runner")
    parser.add_argument("--db", type=Path, default=SCOUTIFY_DB_PATH)
    parser.add_argument("--seed-db", type=Path, default=SEED_DB_PATH)
    parser.add_argument("--init-grid", action="store_true", help="Populate initial Tehran quadtree grid cells")
    parser.add_argument("--waves", nargs="+", type=int, default=[1], help="Which keyword waves to initialize (1, 2, 3)")
    parser.add_argument("--wave", type=int, default=None, help="Scan only this wave")
    parser.add_argument("--no-polygon", action="store_true", help="Use full rectangle instead of Tehran polygon mask")
    parser.add_argument("--retry-failed", action="store_true", help="Reset failed cells back to pending before scanning")
    parser.add_argument("--retry-incomplete", action="store_true", help="Reset done/capped cells with reached_end=0 back to pending")
    parser.add_argument("--retry-limited", action="store_true", help="Reset failed or retryable limited-view cells")
    parser.add_argument("--engine", default="patchright", choices=["patchright", "camoufox"])
    parser.add_argument("--limit", type=int, default=10, help="Max cells to scan in this run")
    parser.add_argument("--max-scrolls", type=int, default=default_pacing.max_scrolls_per_cell)
    parser.add_argument("--delay-min", type=float, default=default_pacing.cell_delay_min)
    parser.add_argument("--delay-max", type=float, default=default_pacing.cell_delay_max)
    parser.add_argument("--headful", action="store_true")
    parser.add_argument("--stats", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    asyncio.run(run_scout(args))


if __name__ == "__main__":
    main()
