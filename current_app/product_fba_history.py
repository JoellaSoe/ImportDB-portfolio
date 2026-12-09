"""Helpers for combining EU, UK, and US product shipment history."""

from __future__ import annotations

from datetime import datetime
from typing import Any


def destination_region(country_code: Any) -> str:
    code = str(country_code or "").strip().upper()
    if code in {"GB", "UK"}:
        return "UK"
    if code == "US":
        return "US"
    return "EU"


def _shipment_key(row: dict[str, Any]) -> str:
    return str(
        row.get("shipment_confirmation_id")
        or row.get("amazon_shipment_id")
        or ""
    ).strip().upper()


def _date_sort_value(row: dict[str, Any]) -> datetime:
    value = row.get("shipment_date")
    return value if isinstance(value, datetime) else datetime.min


def merge_fba_history(
    regional_rows: list[dict[str, Any]],
    usa_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    merged = []
    existing_keys = set()

    for source in regional_rows or []:
        row = dict(source)
        row["destination_region"] = destination_region(row.get("country_code"))
        key = _shipment_key(row)
        if key:
            existing_keys.add(key)
        merged.append(row)

    for source in usa_rows or []:
        row = dict(source)
        key = _shipment_key(row)
        if key and key in existing_keys:
            continue
        row["destination_region"] = "US"
        merged.append(row)

    merged.sort(key=_date_sort_value, reverse=True)
    totals = {
        region: sum(
            int(row.get("item_amount") or 0)
            for row in merged
            if row.get("destination_region") == region
        )
        for region in ("EU", "UK", "US")
    }
    return merged, totals


def active_container_item_total(container_lines: list[dict[str, Any]]) -> int:
    return sum(
        int(row.get("item_amount") or 0)
        for row in container_lines or []
        if str(row.get("shipping_status") or "").strip().lower()
        in {"not_shipped", "outbound"}
    )
