"""Video game enrichment via ScanDex (primary) and UPCitemdb -> IGDB/RAWG (fallback)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from obsidian_vault.models import EnrichedMedia, LookupError, NormalizedBarcode
from obsidian_vault.normalize import clean_game_title
from obsidian_vault.providers.http import ApiClient, dedupe_genres, extract_year
from obsidian_vault.providers.upcitemdb import lookup_upc_product


class IgdbTokenCache:
    """In-memory cache for Twitch OAuth App Access Tokens used with IGDB."""

    def __init__(self) -> None:
        self.access_token: str = ""
        self.expires_at: float = 0.0


_IGDB_TOKEN_CACHE = IgdbTokenCache()


def enrich_game(api: ApiClient, barcode: NormalizedBarcode, fmt: str = "") -> EnrichedMedia:
    """Look up video game metadata via ScanDex or UPCitemdb -> IGDB/RAWG."""
    scandex_hit = _lookup_scandex(api, barcode) if api.settings.scandex_api_token else None
    if scandex_hit is not None:
        scandex_title, scandex_platform, igdb_id = scandex_hit
        resolved_fmt = fmt or scandex_platform
        if igdb_id is not None and _has_igdb_creds(api):
            igdb_media = _fetch_igdb_by_id(api, igdb_id, barcode.canonical, resolved_fmt)
            if igdb_media is not None:
                return igdb_media
        if _has_igdb_creds(api):
            igdb_media = _search_igdb_by_title(
                api, scandex_title, scandex_platform, barcode.canonical, resolved_fmt
            )
            if igdb_media is not None:
                return igdb_media
        if api.settings.rawg_api_key:
            rawg_media = _search_rawg_by_title(
                api, scandex_title, barcode.canonical, resolved_fmt
            )
            if rawg_media is not None:
                return rawg_media
        return EnrichedMedia(
            title=scandex_title,
            media_type="game",
            format=resolved_fmt,
            barcode=barcode.canonical,
            source="scandex",
            source_id=str(igdb_id or barcode.canonical),
        )

    # Fallback: check IGDB/RAWG credentials BEFORE spending UPCitemdb quota
    if not _has_igdb_creds(api) and not api.settings.rawg_api_key:
        raise LookupError(
            "missing_credentials",
            "Configure TWITCH_CLIENT_ID/SECRET (IGDB) or RAWG_API_KEY to enrich UPC game titles.",
            retryable=True,
        )

    upc_product = lookup_upc_product(api, barcode)
    if upc_product is None:
        if not api.settings.scandex_api_token:
            raise LookupError(
                "not_found",
                f"No ScanDex token configured and UPCitemdb missed '{barcode.canonical}'.",
                retryable=True,
            )
        raise LookupError(
            "not_found",
            f"No video game found on ScanDex or UPCitemdb for '{barcode.canonical}'.",
            retryable=True,
        )

    clean_title, inferred_platform = clean_game_title(upc_product.title)
    resolved_fmt = fmt or inferred_platform or ""

    if _has_igdb_creds(api):
        igdb_media = _search_igdb_by_title(
            api, clean_title, resolved_fmt, barcode.canonical, resolved_fmt
        )
        if igdb_media is not None:
            if upc_product.image_url and upc_product.image_url not in igdb_media.cover_candidates:
                igdb_media.cover_candidates.append(upc_product.image_url)
                if not igdb_media.cover_url:
                    igdb_media.cover_url = upc_product.image_url
            return igdb_media

    if api.settings.rawg_api_key:
        rawg_media = _search_rawg_by_title(api, clean_title, barcode.canonical, resolved_fmt)
        if rawg_media is not None:
            # Prefer retail box art from UPCitemdb over RAWG's wide gameplay background_image
            if upc_product.image_url and upc_product.image_url not in rawg_media.cover_candidates:
                rawg_media.cover_candidates.insert(0, upc_product.image_url)
                rawg_media.cover_url = upc_product.image_url
            return rawg_media

    raise LookupError(
        "not_found",
        f"No IGDB/RAWG match for game '{clean_title}' ({barcode.canonical}).",
        retryable=True,
    )


def _has_igdb_creds(api: ApiClient) -> bool:
    return bool(api.settings.twitch_client_id and api.settings.twitch_client_secret)


def _lookup_scandex(
    api: ApiClient,
    barcode: NormalizedBarcode,
) -> tuple[str, str, int | None] | None:
    # ScanDex normalizes UPC-A <-> EAN-13 leading zeros server-side; issue a single lookup.
    code = barcode.canonical
    response = api.request(
        "scandex",
        "GET",
        "https://scandex.gamery.app/api/v2/lookup",
        params={"value": code},
        headers={"Authorization": api.settings.scandex_api_token},
    )
    if response.status_code == 404:
        return None
    if response.status_code in (401, 403):
        raise LookupError(
            "missing_credentials",
            f"ScanDex authentication failed (HTTP {response.status_code}).",
            retryable=False,
        )
    if response.status_code >= 400:
        raise LookupError(
            "network_error",
            f"ScanDex returned HTTP {response.status_code}.",
        )

    payload: dict[str, Any] = response.json()
    igdb_meta = payload.get("igdb_metadata") or {}
    igdb_id = igdb_meta.get("id")
    title = str(igdb_meta.get("name") or payload.get("title") or payload.get("name") or "").strip()
    if not title and igdb_id is None:
        return None

    raw_platform = igdb_meta.get("platform") or payload.get("platform")
    if isinstance(raw_platform, dict):
        platform = str(raw_platform.get("name") or "").strip()
    else:
        platform = str(raw_platform or "").strip()

    return title, platform, int(igdb_id) if igdb_id is not None else None


def _get_igdb_token(api: ApiClient) -> str:
    now = datetime.now(UTC).timestamp()
    if _IGDB_TOKEN_CACHE.access_token and now < _IGDB_TOKEN_CACHE.expires_at - 60:
        return _IGDB_TOKEN_CACHE.access_token

    response = api.request(
        "igdb",
        "POST",
        "https://id.twitch.tv/oauth2/token",
        params={
            "client_id": api.settings.twitch_client_id,
            "client_secret": api.settings.twitch_client_secret,
            "grant_type": "client_credentials",
        },
    )
    if response.status_code in (400, 401, 403):
        raise LookupError(
            "missing_credentials",
            f"Twitch OAuth failed (HTTP {response.status_code}). Check Twitch credentials.",
            retryable=False,
        )
    if response.status_code >= 400:
        raise LookupError("network_error", f"Twitch OAuth returned HTTP {response.status_code}.")

    data = response.json()
    token = str(data.get("access_token") or "")
    expires_in = float(data.get("expires_in") or 3600)
    if not token:
        raise LookupError("missing_credentials", "Twitch OAuth response missing access_token.")
    _IGDB_TOKEN_CACHE.access_token = token
    _IGDB_TOKEN_CACHE.expires_at = now + expires_in
    return token


def _query_igdb(api: ApiClient, body: str) -> list[dict[str, Any]]:
    token = _get_igdb_token(api)
    response = api.request(
        "igdb",
        "POST",
        "https://api.igdb.com/v4/games",
        headers={
            "Client-ID": api.settings.twitch_client_id,
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
        content=body,
    )
    if response.status_code in (401, 403):
        _IGDB_TOKEN_CACHE.access_token = ""
        raise LookupError("missing_credentials", f"IGDB auth failed (HTTP {response.status_code}).")
    if response.status_code >= 400:
        raise LookupError("network_error", f"IGDB returned HTTP {response.status_code}.")
    data = response.json()
    return data if isinstance(data, list) else []


def _igdb_to_media(
    api: ApiClient,
    game: dict[str, Any],
    barcode: str,
    fmt: str,
) -> EnrichedMedia:
    title = str(game.get("name") or "").strip()
    companies = game.get("involved_companies") or []
    devs = [
        str((c.get("company") or {}).get("name") or "").strip()
        for c in companies
        if c.get("developer") and (c.get("company") or {}).get("name")
    ]
    if not devs:
        devs = [
            str((c.get("company") or {}).get("name") or "").strip()
            for c in companies
            if (c.get("company") or {}).get("name")
        ][:1]
    creator = ", ".join(dict.fromkeys(d for d in devs if d))

    release_year = 0
    ts = game.get("first_release_date")
    if isinstance(ts, (int, float)):
        release_year = datetime.fromtimestamp(ts, tz=UTC).year

    genres = dedupe_genres(
        [str(g.get("name") or "") for g in game.get("genres") or []],
        limit=api.settings.max_genres,
    )
    cover = game.get("cover") or {}
    cover_candidates: list[str] = []
    if cover.get("image_id"):
        img_id = cover["image_id"]
        cover_candidates = [
            f"https://images.igdb.com/igdb/image/upload/t_cover_big_2x/{img_id}.jpg",
            f"https://images.igdb.com/igdb/image/upload/t_cover_big/{img_id}.jpg",
        ]
    elif cover.get("url"):
        url = str(cover["url"])
        if url.startswith("//"):
            url = "https:" + url
        cover_candidates = [url]

    resolved_fmt = fmt
    if not resolved_fmt:
        platforms = game.get("platforms") or []
        if platforms and platforms[0].get("name"):
            resolved_fmt = str(platforms[0]["name"])

    return EnrichedMedia(
        title=title,
        media_type="game",
        format=resolved_fmt,
        creator=creator,
        release_year=release_year,
        barcode=barcode,
        cover_url=cover_candidates[0] if cover_candidates else None,
        cover_candidates=cover_candidates,
        genres=genres,
        source="igdb",
        source_id=str(game.get("id") or barcode),
    )


def _fetch_igdb_by_id(
    api: ApiClient,
    igdb_id: int,
    barcode: str,
    fmt: str,
) -> EnrichedMedia | None:
    fields = (
        "fields name, cover.image_id, cover.url, genres.name, first_release_date, "
        "involved_companies.company.name, involved_companies.developer, platforms.name;"
    )
    games = _query_igdb(api, f"{fields} where id = {igdb_id}; limit 1;")
    if not games:
        return None
    return _igdb_to_media(api, games[0], barcode, fmt)


def _search_igdb_by_title(
    api: ApiClient,
    title: str,
    platform_hint: str,
    barcode: str,
    fmt: str,
) -> EnrichedMedia | None:
    escaped = title.replace('"', '\\"')
    fields = (
        "fields name, cover.image_id, cover.url, genres.name, first_release_date, "
        "involved_companies.company.name, involved_companies.developer, platforms.name;"
    )
    games = _query_igdb(api, f'search "{escaped}"; {fields} limit 5;')
    if not games:
        return None
    chosen = _pick_platform_match(games, platform_hint)
    return _igdb_to_media(api, chosen, barcode, fmt)


def _pick_platform_match(games: list[dict[str, Any]], platform_hint: str) -> dict[str, Any]:
    if not platform_hint:
        return games[0]
    hint_lower = platform_hint.lower()
    for game in games:
        for plat in game.get("platforms") or []:
            pname = str(plat.get("name") or "").lower()
            if hint_lower in pname or pname in hint_lower:
                return game
    return games[0]


def _search_rawg_by_title(
    api: ApiClient,
    title: str,
    barcode: str,
    fmt: str,
) -> EnrichedMedia | None:
    response = api.request(
        "rawg",
        "GET",
        "https://api.rawg.io/api/games",
        params={"search": title, "page_size": 5, "key": api.settings.rawg_api_key},
    )
    if response.status_code in (401, 403):
        raise LookupError("missing_credentials", f"RAWG auth failed (HTTP {response.status_code}).")
    if response.status_code >= 400:
        raise LookupError("network_error", f"RAWG returned HTTP {response.status_code}.")

    results = (response.json() or {}).get("results") or []
    if not results:
        return None

    top = results[0]
    game_id = top.get("id")
    detail = top
    if game_id is not None:
        detail_resp = api.request(
            "rawg",
            "GET",
            f"https://api.rawg.io/api/games/{game_id}",
            params={"key": api.settings.rawg_api_key},
        )
        if detail_resp.status_code == 200:
            detail = detail_resp.json()

    devs = [
        str(d.get("name") or "").strip()
        for d in detail.get("developers") or []
        if d.get("name")
    ]
    genres = dedupe_genres(
        [str(g.get("name") or "") for g in detail.get("genres") or []],
        limit=api.settings.max_genres,
    )
    bg = detail.get("background_image") or top.get("background_image")
    cover_candidates = [str(bg)] if bg else []

    return EnrichedMedia(
        title=str(detail.get("name") or top.get("name") or title).strip(),
        media_type="game",
        format=fmt,
        creator=", ".join(devs),
        release_year=extract_year(detail.get("released") or top.get("released")),
        barcode=barcode,
        cover_url=cover_candidates[0] if cover_candidates else None,
        cover_candidates=cover_candidates,
        genres=genres,
        source="rawg",
        source_id=str(game_id or barcode),
    )
