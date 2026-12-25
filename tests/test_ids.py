import unittest

from src.ids import (
    extract_coords_from_url,
    extract_place_identifiers,
    fid_to_cid_and_place_id,
    has_pin_coords,
)


class TestIds(unittest.TestCase):
    def test_fid_to_cid_and_place_id_classic(self) -> None:
        cid, pid = fid_to_cid_and_place_id("0x3f8e0123456789ab:0x1234567890abcdef")
        self.assertEqual(cid, str(0x1234567890ABCDEF))
        self.assertIsNotNone(pid)
        self.assertTrue(pid.startswith("ChIJ"))

    def test_fid_zero_prefix_skips_synthetic_place_id(self) -> None:
        cid, pid = fid_to_cid_and_place_id("0x0:0x12345678")
        self.assertEqual(cid, str(0x12345678))
        self.assertIsNone(pid)

    def test_extract_coords_handles_percent_encoded_pin(self) -> None:
        enc_url = (
            "https://www.google.com/maps/place/Test/"
            "data=!4m7!3m6!1s0x3f8e0123456789ab%3A0x1234567890abcdef"
            "!8m2%213d35.7012345%214d51.3912345"
        )
        self.assertTrue(has_pin_coords(enc_url))
        lat, lng = extract_coords_from_url(enc_url)
        self.assertAlmostEqual(lat, 35.7012345, places=6)
        self.assertAlmostEqual(lng, 51.3912345, places=6)

        ids = extract_place_identifiers(enc_url)
        self.assertEqual(ids["fid"], "0x3f8e0123456789ab:0x1234567890abcdef")
        self.assertIsNotNone(ids["cid"])

    def test_viewport_fallback_not_treated_as_pin(self) -> None:
        vp_url = "https://www.google.com/maps/place/Test/@35.7010,51.3915,16z"
        self.assertFalse(has_pin_coords(vp_url))
        self.assertEqual(extract_coords_from_url(vp_url), (35.701, 51.3915))


if __name__ == "__main__":
    unittest.main()
