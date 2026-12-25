"""Offline extraction of canonical Google Maps identifiers and coordinates.

Safely handles known edge cases:
- `0x0:0x...` zero-prefix feature IDs (still yield decimal `cid`, skip synthetic `ChIJ` Place ID).
- Non-20-byte/extended Place IDs (returned verbatim when present in URL/payload).
"""

import base64
import re
import struct
from typing import Dict, Optional, Tuple
from urllib.parse import unquote, urlencode, urlsplit

RE_FID = re.compile(r"(?:!1s|^)(0x[0-9a-fA-F]+:0x[0-9a-fA-F]+)")
RE_FID_ANY = re.compile(r"\b(0x[0-9a-fA-F]+:0x[0-9a-fA-F]+)\b")
RE_KGMID = re.compile(r"(?:!16s|kgmid=)(/g/[a-zA-Z0-9_\-]+)")
RE_PLACE_ID = re.compile(r"(?:query_place_id=|place_id:|!19s)(ChIJ[a-zA-Z0-9_\-]+)")
RE_CID_PARAM = re.compile(r"[?&]cid=(\d+)")
RE_PIN_COORDS = re.compile(r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)")
RE_VIEWPORT_COORDS = re.compile(r"/@(-?\d+\.\d+),(-?\d+\.\d+)")


def fid_to_cid_and_place_id(fid: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Derives decimal CID (always) and classic 20-byte Place ID (when safe) from a hex fid."""
    if not fid or ":" not in fid:
        return None, None
    try:
        p1_hex, p2_hex = fid.split(":", 1)
        val1 = int(p1_hex, 16)
        val2 = int(p2_hex, 16)
    except ValueError:
        return None, None

    cid = str(val2) if val2 > 0 else None

    # Edge case: `0x0:0x...` placeholder yields a valid CID, but synthetic ChIJ can break API lookups
    if val1 == 0 or val2 == 0:
        return cid, None

    try:
        raw = b"\x0a\x12\x09" + struct.pack("<Q", val1) + b"\x11" + struct.pack("<Q", val2)
        place_id = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return cid, place_id
    except (struct.error, ValueError):
        return cid, None


def place_url(place: dict) -> Optional[str]:
    """Keep place links or build one from a stable identifier, never from a viewport."""
    url = (place.get("google_maps_url") or "").strip()
    if url.startswith("/maps/"):
        url = "https://www.google.com" + url
    try:
        parts = urlsplit(url)
    except ValueError:
        parts = None
    if (parts and parts.scheme == "https"
            and parts.netloc.lower() in {"www.google.com", "google.com", "maps.google.com"}
            and (re.match(r"^/maps/place/[^/]+", parts.path)
                 or (parts.path in ("/maps", "/maps/") and RE_CID_PARAM.search(url)))):
        return url
    cid = str(place.get("cid") or fid_to_cid_and_place_id(place.get("fid"))[0] or "")
    if re.fullmatch(r"[1-9][0-9]{0,19}", cid):
        return f"https://www.google.com/maps?cid={cid}"
    pid = place.get("place_id")
    if pid and re.fullmatch(r"[A-Za-z0-9_-]{15,}", pid) and place.get("title"):
        query = urlencode({"api": 1, "query": place["title"], "query_place_id": pid})
        return f"https://www.google.com/maps/search/?{query}"
    return None


def extract_place_identifiers(url: Optional[str]) -> Dict[str, Optional[str]]:
    """Extracts fid, cid, place_id, and kgmid from a Google Maps place URL."""
    result: Dict[str, Optional[str]] = {
        "fid": None,
        "cid": None,
        "place_id": None,
        "kgmid": None,
    }
    if not url:
        return result

    decoded = unquote(url)

    m_fid = RE_FID.search(decoded) or RE_FID_ANY.search(decoded)
    if m_fid:
        fid = m_fid.group(1).lower()
        result["fid"] = fid
        cid, derived_pid = fid_to_cid_and_place_id(fid)
        result["cid"] = cid
        result["place_id"] = derived_pid

    # Prefer explicit Place ID if present in URL (handles extended >20-byte IDs safely)
    m_pid = RE_PLACE_ID.search(decoded)
    if m_pid:
        result["place_id"] = m_pid.group(1)

    if not result["cid"]:
        m_cid = RE_CID_PARAM.search(decoded)
        if m_cid:
            result["cid"] = m_cid.group(1)

    m_kg = RE_KGMID.search(decoded)
    if m_kg:
        result["kgmid"] = m_kg.group(1)

    return result


def has_pin_coords(url: Optional[str]) -> bool:
    """Returns True if the URL contains explicit pin coordinates (!3d...!4d...), even percent-encoded."""
    if not url:
        return False
    return RE_PIN_COORDS.search(unquote(url)) is not None


def extract_coords_from_url(url: Optional[str]) -> Tuple[Optional[float], Optional[float]]:
    """Extracts pin coordinates (!3d!4d) first, falling back to viewport (/@lat,lng)."""
    if not url:
        return None, None
    decoded = unquote(url)
    m_pin = RE_PIN_COORDS.search(decoded)
    if m_pin:
        try:
            return float(m_pin.group(1)), float(m_pin.group(2))
        except ValueError:
            pass
    m_vp = RE_VIEWPORT_COORDS.search(decoded)
    if m_vp:
        try:
            return float(m_vp.group(1)), float(m_vp.group(2))
        except ValueError:
            pass
    return None, None
