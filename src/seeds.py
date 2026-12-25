"""Shared checks for extraction, discovery and reconciliation."""

import sqlite3
from pathlib import Path

from config import TEHRAN_BBOX


def validate_seed(con: sqlite3.Connection) -> int:
    """Require usable Tehran data, even when the file is a valid SQLite database."""
    if con.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("Seed database failed SQLite quick_check")
    south, west, north, east = TEHRAN_BBOX
    columns = {r[1] for r in con.execute("PRAGMA table_info(seed_venues)")}
    required = {"venue_id", "name", "lat", "lng", "phone_norm", "moderation_status", "is_active"}
    if not required.issubset(columns):
        raise ValueError(f"Missing seed columns: {sorted(required - columns)}")
    try:
        total, usable, invalid = con.execute(
            """SELECT count(*), count(CASE WHEN trim(venue_id) <> '' AND trim(name) <> ''
                     AND lat BETWEEN ? AND ? AND lng BETWEEN ? AND ?
                     AND moderation_status IN ('approved','pending','rejected')
                     AND is_active IN (0,1) THEN 1 END),
                   count(CASE WHEN (lat IS NOT NULL AND lat NOT BETWEEN -90 AND 90)
                                OR (lng IS NOT NULL AND lng NOT BETWEEN -180 AND 180)
                                OR is_active NOT IN (0,1) THEN 1 END)
               FROM seed_venues""",
            (south, north, west, east),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        raise ValueError(f"Incompatible seed schema: {exc}") from exc
    if invalid:
        raise ValueError(f"Invalid coordinate or activity flag in {invalid} seed rows")
    if not total or usable < total * 0.8:
        raise ValueError(f"Unusable Tehran seed: {usable}/{total} valid rows (minimum 80%)")
    return usable


def read_seed(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        validate_seed(con)
        return con
    except Exception:
        con.close()
        raise


def load_density_points(path: Path) -> list[tuple[float, float]]:
    con = read_seed(path)
    try:
        return con.execute(
            """SELECT lat, lng FROM seed_venues WHERE is_active=1
               AND moderation_status IN ('approved','pending')
               AND lat IS NOT NULL AND lng IS NOT NULL"""
        ).fetchall()
    finally:
        con.close()


def count_in_cell(points: list[tuple[float, float]], cell: dict) -> int:
    return sum(
        cell["lat_min"] <= lat <= cell["lat_max"] and cell["lng_min"] <= lng <= cell["lng_max"]
        for lat, lng in points
    )
