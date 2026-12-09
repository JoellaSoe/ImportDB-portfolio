"""Preview or apply a pairwise repair for swapped Amazon listing copy."""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from dotenv import load_dotenv


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR = REPO_ROOT / "output" / "amazon"

PYTHONA_ASIN = "B0TEST0019"
STEEL_CORPS_ASIN = "B0TEST0020"
KNOWN_SELLER_SKUS = {
    PYTHONA_ASIN: "RR-DFBP-6REE",
    STEEL_CORPS_ASIN: "SR-QAJB-J4OH",
}
CONTENT_ATTRIBUTES = ("item_name", "bullet_point", "product_description")

MARKETPLACES = (
    {"id": "ATVPDKIKX0DER", "country": "United States", "code": "US", "region": "NA"},
    {"id": "A1RKKUPIHCS9HS", "country": "Spain", "code": "ES", "region": "EU"},
    {"id": "APJ6JRA9NG5V4", "country": "Italy", "code": "IT", "region": "EU"},
    {"id": "A13V1IB3VIYZZH", "country": "France", "code": "FR", "region": "EU"},
    {"id": "A2NODRKZP88ZB9", "country": "Sweden", "code": "SE", "region": "EU"},
    {"id": "A28R8C7NBKEWEA", "country": "Ireland", "code": "IE", "region": "EU"},
    {"id": "A1805IZSGTT6HS", "country": "Netherlands", "code": "NL", "region": "EU"},
    {"id": "AMEN7PMS3EDWL", "country": "Belgium", "code": "BE", "region": "EU"},
    {"id": "A1C3SOZRARQ6R3", "country": "Poland", "code": "PL", "region": "EU"},
)
MARKETPLACE_BY_CODE = {row["code"]: row for row in MARKETPLACES}


def _load_credentials() -> None:
    load_dotenv(REPO_ROOT / ".env")


def _selected_marketplaces(value: str) -> list[dict[str, str]]:
    codes = [code.strip().upper() for code in value.split(",") if code.strip()]
    unknown = [code for code in codes if code not in MARKETPLACE_BY_CODE]
    if unknown:
        raise ValueError(f"Unknown marketplace code(s): {', '.join(unknown)}")
    return [MARKETPLACE_BY_CODE[code] for code in codes]


def discover_active_skus(
    marketplace_ids: list[str],
    *,
    connection=None,
) -> dict[tuple[str, str], str]:
    owns_connection = connection is None
    if connection is None:
        import mysql.connector

        connection = mysql.connector.connect(
            host=os.environ["DB_HOST"],
            user=os.environ["DB_USER"],
            password=os.environ["DB_PASSWORD"],
            database=os.environ["DB_NAME"],
            port=int(os.environ.get("DB_PORT", "3306")),
        )

    placeholders = ", ".join(["%s"] * len(marketplace_ids))
    cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute(
            f"""
            SELECT seller_sku, asin, marketplace_id
            FROM skus
            WHERE is_active = 1
              AND asin IN (%s, %s)
              AND marketplace_id IN ({placeholders})
            ORDER BY marketplace_id, asin, report_updated_at DESC, seller_sku
            """,
            (PYTHONA_ASIN, STEEL_CORPS_ASIN, *marketplace_ids),
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()
        if owns_connection:
            connection.close()

    grouped: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        key = (str(row["marketplace_id"]), str(row["asin"]).upper())
        grouped.setdefault(key, []).append(str(row["seller_sku"]))

    ambiguous = {key: values for key, values in grouped.items() if len(values) != 1}
    if ambiguous:
        details = "; ".join(f"{key}: {values}" for key, values in ambiguous.items())
        raise RuntimeError(f"Expected one active SKU per ASIN and marketplace; found {details}")
    return {key: values[0] for key, values in grouped.items()}


def _marketplace_values(
    attributes: dict[str, Any],
    attribute_name: str,
    marketplace_id: str,
) -> list[dict[str, Any]]:
    rows = [
        row
        for row in attributes.get(attribute_name) or []
        if isinstance(row, dict)
    ]
    matching = [row for row in rows if row.get("marketplace_id") == marketplace_id]
    if not matching:
        matching = [row for row in rows if not row.get("marketplace_id")]
    return copy.deepcopy(matching)


def listing_product_type(listing: dict[str, Any], marketplace_id: str) -> str:
    for summary in listing.get("summaries") or []:
        if summary.get("marketplaceId") in (None, marketplace_id):
            product_type = str(summary.get("productType") or "").strip()
            if product_type:
                return product_type
    return ""


def listing_asin(listing: dict[str, Any], marketplace_id: str) -> str:
    for summary in listing.get("summaries") or []:
        if summary.get("marketplaceId") in (None, marketplace_id):
            asin = str(summary.get("asin") or "").strip().upper()
            if asin:
                return asin
    return ""


def build_content_patch(
    product_type: str,
    source_attributes: dict[str, Any],
    marketplace_id: str,
) -> dict[str, Any]:
    missing = [
        name
        for name in CONTENT_ATTRIBUTES
        if not _marketplace_values(source_attributes, name, marketplace_id)
    ]
    if missing:
        raise ValueError(f"Source listing is missing: {', '.join(missing)}")

    return {
        "productType": product_type,
        "patches": [
            {
                "op": "replace",
                "path": f"/attributes/{name}",
                "value": _marketplace_values(source_attributes, name, marketplace_id),
            }
            for name in CONTENT_ATTRIBUTES
        ],
    }


def _attribute_text(attributes: dict[str, Any], name: str, marketplace_id: str) -> str:
    values = _marketplace_values(attributes, name, marketplace_id)
    return "\n".join(str(row.get("value") or "").strip() for row in values).strip()


def _assert_expected_source(
    attributes: dict[str, Any],
    marketplace_id: str,
    expected_product: str,
) -> None:
    title = _attribute_text(attributes, "item_name", marketplace_id).casefold()
    if expected_product == "pythona" and "pythona" not in title:
        raise RuntimeError(f"Expected Pythona source copy, got title: {title!r}")
    if expected_product == "steel_corps" and not (
        "steel corps" in title or ("steel" in title and "sentry" in title)
    ):
        raise RuntimeError(f"Expected Steel Corps source copy, got title: {title!r}")


def preview_is_valid(response: dict[str, Any]) -> bool:
    if str(response.get("status") or "").upper() != "VALID":
        return False
    return not any(
        str(issue.get("severity") or "").upper() == "ERROR"
        for issue in response.get("issues") or []
        if isinstance(issue, dict)
    )


def required_attribute_names(response: dict[str, Any]) -> list[str]:
    names = []
    for issue in response.get("issues") or []:
        if not isinstance(issue, dict) or str(issue.get("severity") or "").upper() != "ERROR":
            continue
        for name in issue.get("attributeNames") or []:
            name = str(name or "").strip()
            if name and name not in names:
                names.append(name)
    return names


def add_source_attributes(
    payload: dict[str, Any],
    source_attributes: dict[str, Any],
    marketplace_id: str,
    attribute_names: list[str],
) -> list[str]:
    existing_paths = {patch.get("path") for patch in payload.get("patches") or []}
    added = []
    for name in attribute_names:
        path = f"/attributes/{name}"
        values = _marketplace_values(source_attributes, name, marketplace_id)
        if path in existing_paths or not values:
            continue
        payload["patches"].append(
            {"op": "replace", "path": path, "value": values}
        )
        existing_paths.add(path)
        added.append(name)
    return added


def _get_listing(api, marketplace_id: str, seller_sku: str) -> dict[str, Any]:
    return api.get(
        f"listings/2021-08-01/items/{api.seller_id}/{quote(seller_sku, safe='')}",
        params={
            "marketplaceIds": [marketplace_id],
            "includedData": "summaries,attributes,issues",
            "issueLocale": "en_GB",
        },
    )


def _get_catalog_item(api, marketplace_id: str, asin: str) -> dict[str, Any]:
    return api.get(
        f"catalog/2022-04-01/items/{asin}",
        params={
            "marketplaceIds": [marketplace_id],
            "includedData": "attributes,summaries",
        },
    )


def _patch_listing(
    api,
    marketplace_id: str,
    seller_sku: str,
    payload: dict[str, Any],
    *,
    preview: bool,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "marketplaceIds": [marketplace_id],
        "issueLocale": "en_GB",
    }
    if preview:
        params["mode"] = "VALIDATION_PREVIEW"
    return api.patch(
        f"listings/2021-08-01/items/{api.seller_id}/{quote(seller_sku, safe='')}",
        params=params,
        json_data=payload,
    )


def _preview_with_source_completion(
    api,
    marketplace_id: str,
    seller_sku: str,
    payload: dict[str, Any],
    required_attributes: dict[str, Any],
    *,
    max_attempts: int = 8,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    attempts = []
    added = []
    for attempt_number in range(max_attempts):
        if attempt_number:
            time.sleep(1.05)
        preview = _patch_listing(
            api, marketplace_id, seller_sku, payload, preview=True
        )
        attempts.append(preview)
        if preview_is_valid(preview):
            return preview, attempts, added

        newly_added = add_source_attributes(
            payload,
            required_attributes,
            marketplace_id,
            required_attribute_names(preview),
        )
        if not newly_added:
            return preview, attempts, added
        added.extend(newly_added)
    return attempts[-1], attempts, added


def repair_marketplace(
    marketplace: dict[str, str],
    sku_map: dict[tuple[str, str], str],
    api,
    *,
    apply: bool,
) -> dict[str, Any]:
    marketplace_id = marketplace["id"]
    pythona_sku = sku_map.get((marketplace_id, PYTHONA_ASIN)) or KNOWN_SELLER_SKUS[PYTHONA_ASIN]
    steel_sku = sku_map.get((marketplace_id, STEEL_CORPS_ASIN)) or KNOWN_SELLER_SKUS[STEEL_CORPS_ASIN]
    result: dict[str, Any] = {
        "marketplace": marketplace,
        "pythona": {
            "asin": PYTHONA_ASIN,
            "sku": pythona_sku,
            "sku_source": "database" if (marketplace_id, PYTHONA_ASIN) in sku_map else "known_pair_probe",
        },
        "steel_corps": {
            "asin": STEEL_CORPS_ASIN,
            "sku": steel_sku,
            "sku_source": "database" if (marketplace_id, STEEL_CORPS_ASIN) in sku_map else "known_pair_probe",
        },
    }

    try:
        pythona_listing = _get_listing(api, marketplace_id, pythona_sku)
        time.sleep(1.05)
        steel_listing = _get_listing(api, marketplace_id, steel_sku)
    except Exception as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        if status_code == 404:
            result["status"] = "skipped_missing_listing"
            result["error"] = str(exc)
            return result
        raise

    actual_pythona_asin = listing_asin(pythona_listing, marketplace_id)
    actual_steel_asin = listing_asin(steel_listing, marketplace_id)
    if actual_pythona_asin != PYTHONA_ASIN or actual_steel_asin != STEEL_CORPS_ASIN:
        raise RuntimeError(
            "Listings Items returned unexpected ASINs: "
            f"{pythona_sku}={actual_pythona_asin!r}, {steel_sku}={actual_steel_asin!r}"
        )

    # Offer-only Listings Items frequently omit catalog copy. Catalog Items is the
    # authoritative read source; the seller SKU remains the Listings Items write target.
    time.sleep(1.05)
    pythona_catalog = _get_catalog_item(api, marketplace_id, PYTHONA_ASIN)
    time.sleep(1.05)
    steel_catalog = _get_catalog_item(api, marketplace_id, STEEL_CORPS_ASIN)
    pythona_attributes = pythona_catalog.get("attributes") or {}
    steel_attributes = steel_catalog.get("attributes") or {}
    _assert_expected_source(steel_attributes, marketplace_id, "pythona")
    _assert_expected_source(pythona_attributes, marketplace_id, "steel_corps")

    pythona_product_type = listing_product_type(pythona_listing, marketplace_id)
    steel_product_type = listing_product_type(steel_listing, marketplace_id)
    if not pythona_product_type or not steel_product_type:
        raise RuntimeError("Amazon did not return both listing product types.")

    pythona_payload = build_content_patch(
        pythona_product_type,
        steel_attributes,
        marketplace_id,
    )
    steel_payload = build_content_patch(
        steel_product_type,
        pythona_attributes,
        marketplace_id,
    )
    result["pythona"].update(
        {
            "before_title": _attribute_text(pythona_attributes, "item_name", marketplace_id),
            "after_title": _attribute_text(steel_attributes, "item_name", marketplace_id),
            "product_type": pythona_product_type,
            "payload": pythona_payload,
        }
    )
    result["steel_corps"].update(
        {
            "before_title": _attribute_text(steel_attributes, "item_name", marketplace_id),
            "after_title": _attribute_text(pythona_attributes, "item_name", marketplace_id),
            "product_type": steel_product_type,
            "payload": steel_payload,
        }
    )

    time.sleep(1.05)
    pythona_preview, pythona_attempts, pythona_added = _preview_with_source_completion(
        api,
        marketplace_id,
        pythona_sku,
        pythona_payload,
        pythona_attributes,
    )
    time.sleep(1.05)
    steel_preview, steel_attempts, steel_added = _preview_with_source_completion(
        api,
        marketplace_id,
        steel_sku,
        steel_payload,
        steel_attributes,
    )

    result["pythona"]["preview_attempts"] = pythona_attempts
    result["steel_corps"]["preview_attempts"] = steel_attempts
    result["pythona"]["added_required_attributes"] = pythona_added
    result["steel_corps"]["added_required_attributes"] = steel_added
    result["pythona"]["preview"] = pythona_preview
    result["steel_corps"]["preview"] = steel_preview
    if not preview_is_valid(pythona_preview) or not preview_is_valid(steel_preview):
        result["status"] = "validation_failed"
        return result

    result["status"] = "validated"
    if not apply:
        return result

    time.sleep(1.05)
    result["pythona"]["submission"] = _patch_listing(
        api, marketplace_id, pythona_sku, pythona_payload, preview=False
    )
    time.sleep(1.05)
    result["steel_corps"]["submission"] = _patch_listing(
        api, marketplace_id, steel_sku, steel_payload, preview=False
    )
    submissions = (
        result["pythona"]["submission"],
        result["steel_corps"]["submission"],
    )
    result["status"] = (
        "submitted"
        if all(str(row.get("status") or "").upper() == "ACCEPTED" for row in submissions)
        else "submission_failed"
    )
    return result


def run(
    marketplaces: list[dict[str, str]],
    *,
    apply: bool,
) -> dict[str, Any]:
    _load_credentials()
    from amazon_api import AmazonAPI

    sku_map = discover_active_skus([row["id"] for row in marketplaces])
    clients = {
        "EU": AmazonAPI(region="eu", timeout=60),
        "NA": AmazonAPI(region="na", timeout=60),
    }
    results = []
    for marketplace in marketplaces:
        try:
            result = repair_marketplace(
                marketplace,
                sku_map,
                clients[marketplace["region"]],
                apply=apply,
            )
        except Exception as exc:
            result = {
                "marketplace": marketplace,
                "status": "error",
                "error": str(exc),
            }
        results.append(result)
        print(f"{marketplace['code']}: {result['status']}")

    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "apply" if apply else "validation_preview",
        "intended_mapping": {
            PYTHONA_ASIN: "Cobra-La Pythona",
            STEEL_CORPS_ASIN: "Steel Corps Sentry",
        },
        "marketplaces": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Repair the Pythona/Steel Corps listing-copy swap. Defaults to validation preview."
    )
    parser.add_argument(
        "--marketplaces",
        default=",".join(row["code"] for row in MARKETPLACES),
        help="Comma-separated marketplace codes. Germany and UK are intentionally unavailable.",
    )
    parser.add_argument("--apply", action="store_true", help="Submit validated patches.")
    parser.add_argument(
        "--confirm",
        default="",
        help="Required with --apply; must be APPLY_SWAP.",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.apply and args.confirm != "APPLY_SWAP":
        parser.error("--apply requires --confirm APPLY_SWAP")

    try:
        marketplaces = _selected_marketplaces(args.marketplaces)
        report = run(marketplaces, apply=args.apply)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    output = args.output
    if output is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        output = DEFAULT_OUTPUT_DIR / f"listing-copy-repair-{stamp}.json"
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Report: {output}")

    failed = {
        "error",
        "validation_failed",
        "submission_failed",
    }
    return 1 if any(row["status"] in failed for row in report["marketplaces"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
