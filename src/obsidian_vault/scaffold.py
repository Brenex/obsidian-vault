"""Vault scaffolding utilities for initializing _inbox, Library, Assets, and Bases."""

from __future__ import annotations

from pathlib import Path

from obsidian_vault.icloud import atomic_write_text
from obsidian_vault.models import VALID_MEDIA_TYPES
from obsidian_vault.queue import ensure_inbox_files


def _repo_templates_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "vault_templates"


def init_vault(vault_root: Path, *, overwrite_bases: bool = False) -> list[Path]:
    """Scaffold required obsidian-vault folders, inbox CSVs, and Obsidian Bases files."""
    created_or_updated: list[Path] = []

    vault_root.mkdir(parents=True, exist_ok=True)
    ensure_inbox_files(vault_root)

    for media_type in VALID_MEDIA_TYPES:
        (vault_root / "Library" / media_type).mkdir(parents=True, exist_ok=True)
    (vault_root / "Assets" / "Covers").mkdir(parents=True, exist_ok=True)

    templates_dir = _repo_templates_dir()
    for filename in ("Catalog.base", "ObsidianVault.md"):
        src = templates_dir / filename
        dest = vault_root / filename
        if src.exists() and (overwrite_bases or not dest.exists()):
            atomic_write_text(dest, src.read_text(encoding="utf-8"))
            created_or_updated.append(dest)

    return created_or_updated
