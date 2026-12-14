"""CSV queue ingestion, idempotency, locking, and processed/failed log hygiene."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from obsidian_vault.assets import cache_cover_image
from obsidian_vault.config import Settings
from obsidian_vault.icloud import (
    atomic_write_text,
    ensure_icloud_downloaded,
    icloud_placeholder_for,
    is_icloud_evicted,
    vault_lock,
)
from obsidian_vault.models import VALID_MEDIA_TYPES, LookupError, MediaType, QueueRow
from obsidian_vault.normalize import (
    is_valid_ean13,
    is_valid_isbn10,
    normalize_barcode,
    strip_barcode,
)
from obsidian_vault.providers.http import ApiClient
from obsidian_vault.providers.router import enrich_media
from obsidian_vault.vault_writer import build_barcode_index, write_or_refresh_note

QUEUE_HEADERS = ["barcode", "media_type", "format", "timestamp"]
PROCESSED_HEADERS = [
    "barcode",
    "media_type",
    "format",
    "timestamp",
    "processed_at",
    "result",
    "note_path",
    "source",
]
FAILED_HEADERS = [
    "barcode",
    "media_type",
    "format",
    "timestamp",
    "failed_at",
    "error_code",
    "error_reason",
]


@dataclass(frozen=True, slots=True)
class ProcessSummary:
    """Aggregated counts returned after processing _inbox/media_queue.csv."""

    queued: int = 0
    created: int = 0
    refreshed: int = 0
    duplicates_skipped: int = 0
    failed: int = 0
    dry_run: bool = False


def inbox_paths(vault_root: Path) -> tuple[Path, Path, Path]:
    """Return paths for (media_queue.csv, media_processed.csv, media_failed.csv)."""
    inbox = vault_root / "_inbox"
    return (
        inbox / "media_queue.csv",
        inbox / "media_processed.csv",
        inbox / "media_failed.csv",
    )


def ensure_inbox_files(vault_root: Path) -> None:
    """Create _inbox CSVs with headers if absent, without clobbering evicted iCloud files."""
    queue_path, processed_path, failed_path = inbox_paths(vault_root)
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    for path, headers in (
        (queue_path, QUEUE_HEADERS),
        (processed_path, PROCESSED_HEADERS),
        (failed_path, FAILED_HEADERS),
    ):
        ensure_icloud_downloaded(path)
        if is_icloud_evicted(path) or icloud_placeholder_for(path).exists():
            # File is still evicted on iCloud Drive; never overwrite it with an empty header.
            continue
        if not path.exists() or path.stat().st_size == 0:
            atomic_write_text(path, _format_csv_row(headers) + "\n")


def _format_csv_row(fields: list[str]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="")
    writer.writerow(fields)
    return buf.getvalue()


def _append_csv_rows(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    if not rows:
        return
    ensure_icloud_downloaded(path)
    existing = ""
    if path.exists():
        existing = path.read_text(encoding="utf-8-sig")

    lines: list[str] = []
    if not existing.strip():
        lines.append(_format_csv_row(headers))
    else:
        lines.append(existing.rstrip("\r\n"))

    for row in rows:
        lines.append(_format_csv_row(row))
    atomic_write_text(path, "\n".join(lines) + "\n")


def _is_header_row(row: list[str]) -> bool:
    if not row:
        return False
    first = row[0].strip().lower()
    second = row[1].strip().lower() if len(row) > 1 else ""
    return first == "barcode" and second == "media_type"


def read_queue(queue_path: Path) -> tuple[list[QueueRow], list[str]]:
    """Read queue rows and raw non-empty physical lines from _inbox/media_queue.csv."""
    ensure_icloud_downloaded(queue_path)
    if not queue_path.exists():
        return [], []

    raw_text = queue_path.read_text(encoding="utf-8-sig")
    raw_lines = [line for line in raw_text.splitlines() if line.strip()]
    if not raw_lines:
        return [], []

    rows: list[QueueRow] = []
    consumed_lines: list[str] = []
    for idx, line in enumerate(raw_lines):
        parsed = next(csv.reader([line]))
        if idx == 0 and _is_header_row(parsed):
            continue
        if not parsed or not any(cell.strip() for cell in parsed):
            continue
        barcode = parsed[0].strip() if len(parsed) > 0 else ""
        media_type = parsed[1].strip().lower() if len(parsed) > 1 else ""
        fmt = parsed[2].strip() if len(parsed) > 2 else ""
        timestamp = parsed[3].strip() if len(parsed) > 3 else ""
        rows.append(
            QueueRow(barcode=barcode, media_type=media_type, format=fmt, timestamp=timestamp)
        )
        consumed_lines.append(line)

    return rows, consumed_lines


def _drain_consumed_lines(queue_path: Path, consumed_raw_lines: list[str]) -> None:
    """Remove only the exact lines we processed, preserving rows appended mid-run."""
    if not consumed_raw_lines or not queue_path.exists():
        return
    current_text = queue_path.read_text(encoding="utf-8-sig")
    current_lines = [line for line in current_text.splitlines() if line.strip()]

    remaining_to_remove = list(consumed_raw_lines)
    kept_lines: list[str] = []
    saw_header = False

    for idx, line in enumerate(current_lines):
        parsed = next(csv.reader([line]))
        if idx == 0 and _is_header_row(parsed):
            saw_header = True
            kept_lines.append(line)
            continue
        if line in remaining_to_remove:
            remaining_to_remove.remove(line)
        else:
            kept_lines.append(line)

    if not saw_header:
        kept_lines.insert(0, _format_csv_row(QUEUE_HEADERS))

    atomic_write_text(queue_path, "\n".join(kept_lines) + "\n")


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def resolve_media_type(raw_type: str, raw_barcode: str) -> MediaType:
    """Validate media_type, auto-detecting 'book' from ISBN-10/13 when 'auto' or blank."""
    normalized = raw_type.strip().lower()
    if normalized in VALID_MEDIA_TYPES:
        return normalized  # type: ignore[return-value]

    if normalized in ("", "auto"):
        cleaned = strip_barcode(raw_barcode)
        if is_valid_isbn10(cleaned) or (
            is_valid_ean13(cleaned) and cleaned.startswith(("978", "979"))
        ):
            return "book"
        raise LookupError(
            "invalid_media_type",
            f"Cannot auto-detect media_type for non-ISBN barcode '{raw_barcode}'. "
            "Specify book, movie, music, or game.",
            retryable=False,
        )

    raise LookupError(
        "invalid_media_type",
        f"Unsupported media_type '{raw_type}'. Expected one of {', '.join(VALID_MEDIA_TYPES)}.",
        retryable=False,
    )


def ingest_single_barcode(
    settings: Settings,
    *,
    vault_root: Path,
    barcode: str,
    media_type: str = "auto",
    fmt: str = "",
    refresh: bool = False,
    api_client: ApiClient | None = None,
) -> tuple[Path, str, str]:
    """Directly enrich and write/refresh one barcode into the vault (without CSV queue)."""
    with vault_lock(settings.state_dir, vault_root):
        resolved_type = resolve_media_type(media_type, barcode)
        norm = normalize_barcode(barcode, resolved_type)
        barcode_index = build_barcode_index(vault_root)
        existing_path = next(
            (barcode_index[cand] for cand in norm.candidates if cand in barcode_index),
            None,
        )
        if existing_path is not None and not refresh:
            return existing_path, "duplicate_skipped", "local_index"

        owns_client = api_client is None
        client = api_client or ApiClient(settings)
        try:
            media = enrich_media(client, resolved_type, norm, fmt)
            cover_link = cache_cover_image(
                client,
                vault_root,
                media.barcode,
                media.cover_candidates,
                refresh=refresh,
            )
            note_path, action = write_or_refresh_note(
                vault_root,
                media,
                cover_link,
                refresh=refresh,
                existing_path=existing_path,
            )
            return note_path, action, media.source
        finally:
            if owns_client:
                client.close()


def _is_addon_barcode(raw_barcode: str) -> bool:
    """Return True for short numeric price/add-on barcodes (e.g., 2-5 digit EAN-5/UPC-5)."""
    cleaned = strip_barcode(raw_barcode)
    return bool(cleaned) and cleaned.isdigit() and len(cleaned) < 8


def process_queue(
    settings: Settings,
    *,
    vault_root: Path,
    refresh: bool = False,
    dry_run: bool = False,
    limit: int | None = None,
    api_client: ApiClient | None = None,
) -> ProcessSummary:
    """Process pending rows in _inbox/media_queue.csv with per-item checkpoint commits."""
    with vault_lock(settings.state_dir, vault_root):
        ensure_inbox_files(vault_root)
        queue_path, processed_path, failed_path = inbox_paths(vault_root)
        rows, raw_lines = read_queue(queue_path)
        if limit is not None and limit >= 0:
            rows = rows[:limit]
            raw_lines = raw_lines[:limit]

        if not rows:
            return ProcessSummary(dry_run=dry_run)

        barcode_index = build_barcode_index(vault_root)
        owns_client = api_client is None
        client = api_client or ApiClient(settings)

        created = 0
        refreshed = 0
        duplicates_skipped = 0
        failed = 0

        try:
            for row, raw_line in zip(rows, raw_lines, strict=True):
                try:
                    if _is_addon_barcode(row.barcode):
                        duplicates_skipped += 1
                        if not dry_run:
                            _append_csv_rows(
                                processed_path,
                                PROCESSED_HEADERS,
                                [
                                    [
                                        strip_barcode(row.barcode),
                                        row.media_type,
                                        row.format,
                                        row.timestamp,
                                        _now_iso(),
                                        "addon_barcode_ignored",
                                        "",
                                        "filter",
                                    ]
                                ],
                            )
                            _drain_consumed_lines(queue_path, [raw_line])
                        continue

                    media_type = resolve_media_type(row.media_type, row.barcode)
                    norm = normalize_barcode(row.barcode, media_type)

                    existing_path = next(
                        (barcode_index[cand] for cand in norm.candidates if cand in barcode_index),
                        None,
                    )
                    if existing_path is not None and not refresh:
                        duplicates_skipped += 1
                        if not dry_run:
                            rel = existing_path.relative_to(vault_root).as_posix()
                            _append_csv_rows(
                                processed_path,
                                PROCESSED_HEADERS,
                                [
                                    [
                                        norm.canonical,
                                        media_type,
                                        row.format,
                                        row.timestamp,
                                        _now_iso(),
                                        "duplicate_skipped",
                                        rel,
                                        "local_index",
                                    ]
                                ],
                            )
                            _drain_consumed_lines(queue_path, [raw_line])
                        continue

                    if dry_run:
                        if existing_path is not None:
                            refreshed += 1
                        else:
                            created += 1
                        continue

                    media = enrich_media(client, media_type, norm, row.format)
                    cover_link = cache_cover_image(
                        client,
                        vault_root,
                        media.barcode,
                        media.cover_candidates,
                        refresh=refresh,
                    )
                    note_path, action = write_or_refresh_note(
                        vault_root,
                        media,
                        cover_link,
                        refresh=refresh,
                        existing_path=existing_path,
                    )
                    barcode_index[media.barcode] = note_path
                    for cand in norm.candidates:
                        barcode_index[cand] = note_path

                    if action == "refreshed":
                        refreshed += 1
                    else:
                        created += 1

                    rel = note_path.relative_to(vault_root).as_posix()
                    _append_csv_rows(
                        processed_path,
                        PROCESSED_HEADERS,
                        [
                            [
                                media.barcode,
                                media_type,
                                media.format,
                                row.timestamp,
                                _now_iso(),
                                action,
                                rel,
                                media.source,
                            ]
                        ],
                    )
                    _drain_consumed_lines(queue_path, [raw_line])
                except LookupError as exc:
                    failed += 1
                    if not dry_run:
                        _append_csv_rows(
                            failed_path,
                            FAILED_HEADERS,
                            [
                                [
                                    row.barcode,
                                    row.media_type,
                                    row.format,
                                    row.timestamp,
                                    _now_iso(),
                                    exc.error_code,
                                    exc.reason,
                                ]
                            ],
                        )
                        _drain_consumed_lines(queue_path, [raw_line])
                except Exception as exc:  # pragma: no cover - defensive guard per item
                    failed += 1
                    if not dry_run:
                        _append_csv_rows(
                            failed_path,
                            FAILED_HEADERS,
                            [
                                [
                                    row.barcode,
                                    row.media_type,
                                    row.format,
                                    row.timestamp,
                                    _now_iso(),
                                    "unexpected_error",
                                    str(exc),
                                ]
                            ],
                        )
                        _drain_consumed_lines(queue_path, [raw_line])
        finally:
            if owns_client:
                client.close()

        return ProcessSummary(
            queued=len(rows),
            created=created,
            refreshed=refreshed,
            duplicates_skipped=duplicates_skipped,
            failed=failed,
            dry_run=dry_run,
        )


def retry_failed_rows(
    vault_root: Path,
    *,
    state_dir: Path | None = None,
    error_code: str | None = None,
) -> int:
    """Move failed rows from _inbox/media_failed.csv back into _inbox/media_queue.csv."""
    lock_dir = state_dir or Path("~/.cache/obsidian-vault").expanduser()
    with vault_lock(lock_dir, vault_root):
        ensure_inbox_files(vault_root)
        queue_path, _, failed_path = inbox_paths(vault_root)
        ensure_icloud_downloaded(failed_path)
        if not failed_path.exists():
            return 0

        text = failed_path.read_text(encoding="utf-8-sig")
        lines = [line for line in text.splitlines() if line.strip()]
        if not lines:
            return 0

        requeued: list[list[str]] = []
        kept_failed: list[list[str]] = []

        for idx, line in enumerate(lines):
            parsed = next(csv.reader([line]))
            if idx == 0 and parsed and parsed[0].strip().lower() == "barcode":
                continue
            if len(parsed) < 2:
                continue
            row_code = parsed[5].strip() if len(parsed) > 5 else ""
            if error_code is None or row_code == error_code:
                requeued.append(
                    [
                        parsed[0].strip() if len(parsed) > 0 else "",
                        parsed[1].strip() if len(parsed) > 1 else "",
                        parsed[2].strip() if len(parsed) > 2 else "",
                        parsed[3].strip() if len(parsed) > 3 else "",
                    ]
                )
            else:
                kept_failed.append(parsed)

        if not requeued:
            return 0

        _append_csv_rows(queue_path, QUEUE_HEADERS, requeued)
        new_failed_lines = [_format_csv_row(FAILED_HEADERS)]
        for row in kept_failed:
            new_failed_lines.append(_format_csv_row(row))
        atomic_write_text(failed_path, "\n".join(new_failed_lines) + "\n")
        return len(requeued)
