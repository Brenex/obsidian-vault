"""Shared UPCitemdb retail barcode lookup client for Movies and Video Games."""

from __future__ import annotations

from dataclasses import dataclass

from obsidian_vault.models import LookupError, NormalizedBarcode
from obsidian_vault.providers.http import ApiClient


@dataclass(frozen=True, slots=True)
class UpcProduct:
    """Retail product attributes resolved from UPCitemdb."""

    title: str
    brand: str = ""
    category: str = ""
    image_url: str | None = None
    matched_barcode: str = ""


def lookup_upc_product(api: ApiClient, barcode: NormalizedBarcode) -> UpcProduct | None:
    """Resolve a UPC/EAN barcode via a single UPCitemdb call to conserve daily quota."""
    if api.settings.upcitemdb_user_key:
        url = "https://api.upcitemdb.com/prod/v1/lookup"
        headers = {
            "user_key": api.settings.upcitemdb_user_key,
            "key_type": api.settings.upcitemdb_key_type,
        }
    else:
        url = "https://api.upcitemdb.com/prod/trial/lookup"
        headers = {}

    # Prefer 12-digit UPC-A for US 0-prefixed EAN-13 codes (UPCitemdb treats them equivalently).
    # Issue a single request per barcode to avoid burning 2 of the 100/day free quota on misses.
    candidate = barcode.upc12 or barcode.ean13 or barcode.canonical

    response = api.request(
        "upcitemdb",
        "GET",
        url,
        params={"upc": candidate},
        headers=headers,
    )
    if response.status_code == 404:
        return None
    if response.status_code >= 400:
        raise LookupError(
            "network_error",
            f"UPCitemdb returned HTTP {response.status_code} for {candidate}.",
        )

    payload = response.json()
    code = str(payload.get("code", ""))
    if code in {"EXCEED_LIMIT", "TOO_FAST"}:
        raise LookupError(
            "rate_limit_exceeded",
            f"UPCitemdb limit reached ({code}): {payload.get('message', '')}",
        )
    if code in {"INVALID_UPC", "NOT_FOUND"}:
        return None

    items = payload.get("items") or []
    if not items:
        return None

    item = items[0]
    title = str(item.get("title") or "").strip()
    if not title:
        return None
    images = item.get("images") or []
    image_url = str(images[0]) if images else None
    return UpcProduct(
        title=title,
        brand=str(item.get("brand") or "").strip(),
        category=str(item.get("category") or "").strip(),
        image_url=image_url,
        matched_barcode=candidate,
    )
