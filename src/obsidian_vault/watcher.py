"""Filesystem watcher + polling fallback for iCloud Drive queue updates."""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from obsidian_vault.config import Settings
from obsidian_vault.queue import ProcessSummary, ensure_inbox_files, process_queue

logger = logging.getLogger(__name__)


def _send_macos_notification(summary: ProcessSummary) -> None:
    """Deliver a best-effort macOS desktop notification summarizing a processed batch."""
    osascript = shutil.which("osascript") or "/usr/bin/osascript"
    if not Path(osascript).exists():
        return
    body = (
        f"Created: {summary.created}, Refreshed: {summary.refreshed}, "
        f"Duplicates: {summary.duplicates_skipped}, Failed: {summary.failed}"
    )
    script = (
        "on run argv\n"
        'display notification (item 1 of argv) with title "obsidian-vault"\n'
        "end run"
    )
    try:
        subprocess.run(
            [osascript, "-e", script, body],
            check=False,
            capture_output=True,
            timeout=5.0,
        )
    except Exception:  # pragma: no cover - best-effort desktop notification
        logger.debug("Failed to deliver macOS notification", exc_info=True)


class _InboxEventHandler(FileSystemEventHandler):
    """Signal wakeups when _inbox/media_queue.csv is modified, created, or moved."""

    def __init__(self, target_name: str, wakeup: threading.Event) -> None:
        self.target_name = target_name
        self.wakeup = wakeup

    def _maybe_wake(self, path_str: str | None) -> None:
        if not path_str:
            return
        name = Path(path_str).name
        if name == self.target_name or name == f".{self.target_name}.icloud":
            self.wakeup.set()

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._maybe_wake(event.src_path)

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._maybe_wake(event.src_path)

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._maybe_wake(getattr(event, "dest_path", None))
            self._maybe_wake(event.src_path)


def watch_vault(
    settings: Settings,
    *,
    vault_root: Path,
    refresh: bool = False,
    notify: bool = False,
    on_batch: Callable[[ProcessSummary], None] | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """Continuously watch _inbox/media_queue.csv and process newly synced rows."""
    ensure_inbox_files(vault_root)
    inbox_dir = vault_root / "_inbox"
    wakeup = threading.Event()
    stop = stop_event or threading.Event()

    handler = _InboxEventHandler("media_queue.csv", wakeup)
    observer = Observer()
    observer.schedule(handler, str(inbox_dir), recursive=False)
    observer.start()
    logger.info("Watching %s for barcode queue updates", inbox_dir / "media_queue.csv")

    # Run once immediately at startup to drain anything queued while offline
    wakeup.set()

    try:
        while not stop.is_set():
            triggered = wakeup.wait(timeout=max(1.0, settings.watch_poll_interval_seconds))
            if stop.is_set():
                break
            if triggered:
                wakeup.clear()
                # Debounce rapid iCloud file coordination writes before reading
                if settings.watch_debounce_seconds > 0:
                    time.sleep(settings.watch_debounce_seconds)
                    wakeup.clear()

            try:
                summary = process_queue(settings, vault_root=vault_root, refresh=refresh)
            except Exception:
                logger.exception("Error processing queue batch; will retry on next cycle")
                continue

            if summary.queued > 0:
                logger.info(
                    "Processed batch: queued=%d created=%d refreshed=%d duplicates=%d failed=%d",
                    summary.queued,
                    summary.created,
                    summary.refreshed,
                    summary.duplicates_skipped,
                    summary.failed,
                )
                if notify:
                    _send_macos_notification(summary)
                if on_batch is not None:
                    on_batch(summary)
    finally:
        observer.stop()
        observer.join(timeout=5.0)
