"""Reconciles discovered Google Maps places (`scoutify.db`) against `seed_venues.db`."""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import List

from config import DATA_DIR, SCOUTIFY_DB_PATH, SEED_DB_PATH
from src.db import ScoutifyDB, utc_now_iso
from src.eligibility import screen_candidate, valid_pin
from src.ids import place_url
from src.seeds import read_seed
from src.matcher import SeedVenue, build_seed_spatial_index, match_place_against_seeds
from src.normalizer import normalize_text, to_consonant_skeleton, to_phonetic


def load_seeds(seed_db_path: Path) -> List[SeedVenue]:
    con = read_seed(seed_db_path)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        """
        SELECT venue_id, name, lat, lng, phone_norm, moderation_status, is_active
        FROM seed_venues
        """
    ).fetchall()
    con.close()
    seeds: List[SeedVenue] = []
    for r in rows:
        name = r["name"] or ""
        phon = to_phonetic(name)
        seeds.append(
            SeedVenue(
                venue_id=r["venue_id"],
                name=name,
                lat=r["lat"],
                lng=r["lng"],
                phone_norm=r["phone_norm"],
                moderation_status=r["moderation_status"] or "unknown",
                is_active=int(r["is_active"] or 0),
                norm_name=normalize_text(name),
                phonetic_name=phon,
                skeleton_name=to_consonant_skeleton(phon, is_phonetic=True),
            )
        )
    return seeds


def run_match(args: argparse.Namespace) -> None:
    if not args.seed_db.exists():
        raise FileNotFoundError(f"Seed DB not found: {args.seed_db}. Run scripts/extract_seed_db.py first.")

    seeds = load_seeds(args.seed_db)
    spatial_index = build_seed_spatial_index(seeds)
    if not args.db.is_file():
        raise FileNotFoundError(f"Discovery DB not found: {args.db}")
    with closing(ScoutifyDB(args.db)) as db:
        reconcile(db, args, seeds, spatial_index)


def reconcile(db: ScoutifyDB, args: argparse.Namespace, seeds: list[SeedVenue], spatial_index: dict) -> None:
    where = "WHERE is_sponsored_only = 0" if not args.include_sponsored else ""
    places = db.con.execute(
        f"""
        SELECT place_key, fid, place_id, cid, kgmid, title, category,
               lat, lng, rating, reviews_count, address_snippet,
               is_perm_closed, is_temp_closed, is_sponsored_only, google_maps_url,
               seen_organic, coord_source, phone_norm
        FROM raw_places
        {where}
        """
    ).fetchall()

    # Clear stale match rows so re-runs with narrower filters stay consistent
    db.con.execute("DELETE FROM match_results")

    now = utc_now_iso()
    counts = {
        "matched_approved": 0,
        "matched_pending": 0,
        "matched_inactive": 0,
        "matched_rejected": 0,
        "review_needed": 0,
        "new_candidate": 0,
        "excluded": 0,
    }
    perm_closed_excluded = 0
    new_rows = []
    review_rows = []
    reasons = Counter()

    for row in places:
        p = dict(row)
        p["google_maps_url"] = place_url(p)
        pin = valid_pin(p)
        out = match_place_against_seeds(
            title=p["title"] or "",
            lat=p["lat"] if pin else None,
            lng=p["lng"] if pin else None,
            phone_norm=p["phone_norm"],
            seeds=seeds,
            spatial_index=spatial_index,
        )
        reason = None
        if out.status in ("new_candidate", "review_needed"):
            status, reason = screen_candidate(p)
            if out.status == "review_needed" and status != "excluded":
                reason = reason or "possible_seed_match"
            else:
                out.status = status
        if reason:
            reasons[reason] += 1
        counts[out.status] += 1
        db.con.execute(
            """
            INSERT INTO match_results (
                place_key, matched_venue_id, status, match_tier,
                name_score, dist_m, phone_matched, composite_score,
                matched_seed_name, matched_seed_status, matched_at, reason
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                p["place_key"],
                out.matched_venue_id,
                out.status,
                out.match_tier,
                out.name_score,
                out.dist_m,
                1 if out.phone_matched else 0,
                out.composite_score,
                out.matched_seed_name,
                out.matched_seed_status,
                now,
                reason,
            ),
        )
        if out.status == "new_candidate":
            new_rows.append(dict(p))
        elif out.status == "review_needed":
            review_rows.append(dict(p, reason=reason, matched_seed_name=out.matched_seed_name,
                                    matched_venue_id=out.matched_venue_id, dist_m=out.dist_m,
                                    name_score=out.name_score))
        elif reason == "permanently_closed":
            perm_closed_excluded += 1

    db.con.commit()

    if args.export_csv:
        args.export_csv.parent.mkdir(parents=True, exist_ok=True)
        fieldnames = [
            "place_key", "fid", "place_id", "cid", "kgmid", "title", "category",
            "lat", "lng", "rating", "reviews_count", "address_snippet",
            "is_perm_closed", "is_temp_closed", "is_sponsored_only", "google_maps_url",
        ]
        review_csv = args.export_csv.with_name(args.export_csv.stem + "_review.csv")
        for path, rows, columns in (
            (args.export_csv, new_rows, fieldnames),
            (review_csv, review_rows, fieldnames + ["coord_source", "reason", "matched_seed_name",
                                                    "matched_venue_id", "dist_m", "name_score"]),
        ):
            tmp = path.with_suffix(path.suffix + ".tmp")
            with tmp.open("w", newline="", encoding="utf-8-sig") as fh:
                writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(rows)
            tmp.replace(path)
            print(f"Exported {len(rows)} rows to {path}")

    print(
        json.dumps(
            {
                "total_evaluated": len(places),
                "counts": counts,
                "reasons": dict(reasons),
                "new_candidate_exported": len(new_rows),
                "new_candidate_perm_closed_excluded": perm_closed_excluded,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Match discovered Google Maps venues against seed_venues.db")
    parser.add_argument("--db", type=Path, default=SCOUTIFY_DB_PATH)
    parser.add_argument("--seed-db", type=Path, default=SEED_DB_PATH)
    parser.add_argument("--include-sponsored", action="store_true")
    parser.add_argument("--export-csv", type=Path, default=DATA_DIR / "new_candidates.csv")
    args = parser.parse_args()
    run_match(args)


if __name__ == "__main__":
    main()
