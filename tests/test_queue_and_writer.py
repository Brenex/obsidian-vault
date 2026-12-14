"""Tests for queue processing, idempotency, --refresh preservation, and failure handling."""

from __future__ import annotations

import csv
from pathlib import Path

import httpx
import pytest
import respx

from obsidian_vault.config import Settings
from obsidian_vault.models import LookupError
from obsidian_vault.providers.http import ApiClient
from obsidian_vault.queue import (
    _drain_consumed_lines,
    ensure_inbox_files,
    inbox_paths,
    ingest_single_barcode,
    process_queue,
    resolve_media_type,
    retry_failed_rows,
)
from obsidian_vault.scaffold import init_vault
from obsidian_vault.vault_writer import build_barcode_index, split_frontmatter


@respx.mock
def test_end_to_end_queue_idempotency_and_refresh(
    test_settings: Settings,
    tmp_vault: Path,
    fake_jpeg_bytes: bytes,
) -> None:
    init_vault(tmp_vault)
    queue_path, processed_path, failed_path = inbox_paths(tmp_vault)

    isbn = "9780441172719"
    # Include UTF-8 BOM to mimic iOS Shortcuts output + an invalid barcode
    queue_path.write_text(
        "\ufeffbarcode,media_type,format,timestamp\n"
        f"{isbn},book,Hardcover,2026-12-14T10:00:00Z\n"
        "bad-code,book,Paperback,2026-12-14T10:01:00Z\n",
        encoding="utf-8",
    )

    respx.get("https://openlibrary.org/api/books").mock(
        return_value=httpx.Response(
            200,
            json={
                f"ISBN:{isbn}": {
                    "title": "Dune",
                    "authors": [{"name": "Frank Herbert"}],
                    "publish_date": "1965",
                    "subjects": [{"name": "Science Fiction"}],
                    "cover": {"large": "https://covers.openlibrary.org/b/id/1-L.jpg"},
                }
            },
        )
    )
    respx.get(f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false").mock(
        return_value=httpx.Response(
            200,
            content=fake_jpeg_bytes,
            headers={"Content-Type": "image/jpeg"},
        )
    )

    api = ApiClient(test_settings, sleeper=lambda _: None)
    try:
        summary = process_queue(test_settings, vault_root=tmp_vault, api_client=api)
    finally:
        api.close()

    assert summary.queued == 2
    assert summary.created == 1
    assert summary.failed == 1

    note_path = tmp_vault / "Library" / "book" / "Dune (1965).md"
    assert note_path.exists()
    assert (tmp_vault / "Assets" / "Covers" / f"{isbn}.jpg").exists()

    fm, _ = split_frontmatter(note_path.read_text(encoding="utf-8"))
    assert fm["title"] == "Dune"
    assert fm["media_type"] == "book"
    assert fm["format"] == "Hardcover"
    assert fm["creator"] == "Frank Herbert"
    assert fm["release_year"] == 1965
    assert fm["barcode"] == isbn
    assert fm["cover"] == f"[[Assets/Covers/{isbn}.jpg]]"
    assert fm["genres"] == ["Science Fiction"]
    assert fm["status"] == "owned"
    assert fm["loaned_to"] == ""
    assert fm["rating"] == 0

    # Queue should now be empty (header only), failed row logged to media_failed.csv
    assert len(queue_path.read_text(encoding="utf-8").splitlines()) == 1
    with failed_path.open("r", encoding="utf-8") as handle:
        failed_rows = list(csv.DictReader(handle))
    assert len(failed_rows) == 1
    assert failed_rows[0]["barcode"] == "bad-code"
    assert failed_rows[0]["error_code"] == "invalid_barcode"

    # User edits note (status, loaned_to, rating, custom body); duplicate scan uses ISBN-10
    updated_text = (
        note_path.read_text(encoding="utf-8")
        .replace("loaned_to: ''", 'loaned_to: "Alex"')
        .replace('loaned_to: ""', 'loaned_to: "Alex"')
        .replace("rating: 0", "rating: 5")
    )
    updated_text += "\nLent first edition to Alex.\n"
    note_path.write_text(updated_text, encoding="utf-8")

    # Rescan same book using ISBN-10 (0441172717) -> must skip idempotently by default
    with queue_path.open("a", encoding="utf-8") as handle:
        handle.write("0441172717,book,Hardcover,2026-12-14T11:00:00Z\n")

    api2 = ApiClient(test_settings, sleeper=lambda _: None)
    try:
        dup_summary = process_queue(test_settings, vault_root=tmp_vault, api_client=api2)
    finally:
        api2.close()

    assert dup_summary.duplicates_skipped == 1
    assert dup_summary.created == 0

    # Re-queue and run with --refresh -> updates metadata, preserving user fields and body
    with queue_path.open("a", encoding="utf-8") as handle:
        handle.write(f"{isbn},book,,2026-12-14T12:00:00Z\n")

    respx.get("https://openlibrary.org/api/books").mock(
        return_value=httpx.Response(
            200,
            json={
                f"ISBN:{isbn}": {
                    "title": "Dune (Updated)",
                    "authors": [{"name": "Frank Herbert"}],
                    "publish_date": "1965",
                    "subjects": [{"name": "Science Fiction"}, {"name": "Classic"}],
                    "cover": {"large": "https://covers.openlibrary.org/b/id/1-L.jpg"},
                }
            },
        )
    )
    respx.get(f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false").mock(
        return_value=httpx.Response(200, content=fake_jpeg_bytes)
    )

    api3 = ApiClient(test_settings, sleeper=lambda _: None)
    try:
        ref_summary = process_queue(
            test_settings, vault_root=tmp_vault, refresh=True, api_client=api3
        )
    finally:
        api3.close()

    assert ref_summary.refreshed == 1
    refreshed_text = note_path.read_text(encoding="utf-8")
    ref_fm, ref_body = split_frontmatter(refreshed_text)
    assert ref_fm["title"] == "Dune (Updated)"
    assert ref_fm["genres"] == ["Science Fiction", "Classic"]
    assert ref_fm["format"] == "Hardcover"
    assert ref_fm["loaned_to"] == "Alex"
    assert ref_fm["rating"] == 5
    assert "Lent first edition to Alex." in ref_body

    # Check retry_failed_rows
    moved = retry_failed_rows(tmp_vault, state_dir=test_settings.state_dir)
    assert moved == 1
    assert "bad-code" in queue_path.read_text(encoding="utf-8")


def test_ensure_inbox_files_does_not_clobber_icloud_evicted_placeholder(
    tmp_vault: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("obsidian_vault.icloud.shutil.which", lambda _cmd: None)
    inbox_dir = tmp_vault / "_inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    evicted_stub = inbox_dir / ".media_queue.csv.icloud"
    evicted_stub.write_bytes(b"placeholder")

    ensure_inbox_files(tmp_vault)

    # Must NOT create an empty media_queue.csv that would overwrite the evicted iCloud file
    assert not (inbox_dir / "media_queue.csv").exists()
    assert evicted_stub.exists()


def test_resolve_media_type_auto_isbn_and_symmetric_isbn_index(tmp_vault: Path) -> None:
    assert resolve_media_type("auto", "978-0-441-17271-9") == "book"
    assert resolve_media_type("", "0441172717") == "book"
    with pytest.raises(LookupError) as exc:
        resolve_media_type("auto", "0711719546658")
    assert exc.value.error_code == "invalid_media_type"

    # Note manually stored with ISBN-10 should be indexed under both ISBN-10 and ISBN-13
    book_dir = tmp_vault / "Library" / "book"
    book_dir.mkdir(parents=True, exist_ok=True)
    note = book_dir / "Dune (1965).md"
    note.write_text("---\ntitle: Dune\nbarcode: '0441172717'\n---\n\n# Dune\n", encoding="utf-8")
    index = build_barcode_index(tmp_vault)
    assert index["0441172717"] == note
    assert index["9780441172719"] == note


@respx.mock
def test_ingest_single_barcode_auto_and_duplicate_skip(
    test_settings: Settings,
    tmp_vault: Path,
    fake_jpeg_bytes: bytes,
) -> None:
    init_vault(tmp_vault)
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
                    "cover": {"large": "https://covers.openlibrary.org/b/id/1-L.jpg"},
                }
            },
        )
    )
    respx.get(f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false").mock(
        return_value=httpx.Response(200, content=fake_jpeg_bytes)
    )

    api = ApiClient(test_settings, sleeper=lambda _: None)
    try:
        path1, action1, src1 = ingest_single_barcode(
            test_settings,
            vault_root=tmp_vault,
            barcode=isbn,
            media_type="auto",
            fmt="Hardcover",
            api_client=api,
        )
        path2, action2, src2 = ingest_single_barcode(
            test_settings,
            vault_root=tmp_vault,
            barcode="0441172717",
            media_type="auto",
            api_client=api,
        )
    finally:
        api.close()

    assert action1 == "created"
    assert src1 == "openlibrary"
    assert path1.exists()
    assert action2 == "duplicate_skipped"
    assert src2 == "local_index"
    assert path2 == path1


def test_drain_consumed_lines_preserves_mid_run_appends(tmp_vault: Path) -> None:
    init_vault(tmp_vault)
    queue_path, _, _ = inbox_paths(tmp_vault)
    line1 = "9780441172719,book,Hardcover,2026-12-14T10:00:00Z"
    line2 = "0711719546658,game,PS5,2026-12-14T10:05:00Z"

    queue_path.write_text(
        f"barcode,media_type,format,timestamp\n{line1}\n{line2}\n",
        encoding="utf-8",
    )
    _drain_consumed_lines(queue_path, [line1])

    remaining = queue_path.read_text(encoding="utf-8").splitlines()
    assert remaining == ["barcode,media_type,format,timestamp", line2]
