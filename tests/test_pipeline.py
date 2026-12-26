import asyncio
import csv
import sqlite3
import tempfile
import unittest
from argparse import Namespace
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from config import TEHRAN_BBOX
from run_match import run_match
from run_scout import decide_cell, process_queue, save_scan
from scripts.extract_seed_db import extract_seed
from src.browser import CellScanResult, ScoutBrowser, at_feed_end, has_limited_view, merge_rpc_and_dom
from src.db import ScoutifyDB
from src.eligibility import screen_candidate, usable_discovery
from src.grid import generate_initial_grid
from src.ids import fid_to_cid_and_place_id, place_url
from src.parser import extract_rpc_stats_and_places, parse_dom_feed_cards
from src.seeds import count_in_cell, load_density_points


def fixture(n=1):
    head = "COPY public.businesses_business (id, kind, name, phone, moderation_status, is_active) FROM stdin;\n"
    businesses = "".join(f"{i}\tvenue\tکافه نارنج\t02112345678\tapproved\tt\n" for i in range(n))
    venues = "".join(f"{i}\t35.706\t51.398\n" for i in range(n))
    return head + businesses + "\\.\nCOPY public.businesses_venue (business_id, latitude, longitude) FROM stdin;\n" + venues + "\\.\n"


def example(**changes):
    return dict({
        "title": "کافه سپید", "category": "کافه", "lat": 35.71, "lng": 51.39,
        "google_maps_url": "https://www.google.com/maps/place/Sepid",
        "coord_source": "pin", "seen_organic": 1, "is_temp_closed": 0, "is_perm_closed": 0,
    }, **changes)


class ScreeningTests(unittest.TestCase):
    def test_allowed_categories(self):
        for cat in ("کافی‌شاپ", "کافه، رستوران", "كافه", "Café", "Coffee shop, Bakery"):
            self.assertEqual(screen_candidate(example(category=cat)), ("new_candidate", None))

    def test_ambiguous_and_ineligible(self):
        for changes, expected in (
            ({"category": "کارواش"}, "excluded"),
            ({"category": "Internet cafe"}, "excluded"),
            ({"category": "فروشگاه تلفن همراه"}, "excluded"),
            ({"category": "رستوران"}, "review_needed"),
            ({"category": None}, "review_needed"),
            ({"title": "ظروف کافه و رستوران"}, "review_needed"),
            ({"title": None}, "review_needed"),
            ({"is_perm_closed": 1}, "excluded"),
            ({"is_temp_closed": 1}, "review_needed"),
            ({"lat": 36.57}, "excluded"),
            ({"lat": 35.49}, "review_needed"),
            ({"lat": None}, "review_needed"),
            ({"coord_source": "viewport"}, "review_needed"),
            ({"seen_organic": 0}, "review_needed"),
            ({"google_maps_url": None}, "review_needed"),
        ):
            with self.subTest(changes=changes):
                self.assertEqual(screen_candidate(example(**changes))[0], expected)

    def test_minimal_lead_and_link_fallbacks(self):
        lead = example(category=None)
        self.assertTrue(usable_discovery(lead))
        for changes in ({"lat": float("nan")}, {"lng": None}, {"lat": 91}, {"coord_source": "viewport"},
                        {"title": " "}, {"google_maps_url": None}, {"google_maps_url": "https://evil.com/maps/place/a"},
                        {"is_sponsored": True}, {"organic_verified": False}):
            self.assertFalse(usable_discovery(dict(lead, **changes)), changes)
        self.assertEqual(place_url(dict(lead, google_maps_url="/maps/place/Sepid")), lead["google_maps_url"])
        self.assertEqual(place_url({"fid": "0x1:0x2"}), "https://www.google.com/maps?cid=2")
        self.assertIn("query_place_id=ChIJ123456789012345", place_url({"title": "a", "place_id": "ChIJ123456789012345"}))

    def test_localized_feed_signals(self):
        self.assertTrue(has_limited_view("x" * 8000 + "\nنمای محدودی از Google Maps را می‌بینید. بیشتر دیدن"))
        self.assertTrue(has_limited_view("Limited View"))
        self.assertTrue(at_feed_end("به‌پایان فهرست رسیده‌اید."))
        self.assertTrue(at_feed_end("You've reached the end of the list."))
        self.assertFalse(has_limited_view("پایان فهرست"))

    def test_explicit_phones(self):
        record = [None] * 20
        record[10:12] = ["0x11:0x22", "Cafe Example"]
        record[15] = [["tel:+982112345678"]]
        self.assertEqual(extract_rpc_stats_and_places([record])[0]["phone_norm"], "2112345678")
        cards = parse_dom_feed_cards([{"title": "Example", "phone": "phone:tel:۰۲۱۱۲۳۴۵۶۷۸"}])
        self.assertEqual(cards[0]["phone_norm"], "2112345678")


class PipelineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.dump = root / "dump.sql"
        self.seed = root / "seed.db"
        self.output = root / "out.csv"
        self.path = root / "scan.db"
        self.db = ScoutifyDB(self.path)
        self.addCleanup(self.db.close)
        self.args = Namespace(db=self.path, seed_db=self.seed, export_csv=self.output, include_sponsored=False)
        self.grid = generate_initial_grid(TEHRAN_BBOX, keyword="کافه", hl="fa")
        self.cell = next(c for c in self.grid if c["cell_id"].endswith("r11c11"))
        self.db.seed_cells([self.cell])

    def seed_data(self, n=1):
        self.dump.write_text(fixture(n), encoding="utf-8")
        extract_seed(self.dump, self.seed)

    def put(self, *places):
        return self.db.upsert_places(places, "cell", "کافه", "fa")

    def test_bad_dumps_preserve_seed(self):
        self.seed_data(5)
        before = self.seed.read_bytes()
        for invalid in ("-- empty", fixture(5)[:-3], fixture(5).replace("35.706", "0"), fixture(1)):
            self.dump.write_text(invalid, encoding="utf-8")
            with self.assertRaises(ValueError):
                extract_seed(self.dump, self.seed)
            self.assertEqual(self.seed.read_bytes(), before)
            self.assertFalse(self.seed.with_suffix(".db.tmp").exists())

    def test_empty_seed_cannot_replace_results(self):
        self.seed_data()
        self.put(example())
        run_match(self.args)
        before = self.output.read_bytes()
        with closing(sqlite3.connect(self.seed)) as con:
            con.execute("DELETE FROM seed_venues")
            con.commit()
        with self.assertRaises(ValueError):
            run_match(self.args)
        self.assertEqual(self.output.read_bytes(), before)
        self.assertEqual(self.db.get_stats()["matches"], {"new_candidate": 1})

    def test_aliases_and_sponsorship_in_both_orders(self):
        fid = "0x11:0x22"
        cid, pid = fid_to_cid_and_place_id(fid)
        self.put(example(place_id=pid, is_sponsored=1))
        rpc = merge_rpc_and_dom([example(fid=fid)], [])
        self.assertEqual(self.put(*rpc), 0)
        self.assertEqual(self.db.get_stats()["raw_places_sponsored_only"], 1)
        self.assertEqual(self.put(example(cid=cid, is_sponsored=0)), 0)
        self.put(example(place_id=pid, is_sponsored=1))
        self.assertEqual(self.db.get_stats()["raw_places_organic"], 1)
        self.assertEqual(self.db.get_stats()["raw_places_total"], 1)
        self.put(example(fid="0x1:0x2"))
        self.assertEqual(self.put(example(place_id=fid_to_cid_and_place_id("0x1:0x2")[1])), 0)

    def test_bridge_and_foreign_key(self):
        self.seed_data()
        self.put(example(fid="0x11:0x22"), example(place_id="ChIJextended"))
        run_match(self.args)
        self.put(example(fid="0x11:0x22", place_id="ChIJextended"))
        self.assertEqual(self.db.get_stats()["raw_places_total"], 1)
        self.assertFalse(self.db.con.execute("PRAGMA foreign_key_check").fetchall())

    def test_recover_legacy_incomplete_once(self):
        self.db.con.execute("PRAGMA user_version=0")
        self.db.update_cell_status(self.cell["cell_id"], "done", reached_end=True)
        with closing(ScoutifyDB(self.path)) as reopened:
            cell = reopened.fetch_pending_cells()[0]
            self.assertEqual(cell["last_error"], "empty_feed")
            save_scan(reopened, cell, CellScanResult("no_results", reached_end=True), 0)
        with closing(ScoutifyDB(self.path)) as reopened:
            self.assertFalse(reopened.fetch_pending_cells())

    def test_rpc_and_dom_alias_by_derived_identifier(self):
        fid = "0x11:0x22"
        cid, pid = fid_to_cid_and_place_id(fid)
        for alias in ({"cid": cid}, {"place_id": pid}):
            places = merge_rpc_and_dom([{"fid": fid}], [dict(alias, is_sponsored=1)])
            self.assertEqual(len(places), 1)
            self.assertEqual(places[0]["is_sponsored"], 1)

    def test_output_routing_and_phone(self):
        self.seed_data()
        self.put(
            example(fid="0x1:0x1"),
            example(fid="0x1:0x2", title="کافه نارنج", lat=35.706, lng=51.398, coord_source="viewport"),
            example(fid="0x1:0x3", is_temp_closed=1),
            example(fid="0x1:0x4", is_perm_closed=1),
            example(fid="0x1:0x5", category="کارواش"),
            example(fid="0x1:0x6", title="کافه نارنج", lat=35.722, lng=51.398, phone_norm="2112345678"),
            example(fid="0x1:0x7", source="rpc"),
            example(fid="0x1:0x8", is_sponsored=1),
            example(fid="0x1:0x9", lat=None, lng=None),
            example(google_maps_url=None),
        )
        for _ in range(2):
            run_match(self.args)
            with self.output.open(encoding="utf-8-sig") as file:
                self.assertEqual([r["fid"] for r in csv.DictReader(file)], ["0x1:0x1"])
            with self.output.with_name("out_review.csv").open(encoding="utf-8-sig") as file:
                self.assertCountEqual([r["reason"] for r in csv.DictReader(file)],
                                      ["unverified_coordinates"] * 2 + ["temporarily_closed", "unverified_organic", "missing_place_url"])
            self.assertNotIn(b"2112345678", self.output.read_bytes())
            self.assertEqual(self.db.con.execute("SELECT SUM(phone_matched) FROM match_results").fetchone()[0], 1)

    def test_density_and_incomplete_split(self):
        self.seed_data(105)
        known = count_in_cell(load_density_points(self.seed), self.cell)
        self.assertEqual(known, 105)
        result = CellScanResult("ok", places=[example()], raw_count=120, organic_count=120, in_bounds_count=87, limited_view=True)
        self.assertEqual(decide_cell(self.cell, result, 0)[0], "split")
        result.in_bounds_count = 7
        self.assertEqual(decide_cell(self.cell, result, 4), ("done", "feed_cap_reached"))
        result.raw_count = 100
        result.organic_count = 92
        self.assertEqual(decide_cell(self.cell, result, 4), ("retry_later", "incomplete_scroll"))
        self.assertEqual(decide_cell(dict(self.cell, attempts=1), result, 4), ("done", "feed_cap_reached"))
        result.raw_count = 60
        result.organic_count = 60
        self.assertEqual(decide_cell(dict(self.cell, attempts=1), result, 4), ("retry_later", "incomplete_scroll"))
        result.raw_count = 120
        result.organic_count = 120
        result.reached_end = True
        self.assertEqual(decide_cell(self.cell, result, 4)[0], "done")
        self.assertEqual(decide_cell(dict(self.cell, zoom=18), result, known)[0], "capped_max_zoom")
        self.assertEqual(save_scan(self.db, self.cell, result, known), "split")
        self.assertEqual(self.db.get_stats()["cells"], {"split": 1, "pending": 4})

    def test_bounded_retries(self):
        for res in (
            CellScanResult("ok", reached_end=True, parse_errors=3),
            CellScanResult("ok", reached_end=True),
            CellScanResult("ok", organic_count=10),
            CellScanResult("ok", organic_count=10, error="dom_unavailable", reached_end=True),
            CellScanResult("ok", limited_view=True, organic_count=100, in_bounds_count=100),
            CellScanResult("blocked"), CellScanResult("error"),
        ):
            for expected in ["retry_later", "retry_later", "failed"]:
                c = self.db.fetch_pending_cells()[0]
                self.assertEqual(save_scan(self.db, c, res, 0), expected)
            self.assertFalse(self.db.fetch_pending_cells())
            self.db.reset_cells_for_retry("failed")

    def test_checkpoint_rolls_back(self):
        result = CellScanResult("ok", places=[example()], organic_count=100, in_bounds_count=100)
        with patch.object(self.db, "update_cell_status", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            save_scan(self.db, self.cell, result, 100)
        self.assertEqual(self.db.get_stats()["raw_places_total"], 0)
        self.assertEqual(self.db.get_stats()["cells"], {"pending": 1})

    def run_queue(self, result):
        self.seed_data()
        self.db.seed_cells(self.grid[:2])
        args = Namespace(**vars(self.args), init_grid=False, retry_failed=False, retry_limited=False,
                         retry_incomplete=False, delay_min=0, delay_max=0, max_scrolls=24, engine="patchright",
                         headful=False, wave=1, stats=False, dry_run=False, limit=3)
        browser = AsyncMock()
        browser.scan_cell.return_value = result
        with patch("run_scout.ScoutBrowser", return_value=browser):
            asyncio.run(process_queue(args, self.db))
        browser.close.assert_awaited_once()
        return browser.scan_cell.await_count

    def test_usable_limited_view_does_not_stop_or_requeue(self):
        scan = CellScanResult("ok", places=[example()], organic_count=1, reached_end=True, limited_view=True)
        self.assertEqual(self.run_queue(scan), 3)
        self.assertEqual(self.db.get_stats()["cells"], {"done": 3})
        self.assertEqual(self.db.get_stats()["limited_view_cells"], 3)
        self.assertEqual(self.db.reset_cells_for_retry("limited"), 0)

    def test_missing_link_retries_and_pauses(self):
        scan = CellScanResult("ok", places=[example(google_maps_url=None)], organic_count=1,
                              reached_end=True, limited_view=True)
        self.assertEqual(self.run_queue(scan), 2)
        self.assertEqual(self.db.get_stats()["cells"], {"retry_later": 2, "pending": 1})
        self.assertEqual(self.db.get_stats()["incomplete_scroll_cells"], 2)
        self.assertEqual(self.db.reset_cells_for_retry("limited"), 2)

    def test_one_rpc_error_with_complete_dom_is_recoverable(self):
        scan = CellScanResult("ok", places=[example(fid=f"0x1:0x{i:x}") for i in range(1, 121)],
                              raw_count=120, organic_count=120, in_bounds_count=7,
                              rpc_places_count=100, dom_cards_count=120, parse_errors=1,
                              limited_view=True, reached_end=True)
        self.assertEqual(decide_cell(self.cell, scan, 4), ("done", None))
        self.assertEqual(decide_cell(self.cell, scan, 609), ("split", None))
        for key, value in (("reached_end", False), ("dom_cards_count", 119),
                           ("rpc_places_count", 0), ("parse_errors", 2)):
            with self.subTest(key=key), patch.object(scan, key, value):
                self.assertEqual(decide_cell(self.cell, scan, 4), ("retry_later", "parse_errors"))
        scan.places[0]["lat"] = None
        self.assertEqual(decide_cell(self.cell, scan, 4), ("retry_later", "parse_errors"))

    def test_limited_footer_does_not_interrupt_pagination(self):
        browser = ScoutBrowser()
        page = browser._page = MagicMock()
        page.url = "https://www.google.com/maps/search/test"
        page.goto = AsyncMock()
        page.locator.return_value.first.wait_for = AsyncMock()
        page.locator.return_value.count = AsyncMock(return_value=0)
        cards = [{"title": f"Cafe {i}", "href": f"/maps/place/test/!1s0x11:0x{i}!3d35.706!4d51.398"}
                 for i in (1, 2)]
        browser._extract_dom_cards = AsyncMock(side_effect=[cards[:1], cards[1:], cards[1:]])
        page.evaluate = AsyncMock(side_effect=[
            {"textTail": "نمای محدودی از Google Maps را می‌بینید."}, 1000,
            {"textTail": "به‌پایان فهرست رسیده‌اید. نمای محدود"}, "نمای محدود",
        ])
        with patch("src.browser.asyncio.sleep", new=AsyncMock()):
            result = asyncio.run(browser.scan_cell(self.cell))
        self.assertEqual(result.scrolls_done, 2)
        self.assertTrue(result.limited_view and result.reached_end)
        self.assertEqual(result.usable_count, 2)
        self.assertEqual(decide_cell(self.cell, result, 2), ("done", None))

    def test_block_always_stops_even_with_usable_lead(self):
        scan = CellScanResult("blocked", places=[example()], organic_count=1, limited_view=True, error="http_429")
        self.assertEqual(self.run_queue(scan), 1)
        self.assertEqual(self.db.get_stats()["raw_places_total"], 0)
        self.assertEqual(self.db.get_stats()["cells"], {"retry_later": 1, "pending": 2})

    def test_scanner_detects_footer_and_changed_rpc(self):
        browser = ScoutBrowser()
        page = browser._page = MagicMock()
        page.url = "https://www.google.com/maps/search/test"
        page.locator.return_value.first.wait_for = AsyncMock()
        page.locator.return_value.count = AsyncMock(return_value=0)
        response = MagicMock(url="https://www.google.com/search?tbm=map", status=200, headers={})
        response.text = AsyncMock(return_value='{"changed_schema":true}')

        async def goto(*args, **kwargs):
            page.on.call_args.args[1](response)

        page.goto = goto
        browser._extract_dom_cards = AsyncMock(return_value=[{
            "title": "Cafe", "href": "https://www.google.com/maps/place/test/!1s0x11:0x22!3d35.706!4d51.398"
        }])
        page.evaluate = AsyncMock(side_effect=[
            {"textTail": "به‌پایان فهرست رسیده‌اید."},
            "x" * 8000 + "\nنمای محدودی از Google Maps را می‌بینید.",
        ])
        with patch("src.browser.asyncio.sleep", new=AsyncMock()):
            scan = asyncio.run(browser.scan_cell(self.cell))
        self.assertTrue(scan.limited_view)
        self.assertTrue(scan.reached_end)
        self.assertEqual(scan.parse_errors, 1)
        self.assertEqual(scan.in_bounds_count, 1)
        self.assertEqual(decide_cell(self.cell, scan, 609), ("retry_later", "parse_errors"))
        page.remove_listener.assert_called_once()
