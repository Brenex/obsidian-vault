# obsidian-vault

A decoupled, automated physical media cataloging pipeline ("Delicious Library" clone) for an iCloud-synced **Obsidian** vault (v1.9.10+), supporting **Books, Movies & TV Box Sets, Music, and Video Games**.

Scan barcodes with your iPhone, automatically enrich metadata and cache high-resolution cover artwork locally, and browse your collection as a visual cover-art shelf with lending tracking using native **Obsidian Bases** — with zero third-party Obsidian plugins required.

---

## Features

- **4 Physical Media Types:** Books (ISBN-10 / ISBN-13 `978`/`979`), Movies & TV Box Sets (DVD / Blu-ray / 4K UHD), Music (CD / Vinyl / Cassette), and Video Games (modern & retro consoles).
- **Zero-Plugin Visual Shelf:** Native `Catalog.base` YAML views (`All Media (Shelf)`, `Books`, `Movies`, `Music`, `Video Games`, `Wishlist`, `Loaned Out`, `Master Inventory`) plus `ObsidianVault.md` dashboard.
- **Offline Cover Caching:** Downloads and validates cover art into `Assets/Covers/<barcode>.<ext>` so your shelf renders offline and never suffers link rot.
- **Idempotent & Safe Refresh:** Duplicate scans (including ISBN-10 ↔ ISBN-13 and UPC-A ↔ EAN-13 equivalents) are skipped automatically. Running with `--refresh` updates API metadata and covers while preserving your `status`, `loaned_to`, `rating`, `date_added`, custom frontmatter, and Markdown notes.
- **iCloud Drive Safe:** Detects evicted `.icloud` / dataless files (`brctl download`), prevents clobbering evicted inbox CSVs, uses atomic temp-file writes, and holds inter-process `fcntl.flock` locks outside iCloud Drive (`~/.cache/obsidian-vault/`).
- **Resilient Queue & Quotas:** Per-item checkpoint commits for crash safety, sliding-window rate limiters, persistent daily quota tracking (UPCitemdb free tier), automatic filtering of short `< 8`-digit price/add-on barcodes, and structured failure logging (`_inbox/media_failed.csv`) with one-command retries.
- **Delicious Library Migration (`import-delicious`):** Bulk-import Apple XML plist exports from Delicious Library with hybrid API enrichment (Open Library, Google Books, TMDB, ScanDex, IGDB, RAWG, Discogs) without spending UPCitemdb quota, preserving original `date_added`, physical formats/platforms, ratings, and notes.
- **Obsidian Desktop Plugin (`obsidian-vault-queue`):** Optional community plugin that replaces (or complements) the macOS daemon — automatically processes `_inbox/media_queue.csv` when Obsidian opens, on a configurable timer, on file changes (including `.icloud` placeholders), or on demand via ribbon icon, status bar, and Command Palette.
- **macOS Background Daemon (`launchd`):** Runs continuously even when Obsidian is closed via `watchdog` + iCloud polling with optional macOS notifications (`--notify`) and a one-command `launchd` LaunchAgent installer.

---

## System Architecture

```text
┌───────────────────────────┐
│   iPhone (iOS Shortcut)   │  Scan QR/Barcode loop + media_type & format
└─────────────┬─────────────┘
              │ Appends row + Get File (iCloud sync flush)
              ▼
┌───────────────────────────────────────────────────────────┐
│  iCloud Drive: <VAULT_ROOT>/_inbox/media_queue.csv        │
└─────────────┬─────────────────────────────────────────────┘
              │ watchdog + polling fallback (vault_lock)
              ▼
┌───────────────────────────────────────────────────────────┐
│  obsidian-vault (Obsidian Plugin / CLI / Watch / launchd) │
│  1. Ignore <8-digit price/add-on barcodes                 │
│  2. Normalize ISBN-10/13 & UPC-A/EAN-13                   │
│  3. Enrich via primary & fallback APIs (rate-limited)     │
│  4. Cache cover art -> Assets/Covers/<barcode>.jpg        │
│  5. Write/refresh note -> Library/<media_type>/<Title>.md │
│  6. Log -> _inbox/media_processed.csv or media_failed.csv │
└─────────────┬─────────────────────────────────────────────┘
              │ Synced automatically to macOS & iOS
              ▼
┌───────────────────────────────────────────────────────────┐
│  Obsidian v1.9.10+ (Native Obsidian Bases: Catalog.base)  │
└───────────────────────────────────────────────────────────┘
```

---

## Vault Layout & Note Schema

Running `obsidian-vault init-vault` scaffolds the following structure inside your `VAULT_ROOT`:

```text
<VAULT_ROOT>/
├── Catalog.base                  # Native Obsidian Bases views (8 views)
├── ObsidianVault.md              # Dashboard embedding Loaned Out & Owned Shelf
├── _inbox/
│   ├── media_queue.csv           # Pending scans appended by iOS Shortcut
│   ├── media_processed.csv       # Audit log of created, refreshed, skipped & ignored rows
│   └── media_failed.csv          # Unresolved rows with error_code & error_reason
├── Assets/
│   └── Covers/
│       └── <barcode>.jpg         # Locally cached cover art (.jpg/.png/.webp)
└── Library/
    ├── book/
    ├── movie/
    ├── music/
    └── game/
```

### Unified YAML Frontmatter

Every generated note in `Library/<media_type>/` uses this consistent schema:

```yaml
---
title: "Dune"
media_type: book          # book | movie | music | game
format: "Hardcover"       # Hardcover | 4K UHD | Vinyl | PS5 | Switch 2 | PS1 ...
creator: "Frank Herbert"  # Author, Director/Creator, Artist, or Developer
release_year: 1965
barcode: "9780441172719"
cover: "[[Assets/Covers/9780441172719.jpg]]"
genres:
  - Science Fiction
status: owned             # owned | wishlist | sold
loaned_to: ""             # e.g., "Alex" or "[[Alex]]"
rating: 0                 # 0–5 (rendered as ★☆☆☆☆ in Bases)
date_added: 2026-12-14
---
```

> **Preserved on `--refresh`:** `status`, `loaned_to`, `rating`, `date_added`, any custom frontmatter keys you add, your existing `format` (if set), and the entire Markdown body below the frontmatter.

---

## Prerequisites & Quick Start

### Prerequisites
- **macOS** (for iCloud Drive + `launchd` integration; CLI also runs on Linux/macOS without `launchd`)
- **Python 3.12+** and **[uv](https://docs.astral.sh/uv/)**
- **Obsidian v1.9.10+** with the core **Bases** plugin enabled (**Settings → Core plugins → Bases**)

### 1. Clone & Install

```bash
git clone git@github.com:Brenex/obsidian-vault.git
cd obsidian-vault
uv sync
```

### 2. Find Your iCloud Obsidian Vault Path

```bash
ls -1 "$HOME/Library/Mobile Documents/iCloud~md~obsidian/Documents/"
```

### 3. Configure `.env`

```bash
cp .env.example .env
```

Edit `.env` to set `VAULT_ROOT`, `USER_AGENT`, and your API keys (see [Configuration & API Credentials](#configuration--api-credentials) below).

### 4. Scaffold the Vault & Pin iCloud Downloads

```bash
uv run obsidian-vault init-vault
```

In macOS **Finder**, right-click your vault folder in iCloud Drive and select **Keep Downloaded** so macOS never evicts `_inbox/` or `Assets/Covers/`.

### 5. Verify Setup & Live API Connectivity

```bash
uv run obsidian-vault doctor --ping
```

### 6. Test Your First Item

```bash
# Dry-lookup against APIs without writing to the vault
uv run obsidian-vault lookup 9780441172719

# Catalog directly from the terminal
uv run obsidian-vault add 9780441172719 --format Hardcover
```

Open **`Catalog.base`** or **`ObsidianVault.md`** in Obsidian to view your shelf.

---

## Configuration & API Credentials

All configuration is loaded from `.env` (never committed to Git).

| Variable | Required? | Purpose & Where to Get It |
|---|---|---|
| `VAULT_ROOT` | **Required** | Absolute path to your iCloud Obsidian vault root (can also be overridden via `--vault`) |
| `USER_AGENT` | Recommended | Custom `App/Version (URL; email)` header required by Open Library, Discogs, and MusicBrainz |
| `GOOGLE_BOOKS_API_KEY` | Optional | Books fallback ([Google Cloud Console → Books API](https://console.cloud.google.com/)); works unauthenticated at lower quota |
| `DISCOGS_TOKEN` | Recommended (Music) | Personal access token ([Discogs Developer Settings](https://www.discogs.com/settings/developers)); sent via `Authorization` header |
| `SCANDEX_API_TOKEN` | Recommended (Games) | Barcode-to-IGDB lookup ([ScanDex / Gamery](https://scandex.gamery.app/)) |
| `TWITCH_CLIENT_ID` & `TWITCH_CLIENT_SECRET` | Recommended (Games) | Twitch OAuth credentials for [IGDB API](https://dev.twitch.tv/console/apps) (official vertical cover art + metadata) |
| `RAWG_API_KEY` | Optional (Games) | Fallback game metadata ([RAWG API](https://rawg.io/apidocs)) |
| `THEGAMESDB_API_KEY` | Optional (Game Box Art) | Free physical console box art ([TheGamesDB](https://forums.thegamesdb.net/viewforum.php?f=10)), great for retro PS1/N64/SNES/GameCube |
| `STEAMGRIDDB_API_KEY` | Optional (Game Covers) | Free community `600×900` vertical grids ([SteamGridDB API](https://www.steamgriddb.com/profile/preferences/api)) |
| `MOBYGAMES_API_KEY` | Optional (Paid) | Archival retro cover scans ([MobyGames API](https://www.mobygames.com/api/subscribe/)) — paid subscription only; title/platform lookup |
| `GAME_COVER_PRIORITY` | Optional | Game cover style preference: `igdb` *(default)*, `retail`, or `boxart` (see below) |
| `TMDB_READ_ACCESS_TOKEN` or `TMDB_API_KEY` | Required (Movies/TV) | Free v4 Read Access Token or v3 API key ([TMDB API Settings](https://www.themoviedb.org/settings/api)) |
| `UPCITEMDB_USER_KEY` & `UPCITEMDB_KEY_TYPE` | Optional | Paid UPCitemdb key; leave blank to use the free trial tier (`100 req/day`, `6 req/min`) |
| `WATCH_DEBOUNCE_SECONDS` | Optional | Wait after iCloud write event before reading queue (default: `2.0`) |
| `WATCH_POLL_INTERVAL_SECONDS` | Optional | Fallback polling interval in seconds (default: `15.0`) |
| `MAX_GENRES` | Optional | Maximum genres stored per note (default: `5`) |
| `HTTP_TIMEOUT_SECONDS` | Optional | Per-request HTTP timeout in seconds (default: `15.0`) |
| `OBSIDIAN_VAULT_STATE_DIR` | Optional | Directory for lock files & daily quota state outside iCloud (default: `~/.cache/obsidian-vault`) |

### `GAME_COVER_PRIORITY` Options

- **`igdb`** *(default)* — Clean full-length vertical cover art from IGDB (no console banners, consistent aspect ratio). Falls back to TheGamesDB / MobyGames / UPCitemdb / SteamGridDB / RAWG only if IGDB has no cover.
- **`retail`** — Barcode-exact physical retail case photo from UPCitemdb first (e.g., red Nintendo Switch 2 banner + ESRB), falling back to TheGamesDB → MobyGames → IGDB → SteamGridDB → RAWG. *(Uses 1 UPCitemdb daily call per game.)*
- **`boxart`** — Physical front box art from TheGamesDB first (ideal for retro consoles like PS1, N64, SNES, GameCube without spending UPCitemdb quota), falling back to MobyGames → UPCitemdb (for brand-new releases like Switch 2) → IGDB → SteamGridDB → RAWG.

---

## Metadata Enrichment & Rate Limits

| Media Type | Primary Pipeline | Fallback Pipeline | Built-In Intelligence |
|---|---|---|---|
| **Books** | Open Library Books (`3 req/s`) + Covers (`100 req/5 min`) | Google Books API | Normalizes ISBN-10 ↔ ISBN-13 (`978`/`979`); `media_type=auto` detects ISBNs automatically; queries Google Books when Open Library lacks a cover or author |
| **Music** | Discogs (`60 req/min` auth header) | MusicBrainz (`1 req/s`) + Cover Art Archive | Ranks Discogs pressings by format match, artwork, year & `"Artist - Album"` parsing; prefers MusicBrainz `release-group.first-release-date` |
| **Video Games** | ScanDex `/api/v2/lookup` (`igdb_metadata.id`) → IGDB (`4 req/s`) | UPCitemdb → clean title/platform → IGDB or RAWG | Pre-checks IGDB/RAWG credentials before spending UPCitemdb quota; platform-ID & strict `±2` year validation on TheGamesDB, SteamGridDB, and MobyGames so retro entries never collide with modern remakes |
| **Movies & TV** | UPCitemdb (`100 req/day`, `6 req/min`) → TMDB `search/movie` + `credits` | TMDB `search/tv` (auto-triggered for TV box sets) | Pre-checks TMDB credentials before spending UPCitemdb quota; regex strips retail tokens (`4K UHD`, `Blu-ray`, `SteelBook`, `Criterion`, etc.); ranks TMDB matches by exact title, year & popularity; detects `"Complete Series"` / `"Season X"` / `"Miniseries"` box sets |

- **Price / Add-On Barcode Filter:** Short numeric barcodes under 8 digits (such as 2- to 5-digit EAN-5/UPC-5 price add-ons like `8888`, `52999`, or `90000`) are automatically ignored and logged as `addon_barcode_ignored` in `media_processed.csv` instead of failing into `media_failed.csv`.

---

## CLI Reference

Run commands with `uv run obsidian-vault <command>` (or `.venv/bin/obsidian-vault <command>`):

| Command | Description |
|---|---|
| `init-vault [--vault PATH] [--overwrite-bases]` | Scaffold `_inbox/`, `Library/`, `Assets/Covers/`, `Catalog.base`, and `ObsidianVault.md`. Pass `--overwrite-bases` to update templates in an existing vault. |
| `add <barcode> [--type auto\|book\|movie\|music\|game] [--format FMT] [--refresh] [--json]` | Enrich and catalog a single barcode directly into the vault (bypasses CSV queue). Defaults to `--type auto` (detects ISBNs as `book`). |
| `lookup <barcode> [--type ...] [--format ...]` | Dry-lookup a barcode against APIs and display resolved metadata in a table without writing any files. |
| `process [--refresh] [--dry-run] [--limit N] [--json]` | Process pending rows in `_inbox/media_queue.csv` once. |
| `import-delicious <xml> [--no-enrich] [--refresh] [--dry-run] [--type TYPE] [--limit N] [--use-today-date]` | Import a Delicious Library XML export (Apple plist) with hybrid API enrichment (Open Library/Google Books, TMDB, ScanDex/IGDB/RAWG, Discogs) without consuming UPCitemdb quota, preserving original `date_added`, ratings, and notes. |
| `watch [--refresh] [--notify]` | Continuously watch `_inbox/media_queue.csv` via `watchdog` + iCloud polling. Pass `--notify` for macOS desktop notifications per batch. |
| `retry-failed [--error-code CODE] [--json]` | Move failed rows from `_inbox/media_failed.csv` back into `_inbox/media_queue.csv` (optionally filtered by error code, e.g., `rate_limit_exceeded`). |
| `status [--json]` | Show queued/processed/failed counts, note totals by media type, indexed barcode keys, and remaining UPCitemdb daily quota. |
| `doctor [--ping]` | Validate vault scaffolding, check for evicted `.icloud` files, list configured vs. missing API keys, show UPCitemdb quota, and optionally `--ping` live APIs. |
| `install-plugin [--env-file .env] [--enable] [--overwrite-settings]` | Install the `obsidian-vault-queue` Obsidian desktop plugin into `<vault>/.obsidian/plugins/` pre-configured with your `.venv` Python and `.env` paths. |
| `uninstall-plugin` | Remove the `obsidian-vault-queue` plugin from the vault and `.obsidian/community-plugins.json`. |
| `install-launchd [--env-file .env] [--load]` | Generate `~/Library/LaunchAgents/com.obsidian-vault.watcher.plist` and optionally register it with `launchctl bootstrap`. |
| `uninstall-launchd` | Unload and remove the macOS LaunchAgent plist. |

Every vault command also accepts `--vault <path>` and `--env-file <path>` overrides.

### Importing from Delicious Library

Export your collection from Delicious Library as an XML file (`File → Export…`), then run:

```bash
# Preview what will be imported (no files written, no API calls)
uv run obsidian-vault import-delicious ~/Documents/Library\ Export.xml --dry-run

# Full hybrid import: enriches via configured APIs (zero UPCitemdb quota) with XML fallback
uv run obsidian-vault import-delicious ~/Documents/Library\ Export.xml

# Optional: import one media type at a time, or skip API enrichment entirely
uv run obsidian-vault import-delicious ~/Documents/Library\ Export.xml --type movie
uv run obsidian-vault import-delicious ~/Documents/Library\ Export.xml --no-enrich
```

The importer is idempotent (re-running skips already-cataloged items by barcode/identifier), preserves Delicious Library's original `creationDate` as `date_added` (pass `--use-today-date` to override), carries over ratings and custom notes, and gracefully handles items without EAN/ISBN barcodes.

---

## iPhone Barcode Scanner Shortcut

Full step-by-step instructions are in [docs/ios_shortcut.md](docs/ios_shortcut.md). Key tips for Apple Shortcuts:

1. **Set `media_type` explicitly inside each menu branch:** In Apple Shortcuts, an outer `Menu Result` returns the output of the *last* action inside that branch (which would be `media_format` if you have a nested format menu). Use **Text** → **Set variable `media_type`** inside each branch instead.
2. **Guard against price barcodes on-device (optional):** After `Scan QR or barcode`, tap the `QR/Barcodes` pill inside `Count Characters` and change its type to **`Text`** (otherwise Shortcuts throws *"Unable to decode file contents"*), then alert if `Count < 8`.
3. **Force iCloud Drive flush inside the loop:** Place **Get File** targeting `<VAULT_ROOT>/_inbox/media_queue.csv` right after **Append to Text File** inside the loop (plus once at the end) so tapping Cancel on the camera still flushes iCloud Drive immediately.

---

## Obsidian Bases Views & Lending Tracker

`Catalog.base` provides 8 pre-configured views compatible with Obsidian v1.9.10+:

- **Shelf Cover Grids (`cards`):** `All Media (Shelf)` (owned), `Books`, `Movies`, `Music`, `Video Games`, and `Wishlist` (`status == "wishlist"`).
- **Tables (`table`):** `Loaned Out` and `Master Inventory` (with year range & average rating summaries).
- **Clickable Titles:** Every view uses `formula.item` (`link(file.path, ...)`) so clicking a title opens the note directly.
- **Lending Tracker:** Set `loaned_to` in any note's Properties to a name (`"Alex"`) or a wikilink (`"[[Alex]]"`). Both formats work cleanly in the `Loaned Out` filter and `📤` shelf badge.
- **Star Ratings:** Set `rating` to `1`–`5` in Properties to render `★`/`☆` stars (`rating_stars` formula clamps cleanly to 5 stars).

---

## Obsidian Desktop Plugin (Alternative to macOS Background Service)

If you prefer not to run an always-on macOS `launchd` daemon, you can install the bundled **Obsidian Vault Queue** desktop plugin (`obsidian_plugin/`). It runs inside Obsidian Desktop and invokes your local `obsidian-vault` virtualenv automatically:

- **On Obsidian Startup:** Drains any UPCs synced to `_inbox/media_queue.csv` while Obsidian was closed.
- **File Watching (with Debounce):** Watches both Obsidian vault events and `_inbox/` via Node `fs.watch` (including macOS `.media_queue.csv.icloud` placeholders) to process newly synced iPhone scans automatically.
- **Periodic Timer:** Polls on a configurable interval (default `60s`, set to `0` to disable) with zero subprocess overhead when the queue is empty.
- **On-Demand Sync:** Trigger anytime via the **barcode ribbon icon**, the clickable **status bar indicator**, or Command Palette commands:
  - *Process UPC queue now*
  - *Process UPC queue (refresh existing notes)*
  - *Retry failed UPCs and process queue*
  - *Add barcode directly...* (in-app modal)
  - *Show UPC queue status*
  - *Toggle automatic queue watcher & timer*

### Install & Enable

```bash
uv run obsidian-vault install-plugin --enable
```

Then reload Obsidian (**Cmd + P → Reload app without saving**) and ensure **Community plugins** are turned on in **Settings → Community plugins**. All paths (`pythonPath`, `envFilePath`, `workingDirectory`) are pre-populated automatically in `data.json` and can be adjusted in **Settings → Obsidian Vault Queue**.

- **Update plugin files without resetting your settings:** Re-run `uv run obsidian-vault install-plugin` (add `--overwrite-settings` to reset `data.json`).
- **Uninstall:** `uv run obsidian-vault uninstall-plugin`
- **Coexistence with `launchd`:** Because both the plugin and the `launchd` daemon acquire the same inter-process `vault_lock`, you can safely run either one or both. If switching fully to the Obsidian plugin, you can remove the LaunchAgent with `uv run obsidian-vault uninstall-launchd`.

---

## macOS Background Service (`launchd`)

To run `obsidian-vault watch` continuously in the background even when Obsidian is closed:

```bash
uv run obsidian-vault install-launchd --load
```

The LaunchAgent (`com.obsidian-vault.watcher`) is configured with `RunAtLoad`, `KeepAlive`, `ThrottleInterval=30`, and `ProcessType=Background`.

- **Stdout log:** `~/Library/Logs/obsidian-vault.log`
- **Stderr log:** `~/Library/Logs/obsidian-vault.err.log`
- **Stop & remove:** `uv run obsidian-vault uninstall-launchd`

---

## Troubleshooting

- **Refreshed cover image still shows the old thumbnail in Obsidian:** Because `--refresh` overwrites `Assets/Covers/<barcode>.jpg` in place, Obsidian's Electron image cache may display the old bitmap until reloaded. Press `Cmd + P` → **Reload app without saving** (or restart Obsidian).
- **Evicted `.icloud` warnings in `doctor`:** Right-click your vault folder in Finder → **Keep Downloaded**.
- **UPCitemdb daily quota exhausted (`100/day` free tier):** Remaining movie/game rows are logged to `_inbox/media_failed.csv` with `error_code=rate_limit_exceeded`. The next day, run `uv run obsidian-vault retry-failed --error-code rate_limit_exceeded`.
- **Moved the local repo folder and `uv run pytest` fails with `No such file or directory`:** Virtualenv script shebangs hardcode the old directory path. Recreate `.venv` with `rm -rf .venv && uv sync`.

---

## Development

```bash
# Run the full offline Python test suite (respx-mocked HTTP)
uv run pytest -v

# Run Obsidian plugin Node.js tests (zero npm dependencies)
node --test tests/plugin.test.mjs

# Run Ruff linter
uv run ruff check src tests
```
