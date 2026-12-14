"""Shared HTTP client with rate limiting, retries, and response parsing helpers."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from typing import Any

import httpx

from obsidian_vault.config import Settings
from obsidian_vault.models import LookupError
from obsidian_vault.rate_limit import RateLimitRegistry

_YEAR_RE = re.compile(r"\b(18\d{2}|19\d{2}|20\d{2})\b")
_RETRYABLE_STATUSES = {429, 502, 503, 504}


class ApiClient:
    """Thin httpx wrapper enforcing per-service rate limits, retries, and User-Agent."""

    def __init__(
        self,
        settings: Settings,
        rate_limits: RateLimitRegistry | None = None,
        *,
        client: httpx.Client | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.rate_limits = rate_limits or RateLimitRegistry(settings)
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=settings.http_timeout_seconds,
            follow_redirects=True,
        )
        self._sleeper = sleeper

    def close(self) -> None:
        """Close underlying HTTP client if owned by this instance."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> ApiClient:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def get(
        self,
        service: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        max_retries: int = 2,
    ) -> httpx.Response:
        """Issue an HTTP GET request via request()."""
        return self.request(
            service,
            "GET",
            url,
            params=params,
            headers=headers,
            max_retries=max_retries,
        )

    def request(
        self,
        service: str,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json: Any = None,
        data: Any = None,
        content: bytes | str | None = None,
        max_retries: int = 2,
    ) -> httpx.Response:
        """Issue an HTTP request with rate-limiting and transient retry/backoff."""
        merged_headers = {"User-Agent": self.settings.user_agent}
        if headers:
            merged_headers.update(headers)

        attempt = 0
        while True:
            self.rate_limits.acquire(service, consume_daily=(attempt == 0))
            try:
                response = self._client.request(
                    method=method,
                    url=url,
                    params=params,
                    headers=merged_headers,
                    json=json,
                    data=data,
                    content=content,
                )
            except httpx.HTTPError as exc:
                if attempt < max_retries:
                    attempt += 1
                    self._sleeper(min(2.0**attempt, 8.0))
                    continue
                raise LookupError("network_error", f"{service} request failed: {exc}") from exc

            if service == "upcitemdb":
                self.rate_limits.upcitemdb_daily.update_from_headers(
                    response.headers.get("X-RateLimit-Remaining"),
                    response.headers.get("X-RateLimit-Limit"),
                )

            if response.status_code in _RETRYABLE_STATUSES:
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                if attempt < max_retries and (retry_after is None or retry_after <= 15.0):
                    attempt += 1
                    delay = retry_after if retry_after is not None else min(2.0**attempt, 8.0)
                    self._sleeper(delay)
                    continue
                if response.status_code == 429:
                    raise LookupError(
                        "rate_limit_exceeded",
                        f"{service} returned HTTP 429 Too Many Requests.",
                        retryable=True,
                    )
                raise LookupError(
                    "network_error",
                    f"{service} returned HTTP {response.status_code}.",
                    retryable=True,
                )

            return response


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        return max(0.0, float(header_value))
    except ValueError:
        return None


def extract_year(value: str | int | None) -> int:
    """Extract a 4-digit release year from a date string or integer."""
    if value is None:
        return 0
    if isinstance(value, int):
        return value if 1800 <= value <= 2100 else 0
    match = _YEAR_RE.search(str(value))
    return int(match.group(1)) if match else 0


def dedupe_genres(items: Iterable[str], limit: int = 5) -> list[str]:
    """Normalize, deduplicate case-insensitively, and cap genre lists."""
    seen: set[str] = set()
    result: list[str] = []
    for raw in items:
        cleaned = " ".join(str(raw).split()).strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
        if len(result) >= limit:
            break
    return result
