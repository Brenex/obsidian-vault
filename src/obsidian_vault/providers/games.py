"""Video game enrichment via ScanDex (primary) and UPCitemdb -> IGDB/RAWG (fallback)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from obsidian_vault.models import EnrichedMedia, LookupError, NormalizedBarcode
from obsidian_vault.normalize import clean_game_title
from obsidian_vault.providers.http import ApiClient, dedupe_genres, extract_year
from obsidian_vault.providers.upcitemdb import lookup_upc_product

_GAME_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_GAME_TOKEN_RE = re.compile(r"[a-z0-9]+")

_IGDB_PLATFORM_ALIASES: dict[str, tuple[str, ...]] = {
    "ps1": ("playstation",),
    "ps2": ("playstation 2",),
    "ps3": ("playstation 3",),
    "ps4": ("playstation 4",),
    "ps5": ("playstation 5",),
    "switch": ("nintendo switch",),
    "switch 2": ("nintendo switch 2",),
    "3ds": ("nintendo 3ds",),
    "ds": ("nintendo ds",),
    "gba": ("game boy advance",),
    "gamecube": ("nintendo gamecube", "gamecube"),
    "wii": ("wii",),
    "wii u": ("wii u",),
    "xbox": ("xbox",),
    "xbox 360": ("xbox 360",),
    "xbox one": ("xbox one",),
    "xbox series x": ("xbox series",),
    "dreamcast": ("dreamcast",),
    "pc": ("pc", "windows", "mac"),
}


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
                return _augment_game_covers(api, igdb_media, barcode)
        if _has_igdb_creds(api):
            igdb_media = _search_igdb_by_title(
                api, scandex_title, scandex_platform, barcode.canonical, resolved_fmt
            )
            if igdb_media is not None:
                return _augment_game_covers(api, igdb_media, barcode)
        if api.settings.rawg_api_key:
            rawg_media = _search_rawg_by_title(
                api, scandex_title, barcode.canonical, resolved_fmt
            )
            if rawg_media is not None:
                return _augment_game_covers(api, rawg_media, barcode)
        return _augment_game_covers(
            api,
            EnrichedMedia(
                title=scandex_title,
                media_type="game",
                format=resolved_fmt,
                barcode=barcode.canonical,
                source="scandex",
                source_id=str(igdb_id or barcode.canonical),
            ),
            barcode,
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
            return _augment_game_covers(
                api, igdb_media, barcode, upc_image_url=upc_product.image_url
            )

    if api.settings.rawg_api_key:
        rawg_media = _search_rawg_by_title(api, clean_title, barcode.canonical, resolved_fmt)
        if rawg_media is not None:
            return _augment_game_covers(
                api, rawg_media, barcode, upc_image_url=upc_product.image_url
            )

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
    *,
    year_hint: int | None = None,
) -> EnrichedMedia | None:
    escaped = title.replace('"', '\\"')
    fields = (
        "fields name, cover.image_id, cover.url, genres.name, first_release_date, "
        "involved_companies.company.name, involved_companies.developer, platforms.name;"
    )
    games = _query_igdb(api, f'search "{escaped}"; {fields} limit 8;')
    if not games:
        return None
    chosen = _pick_best_igdb_match(games, title, platform_hint, year_hint=year_hint)
    return _igdb_to_media(api, chosen, barcode, fmt)


def _norm_game_title(text: str) -> str:
    return _GAME_ALNUM_RE.sub("", text.lower())


def _game_titles_compatible(query: str, candidate: str) -> bool:
    q_norm = _norm_game_title(query)
    c_norm = _norm_game_title(candidate)
    if not q_norm or not c_norm:
        return False
    if q_norm == c_norm or q_norm in c_norm or c_norm in q_norm:
        return True
    q_tokens = {
        t for t in _GAME_TOKEN_RE.findall(query.lower()) if t not in {"the", "a", "an", "of"}
    }
    c_tokens = {
        t for t in _GAME_TOKEN_RE.findall(candidate.lower()) if t not in {"the", "a", "an", "of"}
    }
    if not q_tokens or not c_tokens:
        return False
    overlap = len(q_tokens & c_tokens) / min(len(q_tokens), len(c_tokens))
    return overlap >= 0.5


def _platform_matches_igdb(game: dict[str, Any], platform_hint: str) -> bool:
    if not platform_hint:
        return False
    hint_lower = platform_hint.strip().lower()
    aliases = _IGDB_PLATFORM_ALIASES.get(hint_lower, (hint_lower,))
    for plat in game.get("platforms") or []:
        pname = str(plat.get("name") or "").lower()
        for alias in aliases:
            if alias == "playstation":
                if pname == "playstation":
                    return True
            elif alias == "wii":
                if pname == "wii":
                    return True
            elif alias == "xbox":
                if pname == "xbox":
                    return True
            elif alias in pname or pname in alias:
                return True
    return False


def _pick_best_igdb_match(
    games: list[dict[str, Any]],
    query_title: str,
    platform_hint: str,
    *,
    year_hint: int | None = None,
) -> dict[str, Any]:
    q_norm = _norm_game_title(query_title)

    def score(item: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int, int]:
        idx, game = item
        name = str(game.get("name") or "")
        c_norm = _norm_game_title(name)
        if c_norm == q_norm:
            exact = 2
        elif q_norm and (q_norm in c_norm or c_norm in q_norm):
            exact = 1
        else:
            exact = 0
        plat = 1 if _platform_matches_igdb(game, platform_hint) else 0
        has_cover = 1 if (game.get("cover") or {}).get("image_id") else 0
        year_score = 0
        ts = game.get("first_release_date")
        if year_hint and isinstance(ts, (int, float)):
            cand_year = datetime.fromtimestamp(ts, tz=UTC).year
            if abs(cand_year - year_hint) <= 2:
                year_score = 1
        return (exact, plat, year_score, has_cover, -idx)

    return max(enumerate(games), key=score)[1]


def enrich_game_by_title(
    api: ApiClient,
    *,
    raw_title: str,
    platform: str,
    barcode: str,
    norm_barcode: NormalizedBarcode | None = None,
    year_hint: int | None = None,
    fallback_cover_url: str | None = None,
    use_scandex: bool = True,
) -> EnrichedMedia | None:
    """Enrich a video game via ScanDex (optional) -> IGDB/RAWG by title, never using UPCitemdb."""
    synthetic_barcode = norm_barcode or NormalizedBarcode(
        raw=barcode,
        cleaned=barcode,
        canonical=barcode,
        candidates=(barcode,) if barcode else (),
    )

    if use_scandex and norm_barcode is not None and api.settings.scandex_api_token:
        scandex_hit = _lookup_scandex(api, norm_barcode)
        if scandex_hit is not None:
            scandex_title, scandex_platform, igdb_id = scandex_hit
            resolved_fmt = platform or scandex_platform
            if igdb_id is not None and _has_igdb_creds(api):
                igdb_media = _fetch_igdb_by_id(api, igdb_id, barcode, resolved_fmt)
                if igdb_media is not None:
                    return _augment_game_covers(
                        api,
                        igdb_media,
                        synthetic_barcode,
                        fallback_cover_url=fallback_cover_url,
                        allow_upc_fallback=False,
                    )
            if _has_igdb_creds(api) and scandex_title:
                igdb_media = _search_igdb_by_title(
                    api,
                    scandex_title,
                    resolved_fmt,
                    barcode,
                    resolved_fmt,
                    year_hint=year_hint,
                )
                if igdb_media is not None:
                    return _augment_game_covers(
                        api,
                        igdb_media,
                        synthetic_barcode,
                        fallback_cover_url=fallback_cover_url,
                        allow_upc_fallback=False,
                    )

    clean_title, inferred_platform = clean_game_title(raw_title)
    query_title = clean_title or raw_title.strip()
    resolved_fmt = platform or inferred_platform or ""
    if not query_title:
        return None

    if _has_igdb_creds(api):
        igdb_media = _search_igdb_by_title(
            api,
            query_title,
            resolved_fmt,
            barcode,
            resolved_fmt,
            year_hint=year_hint,
        )
        if igdb_media is not None and _game_titles_compatible(query_title, igdb_media.title):
            return _augment_game_covers(
                api,
                igdb_media,
                synthetic_barcode,
                fallback_cover_url=fallback_cover_url,
                allow_upc_fallback=False,
            )

    if api.settings.rawg_api_key:
        rawg_media = _search_rawg_by_title(api, query_title, barcode, resolved_fmt)
        if rawg_media is not None and _game_titles_compatible(query_title, rawg_media.title):
            return _augment_game_covers(
                api,
                rawg_media,
                synthetic_barcode,
                fallback_cover_url=fallback_cover_url,
                allow_upc_fallback=False,
            )

    return None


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


_TGDB_PLATFORM_IDS: dict[str, int] = {
    "playstation 5": 4980,
    "ps5": 4980,
    "playstation 4": 4919,
    "ps4": 4919,
    "playstation 3": 12,
    "ps3": 12,
    "playstation 2": 11,
    "ps2": 11,
    "playstation": 10,
    "ps1": 10,
    "psx": 10,
    "nintendo switch": 4971,
    "switch": 4971,
    "wii u": 38,
    "wii": 9,
    "gamecube": 2,
    "nintendo gamecube": 2,
    "nintendo 64": 3,
    "n64": 3,
    "super nintendo": 6,
    "snes": 6,
    "nes": 7,
    "nintendo entertainment system": 7,
    "game boy advance": 5,
    "gba": 5,
    "nintendo ds": 8,
    "nintendo 3ds": 4912,
    "3ds": 4912,
    "xbox series x": 4981,
    "xbox one": 4920,
    "xbox 360": 15,
    "xbox": 14,
    "sega dreamcast": 16,
    "dreamcast": 16,
    "sega saturn": 17,
    "saturn": 17,
    "sega genesis": 18,
    "genesis": 18,
    "pc": 1,
}


def _resolve_tgdb_platform_id(platform_hint: str) -> int | None:
    lowered = platform_hint.strip().lower()
    if not lowered or "switch 2" in lowered:
        return None
    if lowered in _TGDB_PLATFORM_IDS:
        return _TGDB_PLATFORM_IDS[lowered]
    for key, pid in _TGDB_PLATFORM_IDS.items():
        if key in lowered:
            return pid
    return None


def _year_matches(candidate_year: int, expected_year: int, max_delta: int = 2) -> bool:
    if expected_year <= 0:
        return True
    if candidate_year <= 0:
        return False
    return abs(candidate_year - expected_year) <= max_delta


def _fetch_thegamesdb_cover(
    api: ApiClient,
    title: str,
    platform_hint: str,
    release_year: int,
) -> str | None:
    if not api.settings.thegamesdb_api_key or not title:
        return None
    params: dict[str, Any] = {
        "apikey": api.settings.thegamesdb_api_key,
        "name": title,
        "include": "boxart",
    }
    platform_id = _resolve_tgdb_platform_id(platform_hint)
    if platform_id is not None:
        params["filter[platform]"] = platform_id
    try:
        resp = api.get(
            "thegamesdb",
            "https://api.thegamesdb.net/v1/Games/ByGameName",
            params=params,
        )
    except LookupError:
        return None
    if resp.status_code != 200:
        return None

    payload = resp.json() or {}
    games = (payload.get("data") or {}).get("games") or []
    boxart = (payload.get("include") or {}).get("boxart") or {}
    base_urls = boxart.get("base_url") or {}
    base = base_urls.get("original") or base_urls.get("large") or base_urls.get("medium") or ""
    art_map = boxart.get("data") or {}

    for game in games:
        cand_year = extract_year(game.get("release_date"))
        if not _year_matches(cand_year, release_year):
            continue
        gid = str(game.get("id"))
        entries = art_map.get(gid) or []
        front = [e for e in entries if e.get("type") == "boxart" and e.get("side") == "front"]
        chosen = front[0] if front else (entries[0] if entries else None)
        if chosen and chosen.get("filename"):
            return f"{base}{chosen['filename']}"
    return None


def _fetch_steamgriddb_cover(api: ApiClient, title: str, release_year: int) -> str | None:
    if not api.settings.steamgriddb_api_key or not title:
        return None
    headers = {"Authorization": f"Bearer {api.settings.steamgriddb_api_key}"}
    try:
        search = api.get(
            "steamgriddb",
            f"https://www.steamgriddb.com/api/v2/search/autocomplete/{quote(title)}",
            headers=headers,
        )
    except LookupError:
        return None
    if search.status_code != 200:
        return None

    matches = (search.json() or {}).get("data") or []
    chosen_id: int | None = None
    for item in matches:
        ts = item.get("release_date")
        cand_year = datetime.fromtimestamp(ts, tz=UTC).year if isinstance(ts, (int, float)) else 0
        if _year_matches(cand_year, release_year):
            chosen_id = item.get("id")
            break
    if chosen_id is None:
        return None

    try:
        grids = api.get(
            "steamgriddb",
            f"https://www.steamgriddb.com/api/v2/grids/game/{chosen_id}",
            params={"dimensions": "600x900"},
            headers=headers,
        )
    except LookupError:
        return None
    if grids.status_code != 200:
        return None
    data = (grids.json() or {}).get("data") or []
    return str(data[0]["url"]) if data and data[0].get("url") else None


def _fetch_mobygames_cover(
    api: ApiClient,
    title: str,
    platform_hint: str,
    release_year: int,
) -> str | None:
    if not api.settings.mobygames_api_key or not title:
        return None
    try:
        resp = api.get(
            "mobygames",
            "https://api.mobygames.com/v1/games",
            params={"api_key": api.settings.mobygames_api_key, "title": title, "limit": 5},
        )
    except LookupError:
        return None
    if resp.status_code != 200:
        return None

    hint_lower = platform_hint.strip().lower()
    games = (resp.json() or {}).get("games") or []
    for game in games:
        platforms = game.get("platforms") or []
        years = [extract_year(p.get("first_release_date")) for p in platforms]
        if release_year > 0 and years and not any(_year_matches(y, release_year) for y in years):
            continue
        if hint_lower and platforms:
            plat_match = any(
                hint_lower in str(p.get("platform_name") or "").lower()
                or str(p.get("platform_name") or "").lower() in hint_lower
                for p in platforms
            )
            if not plat_match and len(games) > 1:
                continue
        cover = (game.get("sample_cover") or {}).get("image")
        if cover:
            return str(cover)
    return None


def _dedupe_urls(urls: list[str | None]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for url in urls:
        if url and url not in seen:
            seen.add(url)
            out.append(url)
    return out


def _augment_game_covers(
    api: ApiClient,
    media: EnrichedMedia,
    barcode: NormalizedBarcode,
    *,
    upc_image_url: str | None = None,
    fallback_cover_url: str | None = None,
    allow_upc_fallback: bool = True,
) -> EnrichedMedia:
    """Order and augment game cover candidates according to GAME_COVER_PRIORITY."""
    priority = (api.settings.game_cover_priority or "igdb").strip().lower()
    retail_url = upc_image_url
    if (
        allow_upc_fallback
        and priority == "retail"
        and not retail_url
        and api.rate_limits.upcitemdb_daily.remaining() > 0
    ):
        try:
            upc_hit = lookup_upc_product(api, barcode)
            if upc_hit:
                retail_url = upc_hit.image_url
        except LookupError:
            pass

    existing = list(media.cover_candidates)
    needs_extra = priority in {"retail", "boxart"} or not existing or media.source == "rawg"

    tgdb_url: str | None = None
    moby_url: str | None = None
    sgdb_url: str | None = None
    if needs_extra:
        tgdb_url = _fetch_thegamesdb_cover(api, media.title, media.format, media.release_year)
        moby_url = _fetch_mobygames_cover(api, media.title, media.format, media.release_year)
        sgdb_url = _fetch_steamgriddb_cover(api, media.title, media.release_year)

    if (
        allow_upc_fallback
        and priority == "boxart"
        and not tgdb_url
        and not moby_url
        and not retail_url
        and api.rate_limits.upcitemdb_daily.remaining() > 0
    ):
        try:
            upc_hit = lookup_upc_product(api, barcode)
            if upc_hit:
                retail_url = upc_hit.image_url
        except LookupError:
            pass

    if priority == "retail":
        ordered = _dedupe_urls(
            [retail_url, tgdb_url, moby_url, *existing, sgdb_url, fallback_cover_url]
        )
    elif priority == "boxart":
        ordered = _dedupe_urls(
            [tgdb_url, moby_url, retail_url, *existing, sgdb_url, fallback_cover_url]
        )
    elif media.source == "rawg":
        ordered = _dedupe_urls(
            [retail_url, tgdb_url, moby_url, sgdb_url, *existing, fallback_cover_url]
        )
    else:
        ordered = _dedupe_urls(
            [*existing, tgdb_url, moby_url, retail_url, sgdb_url, fallback_cover_url]
        )

    media.cover_candidates = ordered
    media.cover_url = ordered[0] if ordered else None
    return media
