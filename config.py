"""Configuration for Scoutify: Tehran Google Maps venue discovery (Level 1)."""

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import List, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = PROJECT_ROOT / "logs"

# Latest refactored PostgreSQL dump (read-only input for extract_seed_db.py)
# Override via SCOUTIFY_SQL_DUMP environment variable or --sql CLI flag.
DEFAULT_SQL_DUMP_PATH = Path(os.environ.get("SCOUTIFY_SQL_DUMP", str(DATA_DIR / "cafochino_backup.sql")))
SEED_DB_PATH = DATA_DIR / "seed_venues.db"
SCOUTIFY_DB_PATH = DATA_DIR / "scoutify.db"

# Tehran metro bounding box (validated against cafochino_backup.sql)
TEHRAN_BBOX: Tuple[float, float, float, float] = (35.45, 51.05, 35.90, 51.70)  # min_lat, min_lng, max_lat, max_lng

# Adaptive Quadtree parameters
START_ZOOM: int = 15          # ~3.4 x 3.1 km visible map area at 1280x800 (35.7°N)
MAX_ZOOM: int = 18            # ~0.40 x 0.36 km (0 cells >=95 seed venues at z18!)
OVERLAP_RATIO: float = 0.15   # 15% overlap between adjacent cells
SPLIT_IN_BOUNDS_CAP: int = 95
SPLIT_RAW_CAP: int = 110
MAX_CELL_ATTEMPTS: int = 3

# Keywords (waved)
KEYWORDS_WAVE_1: List[str] = ["کافه"]
KEYWORDS_WAVE_2: List[str] = ["کافه رستوران", "کافی شاپ"]
KEYWORDS_WAVE_3: List[str] = ["cafe", "coffee shop"]

# Pre-baked consent cookies (avoid EU/GDPR interstitial walls)
CONSENT_COOKIES = [
    {
        "name": "SOCS",
        "value": "CAESNQgDEitwSgJBUhADGgEGATAW",
        "domain": ".google.com",
        "path": "/",
    },
    {
        "name": "CONSENT",
        "value": "YES+",
        "domain": ".google.com",
        "path": "/",
    },
]


@dataclass
class PacingConfig:
    viewport_width: int = 1280
    viewport_height: int = 800
    cell_delay_min: float = 5.0
    cell_delay_max: float = 9.0
    scroll_delay_min: float = 1.5
    scroll_delay_max: float = 2.8
    max_scrolls_per_cell: int = 16
    static_height_stop_count: int = 3
    batch_cooldown_every: int = 25
    batch_cooldown_seconds: float = 90.0
    recycle_context_every: int = 15
    recycle_browser_every: int = 150
    page_timeout_ms: int = 30_000
    # Do NOT blanket-block font or image — only media to keep layout & network realistic
    blocked_resource_types: Tuple[str, ...] = ("media",)
    max_rpc_payload_bytes: int = 10 * 1024 * 1024  # 10 MB guard before json.loads
    consent_redirect_limit: int = 3
    empty_feeds_trip_limit: int = 2
    parse_errors_trip_limit: int = 5
    locales_to_test: List[str] = field(default_factory=lambda: ["fa", "en"])
