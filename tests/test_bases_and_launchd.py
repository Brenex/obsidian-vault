"""Validation tests for Obsidian Bases templates and launchd plist rendering."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import yaml
from typer.testing import CliRunner

from obsidian_vault.cli import app
from obsidian_vault.launchd import render_launchd_plist


def test_catalog_base_yaml_schema() -> None:
    base_path = Path(__file__).resolve().parents[1] / "vault_templates" / "Catalog.base"
    data = yaml.safe_load(base_path.read_text(encoding="utf-8"))

    assert isinstance(data, dict)
    formulas = data.get("formulas", {})
    properties = data.get("properties", {})
    views = data.get("views", [])

    assert formulas
    assert "item" in formulas
    assert "link(file.path" in formulas["item"]
    assert "min(rating.floor(), 5)" in formulas["rating_stars"]
    assert "loaned_to.toString().trim()" in formulas["loan_badge"]
    assert views

    # In Obsidian Bases, top-level properties must use note./formula./file. prefix
    for prop_key in properties:
        assert prop_key.startswith(("note.", "formula.", "file.")), (
            f"Property '{prop_key}' must use note./formula./file. prefix"
        )
        if prop_key.startswith("formula."):
            fname = prop_key.removeprefix("formula.")
            assert fname in formulas, f"Undefined formula referenced in properties: {fname}"

    for view in views:
        assert view["type"] in {"cards", "table", "list"}
        for sort_entry in view.get("sort", []):
            assert sort_entry["direction"] in {"ASC", "DESC"}
        for col in view.get("order", []):
            if col.startswith("formula."):
                fname = col.removeprefix("formula.")
                assert fname in formulas, f"Undefined formula in view '{view['name']}': {fname}"
        if view["type"] == "cards":
            assert view.get("image") == "note.cover"
            assert view.get("imageFit") in {"contain", "cover"}
            assert isinstance(view.get("imageAspectRatio"), (int, float))


def test_render_launchd_plist_is_valid_xml(tmp_path: Path) -> None:
    xml_text = render_launchd_plist(
        vault_root=tmp_path / "My Vault",
        env_file=tmp_path / ".env",
        python_bin=tmp_path / ".venv" / "bin" / "python",
        log_dir=tmp_path / "logs",
    )
    root = ET.fromstring(xml_text)
    assert root.tag == "plist"
    rendered_strings = [el.text for el in root.findall(".//string")]
    rendered_keys = [el.text for el in root.findall(".//key")]
    rendered_ints = [el.text for el in root.findall(".//integer")]
    assert "com.obsidian-vault.watcher" in rendered_strings
    assert str(tmp_path / "My Vault") in rendered_strings
    assert "ThrottleInterval" in rendered_keys
    assert "30" in rendered_ints
    assert "ProcessType" in rendered_keys
    assert "Background" in rendered_strings


def test_cli_init_doctor_and_status(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OBSIDIAN_VAULT_STATE_DIR", str(tmp_path / "state"))
    vault = tmp_path / "vault"
    runner = CliRunner()

    res_init = runner.invoke(app, ["init-vault", "--vault", str(vault)])
    assert res_init.exit_code == 0
    assert (vault / "Catalog.base").exists()

    res_doc = runner.invoke(app, ["doctor", "--vault", str(vault)])
    assert res_doc.exit_code == 0
    assert "obsidian-vault Doctor" in res_doc.stdout
    assert "UPCitemdb Quota" in res_doc.stdout

    res_status = runner.invoke(app, ["status", "--vault", str(vault)])
    assert res_status.exit_code == 0
    assert "Indexed barcode keys" in res_status.stdout
