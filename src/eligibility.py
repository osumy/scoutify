"""Screen unmatched discoveries. Keep uncertain evidence available for manual review."""

import math
import re
from typing import Mapping, Any

from config import TEHRAN_BBOX
from src.grid import point_in_polygon
from src.ids import place_url
from src.normalizer import normalize_text


CAFE_TYPES = {
    "کافه", "کافی شاپ", "کافیشاپ", "کافه رستوران", "رستوران کافه", "کافه شکلات",
    "cafe", "coffee shop", "coffeehouse", "cafe restaurant", "espresso bar",
    "coffee store and cafe",
}
UNRELATED = {
    "کارواش", "تعمیرگاه خودرو", "فروشگاه مبلمان", "فروشگاه تلفن همراه", "فروشگاه ابزار",
    "فروشگاه پوشاک زنانه", "کافی نت", "کافینت", "دفتر شرکت", "فروشگاه مصالح ساختمانی",
    "car wash", "auto repair shop", "mobile phone shop", "cell phone store", "furniture store",
    "internet cafe", "internet shop", "corporate office", "hardware store", "tool store",
}


def valid_pin(p: Mapping[str, Any]) -> bool:
    lat, lng = p.get("lat"), p.get("lng")
    return (p.get("coord_source") == "pin" and all(type(v) in (int, float) and math.isfinite(v)
                                              for v in (lat, lng))
            and -90 <= lat <= 90 and -180 <= lng <= 180 and (lat, lng) != (0, 0))


def usable_discovery(p: Mapping[str, Any]) -> bool:
    return bool(not p.get("is_sponsored") and p.get("organic_verified", p.get("source") != "rpc")
                and normalize_text(p.get("title"), remove_stop_words=False)
                and valid_pin(p) and place_url(p))


def screen_candidate(p: Mapping[str, Any]) -> tuple[str, str | None]:
    if p["is_perm_closed"]:
        return "excluded", "permanently_closed"
    if not valid_pin(p):
        return "review_needed", "unverified_coordinates"
    lat, lng = p["lat"], p["lng"]
    south, west, north, east = TEHRAN_BBOX
    if not (south <= lat <= north and west <= lng <= east):
        return "excluded", "outside_tehran_bbox"
    types = {
        normalize_text(part.lower().replace("é", "e"), remove_stop_words=False)
        for part in re.split("[,،;/·]", p["category"] or "")
    }
    if types & UNRELATED:
        if types & CAFE_TYPES:
            return "review_needed", "conflicting_categories"
        return "excluded", "unrelated_category"
    if not point_in_polygon(lat, lng):
        return "review_needed", "outside_urban_polygon"
    if p["is_temp_closed"]:
        return "review_needed", "temporarily_closed"
    if not p["seen_organic"]:
        return "review_needed", "unverified_organic"
    title = normalize_text(p["title"], remove_stop_words=False)
    if not title:
        return "review_needed", "missing_title"
    if not place_url(p):
        return "review_needed", "missing_place_url"
    if title in CAFE_TYPES or any(term in title for term in (
        "تجهیزات", "لوازم کافه", "ظروف", "کافی نت", "کافینت", "مارکت", "یخ فروشی",
        "پخش قهوه", "آموزشگاه", "اموزشگاه", "internet cafe", "coffee equipment", "supplies",
    )):
        return "review_needed", "ambiguous_title"
    if not types & CAFE_TYPES:
        if any(term in title for term in ("کافه", "کافی شاپ", "cafe", "coffee")):
            return "review_needed", "cafe_name_only"
        return "review_needed", "uncertain_category"
    return "new_candidate", None
