"""Core domain models and exception types for obsidian-vault."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

MediaType = Literal["book", "movie", "music", "game"]
MediaStatus = Literal["owned", "wishlist", "sold"]

VALID_MEDIA_TYPES: tuple[MediaType, ...] = ("book", "movie", "music", "game")
VALID_STATUSES: tuple[MediaStatus, ...] = ("owned", "wishlist", "sold")


@dataclass(frozen=True, slots=True)
class QueueRow:
    """Single barcode ingestion entry read from _inbox/media_queue.csv."""

    barcode: str
    media_type: str
    format: str = ""
    timestamp: str = ""


@dataclass(frozen=True, slots=True)
class NormalizedBarcode:
    """Normalized barcode representation and candidate identifiers for API lookups."""

    raw: str
    cleaned: str
    canonical: str
    ean13: str | None = None
    upc12: str | None = None
    isbn10: str | None = None
    isbn13: str | None = None
    candidates: tuple[str, ...] = ()


@dataclass(slots=True)
class EnrichedMedia:
    """Normalized metadata returned by a media enrichment provider."""

    title: str
    media_type: MediaType
    format: str = ""
    creator: str = ""
    release_year: int = 0
    barcode: str = ""
    cover_url: str | None = None
    cover_candidates: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)
    source: str = ""
    source_id: str = ""
    synopsis: str = ""


class LookupError(Exception):
    """Structured error raised when a barcode cannot be resolved."""

    def __init__(self, error_code: str, reason: str, *, retryable: bool = True) -> None:
        super().__init__(reason)
        self.error_code = error_code
        self.reason = reason
        self.retryable = retryable
