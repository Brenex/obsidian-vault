"""Tests for barcode normalization, check digits, and retail title cleaning."""

from __future__ import annotations

import pytest

from obsidian_vault.models import LookupError
from obsidian_vault.normalize import (
    clean_game_title,
    clean_movie_title,
    clean_tv_title,
    is_likely_tv_boxset,
    is_valid_ean13,
    is_valid_isbn10,
    is_valid_upca,
    isbn10_to_isbn13,
    isbn13_to_isbn10,
    normalize_barcode,
    strip_barcode,
)


def test_strip_barcode() -> None:
    assert strip_barcode(" 978-0-441-17271-9 ") == "9780441172719"
    assert strip_barcode("0-439-42089-x") == "043942089X"


def test_isbn_validation_and_conversions() -> None:
    assert is_valid_isbn10("0441172717")
    assert not is_valid_isbn10("0441172718")
    assert is_valid_ean13("9780441172719")
    assert is_valid_ean13("9791032300008")
    assert not is_valid_ean13("9780441172710")

    assert isbn10_to_isbn13("0441172717") == "9780441172719"
    assert isbn13_to_isbn10("9780441172719") == "0441172717"
    assert isbn13_to_isbn10("9791032300008") is None


def test_upca_and_ean13_equivalence() -> None:
    assert is_valid_upca("711719546658")
    from_upc = normalize_barcode("711719546658", "game")
    from_ean = normalize_barcode("0711719546658", "game")

    assert from_upc.canonical == "0711719546658"
    assert from_ean.canonical == "0711719546658"
    assert from_upc.upc12 == "711719546658"
    assert from_ean.upc12 == "711719546658"
    assert from_upc.candidates == ("0711719546658", "711719546658")


def test_book_normalization_handles_isbn10_and_979() -> None:
    b10 = normalize_barcode("0-441-17271-7", "book")
    assert b10.canonical == "9780441172719"
    assert b10.isbn10 == "0441172717"
    assert b10.candidates == ("9780441172719", "0441172717")

    b979 = normalize_barcode("979-10-323-0000-8", "book")
    assert b979.canonical == "9791032300008"
    assert b979.isbn10 is None
    assert b979.candidates == ("9791032300008",)


def test_invalid_barcode_raises_non_retryable_lookup_error() -> None:
    with pytest.raises(LookupError) as exc:
        normalize_barcode("1234567890", "book")
    assert exc.value.error_code == "invalid_barcode"
    assert not exc.value.retryable

    with pytest.raises(LookupError) as exc2:
        normalize_barcode("   ", "movie")
    assert exc2.value.error_code == "invalid_barcode"


@pytest.mark.parametrize(
    ("raw", "expected_title", "expected_year"),
    [
        ("Dune (2021) [4K UHD + Blu-ray + Digital]", "Dune", 2021),
        ("Blade Runner 2049 4K Ultra HD SteelBook", "Blade Runner 2049", None),
        ("Seven Samurai - Criterion Collection [Blu-ray]", "Seven Samurai", None),
        ("The Matrix (1999) Special Edition Widescreen DVD", "The Matrix", 1999),
    ],
)
def test_clean_movie_title(raw: str, expected_title: str, expected_year: int | None) -> None:
    title, year = clean_movie_title(raw)
    assert title == expected_title
    assert year == expected_year


@pytest.mark.parametrize(
    ("raw", "expected_title", "expected_platform"),
    [
        ("God of War Ragnarök - Launch Edition - PlayStation 5", "God of War Ragnarök", "PS5"),
        (
            "The Legend of Zelda: Tears of the Kingdom [Nintendo Switch]",
            "The Legend of Zelda: Tears of the Kingdom",
            "Switch",
        ),
        ("Elden Ring Collector's Edition Xbox Series X", "Elden Ring", "Xbox Series X"),
    ],
)
def test_clean_game_title(raw: str, expected_title: str, expected_platform: str | None) -> None:
    title, platform = clean_game_title(raw)
    assert title == expected_title
    assert platform == expected_platform


@pytest.mark.parametrize(
    ("raw", "expected_is_tv", "expected_title"),
    [
        ("The Wire: The Complete Series [Blu-ray]", True, "The Wire"),
        ("Breaking Bad - Season 1 (DVD)", True, "Breaking Bad"),
        ("Band of Brothers: Complete Miniseries [Blu-ray]", True, "Band of Brothers"),
        ("Dune (2021) [4K UHD + Blu-ray]", False, "Dune"),
    ],
)
def test_tv_boxset_detection_and_cleaning(
    raw: str,
    expected_is_tv: bool,
    expected_title: str,
) -> None:
    assert is_likely_tv_boxset(raw) is expected_is_tv
    if expected_is_tv:
        title, _ = clean_tv_title(raw)
        assert title == expected_title
