# Scoutify: Adaptive Quadtree Google Maps Venue Discovery ☕🗺️

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![Patchright](https://img.shields.io/badge/browser-patchright-green.svg)](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python)
[![SQLite WAL](https://img.shields.io/badge/storage-sqlite3%20WAL-lightgrey.svg)](https://www.sqlite.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A zero-login, Adaptive Quadtree discovery pipeline designed to systematically explore **Tehran** on Google Maps, capture cafes and cafe-restaurants via **`tbm=map` RPC interception**, and reconcile discoveries against an existing PostgreSQL/SQLite venue database to surface genuinely **new venue candidates** for downstream enrichment (e.g., [Mapify](https://github.com/osumy/mapify) and [Matchify](https://github.com/osumy/matchify)).

---

## 🌟 Key Features

- **Zero-Login & Patchright Stealth:** Uses [`patchright`](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python) (driver-patched Playwright/Chromium) with pre-seeded consent cookies (`SOCS`, `CONSENT=YES+`) and `Asia/Tehran` timezone alignment—no Google account required.
- **Adaptive Quadtree Over Tehran Polygon:** Clips the initial grid (`z=15`, ~`3.2 × 2.9 km`, 15% overlap) to Tehran's urban polygon (`178` initial cells) and automatically subdivides saturated cells down to **`z=18`** (~`400 × 363 m`) using local organic pins, feed size and active seed density.
- **`tbm=map` RPC Interception (Primary) + DOM (Complement):** Captures paginated 20-item JSON batches directly from network responses (reliably outperforming virtual-scrolled DOM card counts in live tests) with anchored XSSI stripping (`^\)\]\}'\s*,?\s*\n?`) and `content-length` memory guards.
- **Offline Canonical ID Decoding:** Safely derives decimal `cid` and classic 20-byte `place_id` (`ChIJ...`) from hex `fid` (`0x...:0x...`) without extra network requests—properly handling `0x0:...` zero-prefix placeholders and preserving explicit extended Place IDs.
- **Trap-Hardened Scraping Pipeline:**
  - **Organic-wins sponsored filtering:** Captures DOM cards incrementally before/during/after scrolling with multi-signal ad detection (ad attributes/links, exact normalized badge text outside title elements, top-line badges, and card `aria-label`s) plus alias-aware RPC/DOM merging to reduce ad contamination. RPC-only sightings cannot override an ad flag and need DOM confirmation before entering the main CSV. If a venue runs an ad *and* appears organically, organic wins.
  - **Viewport-bleed protection:** Uses local pin counts and seed density to avoid subdividing sparse cells on feed size alone.
  - **Single-place redirect handling:** Extracts venues directly when Google skips `div[role="feed"]` and redirects to `/maps/place/...`.
  - **Localized end-of-list + RPC-aware scrolling:** Handles both Persian and English end markers, waits for pagination RPCs before counting static stalls, and tracks `incomplete_scroll_cells` and `capped_max_zoom_cells`.
  - **Fail-fast circuit breaker:** Halts cleanly and checkpoints `retry_later` / `failed` (with `MAX_CELL_ATTEMPTS`) on HTTP `429`/`503`, `/sorry/index`, CAPTCHA iframes, consent redirect loops, consecutive feeds with no usable leads, or consecutive parse errors. A `limited_view` notice alone does not stop a scan while usable leads (`title`, verified `pin` coordinates, and valid place link) are captured.
  - **Realistic resource loading:** Blocks only `media` (never blanket-blocking `font` or `image`).
- **Spatial-Indexed Multi-Way Reconciliation (`run_match.py`):** Matches discovered venues against your database (`businesses_venue`, UUID `venue_id`) using cleaned Persian/English normalization (preserving distinctive venue nouns like `کتاب`, `باغ`, `گالری`, `تهران`), cross-script phonetic bridging (`و` ↔ `oo`/`ou`/`o`/`u`, silent trailing `ه` ↔ `-e`/`-eh`), guarded token containment, and a stdlib spatial hash bucket (~20–50× faster than naive loops):
  - `matched_approved` — already active & approved in DB
  - `matched_pending` — already active & pending moderation in DB
  - `matched_inactive` — matched to an inactive (`is_active = 0`) venue in DB
  - `matched_rejected` — previously rejected in DB (prevents re-discovering rejected places)
  - `review_needed` — borderline matches, uncertain categories, temporary closures, unverified pins or organic status, and locations near the city boundary
  - `new_candidate` — unmatched, eligible venue for further verification in `data/new_candidates.csv`
  - `excluded` — unmatched venues with explicit unrelated types, permanent closure or an out-of-bounds pin
- **Validated Seed Extractor** `scripts/extract_seed_db.py` reads a PostgreSQL backup dump (read-only), skips/reports malformed rows, writes atomically via temp file, and extracts only venue matching attributes (`venue_id`, `name`, coords, normalized phone digits, `moderation_status`, types) into a compact SQLite file (`~2.4 MB`).

---

## 🏗️ Architecture

```mermaid
flowchart TD
    SQL[(Refactored PostgreSQL Dump\nRead-Only)] -->|scripts/extract_seed_db.py| SEED[(data/seed_venues.db\nMatching SQLite)]
    POLY[Tehran Urban Polygon\n178 initial z=15 cells] --> Q[(scoutify.db: cells)]
    Q -->|Patchright + Consent Cookies| SCAN[Cell Scanner: tbm=map RPC + Incremental DOM]
    SCAN --> FILTER[Organic-Wins Ad Filter\n+ In-Bounds Pin Filter]
    FILTER -->|dense & zoom < 18| SPLIT[Split into 4 Overlapping Quadrants]
    SPLIT --> Q
    FILTER --> RAW[(scoutify.db: raw_places\nfid, place_id, cid, kgmid)]
    RAW --> MATCH[Spatial-Indexed Matcher\nrun_match.py]
    SEED --> MATCH
    MATCH --> M1[matched_approved / pending / inactive]
    MATCH --> M2[matched_rejected]
    MATCH --> M3[review_needed -> review CSV]
    MATCH --> M5[excluded with reason]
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
│   ├── extract_seed_db.py       # Read-only atomic validated seed extractor from PG SQL dump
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

### 1. Build the Validated Seed Database (Read-Only)

```bash
python scripts/extract_seed_db.py --sql /path/to/cafochino_backup.sql
```

Or set the `SCOUTIFY_SQL_DUMP` environment variable. The scanner and matcher both accept `--seed-db`. A scan requires a valid seed, while grid setup and stats work offline without it.

The extractor rejects missing or truncated target COPY data, empty seeds and invalid coordinates. At least 80% of rows must have usable Tehran coordinates, a name, venue ID and known moderation and activity flags. Replacing an existing seed with fewer than 80% as many usable rows requires `--allow-shrink` after inspecting the dump. This override only relaxes the comparison with the previous file.

### 2. Initialize the Tehran Adaptive Quadtree Grid

```bash
# Wave 1 (کافه, hl=fa) — inspect initial cell count
python run_scout.py --init-grid --waves 1 --dry-run

# Optional additional waves for higher multi-keyword recall
python run_scout.py --init-grid --waves 2 3 --dry-run
```

### 3. Run Discovery (Resumable)

```bash
# Check live availability first. An incomplete pilot exits with code 2.
python scripts/run_pilot.py --quick

# Run a small test batch (logs are also rotated under logs/)
python run_scout.py --limit 10

# Check progress, capped_max_zoom_cells, incomplete_scroll_cells, and limited_view_cells anytime
python run_scout.py --stats

# Recover failed, incomplete, or limited_view cells cleanly
python run_scout.py --retry-failed --retry-incomplete --retry-limited --limit 50

# Run on a remote headless server with conservative pacing
python run_scout.py --wave 1 --limit 100 --delay-min 6 --delay-max 11
```

The default grid has 178 cells per keyword and 890 for all five queries. A valid feed splits below zoom 18 on any of these signals.

- At least 95 verified organic pins inside the cell.
- At least 95 active approved or pending seed venues inside the cell.
- At least 60 local pins and 115 verified organic results, or 95 verified results with no end marker.

A dense cell at zoom 18 is recorded as `capped_max_zoom`. Treat these cells as coverage warnings. Incomplete sparse feeds, parsing failures, missing DOM evidence, unexpected empty results, and feeds missing usable discovery fields (`title`, verified `pin`, and valid place link) are retried up to three attempts. A `limited_view` notice is logged and flagged on the cell, but does not stop or requeue a scan as long as usable leads are captured. A hard block stops the batch immediately; two consecutive feeds with no usable leads or five consecutive parse errors pause it. `--retry-limited` resets only failed or retryable `limited_view` cells (never already-`done` or `capped_max_zoom` ones). Old incomplete or unexpectedly empty completed cells return to the retry queue on first migration. The database keeps partial discoveries, so a CSV can be useful before coverage is complete.

### 4. Reconcile Against Your Database

```bash
python run_match.py --export-csv data/new_candidates.csv
```

The main file requires a verified organic listing, an explicit map pin inside the approximate urban polygon, a recognized cafe category and no closure signal. Names alone cannot qualify a venue. `src/eligibility.py` contains the category and title rules. These are heuristics and should be checked against local samples.

The sibling `new_candidates_review.csv` includes the review reason and any nearby seed match. A custom export path creates the same pair with the chosen stem. Check `match_results.reason` for exclusions. Raw data stays available in SQLite. Matching uses normalized numbers from explicit phone links where available. Neither CSV includes the phone column.

### 5. Run Tests

```bash
python -m unittest discover -s tests -v
```

---

## Live validation

Use the pilot to diagnose a single session. It shares the production scanner. A `limited_view` notice can appear at the bottom of a long Google Maps feed even when RPC calls succeed. The pilot keeps scanning as long as usable leads (`title`, verified `pin`, and valid place link) are captured, records the notice dialog, and pauses only on hard blocks, consecutive feeds with no usable leads, or consecutive parse errors. Inspect `pilot_results/` for the status of each probe.

- `limited_notice=sign_in_for_more_features` means the notice opened a dialog about signing in for features such as reviews and photos. The pilot does not sign in. The dialog alone does not establish a block, a cause for missing records or a guarantee of complete results after login.
- `observed_unique_fids` includes partial probes. `total_unique_fids` counts only completed probes. Per-probe `fields_present` counts parsed values, including zero, and `verified_in_bounds` counts organic pins within the probe rectangle.
- A CAPTCHA or explicit HTTP block takes priority over inspecting notices. Incomplete pilots exit with status 2. A limited notice alone does not affect the exit code. The pilot uses the same default scroll budget as the main scanner.
- A single failed RPC is logged but does not force a retry when other RPCs yielded places, the end marker appeared, and every merged listing has a complete verified DOM card with a name, pin and place link. Multiple failures, a missing end marker or incomplete evidence keep the parse error actionable.

Review the [Google Maps terms](https://www.google.com/help/terms_maps/) before use. They restrict mass downloading and bulk feeds. A successful pilot does not confer permission to build a city-wide database.

Geometric coverage of known seed pins measures the grid only. It does not measure the fraction of venues that Google returned. Validate discovery on dense, moderate and sparse areas, check known venue recovery and manually sample the candidate and review exports before a full run.

### Independent coverage check with OpenStreetMap

The optional offline comparison reads an Overpass JSON export and the local seed. It does not change the discovery database or generate Google Maps IDs. A sample query for the configured Tehran bounding box follows.

```overpass
[out:json][timeout:60][bbox:35.45,51.05,35.90,51.70];
(nwr["amenity"="cafe"];nwr["amenity"="restaurant"]["name"~"کافه|کافی شاپ|café|cafe|coffee",i];);
out center;
```

```bash
python scripts/check_osm_coverage.py data/tehran_osm.json --output data/osm_review.csv
```

The script checks alternative names against the seed, filters the urban polygon and labels approximate way or relation centers. Review unmatched and ambiguous objects manually. Multiple map objects can represent a single venue. Strict matches measure overlap with this seed under the current thresholds. Keep the source attribution and follow the [OpenStreetMap ODbL terms](https://www.openstreetmap.org/copyright) when using or sharing results.

---

## 🔒 Security & Privacy Hygiene

- `.gitignore` strictly excludes `*.db`, `*.sql`, `*.dump`, `*.zip`, `*.rar`, `.env`, `kaggle.json`, `logs/`, `data/`, and `pilot_results/`.
- Treat local databases as sensitive because they may contain normalized business phone numbers.
- Never commit raw database dumps, user tables, emails, comments, or API tokens.
- All RPC JSON responses are stripped with an anchored regex, bounded by a byte-size guard (`content-length` + length check), and parsed with `json.loads` only (never `eval`/`pickle`).

---

## 📜 License

Distributed under the MIT License. See [LICENSE](LICENSE) for details.
