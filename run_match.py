"""Reconciles discovered Google Maps places (`scoutify.db`) against `seed_venues.db`."""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from pathlib import Path
from typing import List

from config import DATA_DIR, SCOUTIFY_DB_PATH, SEED_DB_PATH
from src.db import ScoutifyDB, utc_now_iso
from src.matcher import SeedVenue, build_seed_spatial_index, match_place_against_seeds
from src.normalizer import normalize_text, to_consonant_skeleton, to_phonetic


def load_seeds(seed_db_path: Path) -> List[SeedVenue]:
    con = sqlite3.connect(seed_db_path)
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
    db = ScoutifyDB(args.db)

    where = "WHERE seen_organic = 1" if not args.include_sponsored else ""
    places = db.con.execute(
        f"""
        SELECT place_key, fid, place_id, cid, kgmid, title, category,
               lat, lng, rating, reviews_count, address_snippet,
               is_perm_closed, is_temp_closed, is_sponsored_only, google_maps_url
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
    }
    perm_closed_excluded = 0
    new_rows = []

    for p in places:
        out = match_place_against_seeds(
            title=p["title"] or "",
            lat=p["lat"],
            lng=p["lng"],
            seeds=seeds,
            spatial_index=spatial_index,
        )
        counts[out.status] = counts.get(out.status, 0) + 1
        db.con.execute(
            """
            INSERT INTO match_results (
                place_key, matched_venue_id, status, match_tier,
                name_score, dist_m, phone_matched, composite_score,
                matched_seed_name, matched_seed_status, matched_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(place_key) DO UPDATE SET
                matched_venue_id=excluded.matched_venue_id,
                status=excluded.status,
                match_tier=excluded.match_tier,
                name_score=excluded.name_score,
                dist_m=excluded.dist_m,
                phone_matched=excluded.phone_matched,
                composite_score=excluded.composite_score,
                matched_seed_name=excluded.matched_seed_name,
                matched_seed_status=excluded.matched_seed_status,
                matched_at=excluded.matched_at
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
            ),
        )
        if out.status == "new_candidate":
            if p["is_perm_closed"]:
                perm_closed_excluded += 1
            else:
                new_rows.append(dict(p))

    db.con.commit()
    db.close()

    if args.export_csv:
        args.export_csv.parent.mkdir(parents=True, exist_ok=True)
        fieldnames = [
            "place_key", "fid", "place_id", "cid", "kgmid", "title", "category",
            "lat", "lng", "rating", "reviews_count", "address_snippet",
            "is_perm_closed", "is_temp_closed", "is_sponsored_only", "google_maps_url",
        ]
        with args.export_csv.open("w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(new_rows)
        print(f"Exported {len(new_rows)} new open candidates to {args.export_csv}")

    print(
        json.dumps(
            {
                "total_evaluated": len(places),
                "counts": counts,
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
