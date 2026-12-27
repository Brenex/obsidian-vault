"""Offline tests for Delicious Library XML parsing and hybrid API-enriched importing."""

from __future__ import annotations

import plistlib
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import respx

from obsidian_vault.config import Settings
from obsidian_vault.delicious_import import import_delicious_xml, parse_delicious_xml
from obsidian_vault.providers.http import ApiClient
from obsidian_vault.vault_writer import split_frontmatter


def _write_plist(path: Path, records: list[dict[str, Any]]) -> Path:
    with path.open("wb") as handle:
        plistlib.dump(records, handle, fmt=plistlib.FMT_XML)
    return path


def test_parse_delicious_xml_normalizes_types_formats_and_edge_cases(tmp_path: Path) -> None:
    xml_path = _write_plist(
        tmp_path / "library.xml",
        [
            {
                "type": "Book",
                "title": "The Starcraft Archive: An Anthology",
                "asin": "1416549293",
                "ean": "",
                "isbn": "",
                "formatSingularString": "Hardback",
                "creatorsCompositeString": "Jeff Grubb",
                "genresCompositeString": "Subjects\nScience Fiction",
                "publishDate": datetime(2007, 11, 13),
                "creationDate": datetime(2018, 9, 10),
                "uuidString": "D349CD22-1506-4946-ABBD-A8A4EF594F73",
            },
            {
                "type": "Movie",
                "title": "Patriot, The (2000, Extended Cut) - BD",
                "subtitle": "",
                "ean": "0043396196759",
                "formatSingularString": "DVD",
                "featuresCompositeString": "Region Free Blu-ray\nBlu-ray",
                "publishDate": datetime(2014, 1, 1),
                "creationDate": datetime(2017, 3, 21),
                "uuidString": "11111111-1111-1111-1111-111111111111",
            },
            {
                "type": "Movie",
                "title": "300 Gerard Butler, Lena Headey, David Wenham, Vincent Regan",
                "ean": "0012569823730",
                "formatSingularString": "CD-ROM",
                "publishDate": datetime(2007, 7, 31),
                "creationDate": datetime(2017, 3, 21),
                "uuidString": "22222222-2222-2222-2222-222222222222",
            },
            {
                "type": "VideoGame",
                "title": "Infinite Space - Nintendo DS",
                "asin": "B002BRWU8U",
                "ean": "",
                "formatSingularString": "Video Game",
                "platformsCompositeString": "",
                "creatorsCompositeString": "PlatinumGames",
                "rating": 5.0,
                "publishDate": datetime(2010, 3, 16),
                "creationDate": datetime(2020, 5, 1),
                "uuidString": "74A45D16-C02F-42EC-9CAE-E6EC9183294C",
            },
            {
                "type": "Music",
                "title": "Deus Ex: Human Revolution (Deluxe Double Vinyl)",
                "asin": "",
                "ean": "",
                "formatSingularString": "Vinyl",
                "creatorsCompositeString": "Laced Records",
                "notes": "Tracklist:\nIcarus",
                "creationDate": datetime(2017, 6, 21),
                "uuidString": "3F7A7E21-339E-4BC8-A3C0-9DA8CAB4799B",
            },
        ],
    )

    items = parse_delicious_xml(xml_path)
    assert len(items) == 5

    book, patriot, movie_300, game, music = items
    # Book recovered valid ISBN-10 from ASIN and normalized Hardback -> Hardcover
    assert book.media_type == "book"
    assert book.barcode == "9781416549291"
    assert book.norm_barcode is not None
    assert book.format == "Hardcover"
    assert book.genres == ("Science Fiction",)

    # Movie restored leading article, inferred Blu-ray from features, and extracted year 2000
    assert patriot.media_type == "movie"
    assert patriot.format == "Blu-ray"
    assert patriot.theatrical_year == 2000

    # Actor-stuffed title stripped cleanly and CD-ROM junk format dropped
    assert movie_300.title == "300"
    assert movie_300.format == ""
    assert movie_300.theatrical_year is None

    # Game inferred DS from title, used ASIN identifier, preserved 5-star rating
    assert game.media_type == "game"
    assert game.format == "DS"
    assert game.barcode == "B002BRWU8U"
    assert game.norm_barcode is None
    assert game.rating == 5

    # Music with no EAN or ASIN got deterministic DL-<uuid> key and preserved notes
    assert music.media_type == "music"
    assert music.barcode == "DL-3F7A7E21"
    assert music.format == "Vinyl"
    assert "Icarus" in music.notes


@respx.mock
def test_hybrid_import_enriches_without_upcitemdb_and_is_idempotent(
    tmp_path: Path,
    tmp_vault: Path,
    test_settings: Settings,
    fake_jpeg_bytes: bytes,
) -> None:
    xml_path = _write_plist(
        tmp_path / "library.xml",
        [
            {
                "type": "Book",
                "title": "Dune",
                "ean": "9780441172719",
                "isbn": "0441172717",
                "formatSingularString": "Paperback",
                "creatorsCompositeString": "Frank Herbert",
                "publishDate": datetime(1990, 9, 1),
                "creationDate": datetime(2018, 9, 10),
                "coverImageLargeURLString": "https://amazon.example/dune.jpg",
                "uuidString": "A1",
            },
            {
                "type": "Movie",
                "title": "Inception",
                "subtitle": "(Blu-ray)",
                "ean": "0883929107384",
                "formatSingularString": "Blu-ray",
                "publishDate": datetime(2010, 12, 7),
                "creationDate": datetime(2017, 3, 21),
                "coverImageLargeURLString": "https://amazon.example/inception.jpg",
                "uuidString": "A2",
            },
            {
                "type": "Movie",
                "title": "Bond 50: The Complete 22 Film Collection",
                "subtitle": "[Blu-ray]",
                "ean": "0883904258827",
                "formatSingularString": "Blu-ray",
                "publishDate": datetime(2012, 9, 25),
                "creationDate": datetime(2017, 5, 30),
                "coverImageLargeURLString": "https://amazon.example/bond50.jpg",
                "uuidString": "A3",
            },
            {
                "type": "VideoGame",
                "title": "Dead Space",
                "ean": "0014633157277",
                "formatSingularString": "Video Game",
                "platformsCompositeString": "PlayStation 3",
                "creatorsCompositeString": "EA Redwood Shores",
                "publishDate": datetime(2008, 10, 14),
                "creationDate": datetime(2017, 5, 30),
                "rating": 5.0,
                "coverImageLargeURLString": "https://amazon.example/deadspace.jpg",
                "uuidString": "A4",
            },
            {
                "type": "Music",
                "title": "Deus Ex: Human Revolution (Deluxe Double Vinyl)",
                "ean": "",
                "asin": "",
                "formatSingularString": "Vinyl",
                "creatorsCompositeString": "Laced Records",
                "notes": "Deluxe gold foil pressing",
                "creationDate": datetime(2017, 6, 21),
                "uuidString": "3F7A7E21-339E-4BC8-A3C0-9DA8CAB4799B",
            },
        ],
    )

    # Book: Open Library hit
    respx.get("https://openlibrary.org/api/books").mock(
        return_value=httpx.Response(
            200,
            json={
                "ISBN:9780441172719": {
                    "title": "Dune",
                    "authors": [{"name": "Frank Herbert"}],
                    "publish_date": "1965",
                    "subjects": [{"name": "Science Fiction"}],
                    "cover": {"large": "https://covers.openlibrary.org/b/id/1-L.jpg"},
                }
            },
        )
    )
    respx.get("https://covers.openlibrary.org/b/isbn/9780441172719-L.jpg?default=false").mock(
        return_value=httpx.Response(200, content=fake_jpeg_bytes)
    )

    # Movie: TMDB direct search (no UPCitemdb!)
    respx.get("https://api.themoviedb.org/3/search/movie").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": 27205,
                        "title": "Inception",
                        "release_date": "2010-07-16",
                        "poster_path": "/inception.jpg",
                        "popularity": 95.0,
                    }
                ]
            },
        )
    )
    respx.get("https://api.themoviedb.org/3/movie/27205").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 27205,
                "title": "Inception",
                "release_date": "2010-07-16",
                "overview": "Dream heist.",
                "genres": [{"name": "Science Fiction"}, {"name": "Action"}],
                "poster_path": "/inception.jpg",
                "credits": {"crew": [{"job": "Director", "name": "Christopher Nolan"}]},
            },
        )
    )
    respx.get("https://image.tmdb.org/t/p/w780/inception.jpg").mock(
        return_value=httpx.Response(200, content=fake_jpeg_bytes)
    )
    respx.get("https://amazon.example/bond50.jpg").mock(
        return_value=httpx.Response(200, content=fake_jpeg_bytes)
    )

    # Game: ScanDex misses (404), IGDB matches by title directly (no UPCitemdb!)
    respx.get("https://scandex.gamery.app/api/v2/lookup").mock(return_value=httpx.Response(404))
    respx.post("https://id.twitch.tv/oauth2/token").mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
    )
    respx.post("https://api.igdb.com/v4/games").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": 500,
                    "name": "Dead Space",
                    "first_release_date": 1223942400,
                    "genres": [{"name": "Shooter"}],
                    "platforms": [{"name": "PlayStation 3"}],
                    "cover": {"image_id": "co_ds"},
                    "involved_companies": [
                        {"developer": True, "company": {"name": "EA Redwood Shores"}}
                    ],
                }
            ],
        )
    )
    respx.get("https://images.igdb.com/igdb/image/upload/t_cover_big_2x/co_ds.jpg").mock(
        return_value=httpx.Response(200, content=fake_jpeg_bytes)
    )

    # Music: Discogs title search returns empty -> clean XML fallback with notes preserved
    respx.get("https://api.discogs.com/database/search").mock(
        return_value=httpx.Response(200, json={"results": []})
    )

    # Ensure UPCitemdb is NEVER called
    upc_route = respx.get("https://api.upcitemdb.com/prod/trial/lookup").mock(
        return_value=httpx.Response(500)
    )

    with ApiClient(test_settings, sleeper=lambda _: None) as api:
        summary = import_delicious_xml(
            test_settings,
            vault_root=tmp_vault,
            xml_path=xml_path,
            api_client=api,
        )

    assert not upc_route.called
    assert summary.total_parsed == 5
    assert summary.created == 5
    assert summary.enriched_api == 3  # Dune, Inception, Dead Space
    assert summary.xml_fallback == 2  # Bond 50 boxset, Deus Ex vinyl
    assert summary.covers_cached == 4  # All except Deus Ex vinyl (no cover URL)
    assert summary.failed == 0

    # Verify XML user fields preserved on created notes
    dead_space_note = tmp_vault / "Library" / "game" / "Dead Space (2008).md"
    fm, _ = split_frontmatter(dead_space_note.read_text(encoding="utf-8"))
    assert fm["format"] == "PS3"
    assert fm["rating"] == 5
    assert str(fm["date_added"]) == "2017-05-30"

    bond_note = (
        tmp_vault / "Library" / "movie" / "Bond 50 - The Complete 22 Film Collection (2012).md"
    )
    assert bond_note.exists()

    vinyl_note = (
        tmp_vault / "Library" / "music" / "Deus Ex - Human Revolution (Deluxe Double Vinyl).md"
    )
    vinyl_text = vinyl_note.read_text(encoding="utf-8")
    assert "Deluxe gold foil pressing" in vinyl_text

    # Re-running import is 100% idempotent (skips all 5 without extra API calls)
    with ApiClient(test_settings, sleeper=lambda _: None) as api:
        rerun = import_delicious_xml(
            test_settings,
            vault_root=tmp_vault,
            xml_path=xml_path,
            api_client=api,
        )
    assert rerun.created == 0
    assert rerun.duplicates_skipped == 5
