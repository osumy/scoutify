import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from scripts.check_osm_coverage import compare
from scripts.run_pilot import run_engine
from src.browser import CellScanResult, ScoutBrowser, explains_sign_in
from config import PacingConfig
from src.matcher import SeedVenue


class DiagnosticsTests(unittest.TestCase):
    def test_notice_requires_a_feature_explanation(self):
        self.assertTrue(explains_sign_in("Sign-in to get the best of Google Maps\nReviews & photos"))
        self.assertTrue(explains_sign_in("به سیستم وارد شوید\nمرورها و عکس‌ها"))
        self.assertFalse(explains_sign_in("Sign in"))
        self.assertFalse(explains_sign_in("Unusual traffic"))

    def test_only_opens_notice_help(self):
        browser = ScoutBrowser()
        page = browser._page = MagicMock()
        button = page.get_by_text.return_value.first.get_by_role.return_value
        button.count = AsyncMock(return_value=1)
        button.click = AsyncMock()
        page.locator.return_value.all_inner_texts = AsyncMock(return_value=[
            "Nearby places", "به سیستم وارد شوید\nمرورها و عکس‌ها",
        ])
        self.assertEqual(asyncio.run(browser.inspect_limited_notice()), "sign_in_for_more_features")
        button.click.assert_awaited_once()

    def test_pilot_keeps_usable_limited_results_and_preserves_hard_blocks(self):
        probes = [("enghelab", 35.701, 51.3915, 16, "کافه", "fa")] * 2
        for status in ("ok", "blocked"):
            b = AsyncMock()
            b.scan_cell.return_value = CellScanResult(
                status, limited_view=True, reached_end=True,
                places=[{"fid": "0x1:0x2", "title": "C", "reviews_count": 0,
                         "lat": 35.701, "lng": 51.39, "coord_source": "pin"}],
                organic_count=1,
            )
            b.inspect_limited_notice.return_value = "sign_in_for_more_features"
            with patch("scripts.run_pilot.ScoutBrowser", return_value=b):
                result = asyncio.run(run_engine("patchright", probes, PacingConfig()))
            self.assertEqual(len(result), 1 if status == "blocked" else 2)
            self.assertEqual(result[0].fields_present["reviews_count"], 1)
            self.assertEqual(result[0].fields_present["rating"], 0)
            if status == "blocked":
                self.assertEqual(result[0].status, "blocked")
                b.inspect_limited_notice.assert_not_awaited()
            else:
                self.assertEqual(result[0].status, "ok")
                self.assertEqual(result[0].usable_count, 1)
                self.assertEqual(result[0].limited_notice, "sign_in_for_more_features")
            b.close.assert_awaited_once()

    def test_osm_coverage_separate_source(self):
        cafe = {"type": "node", "id": 5, "tags": {"amenity": "cafe", "name": "Beta"},
                "lat": 35.70, "lon": 51.39}
        way = {"type": "way", "id": 5, "tags": {"amenity": "restaurant", "name": "Cafe Delta"},
               "center": {"lat": 35.74, "lon": 51.4}}
        seed = SeedVenue("1", "Beta", 35.70, 51.39, None, "approved", 1, norm_name="beta")
        stats, rows = compare({"elements": [
            cafe, way, cafe, dict(cafe, id=6, lat=36.5),
            dict(cafe, id=7, tags={"amenity": "cafe"}),
        ]}, [seed])
        self.assertEqual(stats["distinct_approved_seed_matches"], 1)
        self.assertEqual(stats["counts"]["duplicate"], 1)
        self.assertEqual(stats["counts"]["unnamed"], 1)
        self.assertEqual(stats["counts"]["outside_or_missing_pin"], 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["coordinate_type"], "bbox_center")
        self.assertTrue(rows[0]["osm_url"].endswith("/way/5"))
        self.assertIn("ODbL", rows[0]["attribution"])

    def test_empty_or_truncated_osm_snapshot(self):
        for snapshot in ({"elements": []}, {"remark": "timeout", "elements": [{}]}):
            with self.assertRaises(ValueError):
                compare(snapshot, [])
