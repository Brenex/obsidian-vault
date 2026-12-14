"""macOS iCloud Drive sync helpers, inter-process locking, and atomic writes."""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import stat
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def icloud_placeholder_for(path: Path) -> Path:
    """Return the hidden macOS iCloud placeholder path for a given file."""
    return path.parent / f".{path.name}.icloud"


def is_icloud_evicted(path: Path) -> bool:
    """Return True if path is evicted on macOS iCloud Drive (.icloud placeholder or dataless)."""
    placeholder = icloud_placeholder_for(path)
    if not path.exists() and placeholder.exists():
        return True
    return path.exists() and _is_dataless(path)


def _is_dataless(path: Path) -> bool:
    """Return True if a file is an evicted macOS iCloud dataless file."""
    try:
        st = path.stat()
    except OSError:
        return False
    sf_dataless = getattr(stat, "SF_DATALESS", 0x40000000)
    uf_dataless = getattr(stat, "UF_DATALESS", 0x00000000)
    return bool(getattr(st, "st_flags", 0) & (sf_dataless | uf_dataless))


def ensure_icloud_downloaded(path: Path, timeout: float = 10.0) -> Path:
    """Trigger brctl download if an iCloud placeholder (.icloud or dataless) is detected."""
    placeholder = icloud_placeholder_for(path)
    if not is_icloud_evicted(path):
        return path

    brctl = shutil.which("brctl")
    if brctl is None:
        return path

    subprocess.run([brctl, "download", str(path)], check=False, capture_output=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and not placeholder.exists() and not _is_dataless(path):
            return path
        time.sleep(0.25)
    return path


@contextmanager
def vault_lock(state_dir: Path, vault_root: Path) -> Iterator[None]:
    """Acquire an exclusive inter-process lock for a vault outside iCloud Drive."""
    state_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(str(vault_root.resolve()).encode("utf-8")).hexdigest()[:12]
    lock_path = state_dir / f"vault-{digest}.lock"
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """Write text atomically using a temporary file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(content, encoding=encoding)
    os.replace(tmp, path)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write binary bytes atomically using a temporary file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
