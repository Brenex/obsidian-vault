"""Markdown note generation, frontmatter preservation on refresh, and barcode indexing."""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

from obsidian_vault.icloud import atomic_write_text
from obsidian_vault.models import EnrichedMedia
from obsidian_vault.normalize import (
    is_valid_ean13,
    is_valid_isbn10,
    isbn10_to_isbn13,
    isbn13_to_isbn10,
    strip_barcode,
)

_INVALID_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\[\]#^]+')
_WHITESPACE_RE = re.compile(r"\s+")
_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", re.DOTALL)

_SCHEMA_KEY_ORDER = (
    "title",
    "media_type",
    "format",
    "creator",
    "release_year",
    "barcode",
    "cover",
    "genres",
    "status",
    "loaned_to",
    "rating",
    "date_added",
)


def sanitize_filename(name: str, max_length: int = 120) -> str:
    """Sanitize a media title into a cross-platform Obsidian-safe filename stem."""
    cleaned = _INVALID_FILENAME_CHARS_RE.sub(" - ", name)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "Untitled"
    return cleaned[:max_length].rstrip(" .")


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter and body from an Obsidian Markdown note."""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    raw_yaml, body = match.groups()
    try:
        parsed = yaml.safe_load(raw_yaml)
    except yaml.YAMLError:
        return {}, text
    if not isinstance(parsed, dict):
        return {}, text
    return parsed, body


def _index_keys_for_barcode(raw_barcode: Any) -> set[str]:
    cleaned = strip_barcode(str(raw_barcode or ""))
    if not cleaned:
        return set()
    keys = {cleaned}
    if len(cleaned) == 12 and cleaned.isdigit():
        keys.add("0" + cleaned)
    elif len(cleaned) == 13 and cleaned.isdigit() and cleaned.startswith("0"):
        keys.add(cleaned[1:])
    if is_valid_isbn10(cleaned):
        keys.add(isbn10_to_isbn13(cleaned))
    elif is_valid_ean13(cleaned) and cleaned.startswith("978"):
        isbn10 = isbn13_to_isbn10(cleaned)
        if isbn10:
            keys.add(isbn10)
    return keys


def build_barcode_index(vault_root: Path) -> dict[str, Path]:
    """Scan Library/**/*.md and map normalized barcodes to existing note paths."""
    library_dir = vault_root / "Library"
    index: dict[str, Path] = {}
    if not library_dir.exists():
        return index

    for md_path in sorted(library_dir.rglob("*.md")):
        try:
            text = md_path.read_text(encoding="utf-8")
        except OSError:
            continue
        frontmatter, _ = split_frontmatter(text)
        raw_barcode = frontmatter.get("barcode")
        for key in _index_keys_for_barcode(raw_barcode):
            index.setdefault(key, md_path)
    return index


def _render_yaml_frontmatter(data: dict[str, Any]) -> str:
    ordered: dict[str, Any] = {}
    for key in _SCHEMA_KEY_ORDER:
        if key in data:
            ordered[key] = data[key]
    for key, val in data.items():
        if key not in ordered:
            ordered[key] = val

    dumped = yaml.safe_dump(
        ordered,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    ).strip()
    return f"---\n{dumped}\n---\n"


def _build_note_body(
    media: EnrichedMedia,
    cover_wikilink: str | None,
    *,
    notes: str = "",
) -> str:
    lines: list[str] = [f"# {media.title}", ""]
    if cover_wikilink:
        inner = cover_wikilink.removeprefix("[[").removesuffix("]]")
        lines.append(f"![[{inner}|250]]")
        lines.append("")

    lines.append("> [!info] Catalog Details")
    lines.append(f"> - **Barcode:** `{media.barcode}`")
    if media.source:
        lines.append(f"> - **Source:** {media.source}")
    lines.append("")

    if media.synopsis:
        lines.extend(["## Synopsis", "", media.synopsis, ""])

    lines.extend(["## Notes", ""])
    if notes.strip():
        lines.extend([notes.strip(), ""])
    return "\n".join(lines)


def _target_note_path(vault_root: Path, media: EnrichedMedia) -> Path:
    folder = vault_root / "Library" / media.media_type
    folder.mkdir(parents=True, exist_ok=True)
    safe_title = sanitize_filename(media.title)
    stem = f"{safe_title} ({media.release_year})" if media.release_year > 0 else safe_title
    candidate = folder / f"{stem}.md"
    if not candidate.exists():
        return candidate

    existing_fm, _ = split_frontmatter(candidate.read_text(encoding="utf-8"))
    if media.barcode in _index_keys_for_barcode(existing_fm.get("barcode")):
        return candidate
    return folder / f"{stem} [{media.barcode}].md"


def _parse_date_added(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            pass
    return date.today()


def write_or_refresh_note(
    vault_root: Path,
    media: EnrichedMedia,
    cover_wikilink: str | None,
    *,
    refresh: bool = False,
    existing_path: Path | None = None,
    added_date: date | None = None,
    rating: int = 0,
    notes: str = "",
) -> tuple[Path, str]:
    """Create a new catalog note or refresh metadata while preserving user fields."""
    clamped_rating = max(0, min(5, int(round(rating)))) if rating else 0
    if existing_path is not None and existing_path.exists():
        if not refresh:
            return existing_path, "skipped"
        existing_text = existing_path.read_text(encoding="utf-8")
        existing_fm, existing_body = split_frontmatter(existing_text)

        updated_fm = dict(existing_fm)
        updated_fm["title"] = media.title
        updated_fm["media_type"] = media.media_type
        updated_fm["format"] = str(existing_fm.get("format") or media.format or "")
        updated_fm["creator"] = media.creator
        updated_fm["release_year"] = int(media.release_year or 0)
        updated_fm["barcode"] = str(media.barcode)
        updated_fm["cover"] = cover_wikilink or str(existing_fm.get("cover") or "")
        updated_fm["genres"] = list(media.genres)
        updated_fm.setdefault("status", "owned")
        updated_fm.setdefault("loaned_to", "")
        updated_fm.setdefault("rating", clamped_rating)
        updated_fm["date_added"] = _parse_date_added(existing_fm.get("date_added"))

        body = (
            existing_body
            if existing_body.strip()
            else _build_note_body(media, cover_wikilink, notes=notes)
        )
        rendered = _render_yaml_frontmatter(updated_fm) + "\n" + body.lstrip("\n")
        atomic_write_text(existing_path, rendered)
        return existing_path, "refreshed"

    target_path = _target_note_path(vault_root, media)
    frontmatter: dict[str, Any] = {
        "title": media.title,
        "media_type": media.media_type,
        "format": media.format,
        "creator": media.creator,
        "release_year": int(media.release_year or 0),
        "barcode": str(media.barcode),
        "cover": cover_wikilink or "",
        "genres": list(media.genres),
        "status": "owned",
        "loaned_to": "",
        "rating": clamped_rating,
        "date_added": added_date or date.today(),
    }
    body = _build_note_body(media, cover_wikilink, notes=notes)
    rendered = _render_yaml_frontmatter(frontmatter) + "\n" + body
    atomic_write_text(target_path, rendered)
    return target_path, "created"
