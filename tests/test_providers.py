"""Offline mocked integration tests for all media metadata provider pipelines."""

from __future__ import annotations

import httpx
import pytest
import respx

from obsidian_vault.config import Settings
from obsidian_vault.models import LookupError
from obsidian_vault.normalize import normalize_barcode
from obsidian_vault.providers.games import _IGDB_TOKEN_CACHE
from obsidian_vault.providers.http import ApiClient
from obsidian_vault.providers.router import enrich_media
from obsidian_vault.rate_limit import DailyQuotaTracker


@respx.mock
def test_book_openlibrary_primary(test_settings: Settings) -> None:
    isbn = "9780441172719"
    respx.get("https://openlibrary.org/api/books").mock(
        return_value=httpx.Response(
            200,
            json={
                f"ISBN:{isbn}": {
                    "url": "https://openlibrary.org/books/OL123M/Dune",
                    "title": "Dune",
                    "authors": [{"name": "Frank Herbert"}],
                    "publish_date": "August 1965",
                    "subjects": [{"name": "Science Fiction"}, {"name": "Dune"}],
                    "cover": {"large": "https://covers.openlibrary.org/b/id/1-L.jpg"},
                }
            },
        )
    )

    api = ApiClient(test_settings, sleeper=lambda _: None)
    try:
        media = enrich_media(api, "book", normalize_barcode(isbn, "book"), "Hardcover")
    finally:
        api.close()

    assert media.title == "Dune"
    assert media.creator == "Frank Herbert"
    assert media.release_year == 1965
    assert media.genres == ["Science Fiction", "Dune"]
    assert media.source == "openlibrary"
    assert media.cover_candidates[0] == f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false"


@respx.mock
def test_book_google_books_fallback(test_settings: Settings) -> None:
    isbn = "9780441172719"
    respx.get("https://openlibrary.org/api/books").mock(return_value=httpx.Response(200, json={}))
    respx.get("https://www.googleapis.com/books/v1/volumes").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "gb-1",
                        "volumeInfo": {
                            "title": "Dune",
                            "authors": ["Frank Herbert"],
                            "publishedDate": "1965-08-01",
                            "categories": ["Fiction"],
                            "imageLinks": {"thumbnail": "http://books.google.com/cover.jpg"},
                        },
                    }
                ]
            },
        )
    )

    api = ApiClient(test_settings, sleeper=lambda _: None)
    try:
        media = enrich_media(api, "book", normalize_barcode(isbn, "book"), "Paperback")
    finally:
        api.close()

    assert media.source == "google_books"
    assert media.creator == "Frank Herbert"
    assert media.release_year == 1965
    assert media.cover_url == "https://books.google.com/cover.jpg"


@respx.mock
def test_book_openlibrary_missing_cover_merges_google_books(test_settings: Settings) -> None:
    isbn = "9780441172719"
    respx.get("https://openlibrary.org/api/books").mock(
        return_value=httpx.Response(
            200,
            json={
                f"ISBN:{isbn}": {
                    "title": "Dune",
                    "authors": [{"name": "Frank Herbert"}],
                    "publish_date": "1965",
                    "subjects": [{"name": "Science Fiction"}],
                }
            },
        )
    )
    gb_route = respx.get("https://www.googleapis.com/books/v1/volumes").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "gb-1",
                        "volumeInfo": {
                            "title": "Dune",
                            "authors": ["Frank Herbert"],
                            "description": "Arrakis desert saga.",
                            "imageLinks": {"thumbnail": "http://books.google.com/fallback.jpg"},
                        },
                    }
                ]
            },
        )
    )

    api = ApiClient(test_settings, sleeper=lambda _: None)
    try:
        media = enrich_media(api, "book", normalize_barcode(isbn, "book"), "Hardcover")
    finally:
        api.close()

    assert gb_route.called
    assert media.source == "openlibrary"
    assert media.synopsis == "Arrakis desert saga."
    assert "https://books.google.com/fallback.jpg" in media.cover_candidates


@respx.mock
def test_music_discogs_primary_and_musicbrainz_fallback(test_settings: Settings) -> None:
    barcode = "602527826486"
    norm = normalize_barcode(barcode, "music")

    discogs_route = respx.get("https://api.discogs.com/database/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": 999,
                        "title": "Ceremonials",
                        "format": ["Cassette"],
                        "cover_image": "https://i.discogs.com/spacer.gif",
                    },
                    {
                        "id": 3154151,
                        "title": "Florence + The Machine (2) - Ceremonials",
                        "year": "2011",
                        "genre": ["Rock", "Pop"],
                        "style": ["Indie Rock"],
                        "format": ["CD", "Album"],
                        "cover_image": "https://i.discogs.com/ceremonials.jpg",
                    },
                ]
            },
        )
    )

    api = ApiClient(test_settings, sleeper=lambda _: None)
    try:
        media = enrich_media(api, "music", norm, "CD")
    finally:
        api.close()

    # Token must be sent in Authorization header (not URL query params)
    assert discogs_route.calls[0].request.headers["Authorization"] == (
        "Discogs token=test-discogs-token"
    )
    assert "token=" not in str(discogs_route.calls[0].request.url)
    assert media.source == "discogs"
    assert media.creator == "Florence + The Machine"
    assert media.title == "Ceremonials"
    assert media.release_year == 2011
    assert media.genres == ["Rock", "Pop", "Indie Rock"]

    # Now test MusicBrainz fallback when Discogs returns empty
    respx.get("https://api.discogs.com/database/search").mock(
        return_value=httpx.Response(200, json={"results": []})
    )
    respx.get("https://musicbrainz.org/ws/2/release/").mock(
        return_value=httpx.Response(
            200,
            json={
                "releases": [
                    {
                        "id": "mbid-123",
                        "title": "Ceremonials",
                        "date": "2011-10-28",
                        "artist-credit": [{"name": "Florence + The Machine"}],
                        "cover-art-archive": {"front": True, "artwork": True},
                    }
                ]
            },
        )
    )
    respx.get("https://musicbrainz.org/ws/2/release/mbid-123").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "mbid-123",
                "title": "Ceremonials",
                "date": "2011-10-28",
                "genres": [{"name": "indie pop"}],
            },
        )
    )

    api2 = ApiClient(test_settings, sleeper=lambda _: None)
    try:
        mb_media = enrich_media(api2, "music", norm, "Vinyl")
    finally:
        api2.close()

    assert mb_media.source == "musicbrainz"
    assert mb_media.creator == "Florence + The Machine"
    assert mb_media.genres == ["Indie Pop"]
    assert mb_media.cover_url == "https://coverartarchive.org/release/mbid-123/front-500"


@respx.mock
def test_game_scandex_to_igdb_and_upc_rawg_fallback(test_settings: Settings) -> None:
    _IGDB_TOKEN_CACHE.access_token = ""
    _IGDB_TOKEN_CACHE.expires_at = 0.0
    norm = normalize_barcode("0711719546658", "game")

    scandex_route = respx.get("https://scandex.gamery.app/api/v2/lookup").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 1,
                "source": "import",
                "igdb_metadata": {
                    "id": 112875,
                    "name": "God of War Ragnarök",
                    "platform": {"id": 167, "name": "PlayStation 5"},
                },
            },
        )
    )
    respx.post("https://id.twitch.tv/oauth2/token").mock(
        return_value=httpx.Response(200, json={"access_token": "tw-tok", "expires_in": 3600})
    )
    igdb_route = respx.post("https://api.igdb.com/v4/games").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 112875,
                    "name": "God of War Ragnarök",
                    "first_release_date": 1667952000,
                    "genres": [{"name": "Adventure"}, {"name": "Hack and slash"}],
                    "cover": {"image_id": "co5s5v"},
                    "involved_companies": [
                        {"developer": True, "company": {"name": "Santa Monica Studio"}}
                    ],
                }
            ],
        )
    )

    api = ApiClient(test_settings, sleeper=lambda _: None)
    try:
        game = enrich_media(api, "game", norm, "")
    finally:
        api.close()

    assert scandex_route.calls[0].request.headers["Authorization"] == "test-scandex-token"
    assert igdb_route.calls[0].request.headers["Client-ID"] == "test-twitch-id"
    assert igdb_route.calls[0].request.headers["Authorization"] == "Bearer tw-tok"
    assert game.source == "igdb"
    assert game.title == "God of War Ragnarök"
    assert game.creator == "Santa Monica Studio"
    assert game.format == "PlayStation 5"
    assert game.release_year == 2022
    assert game.cover_url == "https://images.igdb.com/igdb/image/upload/t_cover_big_2x/co5s5v.jpg"

    # Fallback: ScanDex 404 + no IGDB creds -> UPCitemdb -> RAWG
    fallback_settings = test_settings.model_copy(
        update={"twitch_client_id": "", "twitch_client_secret": ""}
    )
    respx.get("https://scandex.gamery.app/api/v2/lookup").mock(return_value=httpx.Response(404))
    respx.get("https://api.upcitemdb.com/prod/trial/lookup").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "OK",
                "items": [{"title": "Elden Ring - PlayStation 5", "images": []}],
            },
        )
    )
    respx.get("https://api.rawg.io/api/games").mock(
        return_value=httpx.Response(200, json={"results": [{"id": 326243, "name": "Elden Ring"}]})
    )
    respx.get("https://api.rawg.io/api/games/326243").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 326243,
                "name": "Elden Ring",
                "released": "2022-02-25",
                "genres": [{"name": "RPG"}],
                "developers": [{"name": "FromSoftware"}],
                "background_image": "https://media.rawg.io/elden.jpg",
            },
        )
    )

    api2 = ApiClient(fallback_settings, sleeper=lambda _: None)
    try:
        rawg_game = enrich_media(api2, "game", norm, "")
    finally:
        api2.close()

    assert rawg_game.source == "rawg"
    assert rawg_game.creator == "FromSoftware"
    assert rawg_game.format == "PS5"
    assert rawg_game.release_year == 2022


@respx.mock
def test_movie_upcitemdb_to_tmdb_pipeline(test_settings: Settings) -> None:
    norm = normalize_barcode("883929671236", "movie")
    respx.get("https://api.upcitemdb.com/prod/trial/lookup").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "OK",
                "items": [
                    {
                        "title": "Dune (2021) [4K UHD + Blu-ray + Digital]",
                        "images": [],
                    }
                ],
            },
        )
    )
    respx.get("https://api.themoviedb.org/3/search/movie").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": 438631,
                        "title": "Dune",
                        "release_date": "2021-09-15",
                        "poster_path": "/d5NXSklXo0qyIYkgV94XAgMIckC.jpg",
                    }
                ]
            },
        )
    )
    respx.get("https://api.themoviedb.org/3/movie/438631").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 438631,
                "title": "Dune",
                "release_date": "2021-09-15",
                "genres": [{"name": "Science Fiction"}, {"name": "Adventure"}],
                "overview": "Paul Atreides arrives on Arrakis.",
                "credits": {
                    "crew": [
                        {"job": "Producer", "name": "Mary Parent"},
                        {"job": "Director", "name": "Denis Villeneuve"},
                    ]
                },
            },
        )
    )

    api = ApiClient(test_settings, sleeper=lambda _: None)
    try:
        movie = enrich_media(api, "movie", norm, "")
    finally:
        api.close()

    assert movie.source == "tmdb"
    assert movie.title == "Dune"
    assert movie.creator == "Denis Villeneuve"
    assert movie.format == "4K UHD"
    assert movie.release_year == 2021
    assert movie.genres == ["Science Fiction", "Adventure"]
    assert movie.cover_url == "https://image.tmdb.org/t/p/w780/d5NXSklXo0qyIYkgV94XAgMIckC.jpg"


@respx.mock
def test_movie_tv_boxset_fallback_and_tmdb_ranking(test_settings: Settings) -> None:
    norm = normalize_barcode("883929671236", "movie")
    respx.get("https://api.upcitemdb.com/prod/trial/lookup").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "OK",
                "items": [{"title": "The Wire: The Complete Series [Blu-ray]", "images": []}],
            },
        )
    )
    respx.get("https://api.themoviedb.org/3/search/tv").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": 111,
                        "name": "The Wire Documentary",
                        "first_air_date": "2020-01-01",
                        "popularity": 2.0,
                        "vote_count": 5,
                    },
                    {
                        "id": 1438,
                        "name": "The Wire",
                        "first_air_date": "2002-06-02",
                        "popularity": 95.0,
                        "vote_count": 2100,
                        "poster_path": "/wire.jpg",
                    },
                ]
            },
        )
    )
    respx.get("https://api.themoviedb.org/3/tv/1438").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 1438,
                "name": "The Wire",
                "first_air_date": "2002-06-02",
                "genres": [{"name": "Crime"}, {"name": "Drama"}],
                "created_by": [{"name": "David Simon"}],
                "overview": "Baltimore crime drama.",
                "poster_path": "/wire.jpg",
            },
        )
    )

    api = ApiClient(test_settings, sleeper=lambda _: None)
    try:
        tv_box = enrich_media(api, "movie", norm, "")
    finally:
        api.close()

    assert tv_box.source == "tmdb_tv"
    assert tv_box.title == "The Wire"
    assert tv_box.creator == "David Simon"
    assert tv_box.release_year == 2002
    assert tv_box.format == "Blu-ray"


@respx.mock
def test_missing_downstream_creds_does_not_spend_upcitemdb_quota(test_settings: Settings) -> None:
    upc_route = respx.get("https://api.upcitemdb.com/prod/trial/lookup").mock(
        return_value=httpx.Response(200, json={"code": "OK", "items": []})
    )
    no_tmdb = test_settings.model_copy(update={"tmdb_read_access_token": "", "tmdb_api_key": ""})
    api = ApiClient(no_tmdb, sleeper=lambda _: None)
    try:
        with pytest.raises(LookupError) as exc:
            enrich_media(api, "movie", normalize_barcode("883929671236", "movie"), "")
    finally:
        api.close()
    assert exc.value.error_code == "missing_credentials"
    assert upc_route.call_count == 0

    no_game_creds = test_settings.model_copy(
        update={
            "scandex_api_token": "",
            "twitch_client_id": "",
            "twitch_client_secret": "",
            "rawg_api_key": "",
        }
    )
    api2 = ApiClient(no_game_creds, sleeper=lambda _: None)
    try:
        with pytest.raises(LookupError) as exc2:
            enrich_media(api2, "game", normalize_barcode("0711719546658", "game"), "")
    finally:
        api2.close()
    assert exc2.value.error_code == "missing_credentials"
    assert upc_route.call_count == 0


@respx.mock
def test_single_lookup_call_on_miss_and_no_retry_quota_double_spend(
    test_settings: Settings,
) -> None:
    scandex_route = respx.get("https://scandex.gamery.app/api/v2/lookup").mock(
        return_value=httpx.Response(404)
    )
    upc_route = respx.get("https://api.upcitemdb.com/prod/trial/lookup").mock(
        side_effect=[
            httpx.Response(
                429,
                headers={
                    "Retry-After": "1",
                    "X-RateLimit-Limit": "6",
                    "X-RateLimit-Remaining": "0",
                },
            ),
            httpx.Response(
                200,
                json={"code": "OK", "items": []},
                headers={"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "99"},
            ),
        ]
    )

    api = ApiClient(test_settings, sleeper=lambda _: None)
    try:
        with pytest.raises(LookupError) as exc:
            enrich_media(api, "game", normalize_barcode("0711719546658", "game"), "")
        remaining = api.rate_limits.upcitemdb_daily.remaining()
    finally:
        api.close()

    assert exc.value.error_code == "not_found"
    # ScanDex should make only 1 lookup call on 404 miss (not 2)
    assert scandex_route.call_count == 1
    # UPCitemdb retried once on 429, but burst header (limit=6) didn't poison daily quota
    assert upc_route.call_count == 2
    assert remaining == 99


def test_daily_quota_tracker_exhaustion_and_header_filtering(tmp_path) -> None:
    tracker = DailyQuotaTracker(tmp_path / "quota.json", "upcitemdb", daily_limit=100)
    # Burst header (limit=6 < daily_limit=100) must be ignored
    tracker.update_from_headers("0", "6")
    assert tracker.remaining() == 100

    # Daily header (limit=100) must update remote remaining
    tracker.update_from_headers("42", "100")
    assert tracker.remaining() == 42

    small = DailyQuotaTracker(tmp_path / "quota_small.json", "upcitemdb", daily_limit=2)
    assert small.remaining() == 2
    small.consume()
    small.consume()
    assert small.remaining() == 0
    with pytest.raises(LookupError) as exc:
        small.consume()
    assert exc.value.error_code == "rate_limit_exceeded"


@respx.mock
def test_game_boxart_priority_year_validation_and_retro_match(test_settings: Settings) -> None:
    _IGDB_TOKEN_CACHE.access_token = ""
    _IGDB_TOKEN_CACHE.expires_at = 0.0
    boxart_settings = test_settings.model_copy(
        update={
            "thegamesdb_api_key": "tgdb-key",
            "game_cover_priority": "boxart",
        }
    )

    # Retro PS1 Xenogears (1998): TheGamesDB matches platform=10 + year=1998 and wins
    norm_xeno = normalize_barcode("662248998022", "game")
    respx.get("https://scandex.gamery.app/api/v2/lookup").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 2,
                "igdb_metadata": {
                    "id": 999,
                    "name": "Xenogears",
                    "platform": {"id": 7, "name": "PlayStation"},
                },
            },
        )
    )
    respx.post("https://id.twitch.tv/oauth2/token").mock(
        return_value=httpx.Response(200, json={"access_token": "tw-tok", "expires_in": 3600})
    )
    respx.post("https://api.igdb.com/v4/games").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 999,
                    "name": "Xenogears",
                    "first_release_date": 908841600,  # 1998
                    "cover": {"image_id": "co_igdb_xeno"},
                    "involved_companies": [
                        {"developer": True, "company": {"name": "Square"}}
                    ],
                }
            ],
        )
    )
    tgdb_route = respx.get("https://api.thegamesdb.net/v1/Games/ByGameName").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "games": [
                        {"id": 500, "game_title": "Xenogears", "release_date": "1998-10-20"}
                    ]
                },
                "include": {
                    "boxart": {
                        "base_url": {"original": "https://cdn.thegamesdb.net/orig/"},
                        "data": {
                            "500": [
                                {"type": "boxart", "side": "front", "filename": "xeno-ps1.jpg"}
                            ]
                        },
                    }
                },
            },
        )
    )

    api = ApiClient(boxart_settings, sleeper=lambda _: None)
    try:
        xeno = enrich_media(api, "game", norm_xeno, "PS1")
    finally:
        api.close()

    assert "filter%5Bplatform%5D=10" in str(tgdb_route.calls[0].request.url)
    assert xeno.cover_url == "https://cdn.thegamesdb.net/orig/xeno-ps1.jpg"
    assert (
        "https://images.igdb.com/igdb/image/upload/t_cover_big_2x/co_igdb_xeno.jpg"
        in xeno.cover_candidates
    )

    # 2026 remake must REJECT a 1998 TheGamesDB match and fall back to IGDB
    respx.get("https://api.upcitemdb.com/prod/trial/lookup").mock(
        return_value=httpx.Response(200, json={"code": "OK", "items": []})
    )
    respx.post("https://api.igdb.com/v4/games").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 999,
                    "name": "The Legend of Zelda: Ocarina of Time",
                    "first_release_date": 1793836800,  # 2026
                    "cover": {"image_id": "cocv5r"},
                }
            ],
        )
    )
    respx.get("https://api.thegamesdb.net/v1/Games/ByGameName").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "games": [
                        {
                            "id": 161,
                            "game_title": "The Legend of Zelda: Ocarina of Time",
                            "release_date": "1998-11-23",
                        }
                    ]
                },
                "include": {
                    "boxart": {
                        "base_url": {"original": "https://cdn.thegamesdb.net/orig/"},
                        "data": {
                            "161": [
                                {"type": "boxart", "side": "front", "filename": "oot-n64.jpg"}
                            ]
                        },
                    }
                },
            },
        )
    )

    api2 = ApiClient(boxart_settings, sleeper=lambda _: None)
    try:
        remake = enrich_media(api2, "game", norm_xeno, "Switch 2")
    finally:
        api2.close()

    assert remake.cover_url == "https://images.igdb.com/igdb/image/upload/t_cover_big_2x/cocv5r.jpg"
    assert "https://cdn.thegamesdb.net/orig/oot-n64.jpg" not in remake.cover_candidates
