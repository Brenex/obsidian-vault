# obsidian-vault

Decoupled physical media cataloging pipeline ("Delicious Library" clone) for an iCloud-synced **Obsidian** vault (v1.9.10+), supporting **Books, Movies, Music, and Video Games**.

## Architecture

1. **Capture Layer (iOS Shortcut):** Loops over Apple's native `Scan QR/Barcode` action, tags `media_type` (`book`, `movie`, `music`, `game`) and optional `format`, appends CSV rows to `<VAULT_ROOT>/_inbox/media_queue.csv`, and finishes with a `Get File` action to force iCloud Drive sync. See [docs/ios_shortcut.md](docs/ios_shortcut.md).
2. **Enrichment Layer (Python CLI & Watch Daemon):** Normalizes ISBN/UPC/EAN barcodes, queries primary & fallback APIs with sliding-window rate limits and persistent daily quota tracking, downloads covers locally to `Assets/Covers/`, writes Markdown notes under `Library/<media_type>/`, and logs outcomes to `_inbox/media_processed.csv` and `_inbox/media_failed.csv`.
3. **Presentation Layer (Obsidian Bases):** Native `Catalog.base` YAML configuration providing shelf cover grids (`All Media (Shelf)`, `Books`, `Movies`, `Music`, `Video Games`, `Wishlist`) and tables (`Loaned Out`, `Master Inventory`) with zero third-party plugins.

## Setup

```bash
# 1. Install dependencies with uv
uv sync

# 2. Configure credentials and VAULT_ROOT
cp .env.example .env
# Edit .env with your iCloud vault path and API keys

# 3. Scaffold folders, _inbox CSVs, and Catalog.base in your vault
uv run obsidian-vault init-vault
```

## Metadata APIs & Rate Limits

| Media Type | Primary | Fallback | Notes |
|---|---|---|---|
| **Books** | Open Library Books API (`3 req/s`) + Covers API (`100 req/5 min`) | Google Books API | Normalizes ISBN-10 ↔ ISBN-13 (`978`/`979`); `auto` detects ISBNs as `book`; falls back to Google Books when Open Library lacks covers/authors |
| **Music** | Discogs API (`60 req/min` auth header) | MusicBrainz (`1 req/s`) + Cover Art Archive | Ranks Discogs pressings by format & artwork; falls back to MusicBrainz GTIN + release-group date |
| **Video Games** | ScanDex API (`GET /lookup`) | UPCitemdb → IGDB (Twitch OAuth) or RAWG | Enriches ScanDex `igdb_metadata.id` directly when IGDB configured; pre-checks credentials before spending UPCitemdb quota |
| **Movies** | UPCitemdb (`100 req/day`, `6 req/min` free tier) | TMDB `search/movie` + `search/tv` fallback | Regex strips retail format tokens (`4K UHD`, `Blu-ray`, `SteelBook`, etc.), ranks TMDB matches, and falls back to TMDB TV for season/complete-series box sets |

## CLI Usage

```bash
# Process pending scans once
uv run obsidian-vault process

# Refresh metadata on already-cataloged barcodes while preserving status/loaned_to/rating/notes
uv run obsidian-vault process --refresh

# Dry run
uv run obsidian-vault process --dry-run

# Add a single barcode directly from the terminal (supports --type auto for ISBNs)
uv run obsidian-vault add 9780441172719 --format Paperback

# Inspect API metadata for a barcode without writing to the vault
uv run obsidian-vault lookup 9780441172719 --type auto

# Check vault scaffolding, iCloud download state, API keys, and quotas (+ optional --ping)
uv run obsidian-vault doctor --ping

# Watch _inbox/media_queue.csv continuously (watchdog + iCloud poll + optional macOS notifications)
uv run obsidian-vault watch --notify

# Re-queue failed lookups after adding API keys or waiting for daily quota reset
uv run obsidian-vault retry-failed

# Show queue counts, library totals, and UPCitemdb daily quota remaining
uv run obsidian-vault status

# Install macOS LaunchAgent to run `obsidian-vault watch` on login
uv run obsidian-vault install-launchd --load
```

## Development

```bash
uv run pytest -v
uv run ruff check src tests
```
