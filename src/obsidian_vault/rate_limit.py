"""Thread-safe sliding-window rate limiters and persistent daily quota tracking."""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from obsidian_vault.config import Settings
from obsidian_vault.models import LookupError


class SlidingWindowLimiter:
    """Enforce max requests per window and optional minimum spacing between requests."""

    def __init__(
        self,
        max_calls: int,
        period_seconds: float,
        *,
        min_interval: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.max_calls = max_calls
        self.period_seconds = period_seconds
        self.min_interval = min_interval
        self._clock = clock
        self._sleeper = sleeper
        self._timestamps: deque[float] = deque()
        self._last_call: float | None = None
        self._lock = threading.Lock()

    def acquire(self) -> None:
        """Block until a request slot is available under the configured rate limits."""
        while True:
            with self._lock:
                now = self._clock()
                cutoff = now - self.period_seconds
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()

                wait_for_window = 0.0
                if len(self._timestamps) >= self.max_calls:
                    wait_for_window = (self._timestamps[0] + self.period_seconds) - now

                wait_for_spacing = 0.0
                if self._last_call is not None and self.min_interval > 0:
                    wait_for_spacing = (self._last_call + self.min_interval) - now

                wait = max(wait_for_window, wait_for_spacing)
                if wait <= 0:
                    self._timestamps.append(now)
                    self._last_call = now
                    return
            self._sleeper(wait)


class DailyQuotaTracker:
    """Persist daily API call counts across CLI runs (e.g., UPCitemdb 100 req/day)."""

    def __init__(
        self,
        state_path: Path,
        service: str,
        daily_limit: int,
        *,
        now_utc: Callable[[], datetime] | None = None,
    ) -> None:
        self.state_path = state_path
        self.service = service
        self.daily_limit = daily_limit
        self._now_utc = now_utc or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()

    def _today_key(self) -> str:
        return self._now_utc().strftime("%Y-%m-%d")

    def _read_state(self) -> dict[str, dict[str, Any]]:
        if not self.state_path.exists():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def _write_state(self, state: dict[str, dict[str, Any]]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.state_path.with_name(f".{self.state_path.name}.{os.getpid()}.tmp")
        tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp_path, self.state_path)

    def _entry(self, state: dict[str, dict[str, Any]]) -> dict[str, Any]:
        today = self._today_key()
        entry = state.get(self.service, {})
        if entry.get("date") != today:
            return {"date": today, "count": 0, "remote_remaining": self.daily_limit}
        return entry

    def used_today(self) -> int:
        """Return number of tracked requests consumed today."""
        with self._lock:
            state = self._read_state()
            return int(self._entry(state).get("count", 0))

    def remaining(self) -> int:
        """Return remaining requests available today."""
        with self._lock:
            state = self._read_state()
            entry = self._entry(state)
            local_rem = max(0, self.daily_limit - int(entry.get("count", 0)))
            remote_rem = entry.get("remote_remaining")
            if isinstance(remote_rem, int):
                return max(0, min(local_rem, remote_rem))
            return local_rem

    def consume(self) -> None:
        """Consume one daily quota unit or raise LookupError if exhausted."""
        with self._lock:
            state = self._read_state()
            entry = self._entry(state)
            count = int(entry.get("count", 0))
            remote_rem = entry.get("remote_remaining")
            if count >= self.daily_limit or (isinstance(remote_rem, int) and remote_rem <= 0):
                raise LookupError(
                    "rate_limit_exceeded",
                    f"{self.service} daily quota exhausted ({self.daily_limit}/day).",
                    retryable=True,
                )
            entry["count"] = count + 1
            if isinstance(remote_rem, int):
                entry["remote_remaining"] = max(0, remote_rem - 1)
            state[self.service] = entry
            self._write_state(state)

    def update_from_headers(
        self,
        remaining: str | None,
        limit: str | None = None,
    ) -> None:
        """Sync daily remaining count only when response headers reflect the daily window."""
        if remaining is None:
            return
        try:
            rem_int = int(remaining)
        except ValueError:
            return

        # UPCitemdb reuses X-RateLimit-Remaining for both burst (6/min) and daily (100/day).
        # Ignore burst headers so a 6-req/min burst doesn't poison the daily quota state.
        if limit is not None:
            try:
                limit_int = int(limit)
            except ValueError:
                return
            if limit_int < self.daily_limit:
                return

        with self._lock:
            state = self._read_state()
            entry = self._entry(state)
            entry["remote_remaining"] = max(0, rem_int)
            state[self.service] = entry
            self._write_state(state)


class RateLimitRegistry:
    """Central registry of per-provider rate limiters and daily quotas."""

    def __init__(self, settings: Settings) -> None:
        state_path = settings.state_dir / "quota_state.json"
        discogs_limit = 60 if settings.discogs_token else 25
        upc_burst = 25 if settings.upcitemdb_user_key else 6
        upc_daily_cap = 10_000 if settings.upcitemdb_user_key else 100

        self.limiters: dict[str, SlidingWindowLimiter] = {
            "openlibrary_books": SlidingWindowLimiter(3, 1.0, min_interval=0.35),
            "openlibrary_covers": SlidingWindowLimiter(100, 300.0, min_interval=0.25),
            "google_books": SlidingWindowLimiter(5, 1.0),
            "discogs": SlidingWindowLimiter(discogs_limit, 60.0),
            "musicbrainz": SlidingWindowLimiter(1, 1.1, min_interval=1.1),
            "coverartarchive": SlidingWindowLimiter(5, 1.0),
            "scandex": SlidingWindowLimiter(3, 1.0),
            "igdb": SlidingWindowLimiter(4, 1.0, min_interval=0.26),
            "rawg": SlidingWindowLimiter(5, 1.0),
            "thegamesdb": SlidingWindowLimiter(2, 1.0, min_interval=0.5),
            "steamgriddb": SlidingWindowLimiter(2, 1.0, min_interval=0.5),
            "mobygames": SlidingWindowLimiter(1, 1.1, min_interval=1.1),
            "tmdb": SlidingWindowLimiter(30, 1.0),
            "upcitemdb": SlidingWindowLimiter(upc_burst, 60.0),
        }
        self.upcitemdb_daily = DailyQuotaTracker(
            state_path=state_path,
            service="upcitemdb",
            daily_limit=upc_daily_cap,
        )

    def acquire(self, service: str, *, consume_daily: bool = True) -> None:
        """Acquire rate-limit slot (and daily quota for UPCitemdb) for a service."""
        if service == "upcitemdb" and consume_daily:
            self.upcitemdb_daily.consume()
        limiter = self.limiters.get(service)
        if limiter is not None:
            limiter.acquire()
