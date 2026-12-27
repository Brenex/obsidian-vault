"""Delicious Library XML (Apple plist) parser and hybrid API-enriched importer."""

from __future__ import annotations

import logging
import plistlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from obsidian_vault.assets import cache_cover_image
from obsidian_vault.config import Settings
from obsidian_vault.icloud import vault_lock
from obsidian_vault.models import EnrichedMedia, LookupError, MediaType, NormalizedBarcode
from obsidian_vault.normalize import (
    clean_game_title,
    is_likely_tv_boxset,
    is_valid_isbn10,
    normalize_barcode,
    restore_leading_article,
    strip_barcode,
)
from obsidian_vault.providers.books import enrich_book, enrich_book_by_title
from obsidian_vault.providers.games import enrich_game_by_title
from obsidian_vault.providers.http import ApiClient, dedupe_genres
from obsidian_vault.providers.movies import enrich_movie_by_title
from obsidian_vault.providers.music import enrich_music, enrich_music_by_title
from obsidian_vault.vault_writer import build_barcode_index, write_or_refresh_note

logger = logging.getLogger(__name__)

_TYPE_MAP: dict[str, MediaType] = {
    "Book": "book",
    "Movie": "movie",
    "Music": "music",
    "VideoGame": "game",
}

_PLATFORM_MAP: dict[str, str] = {
    "playstation": "PS1",
    "playstation 1": "PS1",
    "ps1": "PS1",
    "psx": "PS1",
    "playstation 2": "PS2",
    "ps2": "PS2",
    "playstation 3": "PS3",
    "ps3": "PS3",
    "playstation 4": "PS4",
    "ps4": "PS4",
    "playstation 5": "PS5",
    "ps5": "PS5",
    "nintendo switch": "Switch",
    "switch": "Switch",
    "nintendo switch 2": "Switch 2",
    "switch 2": "Switch 2",
    "nintendo 3ds": "3DS",
    "3ds": "3DS",
    "nintendo ds": "DS",
    "ds": "DS",
    "game boy advance": "GBA",
    "gba": "GBA",
    "gamecube": "GameCube",
    "nintendo gamecube": "GameCube",
    "wii": "Wii",
    "nintendo wii": "Wii",
    "wii u": "Wii U",
    "xbox": "Xbox",
    "xbox 360": "Xbox 360",
    "xbox one": "Xbox One",
    "xbox series x": "Xbox Series X",
    "dreamcast": "Dreamcast",
    "sega dreamcast": "Dreamcast",
    "windows": "PC",
    "mac os x": "PC",
    "macos": "PC",
    "pc": "PC",
}

_BOOK_FORMAT_MAP: dict[str, str] = {
    "hardcover": "Hardcover",
    "hardback": "Hardcover",
    "paperback": "Paperback",
    "mass market paperback": "Mass Market Paperback",
    "board book": "Board Book",
    "spiral-bound": "Spiral-bound",
}

_NOISY_GENRES: frozenset[str] = frozenset(
    {
        "subjects",
        "books",
        "movies",
        "dvd",
        "blu-ray",
        "video games",
        "featured categories",
        "specialty stores",
        "general",
        "playstation",
        "playstation 2",
        "playstation 3",
        "playstation 4",
        "playstation 5",
        "xbox",
        "xbox 360",
        "xbox one",
        "wii",
        "wii u",
        "gamecube",
        "nintendo switch",
        "nintendo 3ds",
        "nintendo ds",
        "game boy advance",
        "dreamcast",
        "windows",
        "mac os x",
    }
)

_YEAR_IN_TEXT_RE = re.compile(r"\((19\d{2}|20\d{2})\b")
_ACTOR_STUFFED_TITLE_RE = re.compile(
    r"\s+[A-Z][a-z]+ [A-Z][a-z]+(?:,\s*[A-Z][a-z]+ [A-Z][a-z]+){2,}.*$"
)
_ALL_STUDIO_TITLES_RE = re.compile(r"^all\s+.+\s+titles$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class DeliciousItem:
    """Normalized record parsed from a single Delicious Library XML plist dict."""

    title: str
    raw_title: str
    subtitle: str
    media_type: MediaType
    format: str
    creator: str
    release_year: int
    theatrical_year: int | None
    barcode: str
    norm_barcode: NormalizedBarcode | None
    cover_urls: tuple[str, ...]
    genres: tuple[str, ...]
    date_added: date
    rating: int
    notes: str
    is_tv_hint: bool = False


@dataclass(slots=True)
class ImportSummary:
    """Aggregated counts returned after importing a Delicious Library XML export."""

    total_parsed: int = 0
    created: int = 0
    refreshed: int = 0
    duplicates_skipped: int = 0
    enriched_api: int = 0
    xml_fallback: int = 0
    covers_cached: int = 0
    failed: int = 0
    dry_run: bool = False
    by_type: dict[str, int] = field(default_factory=dict)


ProgressCallback = Callable[[int, int, DeliciousItem, str, str], None]


def _split_lines(value: Any) -> list[str]:
    if not value:
        return []
    return [line.strip() for line in str(value).splitlines() if line.strip()]


def _extract_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _normalize_platform(raw_platforms: Any, raw_title: str) -> str:
    for line in _split_lines(raw_platforms):
        mapped = _PLATFORM_MAP.get(line.lower())
        if mapped:
            return mapped
    _, inferred = clean_game_title(raw_title)
    if inferred:
        return inferred
    lines = _split_lines(raw_platforms)
    return lines[0] if lines else ""


def _normalize_format(entry: dict[str, Any], media_type: MediaType) -> str:
    raw_fmt = str(entry.get("formatSingularString") or "").strip()
    raw_title = str(entry.get("title") or "").strip()

    if media_type == "game":
        return _normalize_platform(entry.get("platformsCompositeString"), raw_title)

    if media_type == "book":
        return _BOOK_FORMAT_MAP.get(raw_fmt.lower(), "")

    if media_type == "movie":
        blob = " ".join(
            [
                raw_title,
                str(entry.get("subtitle") or ""),
                str(entry.get("featuresCompositeString") or ""),
                raw_fmt,
            ]
        ).lower()
        if "4k" in blob or "ultra hd" in blob or "uhd" in blob:
            return "4K UHD"
        if "blu-ray" in blob or "blu ray" in blob or "(bd)" in blob or "- bd" in blob:
            return "Blu-ray"
        if "dvd" in blob:
            return "DVD"
        if raw_fmt.lower() in {"cd-rom", "electronics", ""}:
            return ""
        return raw_fmt

    # Music
    return raw_fmt


def _resolve_barcode(
    entry: dict[str, Any], media_type: MediaType
) -> tuple[str, NormalizedBarcode | None]:
    candidates_raw: list[str] = []
    for key in ("ean", "isbn"):
        val = str(entry.get(key) or "").strip()
        if val:
            candidates_raw.append(val)

    asin = str(entry.get("asin") or "").strip()
    if media_type == "book" and asin and is_valid_isbn10(strip_barcode(asin)):
        candidates_raw.append(asin)

    for raw in candidates_raw:
        try:
            norm = normalize_barcode(raw, media_type)
            return norm.canonical, norm
        except LookupError:
            continue

    if asin:
        return strip_barcode(asin), None

    uuid_str = strip_barcode(str(entry.get("uuidString") or ""))
    if uuid_str:
        return f"DL-{uuid_str[:8]}", None

    return "", None


def _clean_xml_genres(raw_genres: Any, limit: int = 5) -> tuple[str, ...]:
    filtered: list[str] = []
    for line in _split_lines(raw_genres):
        lowered = line.lower()
        if lowered in _NOISY_GENRES or _ALL_STUDIO_TITLES_RE.match(line):
            continue
        filtered.append(line)
    return tuple(dedupe_genres(filtered, limit=limit))


def _clean_movie_raw_title(raw_title: str) -> str:
    cleaned = _ACTOR_STUFFED_TITLE_RE.sub("", raw_title).strip()
    return cleaned or raw_title.strip()


def _detect_tv_hint(entry: dict[str, Any], raw_title: str, subtitle: str) -> bool:
    if is_likely_tv_boxset(raw_title):
        return True
    features = _split_lines(entry.get("featuresCompositeString"))
    feature_lowers = {f.lower() for f in features}
    if "tv" in feature_lowers or "television" in feature_lowers:
        return True
    return "david attenborough" in subtitle.lower()


def parse_delicious_xml(
    xml_path: Path,
    *,
    max_genres: int = 5,
    use_today_date: bool = False,
) -> list[DeliciousItem]:
    """Parse a Delicious Library Apple XML plist export into normalized DeliciousItem records."""
    with xml_path.open("rb") as handle:
        raw_items = plistlib.load(handle)

    if not isinstance(raw_items, list):
        raise ValueError(f"Expected a plist array in {xml_path}, got {type(raw_items).__name__}.")

    today = date.today()
    items: list[DeliciousItem] = []

    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        raw_type = str(entry.get("type") or "").strip()
        media_type = _TYPE_MAP.get(raw_type)
        if media_type is None:
            continue

        raw_title = str(entry.get("title") or "").strip()
        if not raw_title:
            continue
        subtitle = str(entry.get("subtitle") or "").strip()

        display_title = (
            restore_leading_article(_clean_movie_raw_title(raw_title))
            if media_type == "movie"
            else raw_title
        )

        fmt = _normalize_format(entry, media_type)

        creators = _split_lines(entry.get("creatorsCompositeString"))
        if not creators and media_type in ("game", "music"):
            creators = _split_lines(entry.get("publishersCompositeString"))
        creator = ", ".join(dict.fromkeys(creators))

        pub_date = _extract_date(entry.get("publishDate"))
        theatrical_date = _extract_date(entry.get("theatricalDate"))

        theatrical_year: int | None = None
        if media_type == "movie":
            if theatrical_date is not None:
                theatrical_year = theatrical_date.year
            else:
                year_match = _YEAR_IN_TEXT_RE.search(f"{raw_title} {subtitle}")
                if year_match:
                    theatrical_year = int(year_match.group(1))
            release_year = theatrical_year or (pub_date.year if pub_date else 0)
        else:
            release_year = pub_date.year if pub_date else 0

        barcode, norm_barcode = _resolve_barcode(entry, media_type)

        cover_urls_list: list[str] = []
        for key in (
            "coverImageLargeURLString",
            "coverImageMediumURLString",
            "coverImageSmallURLString",
        ):
            url = str(entry.get(key) or "").strip()
            if url and url not in cover_urls_list:
                cover_urls_list.append(url)

        genres = _clean_xml_genres(entry.get("genresCompositeString"), limit=max_genres)

        if use_today_date:
            date_added = today
        else:
            date_added = (
                _extract_date(entry.get("creationDate"))
                or _extract_date(entry.get("purchaseDate"))
                or today
            )

        raw_rating = entry.get("rating") or 0
        try:
            rating = max(0, min(5, int(round(float(raw_rating)))))
        except (TypeError, ValueError):
            rating = 0

        notes = str(entry.get("notes") or "").strip()
        is_tv_hint = (
            _detect_tv_hint(entry, raw_title, subtitle) if media_type == "movie" else False
        )

        items.append(
            DeliciousItem(
                title=display_title,
                raw_title=raw_title,
                subtitle=subtitle,
                media_type=media_type,
                format=fmt,
                creator=creator,
                release_year=release_year,
                theatrical_year=theatrical_year,
                barcode=barcode,
                norm_barcode=norm_barcode,
                cover_urls=tuple(cover_urls_list),
                genres=genres,
                date_added=date_added,
                rating=rating,
                notes=notes,
                is_tv_hint=is_tv_hint,
            )
        )

    return items


def _xml_fallback_media(item: DeliciousItem) -> EnrichedMedia:
    covers = list(item.cover_urls)
    return EnrichedMedia(
        title=item.title,
        media_type=item.media_type,
        format=item.format,
        creator=item.creator,
        release_year=item.release_year,
        barcode=item.barcode,
        cover_url=covers[0] if covers else None,
        cover_candidates=covers,
        genres=list(item.genres),
        source="delicious_library",
        source_id=item.barcode,
    )


def _merge_with_xml(enriched: EnrichedMedia, item: DeliciousItem) -> EnrichedMedia:
    """Fill missing API fields from Delicious Library XML and append XML cover fallbacks."""
    if not enriched.title:
        enriched.title = item.title
    # Always prefer XML physical format/platform when present (APIs rarely know exact copy format)
    if item.format:
        enriched.format = item.format
    if not enriched.creator and item.creator:
        enriched.creator = item.creator
    if not enriched.release_year and item.release_year:
        enriched.release_year = item.release_year
    if not enriched.genres and item.genres:
        enriched.genres = list(item.genres)
    if not enriched.barcode:
        enriched.barcode = item.barcode

    for url in item.cover_urls:
        if url and url not in enriched.cover_candidates:
            enriched.cover_candidates.append(url)
    if not enriched.cover_url and enriched.cover_candidates:
        enriched.cover_url = enriched.cover_candidates[0]
    return enriched


def enrich_delicious_item(
    api: ApiClient,
    item: DeliciousItem,
    *,
    enrich: bool = True,
) -> tuple[EnrichedMedia, bool]:
    """Resolve a DeliciousItem using hybrid API enrichment + XML fallback.

    Returns (media, used_api_enrichment). Never spends UPCitemdb daily quota.
    """
    if not enrich:
        return _xml_fallback_media(item), False

    first_xml_cover = item.cover_urls[0] if item.cover_urls else None
    enriched: EnrichedMedia | None = None

    try:
        if item.media_type == "book":
            if item.norm_barcode is not None:
                try:
                    enriched = enrich_book(api, item.norm_barcode, item.format)
                except LookupError:
                    enriched = None
            if enriched is None:
                enriched = enrich_book_by_title(
                    api,
                    title=item.title,
                    creator=item.creator,
                    barcode=item.barcode,
                    fmt=item.format,
                )

        elif item.media_type == "movie":
            search_title = _clean_movie_raw_title(item.raw_title)
            enriched = enrich_movie_by_title(
                api,
                raw_title=search_title,
                barcode=item.barcode,
                fmt=item.format,
                year_hint=item.theatrical_year,
                fallback_cover_url=first_xml_cover,
                is_tv_hint=item.is_tv_hint,
            )

        elif item.media_type == "game":
            enriched = enrich_game_by_title(
                api,
                raw_title=item.raw_title,
                platform=item.format,
                barcode=item.barcode,
                norm_barcode=item.norm_barcode,
                year_hint=item.release_year or None,
                fallback_cover_url=first_xml_cover,
                use_scandex=True,
            )

        elif item.media_type == "music":
            if item.norm_barcode is not None:
                try:
                    enriched = enrich_music(api, item.norm_barcode, item.format)
                except LookupError:
                    enriched = None
            if enriched is None:
                enriched = enrich_music_by_title(
                    api,
                    title=item.title,
                    creator=item.creator,
                    barcode=item.barcode,
                    fmt=item.format,
                )
    except LookupError as exc:
        logger.warning(
            "API enrichment failed for %s '%s' (%s): %s — falling back to XML",
            item.media_type,
            item.title,
            item.barcode,
            exc.reason,
        )
        enriched = None

    if enriched is not None:
        return _merge_with_xml(enriched, item), True

    return _xml_fallback_media(item), False


def _lookup_existing_note(
    barcode_index: dict[str, Path], item: DeliciousItem
) -> Path | None:
    keys: list[str] = []
    if item.norm_barcode is not None:
        keys.extend(item.norm_barcode.candidates)
    if item.barcode:
        cleaned = strip_barcode(item.barcode)
        if cleaned and cleaned not in keys:
            keys.append(cleaned)
    for key in keys:
        if key in barcode_index:
            return barcode_index[key]
    return None


def import_delicious_xml(
    settings: Settings,
    *,
    vault_root: Path,
    xml_path: Path,
    enrich: bool = True,
    refresh: bool = False,
    dry_run: bool = False,
    use_today_date: bool = False,
    media_type_filter: MediaType | None = None,
    limit: int | None = None,
    api_client: ApiClient | None = None,
    on_progress: ProgressCallback | None = None,
) -> ImportSummary:
    """Import items from a Delicious Library XML export into the Obsidian vault."""
    items = parse_delicious_xml(
        xml_path,
        max_genres=settings.max_genres,
        use_today_date=use_today_date,
    )
    if media_type_filter is not None:
        items = [item for item in items if item.media_type == media_type_filter]
    if limit is not None and limit >= 0:
        items = items[:limit]

    summary = ImportSummary(total_parsed=len(items), dry_run=dry_run)
    for item in items:
        summary.by_type[item.media_type] = summary.by_type.get(item.media_type, 0) + 1

    if not items:
        return summary

    with vault_lock(settings.state_dir, vault_root):
        barcode_index = build_barcode_index(vault_root)
        owns_client = api_client is None
        client = api_client or ApiClient(settings)

        try:
            total = len(items)
            for idx, item in enumerate(items, start=1):
                existing_path = _lookup_existing_note(barcode_index, item)
                if existing_path is not None and not refresh:
                    summary.duplicates_skipped += 1
                    if on_progress is not None:
                        on_progress(idx, total, item, "skipped", "local_index")
                    continue

                if dry_run:
                    if existing_path is not None:
                        summary.refreshed += 1
                        action = "would_refresh"
                    else:
                        summary.created += 1
                        action = "would_create"
                    if on_progress is not None:
                        on_progress(idx, total, item, action, "dry_run")
                    continue

                try:
                    media, used_api = enrich_delicious_item(client, item, enrich=enrich)
                    if used_api:
                        summary.enriched_api += 1
                    else:
                        summary.xml_fallback += 1

                    cover_key = media.barcode or item.barcode
                    cover_link = (
                        cache_cover_image(
                            client,
                            vault_root,
                            cover_key,
                            media.cover_candidates,
                            refresh=refresh,
                        )
                        if cover_key and media.cover_candidates
                        else None
                    )
                    if cover_link:
                        summary.covers_cached += 1

                    note_path, action = write_or_refresh_note(
                        vault_root,
                        media,
                        cover_link,
                        refresh=refresh,
                        existing_path=existing_path,
                        added_date=item.date_added,
                        rating=item.rating,
                        notes=item.notes,
                    )

                    if media.barcode:
                        barcode_index[strip_barcode(media.barcode)] = note_path
                    if item.norm_barcode is not None:
                        for cand in item.norm_barcode.candidates:
                            barcode_index[cand] = note_path

                    if action == "refreshed":
                        summary.refreshed += 1
                    else:
                        summary.created += 1

                    if on_progress is not None:
                        on_progress(idx, total, item, action, media.source)
                except Exception as exc:  # pragma: no cover - defensive guard per item
                    summary.failed += 1
                    logger.exception("Failed importing '%s': %s", item.title, exc)
                    if on_progress is not None:
                        on_progress(idx, total, item, "failed", str(exc))
        finally:
            if owns_client:
                client.close()

    return summary
