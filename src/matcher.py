"""Dual-threshold Strict/Loose matcher against refactored `seed_venues.db` (UUID `venue_id`).

Multi-way output classification:
- `matched_approved`: STRICT match to an active/approved venue already in DB.
- `matched_pending`:  STRICT match to an active/pending venue already in DB.
- `matched_inactive`: STRICT match to an inactive (`is_active = 0`) venue in DB.
- `matched_rejected`: STRICT match to a venue previously rejected in DB.
- `review_needed`:    LOOSE borderline match (needs quick human review).
- `new_candidate`:    No match found — genuinely new Tehran cafe candidate for Level 2!
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Tuple

from rapidfuzz import fuzz

from src.normalizer import (
    is_cross_script,
    normalize_text,
    to_consonant_skeleton,
    to_cross_script_phonetic,
    to_phonetic,
)

# At 35.7°N, 0.030° lat ≈ 3,340 m and 0.030° lng ≈ 2,711 m — both strictly > 2,500 m cutoff.
DEFAULT_BUCKET_DEG: float = 0.030


@dataclass
class SeedVenue:
    venue_id: str
    name: str
    lat: Optional[float]
    lng: Optional[float]
    phone_norm: Optional[str]
    moderation_status: str
    is_active: int
    norm_name: str = ""
    phonetic_name: str = ""
    skeleton_name: str = ""


@dataclass
class MatchOutcome:
    matched_venue_id: Optional[str]
    status: str           # matched_approved | matched_pending | matched_inactive | matched_rejected | review_needed | new_candidate
    match_tier: str       # strict | loose | none
    name_score: float
    dist_m: Optional[float]
    phone_matched: bool
    composite_score: float
    matched_seed_name: Optional[str]
    matched_seed_status: Optional[str]


def haversine_m(lat1: Optional[float], lng1: Optional[float], lat2: Optional[float], lng2: Optional[float]) -> Optional[float]:
    if None in (lat1, lng1, lat2, lng2):
        return None
    if not (-90 <= lat1 <= 90 and -180 <= lng1 <= 180 and -90 <= lat2 <= 90 and -180 <= lng2 <= 180):
        return None
    if (lat1 == 0.0 and lng1 == 0.0) or (lat2 == 0.0 and lng2 == 0.0):
        return None
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(math.sqrt(a))


def compute_name_similarity(
    name_a: str,
    name_b: str,
    norm_a: Optional[str] = None,
    norm_b: Optional[str] = None,
    phon_a: Optional[str] = None,
    phon_b: Optional[str] = None,
    skel_a: Optional[str] = None,
    skel_b: Optional[str] = None,
) -> float:
    na = norm_a if norm_a is not None else normalize_text(name_a)
    nb = norm_b if norm_b is not None else normalize_text(name_b)
    if not na or not nb:
        return 0.0

    direct = fuzz.ratio(na, nb) / 100.0
    joined = fuzz.ratio(na.replace(" ", ""), nb.replace(" ", "")) / 100.0

    pa = phon_a if phon_a is not None else to_phonetic(name_a)
    pb = phon_b if phon_b is not None else to_phonetic(name_b)
    phon = (fuzz.ratio(pa.replace(" ", ""), pb.replace(" ", "")) / 100.0) if (pa and pb) else 0.0

    cross = is_cross_script(na, nb)

    # Cross-script phonetic bridging (ONLY for Persian↔English so same-script pairs
    # like `راد`/`رود` and `دار`/`دور` never collapse into each other!).
    cross_phon_score = 0.0
    cross_skel_score = 0.0
    if cross and pa and pb:
        xa = to_cross_script_phonetic(na, pa)
        xb = to_cross_script_phonetic(nb, pb)
        xa_j, xb_j = xa.replace(" ", ""), xb.replace(" ", "")
        if xa_j and xb_j:
            raw_xphon = fuzz.ratio(xa_j, xb_j) / 100.0
            # Cap below 0.95 long-distance tier for short words (<=3 chars)
            xcap = 0.94 if min(len(xa_j), len(xb_j)) >= 4 else 0.90
            cross_phon_score = raw_xphon * xcap

        # Vowel-less skeleton keeping `v` (bridged Persian `و` <-> English `oo`/`ou`/`u`/`o`)
        xsa = to_consonant_skeleton(xa, is_phonetic=True, keep_v=True)
        xsb = to_consonant_skeleton(xb, is_phonetic=True, keep_v=True)
        if min(len(xsa), len(xsb)) >= 3:
            raw_xs = fuzz.ratio(xsa, xsb) / 100.0
            xscap = 0.92 if min(len(xsa), len(xsb)) >= 4 else 0.89
            cross_skel_score = raw_xs * xscap

    # Guarded standard consonant-skeleton similarity (strips all vowels including English `o`/`u`)
    # Requires >=3 consonants and caps score so unrelated short names don't hit 0.95 long-distance tier.
    skel_score = 0.0
    sa = skel_a if skel_a is not None else to_consonant_skeleton(pa, is_phonetic=True)
    sb = skel_b if skel_b is not None else to_consonant_skeleton(pb, is_phonetic=True)
    if min(len(sa), len(sb)) >= 3:
        raw_skel = fuzz.ratio(sa, sb) / 100.0
        # Handle trailing Persian و (v) acting as vowel u/oo even when cross-script isn't triggered
        sa2 = sa[:-1] if sa.endswith("v") and len(sa) > 3 else sa
        sb2 = sb[:-1] if sb.endswith("v") and len(sb) > 3 else sb
        if sa2 != sa or sb2 != sb:
            raw_skel = max(raw_skel, fuzz.ratio(sa2, sb2) / 100.0)
        cap = 0.92 if min(len(sa), len(sb)) >= 4 else 0.88
        skel_score = raw_skel * cap

    # Guarded token containment: cap below strict 0.85 so single shared neighborhood tokens go to review_needed
    token_score = 0.0
    shorter = na if len(na) <= len(nb) else nb
    if len(shorter.replace(" ", "")) >= 3:
        token_score = fuzz.token_set_ratio(na, nb) / 100.0 * 0.83

    return max(direct, joined, phon, cross_phon_score, cross_skel_score, skel_score, token_score)


def check_phone_match(phone_a: Optional[str], phone_b: Optional[str]) -> bool:
    """Stricter 8-digit trailing match for Tehran landlines/mobiles (7-digit fallback)."""
    if not phone_a or not phone_b:
        return False
    min_len = 8 if (len(phone_a) >= 8 and len(phone_b) >= 8) else 7
    return len(phone_a) >= min_len and len(phone_b) >= min_len and phone_a[-min_len:] == phone_b[-min_len:]


def evaluate_pair(
    title: str,
    lat: Optional[float],
    lng: Optional[float],
    phone_norm: Optional[str],
    seed: SeedVenue,
    norm_title: str,
    phon_title: str,
    skel_title: Optional[str] = None,
) -> Optional[Tuple[str, float, Optional[float], bool, float]]:
    dist = haversine_m(lat, lng, seed.lat, seed.lng)
    if dist is not None and dist > 2500.0:
        return None

    name_score = compute_name_similarity(
        title,
        seed.name,
        norm_title,
        seed.norm_name,
        phon_title,
        seed.phonetic_name,
        skel_title,
        seed.skeleton_name or None,
    )
    phone_hit = check_phone_match(phone_norm, seed.phone_norm)

    if dist is None:
        dist_score = 0.2
    elif dist <= 30.0:
        dist_score = 1.0
    elif dist >= 1000.0:
        dist_score = 0.0
    else:
        dist_score = 1.0 - (dist - 30.0) / 970.0

    composite = 0.65 * name_score + 0.35 * dist_score + (0.15 if phone_hit else 0.0)

    # STRICT tier
    if (
        (phone_hit and name_score >= 0.45 and (dist is None or dist <= 2500.0))
        or (dist is not None and dist <= 150.0 and name_score >= 0.85)
        or (dist is not None and dist <= 350.0 and name_score >= 0.95)
    ):
        return ("strict", name_score, dist, phone_hit, composite)

    # LOOSE tier (human review)
    if (
        (dist is not None and dist <= 500.0 and name_score >= 0.60)
        or (dist is not None and dist <= 1500.0 and name_score >= 0.80)
        or (dist is not None and dist <= 80.0 and name_score >= 0.50)
    ):
        return ("loose", name_score, dist, phone_hit, composite)

    return None


def build_seed_spatial_index(seeds: List[SeedVenue], bucket_deg: float = DEFAULT_BUCKET_DEG) -> dict:
    """Simple stdlib grid index (~3.3 km lat x ~2.7 km lng buckets at 35.7°N).

    Seeds missing coordinates are stored under the `None` key so they remain reachable
    when evaluating places (e.g. if phone_norm is ever supplied).
    """
    index: dict = {}
    for s in seeds:
        if s.lat is None or s.lng is None:
            index.setdefault(None, []).append(s)
            continue
        key = (int(math.floor(s.lat / bucket_deg)), int(math.floor(s.lng / bucket_deg)))
        index.setdefault(key, []).append(s)
    return index


def match_place_against_seeds(
    title: str,
    lat: Optional[float],
    lng: Optional[float],
    seeds: List[SeedVenue],
    phone_norm: Optional[str] = None,
    spatial_index: Optional[dict] = None,
    bucket_deg: float = DEFAULT_BUCKET_DEG,
) -> MatchOutcome:
    """Finds the best matching SeedVenue for a discovered Google Maps place."""
    norm_title = normalize_text(title)
    phon_title = to_phonetic(title)
    skel_title = to_consonant_skeleton(phon_title, is_phonetic=True)

    best_tuple = None
    best_seed: Optional[SeedVenue] = None

    has_coords = (lat is not None and lng is not None
                  and -90 <= lat <= 90 and -180 <= lng <= 180 and (lat, lng) != (0, 0))
    if not has_coords and not phone_norm:
        return MatchOutcome(None, "review_needed", "none", 0.0, None, False, 0.0, None, None)
    if has_coords and spatial_index is not None:
        bx = int(math.floor(lat / bucket_deg))
        by = int(math.floor(lng / bucket_deg))
        candidates: List[SeedVenue] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                candidates.extend(spatial_index.get((bx + dx, by + dy), ()))
        # Only pull coordinate-less seeds if phone matching is requested (non-phone rules need distance)
        if phone_norm:
            candidates.extend(spatial_index.get(None, ()))
    else:
        candidates = seeds

    for s in candidates:
        if has_coords and s.lat is not None and s.lng is not None:
            if abs(s.lat - lat) > 0.024 or abs(s.lng - lng) > 0.030:
                continue
        res = evaluate_pair(title, lat, lng, phone_norm, s, norm_title, phon_title, skel_title)
        if not res:
            continue
        tier, nscore, dist, phit, comp = res
        rank_key = (1 if tier == "strict" else 0, 1 if phit else 0, comp, -(dist if dist is not None else 99999.0))
        if best_tuple is None or rank_key > best_tuple[0]:
            best_tuple = (rank_key, tier, nscore, dist, phit, comp)
            best_seed = s

    if best_tuple is None or best_seed is None:
        return MatchOutcome(
            matched_venue_id=None,
            status="new_candidate" if has_coords else "review_needed",
            match_tier="none",
            name_score=0.0,
            dist_m=None,
            phone_matched=False,
            composite_score=0.0,
            matched_seed_name=None,
            matched_seed_status=None,
        )

    _, tier, nscore, dist, phit, comp = best_tuple
    if tier == "strict":
        if best_seed.moderation_status == "rejected":
            status = "matched_rejected"
        elif not best_seed.is_active:
            status = "matched_inactive"
        elif best_seed.moderation_status == "pending":
            status = "matched_pending"
        elif best_seed.moderation_status == "approved":
            status = "matched_approved"
        else:
            status = "review_needed"
    else:
        status = "review_needed"

    return MatchOutcome(
        matched_venue_id=best_seed.venue_id,
        status=status,
        match_tier=tier,
        name_score=round(nscore, 4),
        dist_m=round(dist, 1) if dist is not None else None,
        phone_matched=phit,
        composite_score=round(comp, 4),
        matched_seed_name=best_seed.name,
        matched_seed_status=best_seed.moderation_status,
    )
