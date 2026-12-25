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

from src.ids import extract_coords_from_url, fid_to_cid_and_place_id, has_pin_coords, place_url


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
            CREATE INDEX IF NOT EXISTS idx_places_pid ON raw_places(place_id);
            CREATE INDEX IF NOT EXISTS idx_places_cid ON raw_places(cid);
            CREATE INDEX IF NOT EXISTS idx_places_organic ON raw_places(seen_organic);
            CREATE INDEX IF NOT EXISTS idx_places_coords ON raw_places(lat, lng);
            CREATE INDEX IF NOT EXISTS idx_match_status ON match_results(status);
            CREATE INDEX IF NOT EXISTS idx_match_venue ON match_results(matched_venue_id);
            """
        )
        # Backward-compatible migrations for pre-existing SQLite databases
        self._ensure_column("cells", "use_polygon", "INTEGER NOT NULL DEFAULT 1")
        self._ensure_column("raw_places", "coord_source", "TEXT")
        self._ensure_column("raw_places", "phone_norm", "TEXT")
        self._ensure_column("match_results", "reason", "TEXT")
        for row in self.con.execute("SELECT place_key, google_maps_url FROM raw_places WHERE coord_source IS NULL").fetchall():
            url = row["google_maps_url"]
            if has_pin_coords(url):
                self.con.execute(
                    "UPDATE raw_places SET lat=?, lng=?, coord_source='pin' WHERE place_key=?",
                    (*extract_coords_from_url(url), row["place_key"]),
                )
            else:
                self.con.execute("UPDATE raw_places SET coord_source='unknown' WHERE place_key=?", (row["place_key"],))
        # A previous version wrote a successful status even after parser failures.
        if self.con.execute("PRAGMA user_version").fetchone()[0] == 0:
            self.con.execute(
                """UPDATE cells SET status='retry_later', attempts=0,
                          last_error=CASE WHEN organic_count=0 THEN 'empty_feed'
                                          WHEN last_error='dom_unavailable' THEN last_error
                                          ELSE 'incomplete_scroll' END
                   WHERE status='done' AND (last_error='dom_unavailable'
                        OR organic_count=0 OR reached_end=0)"""
            )
            self.con.execute("PRAGMA user_version=1")
        self.con.commit()

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        existing = {r["name"] for r in self.con.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in existing:
            self.con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def seed_cells(self, cells: Iterable[Dict[str, Any]], *, commit: bool = True) -> int:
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
        if commit:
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
                WHERE (status IN ('done', 'capped_max_zoom') AND reached_end = 0)
                   OR (status IN ('retry_later','failed') AND last_error IN
                       ('empty_feed','parse_errors','incomplete_scroll','dom_unavailable','missing_discovery_fields'))
                """,
                (now,),
            )
        elif mode == "limited":
            cur = self.con.execute(
                """
                UPDATE cells SET status='pending', attempts=0, limited_view=0, updated_at=?
                WHERE limited_view = 1 AND status IN ('failed', 'retry_later')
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
        commit: bool = True,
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
        if commit:
            self.con.commit()

    def upsert_places(
        self,
        places: Iterable[Dict[str, Any]],
        cell_id: str,
        keyword: str,
        hl: str,
        *,
        commit: bool = True,
    ) -> int:
        """Upserts discovered places, merging RPC + DOM fields and tracking organic vs sponsored-only."""
        now = utc_now_iso()
        new_count = 0
        for p in places:
            fid = (p.get("fid") or "").lower() or None
            derived_cid, derived_pid = fid_to_cid_and_place_id(fid)
            pid = p.get("place_id") or derived_pid
            cid = str(p.get("cid") or derived_cid or "") or None
            key = fid or pid or (f"cid:{cid}" if cid else None)
            if not key:
                title = (p.get("title") or "unknown").strip().lower()
                lat = f"{p['lat']:.5f}" if p.get("lat") is not None else "0"
                lng = f"{p['lng']:.5f}" if p.get("lng") is not None else "0"
                key = f"fallback:{title}:{lat}:{lng}"

            # Look up every strong identifier, including when a later capture supplies
            # the missing link between two formerly independent records.
            rows = self.con.execute(
                """SELECT * FROM raw_places WHERE place_key=? OR fid=? OR place_id=?
                   OR place_id=? OR cid=? ORDER BY first_seen_at, place_key""",
                (key, fid, pid, derived_pid, cid),
            ).fetchall()
            sponsored = bool(p.get("is_sponsored"))
            verified = not sponsored and p.get("organic_verified", p.get("source") != "rpc")
            has_coords = p.get("lat") is not None and p.get("lng") is not None
            record = {
                "place_key": key, "fid": fid, "place_id": pid, "cid": cid, "kgmid": p.get("kgmid"),
                "title": p.get("title"), "category": p.get("category"), "phone_norm": p.get("phone_norm"),
                "lat": p.get("lat"), "lng": p.get("lng"),
                "coord_source": p.get("coord_source") or ("pin" if has_coords else "none"),
                "rating": p.get("rating"), "reviews_count": p.get("reviews_count"),
                "address_snippet": p.get("address_snippet"),
                "is_perm_closed": int(bool(p.get("is_perm_closed"))),
                "is_temp_closed": int(bool(p.get("is_temp_closed"))),
                "is_sponsored_only": int(sponsored), "seen_organic": int(verified),
                "google_maps_url": place_url(p),
                "source_cell_id": cell_id, "source_keyword": keyword, "source_hl": hl,
                "first_seen_at": now, "last_seen_at": now,
            }
            if rows:
                # The oldest key is stable for downstream consumers. Discard stale
                # decisions when aliases coalesce, then recompute in run_match.
                for row in reversed(rows):
                    self._merge_previous(record, row)
                for duplicate in rows[1:]:
                    self.con.execute("DELETE FROM match_results WHERE place_key=?", (duplicate["place_key"],))
                    self.con.execute("DELETE FROM raw_places WHERE place_key=?", (duplicate["place_key"],))
                self.con.execute("DELETE FROM match_results WHERE place_key=?", (record["place_key"],))
                fields = ", ".join(f"{k}=:{k}" for k in record if k != "place_key")
                self.con.execute(f"UPDATE raw_places SET {fields} WHERE place_key=:place_key", record)
            else:
                columns = ", ".join(record)
                values = ", ".join(f":{k}" for k in record)
                self.con.execute(f"INSERT INTO raw_places ({columns}) VALUES ({values})", record)
                new_count += 1
        if commit:
            self.con.commit()
        return new_count

    @staticmethod
    def _merge_previous(record: dict, row: sqlite3.Row) -> None:
        record["place_key"] = row["place_key"]
        record["first_seen_at"] = row["first_seen_at"]
        if row["seen_organic"] or not record["seen_organic"]:
            for name in ("title", "source_cell_id", "source_keyword", "source_hl"):
                record[name] = row[name] or record[name]
        for name in ("fid", "cid", "kgmid", "title", "category", "address_snippet", "phone_norm",
                     "rating", "reviews_count", "google_maps_url"):
            if record[name] is None:
                record[name] = row[name]
        if row["place_id"] and (not record["place_id"] or
                                record["place_id"] == fid_to_cid_and_place_id(record["fid"])[1]):
            record["place_id"] = row["place_id"]
        if row["coord_source"] == "pin" or record["lat"] is None:
            for name in ("lat", "lng", "coord_source"):
                record[name] = row[name]
        for name in ("is_perm_closed", "is_temp_closed", "seen_organic"):
            record[name] = max(row[name] or 0, record[name])
        record["is_sponsored_only"] = int(
            not record["seen_organic"] and (row["is_sponsored_only"] or record["is_sponsored_only"])
        )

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
            """SELECT COUNT(*) FROM cells WHERE (status IN ('done', 'capped_max_zoom') AND reached_end = 0)
               OR (status IN ('failed','retry_later') AND last_error IN
                   ('empty_feed','parse_errors','incomplete_scroll','dom_unavailable','missing_discovery_fields'))"""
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
            "raw_places_unverified": total_places - organic_places - sponsored_only,
            "matches": match_stats,
        }
