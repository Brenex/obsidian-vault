"""Provider routing across Books, Movies, Music, and Video Games."""

from __future__ import annotations

from collections.abc import Callable

from obsidian_vault.models import EnrichedMedia, LookupError, MediaType, NormalizedBarcode
from obsidian_vault.providers.books import enrich_book
from obsidian_vault.providers.games import enrich_game
from obsidian_vault.providers.http import ApiClient
from obsidian_vault.providers.movies import enrich_movie
from obsidian_vault.providers.music import enrich_music

ProviderFn = Callable[[ApiClient, NormalizedBarcode, str], EnrichedMedia]

_ROUTES: dict[MediaType, ProviderFn] = {
    "book": enrich_book,
    "movie": enrich_movie,
    "music": enrich_music,
    "game": enrich_game,
}


def enrich_media(
    api: ApiClient,
    media_type: MediaType,
    barcode: NormalizedBarcode,
    fmt: str = "",
) -> EnrichedMedia:
    """Route normalized barcode lookup to the provider pipeline for media_type."""
    handler = _ROUTES.get(media_type)
    if handler is None:
        raise LookupError(
            "invalid_media_type",
            f"Unsupported media_type '{media_type}'.",
            retryable=False,
        )
    return handler(api, barcode, fmt)
