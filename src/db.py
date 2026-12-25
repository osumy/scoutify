"""SQLite persistence & atomic checkpointing for Scoutify (`data/scoutify.db`).

Tables:
- `cells`: Adaptive Quadtree cells with full resume state (`pending`, `done`, `split`, `retry_later`, `failed`).
- `raw_places`: Discovered Google Maps venues keyed by `fid` (or synthetic key if missing),
  preserving `is_sponsored`, closure flags, `source_cell_id`, and `source_keyword`.
- `match_results`: Reconciliation against `seed_venues.db` (`matched_approved`, `matched_pending`,
  `matched_inactive`, `matched_rejected`, `review_needed`, `new_candidate`).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from src.ids import fid_to_cid_and_place_id


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ScoutifyDB:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(self.db_path, timeout=30.0)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL;")
        self.con.execute("PRAGMA busy_timeout=30000;")
        self.con.execute("PRAGMA synchronous=NORMAL;")
        self.con.execute("PRAGMA foreign_keys=ON;")
        self.init_schema()

    def close(self) -> None:
        self.con.close()

    def init_schema(self) -> None:
        self.con.executescript(
            """
            CREATE TABLE IF NOT EXISTS cells (
                cell_id TEXT PRIMARY KEY,
                parent_id TEXT,
                depth INTEGER NOT NULL DEFAULT 0,
                wave INTEGER NOT NULL DEFAULT 1,
                keyword TEXT NOT NULL,
                hl TEXT NOT NULL DEFAULT 'fa',
                lat_min REAL NOT NULL,
                lat_max REAL NOT NULL,
                lng_min REAL NOT NULL,
                lng_max REAL NOT NULL,
                center_lat REAL NOT NULL,
                center_lng REAL NOT NULL,
                zoom INTEGER NOT NULL,
                use_polygon INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'pending',
                raw_count INTEGER DEFAULT 0,
                organic_count INTEGER DEFAULT 0,
                in_bounds_count INTEGER DEFAULT 0,
                unique_new_count INTEGER DEFAULT 0,
                hit_cap INTEGER DEFAULT 0,
                limited_view INTEGER DEFAULT 0,
                reached_end INTEGER DEFAULT 0,
                attempts INTEGER DEFAULT 0,
                last_error TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS raw_places (
                place_key TEXT PRIMARY KEY,
                fid TEXT,
                place_id TEXT,
                cid TEXT,
                kgmid TEXT,
                title TEXT,
                category TEXT,
                lat REAL,
                lng REAL,
                coord_source TEXT,
                rating REAL,
                reviews_count INTEGER,
                address_snippet TEXT,
                is_perm_closed INTEGER DEFAULT 0,
                is_temp_closed INTEGER DEFAULT 0,
                is_sponsored_only INTEGER DEFAULT 0,
                seen_organic INTEGER DEFAULT 0,
                google_maps_url TEXT,
                source_cell_id TEXT,
                source_keyword TEXT,
                source_hl TEXT,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS match_results (
                place_key TEXT PRIMARY KEY,
                matched_venue_id TEXT,
                status TEXT NOT NULL,
                match_tier TEXT NOT NULL,
                name_score REAL,
                dist_m REAL,
                phone_matched INTEGER DEFAULT 0,
                composite_score REAL,
                matched_seed_name TEXT,
                matched_seed_status TEXT,
                matched_at TEXT NOT NULL,
                FOREIGN KEY (place_key) REFERENCES raw_places(place_key)
            );

            CREATE INDEX IF NOT EXISTS idx_cells_status ON cells(status, wave, depth);
            CREATE INDEX IF NOT EXISTS idx_cells_parent ON cells(parent_id);
            CREATE INDEX IF NOT EXISTS idx_places_fid ON raw_places(fid);
            CREATE INDEX IF NOT EXISTS idx_places_organic ON raw_places(seen_organic);
            CREATE INDEX IF NOT EXISTS idx_places_coords ON raw_places(lat, lng);
            CREATE INDEX IF NOT EXISTS idx_match_status ON match_results(status);
            CREATE INDEX IF NOT EXISTS idx_match_venue ON match_results(matched_venue_id);
            """
        )
        # Backward-compatible migrations for pre-existing SQLite databases
        self._ensure_column("cells", "use_polygon", "INTEGER NOT NULL DEFAULT 1")
        self._ensure_column("raw_places", "coord_source", "TEXT")
        self.con.commit()

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        existing = {r["name"] for r in self.con.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in existing:
            self.con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def seed_cells(self, cells: Iterable[Dict[str, Any]]) -> int:
        now = utc_now_iso()
        inserted = 0
        cur = self.con.cursor()
        for c in cells:
            cur.execute(
                """
                INSERT OR IGNORE INTO cells (
                    cell_id, parent_id, depth, wave, keyword, hl,
                    lat_min, lat_max, lng_min, lng_max,
                    center_lat, center_lng, zoom, use_polygon, status, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?)
                """,
                (
                    c["cell_id"],
                    c.get("parent_id"),
                    c["depth"],
                    c["wave"],
                    c["keyword"],
                    c["hl"],
                    c["lat_min"],
                    c["lat_max"],
                    c["lng_min"],
                    c["lng_max"],
                    c["center_lat"],
                    c["center_lng"],
                    c["zoom"],
                    1 if c.get("use_polygon", 1) else 0,
                    now,
                ),
            )
            inserted += cur.rowcount
        self.con.commit()
        return inserted

    def fetch_pending_cells(
        self,
        limit: int = 50,
        wave: Optional[int] = None,
        include_retry: bool = True,
        max_attempts: int = 3,
    ) -> List[Dict[str, Any]]:
        statuses = ("pending", "retry_later") if include_retry else ("pending",)
        placeholders = ",".join("?" for _ in statuses)
        params: List[Any] = list(statuses) + [max_attempts]
        wave_clause = ""
        if wave is not None:
            wave_clause = "AND wave = ?"
            params.append(wave)
        params.append(limit)
        rows = self.con.execute(
            f"""
            SELECT * FROM cells
            WHERE status IN ({placeholders}) AND attempts < ? {wave_clause}
            ORDER BY
                wave ASC,
                CASE WHEN status = 'pending' THEN 0 ELSE 1 END ASC,
                depth ASC, cell_id ASC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def reset_cells_for_retry(self, mode: str) -> int:
        """Resets selected cell subsets back to `pending` for targeted recovery."""
        now = utc_now_iso()
        if mode == "failed":
            cur = self.con.execute(
                "UPDATE cells SET status='pending', attempts=0, updated_at=? WHERE status='failed'",
                (now,),
            )
        elif mode == "incomplete":
            cur = self.con.execute(
                """
                UPDATE cells SET status='pending', attempts=0, updated_at=?
                WHERE status IN ('done', 'capped_max_zoom') AND reached_end = 0
                """,
                (now,),
            )
        elif mode == "limited":
            cur = self.con.execute(
                """
                UPDATE cells SET status='pending', attempts=0, limited_view=0, updated_at=?
                WHERE limited_view = 1 AND status != 'split'
                """,
                (now,),
            )
        else:
            raise ValueError(f"Unsupported reset mode: {mode}")
        self.con.commit()
        return cur.rowcount

    def update_cell_status(
        self,
        cell_id: str,
        status: str,
        *,
        raw_count: int = 0,
        organic_count: int = 0,
        in_bounds_count: int = 0,
        unique_new_count: int = 0,
        hit_cap: bool = False,
        limited_view: bool = False,
        reached_end: bool = False,
        error: Optional[str] = None,
        increment_attempts: bool = True,
    ) -> None:
        self.con.execute(
            """
            UPDATE cells SET
                status = ?,
                raw_count = ?,
                organic_count = ?,
                in_bounds_count = ?,
                unique_new_count = ?,
                hit_cap = ?,
                limited_view = ?,
                reached_end = ?,
                attempts = attempts + ?,
                last_error = ?,
                updated_at = ?
            WHERE cell_id = ?
            """,
            (
                status,
                raw_count,
                organic_count,
                in_bounds_count,
                unique_new_count,
                1 if hit_cap else 0,
                1 if limited_view else 0,
                1 if reached_end else 0,
                1 if increment_attempts else 0,
                error,
                utc_now_iso(),
                cell_id,
            ),
        )
        self.con.commit()

    def upsert_places(
        self,
        places: Iterable[Dict[str, Any]],
        cell_id: str,
        keyword: str,
        hl: str,
    ) -> int:
        """Upserts discovered places, merging RPC + DOM fields and tracking organic vs sponsored-only."""
        now = utc_now_iso()
        new_count = 0
        cur = self.con.cursor()

        for p in places:
            fid = (p.get("fid") or "").lower() or None
            place_id = p.get("place_id") or None
            cid = p.get("cid") or None
            if fid and (not cid or not place_id):
                d_cid, d_pid = fid_to_cid_and_place_id(fid)
                cid = cid or d_cid
                place_id = place_id or d_pid

            if fid:
                place_key = fid
            elif place_id:
                place_key = place_id
            else:
                title_part = (p.get("title") or "unknown").strip().lower()
                lat_part = f"{p.get('lat', 0):.5f}" if p.get("lat") is not None else "0"
                lng_part = f"{p.get('lng', 0):.5f}" if p.get("lng") is not None else "0"
                place_key = f"fallback:{title_part}:{lat_part}:{lng_part}"

            is_sponsored = 1 if p.get("is_sponsored") else 0
            seen_organic = 0 if is_sponsored else 1

            # Build canonical place URL if missing (useful for Level 2 extraction later)
            gmaps_url = p.get("google_maps_url") or None
            if not gmaps_url and cid:
                gmaps_url = f"https://www.google.com/maps?cid={cid}"

            in_coord_source = p.get("coord_source") or ("pin" if p.get("lat") is not None and p.get("lng") is not None else "none")
            existing = cur.execute(
                "SELECT seen_organic, is_sponsored_only, lat, lng, coord_source FROM raw_places WHERE place_key = ?",
                (place_key,),
            ).fetchone()

            if existing is None:
                cur.execute(
                    """
                    INSERT INTO raw_places (
                        place_key, fid, place_id, cid, kgmid, title, category,
                        lat, lng, coord_source, rating, reviews_count, address_snippet,
                        is_perm_closed, is_temp_closed, is_sponsored_only, seen_organic,
                        google_maps_url, source_cell_id, source_keyword, source_hl,
                        first_seen_at, last_seen_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        place_key,
                        fid,
                        place_id,
                        cid,
                        p.get("kgmid"),
                        p.get("title"),
                        p.get("category"),
                        p.get("lat"),
                        p.get("lng"),
                        in_coord_source,
                        p.get("rating"),
                        p.get("reviews_count"),
                        p.get("address_snippet"),
                        1 if p.get("is_perm_closed") else 0,
                        1 if p.get("is_temp_closed") else 0,
                        0 if seen_organic else 1,
                        seen_organic,
                        gmaps_url,
                        cell_id,
                        keyword,
                        hl,
                        now,
                        now,
                    ),
                )
                new_count += 1
            else:
                merged_organic = 1 if (existing["seen_organic"] or seen_organic) else 0
                upgrading_from_sponsored = existing["is_sponsored_only"] == 1 and seen_organic == 1
                upgrade_coords = (
                    (existing["lat"] is None or existing["lng"] is None or existing["coord_source"] == "viewport")
                    and p.get("lat") is not None
                    and p.get("lng") is not None
                    and in_coord_source != "viewport"
                )
                cur.execute(
                    """
                    UPDATE raw_places SET
                        place_id = COALESCE(raw_places.place_id, ?),
                        cid = COALESCE(raw_places.cid, ?),
                        kgmid = COALESCE(raw_places.kgmid, ?),
                        title = CASE WHEN ? THEN COALESCE(?, raw_places.title) ELSE COALESCE(raw_places.title, ?) END,
                        category = COALESCE(raw_places.category, ?),
                        lat = CASE WHEN ? THEN ? ELSE COALESCE(raw_places.lat, ?) END,
                        lng = CASE WHEN ? THEN ? ELSE COALESCE(raw_places.lng, ?) END,
                        coord_source = CASE WHEN ? THEN ? ELSE COALESCE(raw_places.coord_source, ?) END,
                        rating = COALESCE(?, raw_places.rating),
                        reviews_count = COALESCE(?, raw_places.reviews_count),
                        address_snippet = COALESCE(raw_places.address_snippet, ?),
                        is_perm_closed = MAX(raw_places.is_perm_closed, ?),
                        is_temp_closed = MAX(raw_places.is_temp_closed, ?),
                        seen_organic = ?,
                        is_sponsored_only = ?,
                        source_cell_id = CASE WHEN ? THEN ? ELSE raw_places.source_cell_id END,
                        source_keyword = CASE WHEN ? THEN ? ELSE raw_places.source_keyword END,
                        source_hl = CASE WHEN ? THEN ? ELSE raw_places.source_hl END,
                        google_maps_url = COALESCE(raw_places.google_maps_url, ?),
                        last_seen_at = ?
                    WHERE place_key = ?
                    """,
                    (
                        place_id,
                        cid,
                        p.get("kgmid"),
                        1 if upgrading_from_sponsored else 0,
                        p.get("title"),
                        p.get("title"),
                        p.get("category"),
                        1 if upgrade_coords else 0,
                        p.get("lat"),
                        p.get("lat"),
                        1 if upgrade_coords else 0,
                        p.get("lng"),
                        p.get("lng"),
                        1 if upgrade_coords else 0,
                        in_coord_source,
                        in_coord_source,
                        p.get("rating"),
                        p.get("reviews_count"),
                        p.get("address_snippet"),
                        1 if p.get("is_perm_closed") else 0,
                        1 if p.get("is_temp_closed") else 0,
                        merged_organic,
                        0 if merged_organic else 1,
                        1 if upgrading_from_sponsored else 0,
                        cell_id,
                        1 if upgrading_from_sponsored else 0,
                        keyword,
                        1 if upgrading_from_sponsored else 0,
                        hl,
                        gmaps_url,
                        now,
                        place_key,
                    ),
                )

        self.con.commit()
        return new_count

    def get_stats(self) -> Dict[str, Any]:
        cell_stats = {
            r["status"]: r["cnt"]
            for r in self.con.execute("SELECT status, COUNT(*) AS cnt FROM cells GROUP BY status").fetchall()
        }
        total_places = self.con.execute("SELECT COUNT(*) FROM raw_places").fetchone()[0]
        organic_places = self.con.execute("SELECT COUNT(*) FROM raw_places WHERE seen_organic = 1").fetchone()[0]
        sponsored_only = self.con.execute("SELECT COUNT(*) FROM raw_places WHERE is_sponsored_only = 1").fetchone()[0]
        match_stats = {
            r["status"]: r["cnt"]
            for r in self.con.execute("SELECT status, COUNT(*) AS cnt FROM match_results GROUP BY status").fetchall()
        }
        incomplete_scroll = self.con.execute(
            "SELECT COUNT(*) FROM cells WHERE status IN ('done', 'capped_max_zoom') AND reached_end = 0"
        ).fetchone()[0]
        capped_cells = self.con.execute(
            "SELECT COUNT(*) FROM cells WHERE status = 'capped_max_zoom' OR (status = 'done' AND hit_cap = 1)"
        ).fetchone()[0]
        limited_cells = self.con.execute(
            "SELECT COUNT(*) FROM cells WHERE limited_view = 1"
        ).fetchone()[0]
        return {
            "cells": cell_stats,
            "incomplete_scroll_cells": incomplete_scroll,
            "capped_max_zoom_cells": capped_cells,
            "limited_view_cells": limited_cells,
            "raw_places_total": total_places,
            "raw_places_organic": organic_places,
            "raw_places_sponsored_only": sponsored_only,
            "matches": match_stats,
        }
