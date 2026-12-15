"""Shared pytest fixtures for obsidian-vault tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from obsidian_vault.config import Settings

# Minimal valid JPEG (>100 bytes) for cover download/validation tests
FAKE_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF" + (b"\xab" * 200)


@pytest.fixture()
def fake_jpeg_bytes() -> bytes:
    """Return minimal valid JPEG payload bytes (>100 bytes)."""
    return FAKE_JPEG_BYTES


@pytest.fixture()
def tmp_vault(tmp_path: Path) -> Path:
    """Create a temporary vault directory."""
    vault = tmp_path / "vault"
    vault.mkdir()
    return vault


@pytest.fixture()
def test_settings(tmp_path: Path, tmp_vault: Path) -> Settings:
    """Build test Settings with isolated state_dir and configured credentials."""
    return Settings(
        _env_file=None,
        vault_root=tmp_vault,
        state_dir=tmp_path / "state",
        user_agent="obsidian-vault-test/0.1.0 (test@example.com)",
        google_books_api_key="test-gb-key",
        discogs_token="test-discogs-token",
        scandex_api_token="test-scandex-token",
        twitch_client_id="test-twitch-id",
        twitch_client_secret="test-twitch-secret",
        rawg_api_key="test-rawg-key",
        thegamesdb_api_key="",
        steamgriddb_api_key="",
        mobygames_api_key="",
        game_cover_priority="igdb",
        tmdb_read_access_token="test-tmdb-jwt",
    )
