"""Tehran urban polygon mask and Adaptive Quadtree grid generator.

- Approximates Tehran urban boundary (excludes northern Alborz mountain slopes
  and empty desert fringes to avoid wasting ~35-40% of queries).
- Supports 15% overlap buffering between adjacent cells so border venues aren't missed.
- Splits saturated cells into 4 quadrants cleanly while preserving parent/child IDs.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

# Simplified urban Tehran polygon (lat, lng) covering Districts 1-22 + Rey/Tehranpars/Chitgar
TEHRAN_URBAN_POLYGON: List[Tuple[float, float]] = [
    (35.835, 51.280),  # NW foothills (Shahran / Hesarak)
    (35.835, 51.435),  # North (Tajrish / Darband / Niavaran)
    (35.815, 51.555),  # NE (Sohanak / Ozgol / Lavizan edge)
    (35.755, 51.605),  # East (Hakimiyeh / Tehranpars east)
    (35.665, 51.570),  # SE (Afsariyeh / Khavaran)
    (35.575, 51.480),  # South (Shahr-e Rey / Dowlatabad)
    (35.585, 51.345),  # SW (Baghershahr / Khalazir edge)
    (35.650, 51.175),  # West-South (Shadabad / Tehransar)
    (35.720, 51.105),  # West (Vardavard / Chitgar)
    (35.785, 51.165),  # NW (Chitgar Lake / Olympic Village)
]


def point_in_polygon(lat: float, lng: float, polygon: List[Tuple[float, float]] = TEHRAN_URBAN_POLYGON) -> bool:
    """Ray-casting point-in-polygon check."""
    inside = False
    n = len(polygon)
    j = n - 1
    for i in range(n):
        yi, xi = polygon[i]
        yj, xj = polygon[j]
        if ((yi > lat) != (yj > lat)) and (lng < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def cell_intersects_polygon(
    lat_min: float,
    lat_max: float,
    lng_min: float,
    lng_max: float,
    polygon: List[Tuple[float, float]] = TEHRAN_URBAN_POLYGON,
) -> bool:
    """Checks center, 4 corners, and 4 edge midpoints against the Tehran polygon."""
    mid_lat = (lat_min + lat_max) / 2.0
    mid_lng = (lng_min + lng_max) / 2.0
    samples = [
        (mid_lat, mid_lng),
        (lat_min, lng_min),
        (lat_min, lng_max),
        (lat_max, lng_min),
        (lat_max, lng_max),
        (mid_lat, lng_min),
        (mid_lat, lng_max),
        (lat_min, mid_lng),
        (lat_max, mid_lng),
    ]
    return any(point_in_polygon(lat, lng, polygon) for lat, lng in samples)


def meters_to_lat_lng_delta(meters: float, ref_lat: float = 35.7) -> Tuple[float, float]:
    """Converts ground meters into (d_lat, d_lng) degrees at reference latitude."""
    d_lat = meters / 111_320.0
    d_lng = meters / (111_320.0 * math.cos(math.radians(ref_lat)))
    return d_lat, d_lng


def generate_initial_grid(
    bbox: Tuple[float, float, float, float],
    *,
    keyword: str,
    hl: str,
    wave: int = 1,
    zoom: int = 15,
    cell_width_m: float = 3200.0,
    cell_height_m: float = 2900.0,
    overlap_ratio: float = 0.15,
    use_tehran_polygon: bool = True,
) -> List[Dict[str, Any]]:
    """Generates initial grid cells clipped to Tehran urban polygon with overlap."""
    min_lat, min_lng, max_lat, max_lng = bbox
    ref_lat = (min_lat + max_lat) / 2.0
    d_lat, _ = meters_to_lat_lng_delta(cell_height_m, ref_lat)
    _, d_lng = meters_to_lat_lng_delta(cell_width_m, ref_lat)

    step_lat = d_lat * (1.0 - overlap_ratio)
    step_lng = d_lng * (1.0 - overlap_ratio)

    cells: List[Dict[str, Any]] = []
    row = 0
    lat = min_lat
    while lat < max_lat:
        col = 0
        lng = min_lng
        c_lat_max = min(lat + d_lat, max_lat)
        while lng < max_lng:
            c_lng_max = min(lng + d_lng, max_lng)
            if not use_tehran_polygon or cell_intersects_polygon(lat, c_lat_max, lng, c_lng_max):
                cell_id = f"w{wave}_{hl}_{keyword}_d0_r{row:02d}c{col:02d}"
                cells.append(
                    {
                        "cell_id": cell_id,
                        "parent_id": None,
                        "depth": 0,
                        "wave": wave,
                        "keyword": keyword,
                        "hl": hl,
                        "lat_min": round(lat, 6),
                        "lat_max": round(c_lat_max, 6),
                        "lng_min": round(lng, 6),
                        "lng_max": round(c_lng_max, 6),
                        "center_lat": round((lat + c_lat_max) / 2.0, 6),
                        "center_lng": round((lng + c_lng_max) / 2.0, 6),
                        "zoom": zoom,
                        "use_polygon": 1 if use_tehran_polygon else 0,
                    }
                )
            lng += step_lng
            col += 1
        lat += step_lat
        row += 1
    return cells


def split_cell_quadtree(
    cell: Dict[str, Any],
    max_zoom: int = 18,
    overlap_ratio: float = 0.15,
    clip_bbox: Optional[Tuple[float, float, float, float]] = None,
    use_tehran_polygon: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    """Splits a saturated cell into 4 overlapping child quadrants (SW, SE, NW, NE)."""
    next_zoom = min(int(cell["zoom"]) + 1, max_zoom)
    next_depth = int(cell["depth"]) + 1
    apply_polygon = bool(cell.get("use_polygon", 1)) if use_tehran_polygon is None else use_tehran_polygon

    lat_min, lat_max = float(cell["lat_min"]), float(cell["lat_max"])
    lng_min, lng_max = float(cell["lng_min"]), float(cell["lng_max"])
    mid_lat = (lat_min + lat_max) / 2.0
    mid_lng = (lng_min + lng_max) / 2.0
    pad_lat = ((lat_max - lat_min) / 2.0) * (overlap_ratio / 2.0)
    pad_lng = ((lng_max - lng_min) / 2.0) * (overlap_ratio / 2.0)

    def _clip(la1: float, la2: float, ln1: float, ln2: float) -> Tuple[float, float, float, float]:
        if not clip_bbox:
            return la1, la2, ln1, ln2
        b_min_lat, b_min_lng, b_max_lat, b_max_lng = clip_bbox
        return max(b_min_lat, la1), min(b_max_lat, la2), max(b_min_lng, ln1), min(b_max_lng, ln2)

    quadrants = [
        ("sw", *_clip(lat_min - pad_lat, mid_lat + pad_lat, lng_min - pad_lng, mid_lng + pad_lng)),
        ("se", *_clip(lat_min - pad_lat, mid_lat + pad_lat, mid_lng - pad_lng, lng_max + pad_lng)),
        ("nw", *_clip(mid_lat - pad_lat, lat_max + pad_lat, lng_min - pad_lng, mid_lng + pad_lng)),
        ("ne", *_clip(mid_lat - pad_lat, lat_max + pad_lat, mid_lng - pad_lng, lng_max + pad_lng)),
    ]

    children: List[Dict[str, Any]] = []
    for tag, q_lat_min, q_lat_max, q_lng_min, q_lng_max in quadrants:
        if apply_polygon and not cell_intersects_polygon(q_lat_min, q_lat_max, q_lng_min, q_lng_max):
            continue
        children.append(
            {
                "cell_id": f"{cell['cell_id']}_{tag}",
                "parent_id": cell["cell_id"],
                "depth": next_depth,
                "wave": int(cell["wave"]),
                "keyword": cell["keyword"],
                "hl": cell["hl"],
                "lat_min": round(q_lat_min, 6),
                "lat_max": round(q_lat_max, 6),
                "lng_min": round(q_lng_min, 6),
                "lng_max": round(q_lng_max, 6),
                "center_lat": round((q_lat_min + q_lat_max) / 2.0, 6),
                "center_lng": round((q_lng_min + q_lng_max) / 2.0, 6),
                "zoom": next_zoom,
                "use_polygon": 1 if apply_polygon else 0,
            }
        )
    return children
