import sqlite3
import tempfile
import unittest
from pathlib import Path

from config import OVERLAP_RATIO, START_ZOOM, TEHRAN_BBOX
from scripts.extract_seed_db import extract_seed
from src.db import ScoutifyDB
from src.grid import generate_initial_grid, split_cell_quadtree


class TestGridAndDB(unittest.TestCase):
    def test_initial_grid_and_no_polygon_split(self) -> None:
        poly_cells = generate_initial_grid(
            TEHRAN_BBOX, keyword="کافه", hl="fa", wave=1, zoom=START_ZOOM, overlap_ratio=OVERLAP_RATIO, use_tehran_polygon=True
        )
        self.assertEqual(len(poly_cells), 178)
        self.assertEqual(poly_cells[0]["use_polygon"], 1)

        rect_cells = generate_initial_grid(
            TEHRAN_BBOX, keyword="کافه", hl="fa", wave=1, zoom=START_ZOOM, overlap_ratio=OVERLAP_RATIO, use_tehran_polygon=False
        )
        self.assertGreater(len(rect_cells), len(poly_cells))
        # Corner cell outside Tehran polygon MUST still yield 4 children when use_polygon=0
        corner = rect_cells[0]
        self.assertEqual(corner["use_polygon"], 0)
        children = split_cell_quadtree(corner, max_zoom=18, overlap_ratio=OVERLAP_RATIO, clip_bbox=TEHRAN_BBOX)
        self.assertEqual(len(children), 4)
        self.assertTrue(all(c["use_polygon"] == 0 for c in children))

    def test_db_legacy_migration_and_coord_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            # Create old schema missing cells.use_polygon and raw_places.coord_source
            con = sqlite3.connect(db_path)
            con.executescript(
                """
                CREATE TABLE cells (
                    cell_id TEXT PRIMARY KEY, parent_id TEXT, depth INTEGER NOT NULL DEFAULT 0,
                    wave INTEGER NOT NULL DEFAULT 1, keyword TEXT NOT NULL, hl TEXT NOT NULL DEFAULT 'fa',
                    lat_min REAL NOT NULL, lat_max REAL NOT NULL, lng_min REAL NOT NULL, lng_max REAL NOT NULL,
                    center_lat REAL NOT NULL, center_lng REAL NOT NULL, zoom INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', raw_count INTEGER DEFAULT 0,
                    organic_count INTEGER DEFAULT 0, in_bounds_count INTEGER DEFAULT 0,
                    unique_new_count INTEGER DEFAULT 0, hit_cap INTEGER DEFAULT 0,
                    limited_view INTEGER DEFAULT 0, reached_end INTEGER DEFAULT 0,
                    attempts INTEGER DEFAULT 0, last_error TEXT, updated_at TEXT NOT NULL
                );
                CREATE TABLE raw_places (
                    place_key TEXT PRIMARY KEY, fid TEXT, place_id TEXT, cid TEXT, kgmid TEXT,
                    title TEXT, category TEXT, lat REAL, lng REAL, rating REAL, reviews_count INTEGER,
                    address_snippet TEXT, is_perm_closed INTEGER DEFAULT 0, is_temp_closed INTEGER DEFAULT 0,
                    is_sponsored_only INTEGER DEFAULT 0, seen_organic INTEGER DEFAULT 0,
                    google_maps_url TEXT, source_cell_id TEXT, source_keyword TEXT, source_hl TEXT,
                    first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL
                );
                """
            )
            con.commit()
            con.close()

            db = ScoutifyDB(db_path)
            # First upsert with viewport coord & sponsored
            db.upsert_places(
                [{"fid": "0x3f8e01:0x999", "title": "Old Ad", "lat": 35.70, "lng": 51.39, "coord_source": "viewport", "is_sponsored": 1}],
                "c1", "کافه", "fa",
            )
            # Second upsert upgrades to pin coord & organic
            db.upsert_places(
                [{"fid": "0x3f8e01:0x999", "title": "Real Name", "lat": 35.705, "lng": 51.395, "coord_source": "pin", "is_sponsored": 0}],
                "c2", "کافه", "fa",
            )
            row = db.con.execute("SELECT * FROM raw_places WHERE place_key = '0x3f8e01:0x999'").fetchone()
            self.assertEqual(row["title"], "Real Name")
            self.assertEqual(row["is_sponsored_only"], 0)
            self.assertEqual(row["seen_organic"], 1)
            self.assertAlmostEqual(row["lat"], 35.705, places=6)
            self.assertEqual(row["coord_source"], "pin")
            db.close()

    def test_fetch_orders_wave_before_retry_and_reset_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = ScoutifyDB(Path(tmp) / "q.db")
            base = {
                "parent_id": None, "depth": 0, "keyword": "کافه", "hl": "fa",
                "lat_min": 35.6, "lat_max": 35.7, "lng_min": 51.3, "lng_max": 51.4,
                "center_lat": 35.65, "center_lng": 51.35, "zoom": 15,
            }
            db.seed_cells([
                {**base, "cell_id": "w1_retry", "wave": 1},
                {**base, "cell_id": "w2_pend", "wave": 2},
                {**base, "cell_id": "w1_fail", "wave": 1},
                {**base, "cell_id": "w1_inc", "wave": 1},
                {**base, "cell_id": "w1_lim", "wave": 1},
            ])
            db.update_cell_status("w1_retry", "retry_later", error="tmp")
            db.update_cell_status("w1_fail", "failed", error="err")
            db.update_cell_status("w1_inc", "done", reached_end=False)
            db.update_cell_status("w1_lim", "retry_later", limited_view=True, error="limited_view")

            first = db.fetch_pending_cells(limit=1)[0]
            self.assertEqual(first["wave"], 1)

            self.assertEqual(db.reset_cells_for_retry("failed"), 1)
            self.assertEqual(db.reset_cells_for_retry("incomplete"), 1)
            self.assertEqual(db.reset_cells_for_retry("limited"), 1)
            stats = db.get_stats()
            self.assertEqual(stats["limited_view_cells"], 0)
            db.close()

    def test_extract_seed_atomic_and_malformed_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sql_file = Path(tmp) / "dump.sql"
            out_db = Path(tmp) / "seed.db"
            sql_file.write_text(
                "COPY public.businesses_business (id, kind, name, phone, moderation_status, is_active) FROM stdin;\n"
                "uuid-1\tvenue\tکافه تست\t09121234567\tapproved\tt\n"
                "malformed-only-two-cols\tbad\n"
                "\\.\n"
                "COPY public.businesses_venue (business_id, latitude, longitude) FROM stdin;\n"
                "uuid-1\t35.70\t51.39\n"
                "\\.\n",
                encoding="utf-8",
            )
            extract_seed(sql_file, out_db)
            self.assertTrue(out_db.exists())
            self.assertFalse(out_db.with_suffix(".db.tmp").exists())
            con = sqlite3.connect(out_db)
            cnt = con.execute("SELECT COUNT(*) FROM seed_venues").fetchone()[0]
            con.close()
            self.assertEqual(cnt, 1)


if __name__ == "__main__":
    unittest.main()
