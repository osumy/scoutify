"""Compare an Overpass JSON snapshot against the local seed. No Google IDs are inferred."""

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import DATA_DIR, SEED_DB_PATH
from run_match import load_seeds
from src.grid import point_in_polygon
from src.matcher import build_seed_spatial_index, match_place_against_seeds

ATTRIBUTION = "© OpenStreetMap contributors, ODbL 1.0, https://www.openstreetmap.org/copyright"


def compare(snapshot, seeds):
    """Keep ambiguous OSM objects separate from confirmed Google discoveries."""
    if snapshot.get("remark") or not snapshot.get("elements"):
        raise ValueError("Overpass response is empty or incomplete")
    index = build_seed_spatial_index(seeds)
    stats = Counter()
    seen = set()
    approved = set()
    rows = []
    for obj in snapshot["elements"]:
        tags = obj.get("tags", {})
        kind = obj["type"]
        key = (kind, obj["id"])
        if key in seen:
            stats["duplicate"] += 1
            continue
        seen.add(key)
        if (kind not in ("node", "way", "relation") or tags.get("amenity") not in ("cafe", "restaurant")
                or tags.get("access") in ("private", "no")
                or any(tags.get(k) == "yes" for k in ("abandoned", "disused"))):
            stats["ineligible"] += 1
            continue
        coords = obj if kind == "node" else obj.get("center", {})
        lat, lng = coords.get("lat"), coords.get("lon")
        if lat is None or lng is None or not point_in_polygon(lat, lng):
            stats["outside_or_missing_pin"] += 1
            continue
        names = list(dict.fromkeys(tags[k].strip() for k in ("name:fa", "name", "name:en")
                                   if tags.get(k, "").strip()))
        if not names:
            stats["unnamed"] += 1
            continue
        if tags["amenity"] == "restaurant" and not any(
            word in name.casefold() for name in names for word in ("کافه", "کافی شاپ", "café", "cafe", "coffee")
        ):
            stats["ineligible"] += 1
            continue
        outcomes = [match_place_against_seeds(name, lat, lng, seeds, spatial_index=index) for name in names]
        strict = {o.matched_venue_id for o in outcomes if o.match_tier == "strict"}
        if len(strict) == 1:
            match = next(o for o in outcomes if o.match_tier == "strict")
            stats[match.status] += 1
            if match.status == "matched_approved":
                approved.add(match.matched_venue_id)
            continue
        if strict:
            reason = "conflicting_names"
        elif any(o.status == "review_needed" for o in outcomes):
            reason = "possible_match"
        else:
            reason = "unmatched"
        stats[reason] += 1
        rows.append({
            "reason": reason, "title": names[0], "amenity": tags["amenity"],
            "lat": lat, "lng": lng, "coordinate_type": "point" if kind == "node" else "bbox_center",
            "osm_url": f"https://www.openstreetmap.org/{kind}/{obj['id']}",
            "attribution": ATTRIBUTION,
        })
    return {
        "snapshot": snapshot.get("osm3s", {}).get("timestamp_osm_base"),
        "objects": len(snapshot["elements"]), "counts": dict(stats),
        "distinct_approved_seed_matches": len(approved),
        "approved_seeds_in_polygon": sum(
            s.is_active and s.moderation_status == "approved" and s.lat is not None
            and s.lng is not None and point_in_polygon(s.lat, s.lng) for s in seeds
        ),
        "attribution": ATTRIBUTION,
    }, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--seed-db", type=Path, default=SEED_DB_PATH)
    parser.add_argument("--output", type=Path, default=DATA_DIR / "osm_review.csv")
    args = parser.parse_args()
    if args.output.resolve() in (args.snapshot.resolve(), args.seed_db.resolve()):
        parser.error("Choose an output path distinct from the input files")
    snapshot = json.loads(args.snapshot.read_text(encoding="utf-8-sig"))
    report, rows = compare(snapshot, load_seeds(args.seed_db))
    args.output.parent.mkdir(exist_ok=True, parents=True)
    fields = ["reason", "title", "amenity", "lat", "lng", "coordinate_type", "osm_url", "attribution"]
    with args.output.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            if row["title"].startswith(("=", "+", "-", "@")):
                row["title"] = "'" + row["title"]
            writer.writerow(row)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
