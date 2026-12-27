"""Barcode normalization, check-digit validation, and retail title cleaning."""

from __future__ import annotations

import re

from obsidian_vault.models import LookupError, MediaType, NormalizedBarcode

_NON_BARCODE_RE = re.compile(r"[\s\-_]+")
_YEAR_PARENS_RE = re.compile(r"\((19\d{2}|20\d{2})\)|\[(19\d{2}|20\d{2})\]")
_BRACKETED_TAG_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)")

# Movie retail packaging/format noise stripped before TMDB search
_MOVIE_FORMAT_TOKENS_RE = re.compile(
    r"\b("
    r"4k\s*ultra\s*hd|4k\s*uhd|ultra\s*hd|uhd|"
    r"blu[\s\-]?ray(?:\s*3d)?|bd[\s\-]?live|hd[\s\-]?dvd|dvd|"
    r"digital\s*copy|digital\s*hd|digital\s*code|digital|ultraviolet|uv|"
    r"combo\s*pack|steelbook|steel\s*book|mediabook|digibook|slipcover|"
    r"special\s*edition|collector'?s\s*edition|limited\s*edition|"
    r"(?:\d+(?:st|nd|rd|th)\s+)?anniversary\s*edition|ultimate\s*edition|"
    r"criterion\s*collection|director'?s\s*cut|extended\s*edition|extended\s*cut|"
    r"unrated(?:\s*edition)?|theatrical\s*cut|remastered|restored|"
    r"widescreen|full\s*screen|pan\s*&\s*scan|anamorphic|"
    r"\d+[\s\-]?disc(?:\s*set)?|region\s*[a-c0-9]|ntsc|pal|\bbd\b|"
    r"movie\s*only|includes\s*digital|hdr10\+?|dolby\s*vision|dolby\s*atmos"
    r")\b",
    re.IGNORECASE,
)

# Platform detection + stripping for game retail product names from UPCitemdb
_GAME_PLATFORM_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:playstation\s*5|ps\s*5)\b", re.IGNORECASE), "PS5"),
    (re.compile(r"\b(?:playstation\s*4|ps\s*4)\b", re.IGNORECASE), "PS4"),
    (re.compile(r"\b(?:playstation\s*3|ps\s*3)\b", re.IGNORECASE), "PS3"),
    (re.compile(r"\b(?:playstation\s*2|ps\s*2)\b", re.IGNORECASE), "PS2"),
    (re.compile(r"\b(?:playstation\s*1|ps\s*1|psx)\b", re.IGNORECASE), "PS1"),
    (re.compile(r"\b(?:nintendo\s*switch\s*2|switch\s*2)\b", re.IGNORECASE), "Switch 2"),
    (re.compile(r"\b(?:nintendo\s*switch|switch)\b", re.IGNORECASE), "Switch"),
    (re.compile(r"\b(?:xbox\s*series\s*[xs](?:\s*/\s*[xs])?)\b", re.IGNORECASE), "Xbox Series X"),
    (re.compile(r"\b(?:xbox\s*one)\b", re.IGNORECASE), "Xbox One"),
    (re.compile(r"\b(?:xbox\s*360)\b", re.IGNORECASE), "Xbox 360"),
    (re.compile(r"\b(?:nintendo\s*3ds|3ds)\b", re.IGNORECASE), "3DS"),
    (re.compile(r"\b(?:nintendo\s*ds)\b", re.IGNORECASE), "DS"),
    (re.compile(r"\b(?:game\s*boy\s*advance|gba)\b", re.IGNORECASE), "GBA"),
    (re.compile(r"\b(?:nintendo\s*gamecube|gamecube)\b", re.IGNORECASE), "GameCube"),
    (re.compile(r"\b(?:wii\s*u)\b", re.IGNORECASE), "Wii U"),
    (re.compile(r"\b(?:nintendo\s*wii)\b", re.IGNORECASE), "Wii"),
    (re.compile(r"\b(?:sega\s*dreamcast|dreamcast)\b", re.IGNORECASE), "Dreamcast"),
    (re.compile(r"\b(?:pc\s*dvd|windows\s*pc|pc\s*game)\b", re.IGNORECASE), "PC"),
)

_GAME_EDITION_NOISE_RE = re.compile(
    r"\b("
    r"standard\s*edition|deluxe\s*edition|collector'?s\s*edition|launch\s*edition|"
    r"day\s*one\s*edition|gold\s*edition|ultimate\s*edition|complete\s*edition|"
    r"game\s*of\s*the\s*year(?:\s*edition)?|goty(?:\s*edition)?|"
    r"greatest\s*hits|playstation\s*hits|nintendo\s*selects|platinum\s*hits|"
    r"video\s*game|physical\s*edition|retail\s*box"
    r")\b",
    re.IGNORECASE,
)

_MULTISPACE_RE = re.compile(r"\s+")
_TRAILING_SEP_RE = re.compile(r"[\s\-:/,|]+$")
_LEADING_SEP_RE = re.compile(r"^[\s\-:/,|]+")


def strip_barcode(raw: str) -> str:
    """Strip spaces, hyphens, and underscores while preserving trailing ISBN-10 'X'."""
    cleaned = _NON_BARCODE_RE.sub("", raw.strip())
    return cleaned.upper()


def is_valid_isbn10(code: str) -> bool:
    """Validate a 10-character ISBN-10 check digit."""
    if len(code) != 10 or not code[:9].isdigit() or (code[9] != "X" and not code[9].isdigit()):
        return False
    total = sum((10 - idx) * int(ch) for idx, ch in enumerate(code[:9]))
    total += 10 if code[9] == "X" else int(code[9])
    return total % 11 == 0


def is_valid_ean13(code: str) -> bool:
    """Validate a 13-digit EAN-13 / ISBN-13 / GTIN-13 check digit."""
    if len(code) != 13 or not code.isdigit():
        return False
    weighted = sum(int(ch) * (1 if idx % 2 == 0 else 3) for idx, ch in enumerate(code[:12]))
    check = (10 - (weighted % 10)) % 10
    return check == int(code[12])


def is_valid_upca(code: str) -> bool:
    """Validate a 12-digit UPC-A check digit."""
    if len(code) != 12 or not code.isdigit():
        return False
    return is_valid_ean13("0" + code)


def is_valid_ean8(code: str) -> bool:
    """Validate an 8-digit EAN-8 check digit."""
    if len(code) != 8 or not code.isdigit():
        return False
    weighted = sum(int(ch) * (3 if idx % 2 == 0 else 1) for idx, ch in enumerate(code[:7]))
    check = (10 - (weighted % 10)) % 10
    return check == int(code[7])


def isbn10_to_isbn13(isbn10: str) -> str:
    """Convert a valid ISBN-10 string to ISBN-13 (978 prefix)."""
    stem = "978" + isbn10[:9]
    weighted = sum(int(ch) * (1 if idx % 2 == 0 else 3) for idx, ch in enumerate(stem))
    check = (10 - (weighted % 10)) % 10
    return stem + str(check)


def isbn13_to_isbn10(isbn13: str) -> str | None:
    """Convert a 978-prefixed ISBN-13 string to ISBN-10; return None for 979."""
    if len(isbn13) != 13 or not isbn13.startswith("978") or not isbn13.isdigit():
        return None
    stem = isbn13[3:12]
    total = sum((10 - idx) * int(ch) for idx, ch in enumerate(stem))
    remainder = (11 - (total % 11)) % 11
    check = "X" if remainder == 10 else str(remainder)
    return stem + check


def normalize_barcode(raw: str, media_type: MediaType) -> NormalizedBarcode:
    """Normalize and validate an ISBN, UPC, or EAN barcode for the target media type."""
    cleaned = strip_barcode(raw)
    if not cleaned:
        raise LookupError("invalid_barcode", "Empty barcode value.", retryable=False)

    if media_type == "book":
        return _normalize_book_barcode(raw, cleaned)
    return _normalize_retail_barcode(raw, cleaned)


def _normalize_book_barcode(raw: str, cleaned: str) -> NormalizedBarcode:
    if is_valid_isbn10(cleaned):
        isbn13 = isbn10_to_isbn13(cleaned)
        return NormalizedBarcode(
            raw=raw,
            cleaned=cleaned,
            canonical=isbn13,
            ean13=isbn13,
            isbn10=cleaned,
            isbn13=isbn13,
            candidates=(isbn13, cleaned),
        )

    if is_valid_ean13(cleaned) and cleaned.startswith(("978", "979")):
        isbn10 = isbn13_to_isbn10(cleaned)
        candidates = (cleaned, isbn10) if isbn10 else (cleaned,)
        return NormalizedBarcode(
            raw=raw,
            cleaned=cleaned,
            canonical=cleaned,
            ean13=cleaned,
            isbn10=isbn10,
            isbn13=cleaned,
            candidates=candidates,
        )

    # Some older/non-ISBN paperbacks carry standard UPC-A/EAN-13 retail barcodes.
    if is_valid_upca(cleaned):
        ean13 = "0" + cleaned
        return NormalizedBarcode(
            raw=raw,
            cleaned=cleaned,
            canonical=ean13,
            ean13=ean13,
            upc12=cleaned,
            candidates=(ean13, cleaned),
        )

    if is_valid_ean13(cleaned):
        upc12 = cleaned[1:] if cleaned.startswith("0") else None
        candidates = (cleaned, upc12) if upc12 else (cleaned,)
        return NormalizedBarcode(
            raw=raw,
            cleaned=cleaned,
            canonical=cleaned,
            ean13=cleaned,
            upc12=upc12,
            candidates=candidates,
        )

    raise LookupError(
        "invalid_barcode",
        f"Invalid book ISBN/barcode '{raw}' (cleaned: '{cleaned}').",
        retryable=False,
    )


def _normalize_retail_barcode(raw: str, cleaned: str) -> NormalizedBarcode:
    if is_valid_upca(cleaned):
        ean13 = "0" + cleaned
        return NormalizedBarcode(
            raw=raw,
            cleaned=cleaned,
            canonical=ean13,
            ean13=ean13,
            upc12=cleaned,
            candidates=(ean13, cleaned),
        )

    if is_valid_ean13(cleaned):
        upc12 = cleaned[1:] if cleaned.startswith("0") else None
        candidates = (cleaned, upc12) if upc12 else (cleaned,)
        return NormalizedBarcode(
            raw=raw,
            cleaned=cleaned,
            canonical=cleaned,
            ean13=cleaned,
            upc12=upc12,
            candidates=candidates,
        )

    if is_valid_ean8(cleaned):
        return NormalizedBarcode(
            raw=raw,
            cleaned=cleaned,
            canonical=cleaned,
            candidates=(cleaned,),
        )

    # GTIN-14 with leading packaging digit 0 wrapping a valid EAN-13
    if len(cleaned) == 14 and cleaned.isdigit() and cleaned.startswith("0"):
        inner = cleaned[1:]
        if is_valid_ean13(inner):
            upc12 = inner[1:] if inner.startswith("0") else None
            candidates = (inner, upc12) if upc12 else (inner,)
            return NormalizedBarcode(
                raw=raw,
                cleaned=cleaned,
                canonical=inner,
                ean13=inner,
                upc12=upc12,
                candidates=candidates,
            )

    raise LookupError(
        "invalid_barcode",
        f"Invalid UPC/EAN barcode '{raw}' (cleaned: '{cleaned}').",
        retryable=False,
    )


_TRAILING_ARTICLE_RE = re.compile(r"^(.+?),\s+(The|An|A)$", re.IGNORECASE)


def restore_leading_article(title: str) -> str:
    """Convert inverted library titles like 'Patriot, The' back to 'The Patriot'."""
    match = _TRAILING_ARTICLE_RE.match(title.strip())
    if not match:
        return title.strip()
    body, article = match.groups()
    return f"{article} {body}".strip()


def clean_movie_title(raw_title: str) -> tuple[str, int | None]:
    """Strip DVD/Blu-ray/4K retail packaging tokens and extract optional release year hint."""
    year_hint: int | None = None
    year_match = _YEAR_PARENS_RE.search(raw_title)
    if not year_match:
        year_match = re.search(r"\((19\d{2}|20\d{2})\b", raw_title)
    if year_match:
        group2 = (
            year_match.group(2) if year_match.lastindex and year_match.lastindex >= 2 else None
        )
        year_str = year_match.group(1) or group2
        if year_str:
            year_hint = int(year_str)

    cleaned = _BRACKETED_TAG_RE.sub(" ", raw_title)
    cleaned = _MOVIE_FORMAT_TOKENS_RE.sub(" ", cleaned)
    # Remove trailing separator clusters left after stripping tokens (e.g. "Dune - / +")
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip()
    cleaned = re.sub(r"[\s\-:/,+]+$", "", cleaned)
    cleaned = _LEADING_SEP_RE.sub("", cleaned).strip()
    # Collapse leftover empty connectors like "Title + " or "Title / "
    cleaned = re.sub(r"\s+[+/&-]\s*$", "", cleaned).strip()
    cleaned = restore_leading_article(cleaned)
    return cleaned, year_hint


_TV_SEASON_NOISE_RE = re.compile(
    r"\b("
    r"(?:the\s+)?complete\s+(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|"
    r"\d+(?:st|nd|rd|th)?\s+)?(?:series|seasons?|collection|miniseries|mini[\s\-]?series|box\s*set)|"
    r"seasons?\s*\d+(?:\s*[-–&]\s*\d+)?|"
    r"series\s*\d+(?:\s*[-–&]\s*\d+)?|"
    r"s\d{1,2}(?:\s*[-–]\s*s?\d{1,2})?|"
    r"miniseries|mini[\s\-]?series|tv\s*series|television\s*series|"
    r"box\s*set|vol(?:ume)?\.?\s*\d+"
    r")\b",
    re.IGNORECASE,
)


def is_likely_tv_boxset(raw_title: str) -> bool:
    """Return True if a retail disc title looks like a TV series or season box set."""
    return bool(_TV_SEASON_NOISE_RE.search(raw_title))


def clean_tv_title(raw_title: str) -> tuple[str, int | None]:
    """Strip both disc packaging and TV season/box-set tokens for TMDB TV search."""
    base, year_hint = clean_movie_title(raw_title)
    cleaned = _TV_SEASON_NOISE_RE.sub(" ", base)
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip()
    cleaned = re.sub(r"[\s\-:/,+]+$", "", cleaned)
    cleaned = _LEADING_SEP_RE.sub("", cleaned).strip()
    return cleaned, year_hint


def clean_game_title(raw_title: str) -> tuple[str, str | None]:
    """Strip platform and retail edition suffixes from a game title and infer platform."""
    inferred_platform: str | None = None
    cleaned = raw_title
    for pattern, platform_name in _GAME_PLATFORM_PATTERNS:
        if pattern.search(cleaned):
            if inferred_platform is None:
                inferred_platform = platform_name
            cleaned = pattern.sub(" ", cleaned)

    cleaned = _BRACKETED_TAG_RE.sub(" ", cleaned)
    cleaned = _GAME_EDITION_NOISE_RE.sub(" ", cleaned)
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip()
    cleaned = _TRAILING_SEP_RE.sub("", cleaned)
    cleaned = _LEADING_SEP_RE.sub("", cleaned).strip()
    return cleaned, inferred_platform
