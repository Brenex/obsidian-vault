"""Book metadata enrichment via Open Library (primary) and Google Books (fallback)."""

from __future__ import annotations

from typing import Any

from obsidian_vault.models import EnrichedMedia, LookupError, NormalizedBarcode
from obsidian_vault.providers.http import ApiClient, dedupe_genres, extract_year


def enrich_book(api: ApiClient, barcode: NormalizedBarcode, fmt: str = "") -> EnrichedMedia:
    """Look up book metadata and cover art by ISBN/barcode."""
    ol_result, ol_has_declared_cover = _lookup_openlibrary(api, barcode, fmt)
    needs_gb_enrichment = (
        ol_result is None or not ol_has_declared_cover or not ol_result.creator
    )
    gb_result = _lookup_google_books(api, barcode, fmt) if needs_gb_enrichment else None

    if ol_result is not None:
        if gb_result is not None:
            if not ol_result.creator and gb_result.creator:
                ol_result.creator = gb_result.creator
            if not ol_result.release_year and gb_result.release_year:
                ol_result.release_year = gb_result.release_year
            if not ol_result.genres and gb_result.genres:
                ol_result.genres = gb_result.genres
            if not ol_result.synopsis and gb_result.synopsis:
                ol_result.synopsis = gb_result.synopsis
            for candidate in gb_result.cover_candidates:
                if candidate not in ol_result.cover_candidates:
                    ol_result.cover_candidates.append(candidate)
            if not ol_result.cover_url and ol_result.cover_candidates:
                ol_result.cover_url = ol_result.cover_candidates[0]
        return ol_result

    if gb_result is not None:
        return gb_result

    raise LookupError(
        "not_found",
        f"No book metadata found on Open Library or Google Books for '{barcode.canonical}'.",
        retryable=True,
    )


def _lookup_openlibrary(
    api: ApiClient,
    barcode: NormalizedBarcode,
    fmt: str,
) -> tuple[EnrichedMedia | None, bool]:
    for isbn in barcode.candidates:
        bibkey = f"ISBN:{isbn}"
        response = api.request(
            "openlibrary_books",
            "GET",
            "https://openlibrary.org/api/books",
            params={"bibkeys": bibkey, "format": "json", "jscmd": "data"},
        )
        if response.status_code == 404:
            continue
        if response.status_code >= 400:
            raise LookupError(
                "network_error",
                f"Open Library returned HTTP {response.status_code}.",
            )
        payload: dict[str, Any] = response.json()
        book = payload.get(bibkey)
        if not book:
            continue

        title = str(book.get("title") or "").strip()
        if not title:
            continue

        authors = [str(a.get("name", "")).strip() for a in book.get("authors") or []]
        creator = ", ".join(name for name in authors if name)
        release_year = extract_year(book.get("publish_date"))
        subjects = [str(s.get("name", "")) for s in book.get("subjects") or []]
        genres = dedupe_genres(subjects, limit=api.settings.max_genres)

        cover_obj = book.get("cover") or {}
        has_declared_cover = bool(cover_obj.get("large") or cover_obj.get("medium"))
        cover_candidates: list[str] = [
            f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false"
        ]
        for size in ("large", "medium"):
            if cover_obj.get(size):
                url = str(cover_obj[size])
                if url not in cover_candidates:
                    cover_candidates.append(url)

        return (
            EnrichedMedia(
                title=title,
                media_type="book",
                format=fmt,
                creator=creator,
                release_year=release_year,
                barcode=barcode.canonical,
                cover_url=cover_candidates[0],
                cover_candidates=cover_candidates,
                genres=genres,
                source="openlibrary",
                source_id=str(book.get("url") or isbn),
            ),
            has_declared_cover,
        )
    return None, False


def _lookup_google_books(
    api: ApiClient,
    barcode: NormalizedBarcode,
    fmt: str,
) -> EnrichedMedia | None:
    for isbn in barcode.candidates:
        params: dict[str, str] = {"q": f"isbn:{isbn}"}
        if api.settings.google_books_api_key:
            params["key"] = api.settings.google_books_api_key

        response = api.request(
            "google_books",
            "GET",
            "https://www.googleapis.com/books/v1/volumes",
            params=params,
        )
        if response.status_code >= 400:
            raise LookupError(
                "network_error",
                f"Google Books returned HTTP {response.status_code}.",
            )
        payload: dict[str, Any] = response.json()
        items = payload.get("items") or []
        if not items:
            continue

        volume = items[0]
        info = volume.get("volumeInfo") or {}
        title = str(info.get("title") or "").strip()
        if not title:
            continue

        authors = [str(a).strip() for a in info.get("authors") or [] if str(a).strip()]
        creator = ", ".join(authors)
        release_year = extract_year(info.get("publishedDate"))
        genres = dedupe_genres(info.get("categories") or [], limit=api.settings.max_genres)

        image_links = info.get("imageLinks") or {}
        cover_candidates: list[str] = []
        for size in ("extraLarge", "large", "medium", "thumbnail", "smallThumbnail"):
            raw_url = image_links.get(size)
            if raw_url:
                secure = str(raw_url).replace("http://", "https://", 1)
                if secure not in cover_candidates:
                    cover_candidates.append(secure)

        return EnrichedMedia(
            title=title,
            media_type="book",
            format=fmt,
            creator=creator,
            release_year=release_year,
            barcode=barcode.canonical,
            cover_url=cover_candidates[0] if cover_candidates else None,
            cover_candidates=cover_candidates,
            genres=genres,
            source="google_books",
            source_id=str(volume.get("id") or isbn),
            synopsis=str(info.get("description") or "").strip(),
        )
    return None


def enrich_book_by_title(
    api: ApiClient,
    *,
    title: str,
    creator: str = "",
    barcode: str = "",
    fmt: str = "",
) -> EnrichedMedia | None:
    """Fallback Google Books lookup by title (and optional author) without an ISBN."""
    clean_title = title.strip()
    if not clean_title:
        return None

    query = f'intitle:"{clean_title}"'
    first_author = creator.split(",")[0].strip() if creator else ""
    if first_author:
        query += f' inauthor:"{first_author}"'

    params: dict[str, str] = {"q": query, "maxResults": "3"}
    if api.settings.google_books_api_key:
        params["key"] = api.settings.google_books_api_key

    response = api.request(
        "google_books",
        "GET",
        "https://www.googleapis.com/books/v1/volumes",
        params=params,
    )
    if response.status_code >= 400:
        raise LookupError(
            "network_error",
            f"Google Books returned HTTP {response.status_code}.",
        )
    payload: dict[str, Any] = response.json()
    items = payload.get("items") or []
    if not items:
        return None

    volume = items[0]
    info = volume.get("volumeInfo") or {}
    found_title = str(info.get("title") or "").strip()
    if not found_title:
        return None

    authors = [str(a).strip() for a in info.get("authors") or [] if str(a).strip()]
    image_links = info.get("imageLinks") or {}
    cover_candidates: list[str] = []
    for size in ("extraLarge", "large", "medium", "thumbnail", "smallThumbnail"):
        raw_url = image_links.get(size)
        if raw_url:
            secure = str(raw_url).replace("http://", "https://", 1)
            if secure not in cover_candidates:
                cover_candidates.append(secure)

    return EnrichedMedia(
        title=found_title,
        media_type="book",
        format=fmt,
        creator=", ".join(authors),
        release_year=extract_year(info.get("publishedDate")),
        barcode=barcode,
        cover_url=cover_candidates[0] if cover_candidates else None,
        cover_candidates=cover_candidates,
        genres=dedupe_genres(info.get("categories") or [], limit=api.settings.max_genres),
        source="google_books",
        source_id=str(volume.get("id") or barcode),
        synopsis=str(info.get("description") or "").strip(),
    )
