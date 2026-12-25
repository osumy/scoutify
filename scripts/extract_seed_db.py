"""Read-only, validated seed extractor from cafochino_backup.sql -> data/seed_venues.db.

Extracts ONLY venue matching attributes:
- businesses_business (kind='venue'): id (uuid), name, normalized phone digits, moderation_status, is_active
- businesses_venue: business_id, legacy_id, city, neighborhood, latitude, longitude, location_type,
                    google_rating, google_reviews_count
- businesses_venue_types: venue_id -> venuetype_id (joined as comma-separated string)
- cafes_cafeaddress (LEFT JOIN): latitude, longitude, city, neighborhood, province, district

NO user tables, NO emails, NO comments, NO descriptions, NO passwords/tokens are read or stored.
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import DEFAULT_SQL_DUMP_PATH, SEED_DB_PATH, TEHRAN_BBOX
from src.normalizer import normalize_phone
from src.seeds import validate_seed

COPY_RE = re.compile(r"^COPY public\.([a-zA-Z0-9_]+) \(([^)]+)\) FROM stdin;$")
TARGET_TABLES = {
    "businesses_business",
    "businesses_venue",
    "businesses_venue_types",
    "cafes_cafeaddress",
}


def unescape_pg_field(val: str) -> Optional[str]:
    if val == r"\N":
        return None
    if "\\" not in val:
        return val
    return (
        val.replace(r"\t", "\t")
        .replace(r"\n", "\n")
        .replace(r"\r", "\r")
        .replace(r"\\", "\\")
    )


def to_float(val: Optional[str]) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except ValueError:
        return None


def to_int(val: Optional[str]) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except ValueError:
        return None


def iter_copy_blocks(
    sql_path: Path,
    malformed_counts: Optional[Dict[str, int]] = None,
) -> Iterator[Tuple[str, List[str], Iterator[Dict[str, Optional[str]]]]]:
    with sql_path.open("r", encoding="utf-8", errors="replace") as fh:
        while True:
            line = fh.readline()
            if not line:
                break
            m = COPY_RE.match(line.rstrip("\r\n"))
            if not m:
                continue
            table = m.group(1)
            cols = [c.strip() for c in m.group(2).split(",")]
            if table not in TARGET_TABLES:
                # Skip quickly to end of COPY block
                while True:
                    skip = fh.readline()
                    if not skip or skip.rstrip("\r\n") == r"\.":
                        break
                continue

            rows: List[Dict[str, Optional[str]]] = []
            while True:
                data_line = fh.readline()
                if not data_line:
                    raise ValueError(f"Truncated COPY block for {table}")
                stripped = data_line.rstrip("\r\n")
                if stripped == r"\.":
                    break
                parts = stripped.split("\t")
                if len(parts) != len(cols):
                    if malformed_counts is not None:
                        malformed_counts[table] = malformed_counts.get(table, 0) + 1
                    continue
                rows.append({c: unescape_pg_field(v) for c, v in zip(cols, parts)})
            yield table, cols, iter(rows)


def extract_seed(sql_path: Path, out_db: Path, *, allow_shrink: bool = False) -> None:
    if not sql_path.exists():
        raise FileNotFoundError(f"SQL dump not found: {sql_path}")

    businesses: Dict[str, dict] = {}
    venues: Dict[str, dict] = {}
    venue_types: Dict[str, List[str]] = {}
    addresses: Dict[str, dict] = {}
    malformed_counts: Dict[str, int] = {}

    for table, cols, rows in iter_copy_blocks(sql_path, malformed_counts=malformed_counts):
        if table == "businesses_business":
            required = {"id", "kind", "name", "moderation_status", "is_active"}
            if not required.issubset(cols):
                raise ValueError(f"Missing business columns: {sorted(required.difference(cols))}")
            for r in rows:
                if r.get("kind") != "venue":
                    continue
                bid = r["id"]
                if not bid:
                    continue
                businesses[bid] = {
                    "name": r.get("name") or "",
                    "phone_norm": normalize_phone(r.get("phone")),
                    "moderation_status": r.get("moderation_status") or "unknown",
                    "is_active": 1 if r.get("is_active") in ("t", "true", "1") else 0,
                }
        elif table == "businesses_venue":
            for r in rows:
                bid = r.get("business_id")
                if not bid:
                    continue
                venues[bid] = {
                    "legacy_id": to_int(r.get("legacy_id")),
                    "city": r.get("city"),
                    "neighborhood": r.get("neighborhood"),
                    "lat": to_float(r.get("latitude")),
                    "lng": to_float(r.get("longitude")),
                    "location_type": r.get("location_type"),
                    "google_rating": to_float(r.get("google_rating")),
                    "google_reviews_count": to_int(r.get("google_reviews_count")),
                }
        elif table == "businesses_venue_types":
            for r in rows:
                vid = r.get("venue_id")
                vt = r.get("venuetype_id")
                if vid and vt:
                    venue_types.setdefault(vid, []).append(vt)
        elif table == "cafes_cafeaddress":
            for r in rows:
                vid = r.get("venue_id")
                if not vid:
                    continue
                addresses[vid] = {
                    "lat": to_float(r.get("latitude")),
                    "lng": to_float(r.get("longitude")),
                    "city": r.get("city"),
                    "neighborhood": r.get("neighborhood"),
                    "province": r.get("province"),
                    "district": r.get("district"),
                }

    if not businesses:
        raise ValueError("No venue businesses found in SQL COPY data")
    out_db.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = out_db.with_suffix(out_db.suffix + ".tmp")
    if tmp_db.exists():
        tmp_db.unlink()

    con = sqlite3.connect(tmp_db)
    try:
        cur = con.cursor()
        cur.execute(
            """
            CREATE TABLE seed_venues (
                venue_id TEXT PRIMARY KEY,
                legacy_id INTEGER,
                name TEXT NOT NULL,
                lat REAL,
                lng REAL,
                coord_source TEXT,
                city TEXT,
                province TEXT,
                district TEXT,
                neighborhood TEXT,
                venue_types TEXT,
                location_type TEXT,
                phone_norm TEXT,
                moderation_status TEXT,
                is_active INTEGER,
                google_rating REAL,
                google_reviews_count INTEGER,
                in_tehran_bbox INTEGER
            )
            """
        )

        min_lat, min_lng, max_lat, max_lng = TEHRAN_BBOX
        inserted = 0
        in_bbox_count = 0
        status_counts: Dict[str, int] = {}

        for vid, biz in businesses.items():
            v = venues.get(vid, {})
            addr = addresses.get(vid, {})

            # Prefer geocoded cafes_cafeaddress coords, LEFT JOIN fallback to businesses_venue
            if addr.get("lat") is not None and addr.get("lng") is not None:
                lat, lng, coord_source = addr["lat"], addr["lng"], "cafeaddress"
            elif v.get("lat") is not None and v.get("lng") is not None:
                lat, lng, coord_source = v["lat"], v["lng"], "venue"
            else:
                lat, lng, coord_source = None, None, "none"

            in_bbox = (
                1
                if (
                    lat is not None
                    and lng is not None
                    and min_lat <= lat <= max_lat
                    and min_lng <= lng <= max_lng
                )
                else 0
            )
            if in_bbox:
                in_bbox_count += 1

            st = biz["moderation_status"]
            status_counts[st] = status_counts.get(st, 0) + 1

            vtypes = ",".join(sorted(set(venue_types.get(vid, [])))) or None
            cur.execute(
                """
                INSERT INTO seed_venues VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    vid,
                    v.get("legacy_id"),
                    biz["name"],
                    lat,
                    lng,
                    coord_source,
                    addr.get("city") or v.get("city"),
                    addr.get("province"),
                    addr.get("district"),
                    addr.get("neighborhood") or v.get("neighborhood"),
                    vtypes,
                    v.get("location_type"),
                    biz["phone_norm"],
                    st,
                    biz["is_active"],
                    v.get("google_rating"),
                    v.get("google_reviews_count"),
                    in_bbox,
                ),
            )
            inserted += 1

        cur.execute("CREATE INDEX idx_seed_coords ON seed_venues(in_tehran_bbox, lat, lng)")
        cur.execute("CREATE INDEX idx_seed_status ON seed_venues(moderation_status, is_active)")
        con.commit()
        usable = validate_seed(con)
        if out_db.exists() and not allow_shrink:
            previous = sqlite3.connect(out_db.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                previous_count = previous.execute("SELECT COUNT(*) FROM seed_venues").fetchone()[0]
            finally:
                previous.close()
            if usable < previous_count * 0.8:
                raise ValueError(f"Seed shrank from {previous_count} rows to {usable} usable rows. Check the dump before using --allow-shrink.")
        con.close()
        tmp_db.replace(out_db)
    except Exception:
        con.close()
        if tmp_db.exists():
            tmp_db.unlink()
        raise

    size_kb = out_db.stat().st_size / 1024
    print(f"Done: {inserted} venues written to {out_db} ({size_kb:.1f} KB)")
    print(f"In Tehran bbox {TEHRAN_BBOX}: {in_bbox_count}")
    print(f"Moderation statuses: {status_counts}")
    print(f"Venues with normalized phone: {sum(1 for b in businesses.values() if b['phone_norm'])}")
    print(f"Venues missing cafes_cafeaddress row: {len(set(businesses) - set(addresses))}")
    if malformed_counts:
        print(f"WARNING: skipped malformed COPY rows: {malformed_counts}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract validated seed SQLite DB from cafochino_backup.sql")
    parser.add_argument("--sql", type=Path, default=DEFAULT_SQL_DUMP_PATH)
    parser.add_argument("--out", type=Path, default=SEED_DB_PATH)
    parser.add_argument("--allow-shrink", action="store_true", help="Allow replacing a larger seed after checking the dump")
    args = parser.parse_args()
    extract_seed(args.sql, args.out, allow_shrink=args.allow_shrink)


if __name__ == "__main__":
    main()
