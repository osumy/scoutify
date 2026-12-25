import unittest

from src.browser import merge_rpc_and_dom
from src.parser import (
    detect_closure_flags,
    extract_rpc_stats_and_places,
    parse_dom_feed_cards,
    safe_load_gmaps_json,
)


class TestParserAndAds(unittest.TestCase):
    def test_safe_load_gmaps_json_strips_xssi_and_enforces_size(self) -> None:
        self.assertEqual(safe_load_gmaps_json(")]}'\n{\"ok\": true}"), {"ok": True})
        self.assertEqual(safe_load_gmaps_json(")]}',\n[1, 2]"), [1, 2])
        self.assertIsNone(safe_load_gmaps_json("{\"a\": \"1234567890\"}", max_bytes=8))
        self.assertIsNone(safe_load_gmaps_json("not json"))

    def test_detect_closure_flags_persian_arabic_zwnj(self) -> None:
        self.assertEqual(detect_closure_flags("Permanently closed"), (1, 0))
        self.assertEqual(detect_closure_flags("بسته‌شده به\u200cصورت دائمی"), (1, 0))
        self.assertEqual(detect_closure_flags("دائماً بسته"), (1, 0))
        self.assertEqual(detect_closure_flags("برای همیشه بسته"), (1, 0))
        self.assertEqual(detect_closure_flags("Temporarily closed"), (0, 1))
        self.assertEqual(detect_closure_flags("بسته شده موقتاً"), (0, 1))
        self.assertEqual(detect_closure_flags("به‌طور موقت بسته"), (0, 1))
        self.assertEqual(detect_closure_flags("کافه باز است"), (0, 0))

    def test_rpc_nested_meta_and_duplicate_fid_merge(self) -> None:
        fid = "0x3f8e0123456789ab:0x1234567890abcdef"
        pid = "ChIJq4lnRSMBjj8R782rkHhWNBI"
        kg = "/g/11abcdefg"

        # First occurrence: title + coords only
        rec1 = [None] * 20
        rec1[9] = [None, None, 35.701, 51.391]
        rec1[10] = fid
        rec1[11] = "Cafe Test"

        # Second occurrence: adds category, rating, reviews, nested place_id/kgmid, temp closed
        rec2 = [None] * 20
        rec2[4] = [None, None, None, None, None, None, None, 4.6, 120]
        rec2[10] = fid
        rec2[11] = "Cafe Test"
        rec2[13] = ["Cafe", "Coffee shop"]
        rec2[15] = [[pid], [kg, "به‌طور موقت بسته"]]
        rec2[18] = "Enghelab St, Tehran"

        places = extract_rpc_stats_and_places({"items": [rec1, rec2]})
        self.assertEqual(len(places), 1)
        p = places[0]
        self.assertEqual(p["place_id"], pid)
        self.assertEqual(p["kgmid"], kg)
        self.assertEqual(p["category"], "Cafe, Coffee shop")
        self.assertEqual(p["rating"], 4.6)
        self.assertEqual(p["reviews_count"], 120)
        self.assertEqual(p["address_snippet"], "Enghelab St, Tehran")
        self.assertEqual(p["coord_source"], "pin")
        self.assertEqual(p["is_temp_closed"], 1)

    def test_parse_dom_feed_cards_encoded_pin_and_raw_text_closure(self) -> None:
        cards = parse_dom_feed_cards([
            {
                "title": "Cafe Closed",
                "href": "https://www.google.com/maps/place/X/data=!1s0x3f8e01:0x2233%213d35.71%214d51.40",
                "raw_text": "Cafe Closed\nبسته\u200cشده به\u200cصورت دائمی",
                "is_sponsored": True,
                "is_perm_closed": False,
                "is_temp_closed": False,
            }
        ])
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["coord_source"], "pin")
        self.assertAlmostEqual(cards[0]["lat"], 35.71, places=5)
        self.assertEqual(cards[0]["is_perm_closed"], 1)
        self.assertEqual(cards[0]["is_sponsored"], 1)

    def test_merge_organic_wins_and_sponsored_alias_matching(self) -> None:
        fid_a = "0x3f8e01:0x1111"
        pid_a = "ChIJaaaaaaaaaaaaaaaaaaaaaaa"
        fid_b = "0x3f8e01:0x2222"
        fid_c = "0x3f8e01:0x3333"

        rpc = [
            {"fid": fid_a, "place_id": pid_a, "title": "Cafe AdOnly", "lat": 35.70, "lng": 51.39, "coord_source": "pin"},
            {"fid": fid_b, "title": "Cafe Both", "lat": 35.71, "lng": 51.40, "coord_source": "pin"},
            {"fid": fid_c, "title": "Cafe TitleOnly", "lat": 35.72, "lng": 51.41, "coord_source": "pin"},
        ]
        dom = [
            # Matched via place_id alias even though DOM lacks fid!
            {"fid": None, "place_id": pid_a, "title": "Cafe AdOnly", "is_sponsored": 1, "lat": 35.70, "lng": 51.39, "coord_source": "viewport"},
            # Appears both sponsored AND organic -> organic wins!
            {"fid": fid_b, "title": "Cafe Both", "is_sponsored": 1},
            {"fid": fid_b, "title": "Cafe Both", "is_sponsored": 0},
            # Matched via title + proximity (~10m) even though DOM lacks fid/place_id!
            {"fid": None, "place_id": None, "title": "cafe titleonly", "is_sponsored": 1, "lat": 35.7201, "lng": 51.4101, "coord_source": "pin"},
            # Same title but far away -> must NOT merge with Cafe TitleOnly
            {"fid": None, "place_id": None, "title": "cafe titleonly", "is_sponsored": 0, "lat": 35.78, "lng": 51.50, "coord_source": "pin"},
        ]

        merged = merge_rpc_and_dom(rpc, dom)
        self.assertEqual(len(merged), 4)
        by_fid = {m["fid"]: m for m in merged if m.get("fid")}
        self.assertEqual(by_fid[fid_a]["is_sponsored"], 1)
        self.assertEqual(by_fid[fid_a]["coord_source"], "pin")
        self.assertEqual(by_fid[fid_b]["is_sponsored"], 0)
        self.assertEqual(by_fid[fid_c]["is_sponsored"], 1)

        far = [m for m in merged if not m.get("fid")]
        self.assertEqual(len(far), 1)
        self.assertEqual(far[0]["is_sponsored"], 0)


if __name__ == "__main__":
    unittest.main()
