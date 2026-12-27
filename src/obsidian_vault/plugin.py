"""Obsidian desktop plugin installation and uninstallation helpers."""

from __future__ import annotations

import json
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from obsidian_vault.icloud import atomic_write_text
from obsidian_vault.launchd import default_plist_path

PLUGIN_ID = "obsidian-vault-queue"
PLUGIN_FILES = ("manifest.json", "main.js", "styles.css")


@dataclass(frozen=True, slots=True)
class PluginInstallResult:
    """Result metadata returned after installing the Obsidian desktop plugin."""

    plugin_dir: Path
    copied_files: tuple[Path, ...]
    data_json_path: Path
    enabled_in_community_plugins: bool
    launchd_installed: bool


def plugin_source_dir(workdir: Path | None = None) -> Path:
    """Return path to the bundled obsidian_plugin/ assets inside the repository."""
    repo_root = workdir or Path(__file__).resolve().parents[2]
    return repo_root / "obsidian_plugin"


def plugin_dest_dir(vault_root: Path) -> Path:
    """Return destination directory inside <vault>/.obsidian/plugins/."""
    return vault_root / ".obsidian" / "plugins" / PLUGIN_ID


def default_plugin_settings(
    *,
    python_bin: Path,
    env_file: Path | None,
    workdir: Path,
) -> dict[str, Any]:
    """Return initial data.json settings pre-wired to this repository and virtualenv."""
    return {
        "pythonPath": str(python_bin),
        "envFilePath": str(env_file) if env_file is not None else "",
        "workingDirectory": str(workdir),
        "queueFile": "_inbox/media_queue.csv",
        "enabled": True,
        "autoProcessOnStartup": True,
        "watchFileChanges": True,
        "debounceSeconds": 2,
        "pollIntervalSeconds": 60,
        "refreshExisting": False,
        "showNotices": True,
    }


def _enable_in_community_plugins(vault_root: Path) -> bool:
    """Ensure PLUGIN_ID is listed in <vault>/.obsidian/community-plugins.json."""
    config_path = vault_root / ".obsidian" / "community-plugins.json"
    plugins: list[str] = []
    if config_path.exists():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                plugins = [str(item) for item in loaded if isinstance(item, str)]
        except json.JSONDecodeError:
            plugins = []

    if PLUGIN_ID in plugins:
        return False

    plugins.append(PLUGIN_ID)
    atomic_write_text(config_path, json.dumps(plugins, indent=2) + "\n")
    return True


def _disable_in_community_plugins(vault_root: Path) -> bool:
    """Remove PLUGIN_ID from <vault>/.obsidian/community-plugins.json if present."""
    config_path = vault_root / ".obsidian" / "community-plugins.json"
    if not config_path.exists():
        return False
    try:
        loaded = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    if not isinstance(loaded, list) or PLUGIN_ID not in loaded:
        return False

    updated = [item for item in loaded if item != PLUGIN_ID]
    atomic_write_text(config_path, json.dumps(updated, indent=2) + "\n")
    return True


def install_obsidian_plugin(
    *,
    vault_root: Path,
    env_file: Path | None = None,
    python_bin: Path | None = None,
    workdir: Path | None = None,
    enable: bool = False,
    overwrite_settings: bool = False,
) -> PluginInstallResult:
    """Install the obsidian-vault-queue desktop plugin into an Obsidian vault."""
    repo_root = (workdir or Path(__file__).resolve().parents[2]).resolve()
    src_dir = plugin_source_dir(repo_root)
    if not src_dir.exists():
        raise FileNotFoundError(f"Plugin source directory not found: {src_dir}")

    dest_dir = plugin_dest_dir(vault_root)
    dest_dir.mkdir(parents=True, exist_ok=True)

    copied: list[Path] = []
    for filename in PLUGIN_FILES:
        src_file = src_dir / filename
        if not src_file.exists():
            raise FileNotFoundError(f"Missing plugin asset: {src_file}")
        dest_file = dest_dir / filename
        atomic_write_text(dest_file, src_file.read_text(encoding="utf-8"))
        copied.append(dest_file)

    resolved_python = python_bin or Path(sys.executable)
    resolved_env = env_file.resolve() if env_file is not None else None
    defaults = default_plugin_settings(
        python_bin=resolved_python,
        env_file=resolved_env,
        workdir=repo_root,
    )

    data_json_path = dest_dir / "data.json"
    merged_settings = dict(defaults)
    if data_json_path.exists() and not overwrite_settings:
        try:
            existing = json.loads(data_json_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                merged_settings.update(existing)
                # Always refresh path defaults if they were previously left blank
                for key in ("pythonPath", "envFilePath", "workingDirectory"):
                    if not merged_settings.get(key) and defaults.get(key):
                        merged_settings[key] = defaults[key]
        except json.JSONDecodeError:
            pass

    atomic_write_text(data_json_path, json.dumps(merged_settings, indent=2) + "\n")

    enabled_changed = _enable_in_community_plugins(vault_root) if enable else False
    return PluginInstallResult(
        plugin_dir=dest_dir,
        copied_files=tuple(copied),
        data_json_path=data_json_path,
        enabled_in_community_plugins=enabled_changed,
        launchd_installed=default_plist_path().exists(),
    )


def uninstall_obsidian_plugin(
    *,
    vault_root: Path,
    disable: bool = True,
) -> bool:
    """Remove the obsidian-vault-queue plugin from an Obsidian vault."""
    dest_dir = plugin_dest_dir(vault_root)
    removed = False
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
        removed = True
    if disable:
        _disable_in_community_plugins(vault_root)
    return removed
