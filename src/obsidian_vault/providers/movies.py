"""Movie & TV box-set enrichment via UPCitemdb -> retail token stripping -> TMDB API."""

from __future__ import annotations

import re
from typing import Any

from obsidian_vault.models import EnrichedMedia, LookupError, NormalizedBarcode
from obsidian_vault.normalize import clean_movie_title, clean_tv_title, is_likely_tv_boxset
from obsidian_vault.providers.http import ApiClient, dedupe_genres, extract_year
from obsidian_vault.providers.upcitemdb import UpcProduct, lookup_upc_product

_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_COLLECTION_BOXSET_RE = re.compile(
    r"\b(?:trilogy|quadrilogy|anthology|\d+[\s\-]?film\s+collection|complete\s+\d+\s+film|"
    r"motion\s+picture\s+trilogy|multi[\s\-]?feature|double\s+feature)\b",
    re.IGNORECASE,
)


def _titles_are_compatible(query: str, candidate: str) -> bool:
    """Guard against unrelated TMDB matches when enriching directly by title."""
    q_norm = _norm_compare(query)
    c_norm = _norm_compare(candidate)
    if not q_norm or not c_norm:
        return False
    if q_norm == c_norm:
        return True
    q_tokens = {
        t for t in _TOKEN_RE.findall(query.lower()) if t not in {"the", "a", "an", "of"}
    }
    c_tokens = {
        t for t in _TOKEN_RE.findall(candidate.lower()) if t not in {"the", "a", "an", "of"}
    }
    if not q_tokens or not c_tokens:
        return False
    jaccard = len(q_tokens & c_tokens) / len(q_tokens | c_tokens)
    return jaccard >= 0.6


def enrich_movie_by_title(
    api: ApiClient,
    *,
    raw_title: str,
    barcode: str,
    fmt: str = "",
    year_hint: int | None = None,
    fallback_cover_url: str | None = None,
    is_tv_hint: bool = False,
) -> EnrichedMedia | None:
    """Enrich a movie or TV box set directly via TMDB without consuming UPCitemdb quota."""
    if not api.settings.tmdb_read_access_token and not api.settings.tmdb_api_key:
        return None

    # Multi-film box sets (e.g., Bond 50, LOTR Trilogy) should keep their collection title
    # instead of collapsing into a single movie entry.
    if _COLLECTION_BOXSET_RE.search(raw_title):
        return None

    synthetic_barcode = NormalizedBarcode(
        raw=barcode,
        cleaned=barcode,
        canonical=barcode,
        candidates=(barcode,) if barcode else (),
    )
    synthetic_upc = UpcProduct(
        title=raw_title,
        image_url=fallback_cover_url,
        matched_barcode=barcode,
    )

    prefer_tv = is_tv_hint or is_likely_tv_boxset(raw_title)
    if prefer_tv:
        tv_title, extracted_tv_year = clean_tv_title(raw_title)
        tv_year = year_hint or extracted_tv_year
        if tv_title:
            tv_media = _enrich_from_tmdb_tv(
                api, synthetic_barcode, fmt, synthetic_upc, tv_title, tv_year
            )
            if tv_media is None and tv_year is not None:
                tv_media = _enrich_from_tmdb_tv(
                    api, synthetic_barcode, fmt, synthetic_upc, tv_title, None
                )
            if tv_media is not None and _titles_are_compatible(tv_title, tv_media.title):
                return tv_media

    clean_title, extracted_year = clean_movie_title(raw_title)
    effective_year = year_hint or extracted_year
    if not clean_title:
        return None

    movie_hit = _search_tmdb_movie(api, clean_title, effective_year)
    if movie_hit is None and effective_year is not None:
        movie_hit = _search_tmdb_movie(api, clean_title, None)

    if movie_hit is not None:
        hit_title = str(movie_hit.get("title") or "")
        if _titles_are_compatible(clean_title, hit_title):
            return _build_movie_media(
                api, synthetic_barcode, fmt, synthetic_upc, clean_title, movie_hit
            )

    if not prefer_tv:
        tv_title, extracted_tv_year = clean_tv_title(raw_title)
        tv_year = year_hint or extracted_tv_year
        if tv_title:
            tv_media = _enrich_from_tmdb_tv(
                api, synthetic_barcode, fmt, synthetic_upc, tv_title, tv_year
            )
            if tv_media is None and tv_year is not None:
                tv_media = _enrich_from_tmdb_tv(
                    api, synthetic_barcode, fmt, synthetic_upc, tv_title, None
                )
            if tv_media is not None and _titles_are_compatible(tv_title, tv_media.title):
                return tv_media

    return None


def enrich_movie(api: ApiClient, barcode: NormalizedBarcode, fmt: str = "") -> EnrichedMedia:
    """Resolve movie/TV-disc UPC/EAN via UPCitemdb, clean title, and enrich via TMDB."""
    # Pre-check TMDB credentials BEFORE spending UPCitemdb daily quota
    if not api.settings.tmdb_read_access_token and not api.settings.tmdb_api_key:
        raise LookupError(
            "missing_credentials",
            "Configure TMDB_READ_ACCESS_TOKEN or TMDB_API_KEY in .env to enrich movies.",
            retryable=True,
        )

    upc_product = lookup_upc_product(api, barcode)
    if upc_product is None:
        raise LookupError(
            "not_found",
            f"UPCitemdb returned no product match for movie barcode '{barcode.canonical}'.",
            retryable=True,
        )

    if is_likely_tv_boxset(upc_product.title):
        tv_title, tv_year = clean_tv_title(upc_product.title)
        if tv_title:
            tv_media = _enrich_from_tmdb_tv(api, barcode, fmt, upc_product, tv_title, tv_year)
            if tv_media is not None:
                return tv_media

    clean_title, year_hint = clean_movie_title(upc_product.title)
    if not clean_title:
        raise LookupError(
            "not_found",
            f"Could not extract clean movie title from UPCitemdb title '{upc_product.title}'.",
            retryable=False,
        )

    movie_hit = _search_tmdb_movie(api, clean_title, year_hint)
    if movie_hit is None and year_hint is not None:
        movie_hit = _search_tmdb_movie(api, clean_title, None)

    if movie_hit is not None:
        return _build_movie_media(api, barcode, fmt, upc_product, clean_title, movie_hit)

    # Fallback to TMDB TV search for unmarked box sets / miniseries
    tv_title, tv_year = clean_tv_title(upc_product.title)
    if tv_title:
        tv_media = _enrich_from_tmdb_tv(api, barcode, fmt, upc_product, tv_title, tv_year)
        if tv_media is not None:
            return tv_media

    raise LookupError(
        "not_found",
        f"TMDB found no movie or TV match for '{clean_title}' (from '{upc_product.title}').",
        retryable=True,
    )


def _norm_compare(text: str) -> str:
    return _ALNUM_RE.sub("", text.lower())


def _rank_tmdb_result(
    item: dict[str, Any],
    query_title: str,
    year_hint: int | None,
    *,
    title_key: str,
    date_key: str,
) -> tuple[int, int, float]:
    candidate_title = str(item.get(title_key) or "")
    exact = 1 if _norm_compare(candidate_title) == _norm_compare(query_title) else 0
    cand_year = extract_year(item.get(date_key))
    year_score = 1 if (year_hint is not None and cand_year == year_hint) else 0
    popularity = float(item.get("popularity") or 0.0) + float(item.get("vote_count") or 0) * 0.01
    return (exact, year_score, popularity)


def _tmdb_auth(api: ApiClient) -> tuple[dict[str, str], dict[str, Any]]:
    headers = {"Accept": "application/json"}
    params: dict[str, Any] = {}
    if api.settings.tmdb_read_access_token:
        headers["Authorization"] = f"Bearer {api.settings.tmdb_read_access_token}"
    elif api.settings.tmdb_api_key:
        params["api_key"] = api.settings.tmdb_api_key
    return headers, params


def _search_tmdb_movie(
    api: ApiClient,
    title: str,
    year_hint: int | None,
) -> dict[str, Any] | None:
    headers, params = _tmdb_auth(api)
    params["query"] = title
    params["language"] = "en-US"
    if year_hint is not None:
        params["year"] = year_hint

    response = api.request(
        "tmdb",
        "GET",
        "https://api.themoviedb.org/3/search/movie",
        params=params,
        headers=headers,
    )
    if response.status_code in (401, 403):
        raise LookupError(
            "missing_credentials",
            f"TMDB authentication failed (HTTP {response.status_code}).",
            retryable=False,
        )
    if response.status_code >= 400:
        raise LookupError("network_error", f"TMDB search returned HTTP {response.status_code}.")

    results = (response.json() or {}).get("results") or []
    if not results:
        return None
    return max(
        results,
        key=lambda r: _rank_tmdb_result(
            r, title, year_hint, title_key="title", date_key="release_date"
        ),
    )


def _fetch_tmdb_details(api: ApiClient, kind: str, tmdb_id: int) -> dict[str, Any]:
    headers, params = _tmdb_auth(api)
    params["append_to_response"] = "credits"
    params["language"] = "en-US"
    response = api.request(
        "tmdb",
        "GET",
        f"https://api.themoviedb.org/3/{kind}/{tmdb_id}",
        params=params,
        headers=headers,
    )
    if response.status_code >= 400:
        raise LookupError(
            "network_error",
            f"TMDB {kind} details returned HTTP {response.status_code}.",
        )
    return response.json() or {}


def _build_movie_media(
    api: ApiClient,
    barcode: NormalizedBarcode,
    fmt: str,
    upc_product: UpcProduct,
    clean_title: str,
    movie_hit: dict[str, Any],
) -> EnrichedMedia:
    movie_id = movie_hit["id"]
    detail = _fetch_tmdb_details(api, "movie", movie_id)

    crew = (detail.get("credits") or {}).get("crew") or []
    directors = [
        str(member.get("name") or "").strip()
        for member in crew
        if member.get("job") == "Director" and member.get("name")
    ]
    creator = ", ".join(dict.fromkeys(directors))
    genres = dedupe_genres(
        [str(g.get("name") or "") for g in detail.get("genres") or []],
        limit=api.settings.max_genres,
    )

    cover_candidates: list[str] = []
    poster_path = detail.get("poster_path") or movie_hit.get("poster_path")
    if poster_path:
        cover_candidates.append(f"https://image.tmdb.org/t/p/w780{poster_path}")
    if upc_product.image_url and upc_product.image_url not in cover_candidates:
        cover_candidates.append(upc_product.image_url)

    inferred_fmt = fmt or _infer_movie_format(upc_product.title)
    return EnrichedMedia(
        title=str(detail.get("title") or movie_hit.get("title") or clean_title).strip(),
        media_type="movie",
        format=inferred_fmt,
        creator=creator,
        release_year=extract_year(detail.get("release_date") or movie_hit.get("release_date")),
        barcode=barcode.canonical,
        cover_url=cover_candidates[0] if cover_candidates else None,
        cover_candidates=cover_candidates,
        genres=genres,
        source="tmdb",
        source_id=str(movie_id),
        synopsis=str(detail.get("overview") or "").strip(),
    )


def _enrich_from_tmdb_tv(
    api: ApiClient,
    barcode: NormalizedBarcode,
    fmt: str,
    upc_product: UpcProduct,
    tv_title: str,
    year_hint: int | None,
) -> EnrichedMedia | None:
    headers, params = _tmdb_auth(api)
    params["query"] = tv_title
    params["language"] = "en-US"
    if year_hint is not None:
        params["first_air_date_year"] = year_hint

    response = api.request(
        "tmdb",
        "GET",
        "https://api.themoviedb.org/3/search/tv",
        params=params,
        headers=headers,
    )
    if response.status_code in (401, 403):
        raise LookupError(
            "missing_credentials",
            f"TMDB authentication failed (HTTP {response.status_code}).",
            retryable=False,
        )
    if response.status_code >= 400:
        raise LookupError("network_error", f"TMDB TV search returned HTTP {response.status_code}.")

    results = (response.json() or {}).get("results") or []
    if not results:
        return None

    hit = max(
        results,
        key=lambda r: _rank_tmdb_result(
            r, tv_title, year_hint, title_key="name", date_key="first_air_date"
        ),
    )
    tv_id = hit["id"]
    detail = _fetch_tmdb_details(api, "tv", tv_id)

    creators = [
        str(c.get("name") or "").strip()
        for c in detail.get("created_by") or []
        if c.get("name")
    ]
    if not creators:
        crew = (detail.get("credits") or {}).get("crew") or []
        creators = [
            str(m.get("name") or "").strip()
            for m in crew
            if m.get("job") in ("Executive Producer", "Director") and m.get("name")
        ][:2]

    genres = dedupe_genres(
        [str(g.get("name") or "") for g in detail.get("genres") or []],
        limit=api.settings.max_genres,
    )
    cover_candidates: list[str] = []
    poster_path = detail.get("poster_path") or hit.get("poster_path")
    if poster_path:
        cover_candidates.append(f"https://image.tmdb.org/t/p/w780{poster_path}")
    if upc_product.image_url and upc_product.image_url not in cover_candidates:
        cover_candidates.append(upc_product.image_url)

    inferred_fmt = fmt or _infer_movie_format(upc_product.title)
    return EnrichedMedia(
        title=str(detail.get("name") or hit.get("name") or tv_title).strip(),
        media_type="movie",
        format=inferred_fmt,
        creator=", ".join(dict.fromkeys(creators)),
        release_year=extract_year(detail.get("first_air_date") or hit.get("first_air_date")),
        barcode=barcode.canonical,
        cover_url=cover_candidates[0] if cover_candidates else None,
        cover_candidates=cover_candidates,
        genres=genres,
        source="tmdb_tv",
        source_id=str(tv_id),
        synopsis=str(detail.get("overview") or "").strip(),
    )


def _infer_movie_format(raw_title: str) -> str:
    lower = raw_title.lower()
    if "4k" in lower or "uhd" in lower:
        return "4K UHD"
    if "blu-ray" in lower or "blu ray" in lower:
        return "Blu-ray"
    if "dvd" in lower:
        return "DVD"
    return ""
