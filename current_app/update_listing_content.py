"""Validate and update localized Amazon listing copy for an existing ASIN."""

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
DEFAULT_CONTENT_FILE = Path(__file__).resolve().parent / "data" / "listing_content_example.json"
TITLE_LIMIT = 75
CONTENT_ATTRIBUTES = ("item_name", "bullet_point", "product_description")

MARKETPLACES = (
    {"id": "ATVPDKIKX0DER", "code": "US", "region": "NA", "locale": "en_US", "content": "en"},
    {"id": "A1PA6795UKMFR9", "code": "DE", "region": "EU", "locale": "de_DE", "content": "de"},
    {"id": "A1RKKUPIHCS9HS", "code": "ES", "region": "EU", "locale": "es_ES", "content": "es"},
    {"id": "APJ6JRA9NG5V4", "code": "IT", "region": "EU", "locale": "it_IT", "content": "it"},
    {"id": "A13V1IB3VIYZZH", "code": "FR", "region": "EU", "locale": "fr_FR", "content": "fr"},
    {"id": "A2NODRKZP88ZB9", "code": "SE", "region": "EU", "locale": "sv_SE", "content": "sv"},
    {"id": "A28R8C7NBKEWEA", "code": "IE", "region": "EU", "locale": "en_IE", "content": "en"},
    {"id": "A1805IZSGTT6HS", "code": "NL", "region": "EU", "locale": "nl_NL", "content": "nl"},
    {"id": "AMEN7PMS3EDWL", "code": "BE", "region": "EU", "locale": "fr_BE", "content": "fr"},
    {"id": "A1F83G8C2ARO7P", "code": "UK", "region": "EU", "locale": "en_GB", "content": "en"},
    {"id": "A1C3SOZRARQ6R3", "code": "PL", "region": "EU", "locale": "pl_PL", "content": "pl"},
)
MARKETPLACE_BY_ID = {row["id"]: row for row in MARKETPLACES}


def load_content(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    asin = str(payload.get("asin") or "").strip().upper()
    content = payload.get("content") or {}
    if len(asin) != 10 or not content:
        raise ValueError("Content file requires a 10-character ASIN and localized content.")
    for key, values in content.items():
        title = str(values.get("title") or "").strip()
        bullets = values.get("bullet_points") or []
        description = str(values.get("description") or "").strip()
        if not title or not bullets or not description:
            raise ValueError(f"Localization {key!r} is missing title, bullets, or description.")
        if len(title) > TITLE_LIMIT:
            raise ValueError(
                f"Localization {key!r} title is {len(title)} characters; limit is {TITLE_LIMIT}."
            )
        if len(bullets) != 5 or any(not str(value).strip() for value in bullets):
            raise ValueError(f"Localization {key!r} must contain exactly five bullet points.")
    return {"asin": asin, "content": content}


def discover_active_skus(asin: str, *, connection=None) -> dict[str, list[str]]:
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

    cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT seller_sku, marketplace_id
            FROM skus
            WHERE asin = %s AND is_active = 1
            ORDER BY marketplace_id, report_updated_at DESC, seller_sku
            """,
            (asin,),
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()
        if owns_connection:
            connection.close()

    grouped: dict[str, list[str]] = {}
    for row in rows:
        marketplace_id = str(row["marketplace_id"])
        seller_sku = str(row["seller_sku"])
        if seller_sku not in grouped.setdefault(marketplace_id, []):
            grouped[marketplace_id].append(seller_sku)
    return grouped


def _marketplace_values(
    attributes: dict[str, Any], attribute_name: str, marketplace_id: str
) -> list[dict[str, Any]]:
    rows = [row for row in attributes.get(attribute_name) or [] if isinstance(row, dict)]
    matching = [row for row in rows if row.get("marketplace_id") == marketplace_id]
    if not matching:
        matching = [row for row in rows if not row.get("marketplace_id")]
    return copy.deepcopy(matching)


def _listing_summary_value(
    listing: dict[str, Any], marketplace_id: str, name: str
) -> str:
    for summary in listing.get("summaries") or []:
        if summary.get("marketplaceId") in (None, marketplace_id):
            value = str(summary.get(name) or "").strip()
            if value:
                return value
    return ""


def build_content_patch(
    product_type: str,
    marketplace: dict[str, str],
    localized: dict[str, Any],
) -> dict[str, Any]:
    marketplace_id = marketplace["id"]
    locale = marketplace["locale"]

    def text_row(value: str) -> dict[str, Any]:
        return {
            "value": str(value).strip(),
            "marketplace_id": marketplace_id,
            "language_tag": locale,
        }

    return {
        "productType": product_type,
        "patches": [
            {
                "op": "replace",
                "path": "/attributes/item_name",
                "value": [text_row(localized["title"])],
            },
            {
                "op": "replace",
                "path": "/attributes/bullet_point",
                "value": [text_row(value) for value in localized["bullet_points"]],
            },
            {
                "op": "replace",
                "path": "/attributes/product_description",
                "value": [text_row(localized["description"])],
            },
        ],
    }


def preview_is_valid(response: dict[str, Any]) -> bool:
    return str(response.get("status") or "").upper() == "VALID" and not any(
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


def has_title_catalog_conflict(response: dict[str, Any]) -> bool:
    errors = [
        issue
        for issue in response.get("issues") or []
        if isinstance(issue, dict) and str(issue.get("severity") or "").upper() == "ERROR"
    ]
    return bool(errors) and all(
        str(issue.get("code") or "") == "8541"
        and "item_name" in (issue.get("attributeNames") or [])
        for issue in errors
    )


def remove_title_patch(payload: dict[str, Any]) -> None:
    payload["patches"] = [
        patch
        for patch in payload.get("patches") or []
        if patch.get("path") != "/attributes/item_name"
    ]


def add_catalog_requirements(
    payload: dict[str, Any],
    catalog_attributes: dict[str, Any],
    marketplace_id: str,
    names: list[str],
) -> list[str]:
    paths = {patch.get("path") for patch in payload.get("patches") or []}
    added = []
    for name in names:
        path = f"/attributes/{name}"
        values = _marketplace_values(catalog_attributes, name, marketplace_id)
        if path in paths or not values:
            continue
        payload["patches"].append({"op": "replace", "path": path, "value": values})
        paths.add(path)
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


def _get_catalog(api, marketplace_id: str, asin: str) -> dict[str, Any]:
    return api.get(
        f"catalog/2022-04-01/items/{asin}",
        params={"marketplaceIds": [marketplace_id], "includedData": "attributes,summaries"},
    )


def _patch(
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


def validate_plan(
    api,
    marketplace_id: str,
    seller_sku: str,
    payload: dict[str, Any],
    catalog_attributes: dict[str, Any],
    *,
    max_attempts: int = 8,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    attempts = []
    added = []
    for attempt_number in range(max_attempts):
        if attempt_number:
            time.sleep(1.05)
        preview = _patch(api, marketplace_id, seller_sku, payload, preview=True)
        attempts.append(preview)
        if preview_is_valid(preview):
            return preview, attempts, added
        newly_added = add_catalog_requirements(
            payload,
            catalog_attributes,
            marketplace_id,
            required_attribute_names(preview),
        )
        if not newly_added:
            return preview, attempts, added
        added.extend(newly_added)
    return attempts[-1], attempts, added


def build_plans(
    content_config: dict[str, Any],
    sku_map: dict[str, list[str]],
    clients: dict[str, Any],
) -> list[dict[str, Any]]:
    asin = content_config["asin"]
    content = content_config["content"]
    plans = []
    catalog_cache: dict[str, dict[str, Any]] = {}

    # Ireland's reporting row is sometimes absent even when the shared EU SKU exists.
    if "A28R8C7NBKEWEA" not in sku_map:
        eu_skus = [
            sku
            for marketplace_id, skus in sku_map.items()
            if MARKETPLACE_BY_ID.get(marketplace_id, {}).get("region") == "EU"
            for sku in skus
        ]
        if eu_skus:
            sku_map["A28R8C7NBKEWEA"] = [max(set(eu_skus), key=eu_skus.count)]

    for marketplace_id, seller_skus in sku_map.items():
        marketplace = MARKETPLACE_BY_ID.get(marketplace_id)
        if marketplace is None:
            plans.append({
                "marketplace_id": marketplace_id,
                "status": "unsupported_marketplace",
                "seller_skus": seller_skus,
            })
            continue

        api = clients[marketplace["region"]]
        localized = content[marketplace["content"]]
        if marketplace_id not in catalog_cache:
            try:
                catalog_cache[marketplace_id] = _get_catalog(api, marketplace_id, asin)
            except Exception as exc:
                plans.append({
                    "marketplace": marketplace,
                    "status": "catalog_error",
                    "error": str(exc),
                })
                continue
            time.sleep(1.05)
        catalog_attributes = catalog_cache[marketplace_id].get("attributes") or {}

        for seller_sku in seller_skus:
            plan: dict[str, Any] = {
                "marketplace": marketplace,
                "seller_sku": seller_sku,
                "asin": asin,
                "title": localized["title"],
                "title_length": len(localized["title"]),
            }
            try:
                listing = _get_listing(api, marketplace_id, seller_sku)
                actual_asin = _listing_summary_value(listing, marketplace_id, "asin").upper()
                product_type = _listing_summary_value(listing, marketplace_id, "productType")
                if actual_asin != asin:
                    raise RuntimeError(f"SKU resolves to {actual_asin!r}, expected {asin}.")
                if not product_type:
                    raise RuntimeError("Amazon did not return a product type.")
                payload = build_content_patch(product_type, marketplace, localized)
                time.sleep(1.05)
                preview, attempts, added = validate_plan(
                    api,
                    marketplace_id,
                    seller_sku,
                    payload,
                    catalog_attributes,
                )
                full_preview = preview
                title_status = "validated"
                if not preview_is_valid(preview) and has_title_catalog_conflict(preview):
                    remove_title_patch(payload)
                    time.sleep(1.05)
                    partial_preview, partial_attempts, partial_added = validate_plan(
                        api,
                        marketplace_id,
                        seller_sku,
                        payload,
                        catalog_attributes,
                    )
                    preview = partial_preview
                    attempts.extend(partial_attempts)
                    added.extend(partial_added)
                    title_status = "catalog_locked"
                plan.update({
                    "product_type": product_type,
                    "payload": payload,
                    "preview": preview,
                    "full_preview": full_preview,
                    "preview_attempts": attempts,
                    "added_required_attributes": added,
                    "title_status": title_status,
                    "status": (
                        "validated_partial"
                        if preview_is_valid(preview) and title_status == "catalog_locked"
                        else "validated"
                        if preview_is_valid(preview)
                        else "validation_failed"
                    ),
                })
            except Exception as exc:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                plan["status"] = "missing_listing" if status_code == 404 else "error"
                plan["error"] = str(exc)
            plans.append(plan)
            print(f"{marketplace['code']} {seller_sku}: {plan['status']}", flush=True)
            time.sleep(1.05)
    return plans


def submit_plans(plans: list[dict[str, Any]], clients: dict[str, Any]) -> None:
    for plan in plans:
        if plan.get("status") not in {"validated", "validated_partial"}:
            continue
        was_partial = plan["status"] == "validated_partial"
        marketplace = plan["marketplace"]
        api = clients[marketplace["region"]]
        response = _patch(
            api,
            marketplace["id"],
            plan["seller_sku"],
            plan["payload"],
            preview=False,
        )
        plan["submission"] = response
        accepted = str(response.get("status") or "").upper() == "ACCEPTED"
        plan["status"] = (
            ("submitted_partial" if was_partial else "submitted")
            if accepted
            else "submission_failed"
        )
        print(f"{marketplace['code']} {plan['seller_sku']}: {plan['status']}", flush=True)
        time.sleep(1.05)


def run(content_path: Path, *, apply: bool) -> dict[str, Any]:
    load_dotenv(REPO_ROOT / ".env")
    from amazon_api import AmazonAPI

    content_config = load_content(content_path)
    sku_map = discover_active_skus(content_config["asin"])
    clients = {
        "EU": AmazonAPI(region="eu", timeout=60),
        "NA": AmazonAPI(region="na", timeout=60),
    }
    plans = build_plans(content_config, sku_map, clients)
    if apply:
        submit_plans(plans, clients)
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "apply" if apply else "validation_preview",
        "content_file": str(content_path.resolve()),
        "asin": content_config["asin"],
        "plans": plans,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--content", type=Path, default=DEFAULT_CONTENT_FILE)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm", default="")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.apply and args.confirm != "UPDATE_LISTING_CONTENT":
        parser.error("--apply requires --confirm UPDATE_LISTING_CONTENT")

    try:
        report = run(args.content.resolve(), apply=args.apply)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    output = args.output
    if output is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        output = DEFAULT_OUTPUT_DIR / f"listing-content-update-{report['asin']}-{stamp}.json"
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Report: {output}", flush=True)

    failed_statuses = {"error", "catalog_error", "validation_failed", "submission_failed"}
    return 1 if any(plan.get("status") in failed_statuses for plan in report["plans"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
