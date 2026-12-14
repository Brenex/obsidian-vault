"""macOS launchd LaunchAgent generation and installation helpers."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape

LAUNCHD_LABEL = "com.obsidian-vault.watcher"


def default_plist_path() -> Path:
    """Return user LaunchAgent plist destination path on macOS."""
    return Path("~/Library/LaunchAgents").expanduser() / f"{LAUNCHD_LABEL}.plist"


def render_launchd_plist(
    *,
    vault_root: Path,
    env_file: Path,
    workdir: Path | None = None,
    python_bin: Path | None = None,
    log_dir: Path | None = None,
) -> str:
    """Render the macOS launchd plist XML from template."""
    repo_root = workdir or Path(__file__).resolve().parents[2]
    template_path = repo_root / "launchd" / f"{LAUNCHD_LABEL}.plist.template"
    template = template_path.read_text(encoding="utf-8")

    logs = log_dir or Path("~/Library/Logs").expanduser()
    resolved_python = python_bin or Path(sys.executable)

    replacements = {
        "{{LABEL}}": escape(LAUNCHD_LABEL),
        "{{PYTHON_BIN}}": escape(str(resolved_python)),
        "{{VAULT_ROOT}}": escape(str(vault_root)),
        "{{ENV_FILE}}": escape(str(env_file)),
        "{{WORKDIR}}": escape(str(repo_root)),
        "{{LOG_OUT}}": escape(str(logs / "obsidian-vault.log")),
        "{{LOG_ERR}}": escape(str(logs / "obsidian-vault.err.log")),
    }
    rendered = template
    for key, val in replacements.items():
        rendered = rendered.replace(key, val)
    return rendered


def install_launchd_plist(
    *,
    vault_root: Path,
    env_file: Path,
    plist_path: Path | None = None,
    load: bool = False,
) -> tuple[Path, str]:
    """Write LaunchAgent plist and optionally register it with launchctl."""
    dest = plist_path or default_plist_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    Path("~/Library/Logs").expanduser().mkdir(parents=True, exist_ok=True)

    content = render_launchd_plist(vault_root=vault_root, env_file=env_file)
    dest.write_text(content, encoding="utf-8")

    uid = os.getuid()
    domain = f"gui/{uid}"
    if not load:
        return dest, f"launchctl bootstrap {domain} {dest}"

    launchctl = shutil.which("launchctl") or "/bin/launchctl"
    if not Path(launchctl).exists():
        return dest, "launchctl binary not found; load the plist manually in macOS Terminal."

    subprocess.run([launchctl, "bootout", domain, str(dest)], check=False, capture_output=True)
    proc = subprocess.run(
        [launchctl, "bootstrap", domain, str(dest)],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"launchctl bootstrap failed: {proc.stderr.strip() or proc.stdout}")
    return dest, f"Loaded {LAUNCHD_LABEL} into {domain}"


def uninstall_launchd_plist(*, plist_path: Path | None = None, unload: bool = True) -> bool:
    """Unload (if requested) and delete the LaunchAgent plist."""
    dest = plist_path or default_plist_path()
    if unload:
        launchctl = shutil.which("launchctl") or "/bin/launchctl"
        if Path(launchctl).exists():
            uid = os.getuid()
            subprocess.run(
                [launchctl, "bootout", f"gui/{uid}", str(dest)],
                check=False,
                capture_output=True,
            )
    if dest.exists():
        dest.unlink()
        return True
    return False
