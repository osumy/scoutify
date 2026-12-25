"""Safe parsing helpers for Google Maps `tbm=map` payloads and feed DOM cards.

Security & robustness guarantees:
- Anchored XSSI prefix stripping (`^)]}'\\s*\\n?`).
- Strict byte-size cap before `json.loads`.
- No `eval`/`pickle`.
- Structural/heuristic extraction rather than brittle hardcoded array indices.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from src.ids import extract_coords_from_url, extract_place_identifiers

XSSI_PREFIX_RE = re.compile(r"^\)\]\}'\s*,?\s*\n?")
FID_STRICT_RE = re.compile(r"^0x[0-9a-fA-F]+:0x[0-9a-fA-F]+$")
KGMID_STRICT_RE = re.compile(r"^/g/[a-zA-Z0-9_\-]+$")
PLACE_ID_STRICT_RE = re.compile(r"^ChIJ[a-zA-Z0-9_\-]{15,}$")


def safe_load_gmaps_json(raw_text: str, max_bytes: int = 10 * 1024 * 1024) -> Optional[Any]:
    """Safely strips Google's XSSI prefix and parses JSON within size limits."""
    if not raw_text:
        return None
    if len(raw_text.encode("utf-8", errors="ignore")) > max_bytes:
        return None
    cleaned = XSSI_PREFIX_RE.sub("", raw_text, count=1)
    try:
        return json.loads(cleaned)
    except (json.JSONDecodeError, RecursionError, ValueError):
        return None


def _looks_like_coords_pair(obj: Any) -> Optional[Tuple[float, float]]:
    """Detects `[None, None, lat, lng]` coordinate sub-arrays used inside Google Maps RPC items."""
    if (
        isinstance(obj, list)
        and len(obj) >= 4
        and obj[0] is None
        and obj[1] is None
        and isinstance(obj[2], (int, float))
        and isinstance(obj[3], (int, float))
    ):
        lat, lng = float(obj[2]), float(obj[3])
        if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0 and not (lat == 0.0 and lng == 0.0):
            return lat, lng
    return None


def extract_rpc_stats_and_places(payload: Any) -> List[Dict[str, Any]]:
    """Heuristically walks a decoded `tbm=map` payload to extract place records.

    Avoids hardcoding root indices like `data[64]` so it survives minor schema shifts.
    """
    found: Dict[str, Dict[str, Any]] = {}

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 14:
            return
        if isinstance(node, list):
            # Typical place record array contains a hex fid string (0x...:0x...) near index 10
            if 12 <= len(node) <= 300:
                fid = None
                for elem in node[:20]:
                    if isinstance(elem, str) and FID_STRICT_RE.match(elem):
                        fid = elem.lower()
                        break
                if fid:
                    title = node[11] if len(node) > 11 and isinstance(node[11], str) else None
                    # Find coordinates array nearby
                    lat, lng = None, None
                    for elem in node[:16]:
                        cp = _looks_like_coords_pair(elem)
                        if cp:
                            lat, lng = cp
                            break
                    # Find category list (list of strings like ['Cafe', 'Coffee shop'])
                    categories = None
                    if len(node) > 13 and isinstance(node[13], list) and all(isinstance(x, str) for x in node[13]):
                        categories = ", ".join(node[13])
                    # Find rating & review count heuristically if present in classic slot
                    rating = None
                    reviews_count = None
                    if len(node) > 4 and isinstance(node[4], list) and len(node[4]) >= 9:
                        r_val = node[4][7]
                        c_val = node[4][8]
                        if isinstance(r_val, (int, float)) and not isinstance(r_val, bool) and 0 < r_val <= 5:
                            rating = float(r_val)
                        if isinstance(c_val, int) and not isinstance(c_val, bool) and c_val >= 0:
                            reviews_count = int(c_val)
                    # Address snippet from classic Google Maps RPC slots (18 full / 39 short)
                    address_snippet = None
                    for idx in (18, 39):
                        if len(node) > idx and isinstance(node[idx], str):
                            cand = node[idx].strip()
                            if (
                                cand
                                and cand != title
                                and not cand.startswith(("0x", "/", "http://", "https://"))
                            ):
                                address_snippet = cand
                                break
                    # Place ID / KGMID and closure markers in shallow elements
                    place_id = None
                    kgmid = None
                    is_perm_closed = 0
                    is_temp_closed = 0

                    def _scan_flags(val: Any, d: int = 0) -> None:
                        nonlocal is_perm_closed, is_temp_closed
                        if d > 2:
                            return
                        if isinstance(val, str):
                            low = val.lower()
                            if (
                                "permanently closed" in low
                                or "بسته شده به صورت دائمی" in val
                                or "دائماً بسته" in val
                            ):
                                is_perm_closed = 1
                            if (
                                "temporarily closed" in low
                                or "بسته شده موقتاً" in val
                                or "موقتاً بسته" in val
                            ):
                                is_temp_closed = 1
                        elif isinstance(val, list):
                            for item in val[:40]:
                                _scan_flags(item, d + 1)

                    for elem in node:
                        if isinstance(elem, str):
                            if not place_id and PLACE_ID_STRICT_RE.match(elem):
                                place_id = elem
                            elif not kgmid and KGMID_STRICT_RE.match(elem):
                                kgmid = elem
                            else:
                                _scan_flags(elem, 0)
                        elif isinstance(elem, list):
                            _scan_flags(elem, 1)

                    if title:
                        entry = found.setdefault(
                            fid,
                            {
                                "fid": fid,
                                "place_id": place_id,
                                "kgmid": kgmid,
                                "title": title,
                                "category": categories,
                                "address_snippet": address_snippet,
                                "lat": lat,
                                "lng": lng,
                                "rating": rating,
                                "reviews_count": reviews_count,
                                "is_perm_closed": is_perm_closed,
                                "is_temp_closed": is_temp_closed,
                                "source": "rpc",
                            },
                        )
                        if not entry.get("place_id") and place_id:
                            entry["place_id"] = place_id
                        if not entry.get("kgmid") and kgmid:
                            entry["kgmid"] = kgmid
                        if not entry.get("address_snippet") and address_snippet:
                            entry["address_snippet"] = address_snippet
                        if entry.get("lat") is None and lat is not None:
                            entry["lat"], entry["lng"] = lat, lng
                        if is_perm_closed:
                            entry["is_perm_closed"] = 1
                        if is_temp_closed:
                            entry["is_temp_closed"] = 1
                    return  # Don't recurse deep inside an already-matched place record

            for child in node:
                if isinstance(child, (list, dict)):
                    walk(child, depth + 1)
        elif isinstance(node, dict):
            for v in node.values():
                if isinstance(v, (list, dict)):
                    walk(v, depth + 1)

    walk(payload)
    return list(found.values())


def parse_dom_feed_cards(raw_cards: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalizes place card dicts extracted from `div[role="feed"]` in the browser DOM."""
    results: List[Dict[str, Any]] = []
    for card in raw_cards:
        href = card.get("href") or ""
        ids = extract_place_identifiers(href)
        lat, lng = extract_coords_from_url(href)
        is_pin_coord = "!3d" in href and "!4d" in href
        title = (card.get("title") or "").strip() or None
        if not ids["fid"] and not ids["place_id"] and not title:
            continue
        results.append(
            {
                "fid": ids["fid"],
                "cid": ids["cid"],
                "place_id": ids["place_id"],
                "kgmid": ids["kgmid"],
                "title": title,
                "category": card.get("category"),
                "rating": card.get("rating"),
                "reviews_count": card.get("reviews_count"),
                "address_snippet": card.get("address"),
                "is_sponsored": 1 if card.get("is_sponsored") else 0,
                "is_perm_closed": 1 if card.get("is_perm_closed") else 0,
                "is_temp_closed": 1 if card.get("is_temp_closed") else 0,
                "lat": lat,
                "lng": lng,
                "coord_source": "pin" if is_pin_coord else ("viewport" if lat is not None else "none"),
                "google_maps_url": href,
                "source": "dom",
            }
        )
    return results
