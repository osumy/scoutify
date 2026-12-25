# Scoutify: Adaptive Quadtree Google Maps Venue Discovery ☕🗺️

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![Patchright](https://img.shields.io/badge/browser-patchright-green.svg)](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python)
[![SQLite WAL](https://img.shields.io/badge/storage-sqlite3%20WAL-lightgrey.svg)](https://www.sqlite.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A zero-login, Adaptive Quadtree discovery pipeline designed to systematically explore **Tehran** on Google Maps, capture cafes and cafe-restaurants via **`tbm=map` RPC interception**, and reconcile discoveries against an existing PostgreSQL/SQLite venue database to surface genuinely **new venue candidates** for downstream enrichment (e.g., [Mapify](https://github.com/osumy/mapify) and [Matchify](https://github.com/osumy/matchify)).

---

## 🌟 Key Features

- **Zero-Login & Patchright Stealth:** Uses [`patchright`](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python) (driver-patched Playwright/Chromium) with pre-seeded consent cookies (`SOCS`, `CONSENT=YES+`) and `Asia/Tehran` timezone alignment—no Google account required.
- **Adaptive Quadtree Over Tehran Polygon:** Clips the initial grid (`z=15`, ~`3.2 × 2.9 km`, 15% overlap) to Tehran's urban polygon (`178` initial cells) and automatically subdivides saturated cells down to **`z=18`** (~`400 × 363 m`) whenever **organic in-bounds** results approach Google Maps' ~120-result ceiling.
- **`tbm=map` RPC Interception (Primary) + DOM (Complement):** Captures paginated 20-item JSON batches directly from network responses (reliably outperforming virtual-scrolled DOM card counts in live tests) with anchored XSSI stripping (`^\)\]\}'\s*,?\s*\n?`) and `content-length` memory guards.
- **Offline Canonical ID Decoding:** Safely derives decimal `cid` and classic 20-byte `place_id` (`ChIJ...`) from hex `fid` (`0x...:0x...`) without extra network requests—properly handling `0x0:...` zero-prefix placeholders and preserving explicit extended Place IDs.
- **Trap-Hardened Scraping Pipeline:**
  - **Organic-wins sponsored filtering:** Captures DOM cards incrementally before/during/after scrolling with multi-signal ad detection (ad attributes/links, exact normalized badge text outside title elements, top-line badges, and card `aria-label`s) plus alias-aware RPC/DOM merging so ads never inflate saturation counts, trigger false splits, or pollute `new_candidates.csv`. If a venue runs an ad *and* appears organically, organic wins.
  - **Viewport-bleed protection:** Splits cells strictly on organic **in-bounds** count (ignoring Google's outer-edge bleed in sparse areas).
  - **Single-place redirect handling:** Extracts venues directly when Google skips `div[role="feed"]` and redirects to `/maps/place/...`.
  - **Localized end-of-list + RPC-aware scrolling:** Handles both Persian and English end markers, waits for pagination RPCs before counting static stalls, and tracks `incomplete_scroll_cells` and `capped_max_zoom_cells`.
  - **Fail-fast circuit breaker:** Halts cleanly and checkpoints `retry_later` / `failed` (with `MAX_CELL_ATTEMPTS`) on HTTP `429`/`503`, `/sorry/index`, CAPTCHA iframes, consent redirect loops, consecutive `limited_view` responses, or consecutive empty feeds.
  - **Realistic resource loading:** Blocks only `media` (never blanket-blocking `font` or `image`).
- **Spatial-Indexed Multi-Way Reconciliation (`run_match.py`):** Matches discovered venues against your database (`businesses_venue`, UUID `venue_id`) using cleaned Persian/English normalization (preserving distinctive venue nouns like `کتاب`, `باغ`, `گالری`, `تهران`), cross-script phonetic bridging (`و` ↔ `oo`/`ou`/`o`/`u`, silent trailing `ه` ↔ `-e`/`-eh`), guarded token containment, and a stdlib spatial hash bucket (~20–50× faster than naive loops):
  - `matched_approved` — already active & approved in DB
  - `matched_pending` — already active & pending moderation in DB
  - `matched_inactive` — matched to an inactive (`is_active = 0`) venue in DB
  - `matched_rejected` — previously rejected in DB (prevents re-discovering rejected places)
  - `review_needed` — borderline loose match for human review
  - `new_candidate` — genuinely new venue (open venues exported to `data/new_candidates.csv`; permanently closed exclusions reported separately)
- **Zero-PII Seed Extractor:** `scripts/extract_seed_db.py` reads a PostgreSQL backup dump (read-only), skips/reports malformed rows, writes atomically via temp file, and extracts only non-PII venue matching attributes (`venue_id`, `name`, coords, normalized phone digits, `moderation_status`, types) into a compact SQLite file (`~2.4 MB`).

---

## 🏗️ Architecture

```mermaid
flowchart TD
    SQL[(Refactored PostgreSQL Dump\nRead-Only)] -->|scripts/extract_seed_db.py| SEED[(data/seed_venues.db\nZero-PII SQLite)]
    POLY[Tehran Urban Polygon\n178 initial z=15 cells] --> Q[(scoutify.db: cells)]
    Q -->|Patchright + Consent Cookies| SCAN[Cell Scanner: tbm=map RPC + Incremental DOM]
    SCAN --> FILTER[Organic-Wins Ad Filter\n+ In-Bounds Pin Filter]
    FILTER -->|in_bounds >= 95 & zoom < 18| SPLIT[Split into 4 Overlapping Quadrants]
    SPLIT --> Q
    FILTER --> RAW[(scoutify.db: raw_places\nfid, place_id, cid, kgmid)]
    RAW --> MATCH[Spatial-Indexed Matcher\nrun_match.py]
    SEED --> MATCH
    MATCH --> M1[matched_approved / pending / inactive]
    MATCH --> M2[matched_rejected]
    MATCH --> M3[review_needed]
    MATCH --> M4[new_candidate -> CSV]
```

---

## 📁 Project Structure

```text
scoutify/
├── config.py                    # Grid bounds, zoom levels, waves, pacing & circuit breaker
├── run_scout.py                 # Main Level-1 discovery CLI (resume, retry flags, file logs, stats)
├── run_match.py                 # Multi-way reconciliation CLI + CSV export
├── requirements.txt
├── LICENSE
├── scripts/
│   ├── extract_seed_db.py       # Read-only atomic zero-PII seed extractor from PG SQL dump
│   └── run_pilot.py             # Low-risk Tehran benchmark (engine, hl=fa/en, keyword lift)
├── src/
│   ├── browser.py               # Patchright (default) / optional Camoufox adapter + ad hardening
│   ├── db.py                    # SQLite WAL manager, migrations & atomic checkpointing
│   ├── grid.py                  # Tehran polygon mask & Adaptive Quadtree splitter
│   ├── ids.py                   # Offline fid / cid / place_id / kgmid & URL coord decoder
│   ├── matcher.py               # Spatial-indexed Strict/Loose dual-threshold matcher
│   ├── normalizer.py            # Cleaned Persian/Arabic/English text & cross-script phonetics
│   └── parser.py                # Safe XSSI-stripped RPC parser & DOM card normalizer
└── tests/                       # Stdlib unittest suite
```

---

## ⚡ Quickstart

```bash
# Clone & set up isolated environment
git clone https://github.com/osumy/scoutify.git
cd scoutify
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
source .venv/bin/activate

pip install -r requirements.txt
patchright install chromium
```

### 1. Build the Zero-PII Seed Database (Read-Only)

```bash
python scripts/extract_seed_db.py --sql /path/to/cafochino_backup.sql
```

Or set the `SCOUTIFY_SQL_DUMP` environment variable.

### 2. Initialize the Tehran Adaptive Quadtree Grid

```bash
# Wave 1 (کافه, hl=fa) — inspect initial cell count
python run_scout.py --init-grid --waves 1 --dry-run

# Optional additional waves for higher multi-keyword recall
python run_scout.py --init-grid --waves 2 3 --dry-run
```

### 3. Run Discovery (Resumable)

```bash
# Run a small test batch (logs are also rotated under logs/)
python run_scout.py --limit 10

# Check progress, capped_max_zoom_cells, incomplete_scroll_cells, and limited_view_cells anytime
python run_scout.py --stats

# Recover failed, incomplete, or limited_view cells cleanly
python run_scout.py --retry-failed --retry-incomplete --retry-limited --limit 50

# Run on a remote headless server with conservative pacing
python run_scout.py --wave 1 --limit 100 --delay-min 6 --delay-max 11
```

### 4. Reconcile Against Your Database

```bash
python run_match.py --export-csv data/new_candidates.csv
```

### 5. Run Tests

```bash
python -m unittest discover -s tests -v
```

---

## 🔬 Pilot & Live Validation Notes

- **Engine:** `patchright` completed **6/6** Tehran pilot probes and **5/5** live end-to-end discovery cells cleanly (**0 blocks, 0 CAPTCHAs, `limited_view = False`**).
- **RPC vs. DOM:** Intercepting `tbm=map` consistently yielded **more complete batches** (`60`/`80`/`120` places) than reading virtual-scrolled DOM cards (`52`/`66`).
- **Multi-keyword & bilingual lift (Enghelab pilot tile, baseline `کافه:fa` = 80):**
  - `کافه` (`hl=en`): **+30** new unique venues
  - `کافه رستوران` (`hl=fa`): **+27** new unique venues
  - `کافی شاپ` (`hl=fa`): **+39** new unique venues
  - `cafe` (`hl=en`): **+51** new unique venues
- **Quadtree depth validation (against `7,496` Tehran seed venues):**
  - Initial `z=15` polygon grid covers **99.59%** (`7,465 / 7,496`) of in-bbox seed venues.
  - Cells with ≥95 seed venues drop from **37** (`z=15`) → **20** (`z=16`) → **5** (`z=17`) → **0** (`z=18`, max **73** venues/cell).

---

## 🔒 Security & Privacy Hygiene

- `.gitignore` strictly excludes `*.db`, `*.sql`, `*.dump`, `*.zip`, `*.rar`, `.env`, `kaggle.json`, `logs/`, `data/`, and `pilot_results/`.
- Never commit raw database dumps, user tables, emails, comments, or API tokens.
- All RPC JSON responses are stripped with an anchored regex, bounded by a byte-size guard (`content-length` + length check), and parsed with `json.loads` only (never `eval`/`pickle`).

---

## 📜 License

Distributed under the MIT License. See [LICENSE](LICENSE) for details.
