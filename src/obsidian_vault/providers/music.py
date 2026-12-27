"""Music release enrichment via Discogs (primary) and MusicBrainz + CAA (fallback)."""

from __future__ import annotations

import re
from typing import Any

from obsidian_vault.models import EnrichedMedia, LookupError, NormalizedBarcode
from obsidian_vault.providers.http import ApiClient, dedupe_genres, extract_year

_DISCOGS_DISAMBIG_RE = re.compile(r"\s*\(\d+\)$")


def enrich_music(api: ApiClient, barcode: NormalizedBarcode, fmt: str = "") -> EnrichedMedia:
    """Look up CD/Vinyl metadata and cover art by UPC/EAN barcode."""
    if api.settings.discogs_token:
        discogs_result = _lookup_discogs(api, barcode, fmt)
        if discogs_result is not None:
            return discogs_result

    mb_result = _lookup_musicbrainz(api, barcode, fmt)
    if mb_result is not None:
        return mb_result

    raise LookupError(
        "not_found",
        f"No music release found on Discogs or MusicBrainz for '{barcode.canonical}'.",
        retryable=True,
    )


def _split_discogs_title(raw_title: str) -> tuple[str, str]:
    if " - " in raw_title:
        artist, album = raw_title.split(" - ", 1)
        artist = _DISCOGS_DISAMBIG_RE.sub("", artist.strip()).strip()
        return artist, album.strip()
    return "", raw_title.strip()


def _score_discogs_result(item: dict[str, Any], requested_fmt: str) -> tuple[int, int, int, int]:
    """Rank Discogs release candidates by format match, cover availability, year, and title."""
    formats = [str(f).lower() for f in (item.get("format") or [])]
    fmt_match = 0
    if requested_fmt:
        req = requested_fmt.lower()
        if any(req in f or f in req for f in formats):
            fmt_match = 2
    elif "album" in formats:
        fmt_match = 1

    cover = str(item.get("cover_image") or "")
    has_cover = 1 if (cover and "spacer.gif" not in cover) else 0
    has_year = 1 if extract_year(item.get("year")) > 0 else 0
    has_artist_sep = 1 if " - " in str(item.get("title") or "") else 0
    return (fmt_match, has_cover, has_year, has_artist_sep)


def _lookup_discogs(
    api: ApiClient,
    barcode: NormalizedBarcode,
    fmt: str,
) -> EnrichedMedia | None:
    headers = {"Authorization": f"Discogs token={api.settings.discogs_token}"}
    for code in barcode.candidates:
        response = api.request(
            "discogs",
            "GET",
            "https://api.discogs.com/database/search",
            params={"type": "release", "barcode": code},
            headers=headers,
        )
        if response.status_code in (401, 403):
            raise LookupError(
                "missing_credentials",
                f"Discogs auth failed (HTTP {response.status_code}). Check DISCOGS_TOKEN.",
                retryable=False,
            )
        if response.status_code >= 400:
            raise LookupError(
                "network_error",
                f"Discogs returned HTTP {response.status_code}.",
            )

        payload: dict[str, Any] = response.json()
        results = payload.get("results") or []
        if not results:
            continue

        item = max(results, key=lambda r: _score_discogs_result(r, fmt))
        creator, title = _split_discogs_title(str(item.get("title") or ""))
        if not title:
            continue

        genres = dedupe_genres(
            [*(item.get("genre") or []), *(item.get("style") or [])],
            limit=api.settings.max_genres,
        )
        cover_candidates = [
            str(url)
            for url in (item.get("cover_image"), item.get("thumb"))
            if url and "spacer.gif" not in str(url)
        ]
        inferred_fmt = fmt or ", ".join(
            str(f) for f in (item.get("format") or [])[:2] if str(f).strip()
        )
        return EnrichedMedia(
            title=title,
            media_type="music",
            format=inferred_fmt,
            creator=creator,
            release_year=extract_year(item.get("year")),
            barcode=barcode.canonical,
            cover_url=cover_candidates[0] if cover_candidates else None,
            cover_candidates=cover_candidates,
            genres=genres,
            source="discogs",
            source_id=str(item.get("id") or code),
        )
    return None


def _join_mb_artists(artist_credit: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for entry in artist_credit:
        name = entry.get("name") or (entry.get("artist") or {}).get("name") or ""
        if name:
            parts.append(str(name) + str(entry.get("joinphrase") or ""))
    return "".join(parts).strip()


def _lookup_musicbrainz(
    api: ApiClient,
    barcode: NormalizedBarcode,
    fmt: str,
) -> EnrichedMedia | None:
    for code in barcode.candidates:
        response = api.request(
            "musicbrainz",
            "GET",
            "https://musicbrainz.org/ws/2/release/",
            params={"query": f"barcode:{code}", "fmt": "json"},
        )
        if response.status_code >= 400:
            raise LookupError(
                "network_error",
                f"MusicBrainz returned HTTP {response.status_code}.",
            )

        payload: dict[str, Any] = response.json()
        releases = payload.get("releases") or []
        if not releases:
            continue

        release = releases[0]
        mbid = str(release.get("id") or "")
        title = str(release.get("title") or "").strip()
        if not title:
            continue

        creator = _join_mb_artists(release.get("artist-credit") or [])
        release_year = extract_year(release.get("date"))
        raw_genres: list[str] = []

        if mbid:
            detail_resp = api.request(
                "musicbrainz",
                "GET",
                f"https://musicbrainz.org/ws/2/release/{mbid}",
                params={"fmt": "json", "inc": "artist-credits+release-groups+genres+tags"},
            )
            if detail_resp.status_code == 200:
                detail = detail_resp.json()
                title = str(detail.get("title") or title).strip()
                if not creator:
                    creator = _join_mb_artists(detail.get("artist-credit") or [])
                rg = detail.get("release-group") or {}
                if not release_year:
                    release_year = extract_year(
                        rg.get("first-release-date") or detail.get("date")
                    )
                for bucket in (detail, rg):
                    for g in bucket.get("genres") or []:
                        if g.get("name"):
                            raw_genres.append(str(g["name"]).title())
                    for t in bucket.get("tags") or []:
                        if t.get("name"):
                            raw_genres.append(str(t["name"]).title())
                if not release.get("cover-art-archive") and detail.get("cover-art-archive"):
                    release["cover-art-archive"] = detail["cover-art-archive"]

        caa = release.get("cover-art-archive") or {}
        cover_candidates: list[str] = []
        if mbid and (caa.get("front") or caa.get("artwork")):
            cover_candidates = [
                f"https://coverartarchive.org/release/{mbid}/front-500",
                f"https://coverartarchive.org/release/{mbid}/front",
            ]

        inferred_fmt = fmt
        if not inferred_fmt:
            media_list = release.get("media") or []
            if media_list and media_list[0].get("format"):
                inferred_fmt = str(media_list[0]["format"])

        return EnrichedMedia(
            title=title,
            media_type="music",
            format=inferred_fmt,
            creator=creator,
            release_year=release_year,
            barcode=barcode.canonical,
            cover_url=cover_candidates[0] if cover_candidates else None,
            cover_candidates=cover_candidates,
            genres=dedupe_genres(raw_genres, limit=api.settings.max_genres),
            source="musicbrainz",
            source_id=mbid or code,
        )
    return None


def enrich_music_by_title(
    api: ApiClient,
    *,
    title: str,
    creator: str = "",
    barcode: str = "",
    fmt: str = "",
) -> EnrichedMedia | None:
    """Fallback Discogs search by title (and optional format) when barcode lookup misses."""
    if not api.settings.discogs_token or not title.strip():
        return None
    headers = {"Authorization": f"Discogs token={api.settings.discogs_token}"}
    query = f"{creator} {title}".strip() if creator else title.strip()
    params: dict[str, str] = {"type": "release", "q": query, "per_page": "5"}
    if fmt:
        params["format"] = fmt

    response = api.request(
        "discogs",
        "GET",
        "https://api.discogs.com/database/search",
        params=params,
        headers=headers,
    )
    if response.status_code >= 400:
        return None

    results = (response.json() or {}).get("results") or []
    if not results:
        return None

    item = max(results, key=lambda r: _score_discogs_result(r, fmt))
    found_creator, found_title = _split_discogs_title(str(item.get("title") or ""))
    if not found_title:
        return None

    genres = dedupe_genres(
        [*(item.get("genre") or []), *(item.get("style") or [])],
        limit=api.settings.max_genres,
    )
    cover_candidates = [
        str(url)
        for url in (item.get("cover_image"), item.get("thumb"))
        if url and "spacer.gif" not in str(url)
    ]
    inferred_fmt = fmt or ", ".join(
        str(f) for f in (item.get("format") or [])[:2] if str(f).strip()
    )
    return EnrichedMedia(
        title=found_title,
        media_type="music",
        format=inferred_fmt,
        creator=found_creator or creator,
        release_year=extract_year(item.get("year")),
        barcode=barcode,
        cover_url=cover_candidates[0] if cover_candidates else None,
        cover_candidates=cover_candidates,
        genres=genres,
        source="discogs",
        source_id=str(item.get("id") or barcode),
    )
