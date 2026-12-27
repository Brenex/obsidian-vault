"""Tests for the Obsidian desktop plugin installer and CLI JSON output modes."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import respx
from typer.testing import CliRunner

from obsidian_vault.cli import app
from obsidian_vault.plugin import (
    PLUGIN_FILES,
    PLUGIN_ID,
    install_obsidian_plugin,
    plugin_dest_dir,
    plugin_source_dir,
    uninstall_obsidian_plugin,
)


def test_bundled_plugin_assets_and_manifest_schema() -> None:
    src = plugin_source_dir()
    assert src.exists()
    for filename in PLUGIN_FILES:
        assert (src / filename).exists(), f"Missing plugin asset: {filename}"

    manifest = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["id"] == PLUGIN_ID
    assert manifest["isDesktopOnly"] is True
    assert manifest["name"]
    assert manifest["version"]
    assert manifest["minAppVersion"]


def test_install_preserves_settings_and_manages_community_plugins(tmp_path: Path) -> None:
    vault = tmp_path / "Vault"
    (vault / ".obsidian").mkdir(parents=True)
    community_json = vault / ".obsidian" / "community-plugins.json"
    community_json.write_text(json.dumps(["dataview"]), encoding="utf-8")

    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    fake_python = tmp_path / ".venv" / "bin" / "python"

    res = install_obsidian_plugin(
        vault_root=vault,
        env_file=env_file,
        python_bin=fake_python,
        enable=True,
    )
    assert res.plugin_dir == plugin_dest_dir(vault)
    assert res.enabled_in_community_plugins is True
    for filename in PLUGIN_FILES:
        assert (res.plugin_dir / filename).exists()

    data = json.loads(res.data_json_path.read_text(encoding="utf-8"))
    assert data["pythonPath"] == str(fake_python)
    assert data["envFilePath"] == str(env_file.resolve())
    assert data["autoProcessOnStartup"] is True
    assert data["watchFileChanges"] is True
    assert data["pollIntervalSeconds"] == 60

    enabled = json.loads(community_json.read_text(encoding="utf-8"))
    assert enabled == ["dataview", PLUGIN_ID]

    # Customize a setting, re-install without --overwrite-settings -> user setting preserved
    data["pollIntervalSeconds"] = 120
    data["showNotices"] = False
    res.data_json_path.write_text(json.dumps(data), encoding="utf-8")

    res2 = install_obsidian_plugin(
        vault_root=vault,
        env_file=env_file,
        python_bin=fake_python,
        enable=True,
        overwrite_settings=False,
    )
    assert res2.enabled_in_community_plugins is False  # already enabled, not duplicated
    data2 = json.loads(res2.data_json_path.read_text(encoding="utf-8"))
    assert data2["pollIntervalSeconds"] == 120
    assert data2["showNotices"] is False
    assert json.loads(community_json.read_text(encoding="utf-8")) == ["dataview", PLUGIN_ID]

    # Overwrite settings resets defaults
    res3 = install_obsidian_plugin(
        vault_root=vault,
        env_file=env_file,
        python_bin=fake_python,
        overwrite_settings=True,
    )
    data3 = json.loads(res3.data_json_path.read_text(encoding="utf-8"))
    assert data3["pollIntervalSeconds"] == 60
    assert data3["showNotices"] is True

    # Uninstall removes folder and cleans community-plugins.json without dropping other plugins
    assert uninstall_obsidian_plugin(vault_root=vault, disable=True) is True
    assert not res.plugin_dir.exists()
    assert json.loads(community_json.read_text(encoding="utf-8")) == ["dataview"]
    assert uninstall_obsidian_plugin(vault_root=vault, disable=True) is False


@respx.mock
def test_cli_json_flags_and_install_uninstall_commands(
    tmp_path: Path, monkeypatch, fake_jpeg_bytes: bytes
) -> None:
    monkeypatch.setenv("OBSIDIAN_VAULT_STATE_DIR", str(tmp_path / "state"))
    empty_env = tmp_path / ".env"
    empty_env.write_text("", encoding="utf-8")
    vault = tmp_path / "vault"
    runner = CliRunner()

    assert (
        runner.invoke(
            app, ["init-vault", "--vault", str(vault), "--env-file", str(empty_env)]
        ).exit_code
        == 0
    )

    # Install & uninstall via CLI
    res_inst = runner.invoke(
        app,
        ["install-plugin", "--vault", str(vault), "--env-file", str(empty_env), "--enable"],
    )
    assert res_inst.exit_code == 0
    assert (vault / ".obsidian" / "plugins" / PLUGIN_ID / "main.js").exists()

    # Empty queue process --json
    res_proc = runner.invoke(
        app, ["process", "--vault", str(vault), "--env-file", str(empty_env), "--json"]
    )
    assert res_proc.exit_code == 0
    payload = json.loads(res_proc.stdout)
    assert payload["queued"] == 0
    assert payload["created"] == 0

    # status --json
    res_status = runner.invoke(
        app, ["status", "--vault", str(vault), "--env-file", str(empty_env), "--json"]
    )
    assert res_status.exit_code == 0
    status_data = json.loads(res_status.stdout)
    assert status_data["queued"] == 0
    assert status_data["failed"] == 0
    assert "book" in status_data["notes"]
    assert status_data["upcitemdb_limit"] > 0

    # retry-failed --json
    res_retry = runner.invoke(
        app, ["retry-failed", "--vault", str(vault), "--env-file", str(empty_env), "--json"]
    )
    assert res_retry.exit_code == 0
    assert json.loads(res_retry.stdout) == {"requeued": 0}

    # add --json (success and structured LookupError)
    isbn = "9780441172719"
    respx.get("https://openlibrary.org/api/books").mock(
        return_value=httpx.Response(
            200,
            json={
                f"ISBN:{isbn}": {
                    "title": "Dune",
                    "authors": [{"name": "Frank Herbert"}],
                    "publish_date": "1965",
                    "cover": {"large": "https://covers.openlibrary.org/b/id/1-L.jpg"},
                }
            },
        )
    )
    respx.get(f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false").mock(
        return_value=httpx.Response(
            200,
            content=fake_jpeg_bytes,
            headers={"content-type": "image/jpeg"},
        )
    )
    respx.get("https://covers.openlibrary.org/b/id/1-L.jpg").mock(
        return_value=httpx.Response(
            200,
            content=fake_jpeg_bytes,
            headers={"content-type": "image/jpeg"},
        )
    )
    res_add = runner.invoke(
        app,
        ["add", isbn, "--vault", str(vault), "--env-file", str(empty_env), "--json"],
    )
    assert res_add.exit_code == 0
    add_data = json.loads(res_add.stdout)
    assert add_data["ok"] is True
    assert add_data["action"] == "created"
    assert add_data["note_path"].startswith("Library/book/")

    res_bad = runner.invoke(
        app,
        ["add", "not-a-barcode", "--vault", str(vault), "--env-file", str(empty_env), "--json"],
    )
    assert res_bad.exit_code == 1
    bad_data = json.loads(res_bad.stdout)
    assert bad_data["ok"] is False
    assert bad_data["error_code"] == "invalid_media_type"

    res_uninst = runner.invoke(
        app, ["uninstall-plugin", "--vault", str(vault), "--env-file", str(empty_env)]
    )
    assert res_uninst.exit_code == 0
    assert not (vault / ".obsidian" / "plugins" / PLUGIN_ID).exists()
