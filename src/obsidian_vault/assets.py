"""Local cover artwork caching with validation and atomic writes."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from obsidian_vault.icloud import (
    atomic_write_bytes,
    ensure_icloud_downloaded,
    icloud_placeholder_for,
)
from obsidian_vault.models import LookupError
from obsidian_vault.providers.http import ApiClient

_SUPPORTED_EXTENSIONS = (".jpg", ".jpeg", ".webp", ".png")
_MIN_IMAGE_BYTES = 100


def _detect_image_extension(data: bytes, content_type: str | None) -> str | None:
    if len(data) < _MIN_IMAGE_BYTES:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"

    if content_type:
        ct = content_type.split(";", 1)[0].strip().lower()
        if ct in ("image/jpeg", "image/jpg"):
            return ".jpg"
        if ct == "image/webp":
            return ".webp"
        if ct == "image/png":
            return ".png"
    return None


def _service_for_cover_url(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if "openlibrary.org" in host:
        return "openlibrary_covers"
    if "coverartarchive.org" in host:
        return "coverartarchive"
    return "covers_generic"


def find_cached_cover(vault_root: Path, barcode: str) -> Path | None:
    """Return existing cached cover file path for barcode if present (handling iCloud eviction)."""
    covers_dir = vault_root / "Assets" / "Covers"
    for ext in _SUPPORTED_EXTENSIONS:
        candidate = covers_dir / f"{barcode}{ext}"
        if not candidate.exists() and icloud_placeholder_for(candidate).exists():
            ensure_icloud_downloaded(candidate)
        if candidate.exists() and candidate.stat().st_size >= _MIN_IMAGE_BYTES:
            return candidate
    return None


def cover_wikilink_for_path(vault_root: Path, cover_path: Path) -> str:
    """Return vault-relative Obsidian wikilink string for a cached cover file."""
    rel = cover_path.relative_to(vault_root).as_posix()
    return f"[[{rel}]]"


def cache_cover_image(
    api: ApiClient,
    vault_root: Path,
    barcode: str,
    candidates: list[str],
    *,
    refresh: bool = False,
) -> str | None:
    """Download and cache the first valid cover image locally; return wikilink or None."""
    if not refresh:
        existing = find_cached_cover(vault_root, barcode)
        if existing is not None:
            return cover_wikilink_for_path(vault_root, existing)

    covers_dir = vault_root / "Assets" / "Covers"
    covers_dir.mkdir(parents=True, exist_ok=True)

    for url in candidates:
        if not url:
            continue
        service = _service_for_cover_url(url)
        try:
            response = api.request(service, "GET", url)
        except LookupError:
            continue
        if response.status_code != 200:
            continue

        ext = _detect_image_extension(response.content, response.headers.get("Content-Type"))
        if ext is None:
            continue

        target = covers_dir / f"{barcode}{ext}"
        atomic_write_bytes(target, response.content)
        # Clean up stale sibling format if cover extension changed on refresh
        for old_ext in _SUPPORTED_EXTENSIONS:
            if old_ext != ext:
                stale = covers_dir / f"{barcode}{old_ext}"
                if stale.exists():
                    stale.unlink()
        return cover_wikilink_for_path(vault_root, target)

    return None
