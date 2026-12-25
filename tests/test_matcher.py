import unittest

from src.matcher import (
    SeedVenue,
    build_seed_spatial_index,
    compute_name_similarity,
    match_place_against_seeds,
)
from src.normalizer import normalize_text, to_consonant_skeleton, to_phonetic


def _seed(
    venue_id: str,
    name: str,
    lat: float | None = 35.7010,
    lng: float | None = 51.3915,
    status: str = "approved",
    is_active: int = 1,
    phone: str | None = None,
) -> SeedVenue:
    phon = to_phonetic(name)
    return SeedVenue(
        venue_id=venue_id,
        name=name,
        lat=lat,
        lng=lng,
        phone_norm=phone,
        moderation_status=status,
        is_active=is_active,
        norm_name=normalize_text(name),
        phonetic_name=phon,
        skeleton_name=to_consonant_skeleton(phon, is_phonetic=True),
    )


class TestMatcher(unittest.TestCase):
    def test_cross_script_true_positives_strict_within_150m(self) -> None:
        pairs = [
            ("کافه چوب", "Choob Cafe"),
            ("کافه نون", "Noon Cafe"),
            ("کافه لوتوس", "Lotus Cafe"),
            ("کافه توت", "Toot Cafe"),
            ("کافه رود", "Rood Cafe"),
            ("کافه دوستی", "Doosti Cafe"),
            ("کافه گردو", "Gerdoo Cafe"),
            ("کافه لاله", "Lale Cafe"),
            ("کافه لاله", "Laleh Cafe"),
            ("کافه خانه", "Khane Cafe"),
            ("کافه خانه", "Khaneh Cafe"),
            ("کافه پسته", "Peste Cafe"),
            ("کافه ویونا", "Viuna Cafe"),
            ("کافه دیبا", "Diba Cafe"),
            ("کافه مونا", "Mona Cafe"),
            ("کافه لمیز", "Lamiz Coffee"),
            ("کافه سام", "Sam's Cafe"),
            ("کافه شیلا", "Shila"),
            ("کافه ژین", "Zhin Cafe"),
            ("کافه نخل", "Nakhl Cafe"),
        ]
        for fa, en in pairs:
            with self.subTest(fa=fa, en=en):
                sc = compute_name_similarity(fa, en)
                self.assertGreaterEqual(sc, 0.85, f"{fa} vs {en} scored only {sc:.3f}")
                s = _seed("v1", fa, lat=35.7010, lng=51.3915)
                out = match_place_against_seeds(en, 35.7012, 51.3917, [s], spatial_index=build_seed_spatial_index([s]))
                self.assertEqual(out.status, "matched_approved", f"{fa} vs {en} got {out}")

    def test_distinct_venues_do_not_false_match(self) -> None:
        negatives = [
            ("کافه باغ", "کافه کتاب"),
            ("کافه گالری", "کافه تهران"),
            ("کافه بیکری", "کافه بستنی"),
            ("کافه راد", "کافه رود"),
            ("کافه دار", "کافه دور"),
        ]
        for a, b in negatives:
            with self.subTest(a=a, b=b):
                sc = compute_name_similarity(a, b)
                self.assertLess(sc, 0.85, f"{a} vs {b} unexpectedly high: {sc:.3f}")

        # Verify STOP_WORDS fix keeps distinctive nouns separate (not even review_needed at 200m)
        s = _seed("v1", "کافه باغ", lat=35.7010, lng=51.3915)
        out = match_place_against_seeds("کافه کتاب", 35.7025, 51.3915, [s], spatial_index=build_seed_spatial_index([s]))
        self.assertEqual(out.status, "new_candidate")

        s2 = _seed("v2", "کافه گالری", lat=35.7010, lng=51.3915)
        out2 = match_place_against_seeds("کافه تهران", 35.7025, 51.3915, [s2], spatial_index=build_seed_spatial_index([s2]))
        self.assertEqual(out2.status, "new_candidate")

    def test_inactive_pending_rejected_classifications(self) -> None:
        seeds = [
            _seed("approved", "کافه الف", lat=35.70, lng=51.39, status="approved", is_active=1),
            _seed("inactive", "کافه باء", lat=35.71, lng=51.39, status="approved", is_active=0),
            _seed("pending", "کافه جیم", lat=35.72, lng=51.39, status="pending", is_active=1),
            _seed("rejected", "کافه دال", lat=35.73, lng=51.39, status="rejected", is_active=0),
        ]
        idx = build_seed_spatial_index(seeds)
        self.assertEqual(match_place_against_seeds("کافه الف", 35.70, 51.39, seeds, spatial_index=idx).status, "matched_approved")
        self.assertEqual(match_place_against_seeds("کافه باء", 35.71, 51.39, seeds, spatial_index=idx).status, "matched_inactive")
        self.assertEqual(match_place_against_seeds("کافه جیم", 35.72, 51.39, seeds, spatial_index=idx).status, "matched_pending")
        self.assertEqual(match_place_against_seeds("کافه دال", 35.73, 51.39, seeds, spatial_index=idx).status, "matched_rejected")

    def test_spatial_index_covers_2400m_east_west(self) -> None:
        # Place is 2,350m east of seed right across a bucket boundary; phone_norm tier must still find it
        s = _seed("far", "کافه شرق", lat=35.70, lng=51.4199, phone="2188776655")
        idx = build_seed_spatial_index([s])
        # ~0.0260 deg east ≈ 2,350 m at 35.7°N
        out = match_place_against_seeds("کافه شرق", 35.70, 51.4459, [s], phone_norm="2188776655", spatial_index=idx)
        self.assertEqual(out.status, "matched_approved")
        self.assertTrue(out.phone_matched)

    def test_no_coord_seed_only_used_with_phone(self) -> None:
        s = _seed("nocoord", "کافه بدون لوکیشن", lat=None, lng=None, phone="2144332211")
        idx = build_seed_spatial_index([s])
        # Without phone, must stay new_candidate
        self.assertEqual(match_place_against_seeds("کافه بدون لوکیشن", 35.70, 51.39, [s], spatial_index=idx).status, "new_candidate")
        # With matching phone, must resolve
        out = match_place_against_seeds("کافه بدون لوکیشن", 35.70, 51.39, [s], phone_norm="2144332211", spatial_index=idx)
        self.assertEqual(out.status, "matched_approved")


if __name__ == "__main__":
    unittest.main()
