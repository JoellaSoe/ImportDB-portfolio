"""Read-only evidence gathering and guarded AI diagnosis for new issues."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import mysql.connector
from dotenv import load_dotenv
from openai import OpenAI
from pydantic import BaseModel, Field


REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env")
load_dotenv(Path(__file__).resolve().parent / ".env")

LOGGER = logging.getLogger("issue_diagnosis")
MODEL = os.getenv("ISSUE_DIAGNOSIS_MODEL", "gpt-5.4-mini")
MAX_MARKETPLACES = max(1, int(os.getenv("ISSUE_DIAGNOSIS_MAX_MARKETPLACES", "8")))
MAX_IMAGE_INPUTS = max(0, int(os.getenv("ISSUE_DIAGNOSIS_MAX_IMAGES", "8")))

MARKETPLACES = (
    {"id": "A1RKKUPIHCS9HS", "country": "Spain", "code": "ES", "region": "EU"},
    {"id": "A1F83G8C2ARO7P", "country": "United Kingdom", "code": "UK", "region": "EU"},
    {"id": "A13V1IB3VIYZZH", "country": "France", "code": "FR", "region": "EU"},
    {"id": "AMEN7PMS3EDWL", "country": "Belgium", "code": "BE", "region": "EU"},
    {"id": "A1805IZSGTT6HS", "country": "Netherlands", "code": "NL", "region": "EU"},
    {"id": "A1PA6795UKMFR9", "country": "Germany", "code": "DE", "region": "EU"},
    {"id": "APJ6JRA9NG5V4", "country": "Italy", "code": "IT", "region": "EU"},
    {"id": "A2NODRKZP88ZB9", "country": "Sweden", "code": "SE", "region": "EU"},
    {"id": "A1C3SOZRARQ6R3", "country": "Poland", "code": "PL", "region": "EU"},
    {"id": "A33AVAJ2PDY3EV", "country": "Turkey", "code": "TR", "region": "EU"},
    {"id": "A2EUQ1WTGCTBG2", "country": "Canada", "code": "CA", "region": "NA"},
    {"id": "ATVPDKIKX0DER", "country": "United States", "code": "US", "region": "NA"},
    {"id": "A1AM78C64UM0Y8", "country": "Mexico", "code": "MX", "region": "NA"},
)
MARKETPLACE_BY_ID = {row["id"]: row for row in MARKETPLACES}
MARKETPLACE_BY_CODE = {row["code"]: row for row in MARKETPLACES}
DEFAULT_MARKETPLACE_CODES = ("DE", "UK", "US")

CREATION_HISTORY_FIELDS = {
    "issue_created",
    "status",
    "priority",
    "worth_solving",
    "comment_comment",
    "next_action_by",
}


class DiagnosisFinding(BaseModel):
    category: str = Field(description="Concrete problem category")
    marketplace_codes: list[str] = Field(default_factory=list)
    evidence: str
    impact: str
    confidence: Literal["low", "medium", "high"]


CanonicalGPSRRequirement = Literal[
    "manufacturer_contact_details",
    "responsible_person_contact_details",
    "warning_and_safety_information",
    "other",
]


class MarketplaceDiagnosis(BaseModel):
    marketplace_code: str
    marketplace_country: str
    asin: str
    seller_central_status: str
    customer_page_status: str
    affected_by_issue: Literal["yes", "no", "unclear"]
    requirements: list[CanonicalGPSRRequirement] = Field(default_factory=list)
    problem_summary: str
    evidence: str
    checks_performed: list[str] = Field(default_factory=list)
    remaining_uncertainty: str = ""


class IssueDiagnosisResult(BaseModel):
    observed_problem: str
    diagnosis_summary: str
    intents: list[str]
    findings: list[DiagnosisFinding]
    marketplace_results: list[MarketplaceDiagnosis] = Field(default_factory=list)
    recommended_next_action: str
    clarification_questions: list[str] = Field(default_factory=list, max_length=3)
    suggested_priority: int = Field(ge=1, le=4)
    confidence: Literal["low", "medium", "high"]
    sufficient_to_start_fix: bool


def db_config_from_env() -> dict[str, Any]:
    required = ("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME")
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise RuntimeError(f"Missing database settings: {', '.join(missing)}")
    return {
        "host": os.environ["DB_HOST"],
        "user": os.environ["DB_USER"],
        "password": os.environ["DB_PASSWORD"],
        "database": os.environ["DB_NAME"],
        "port": int(os.getenv("DB_PORT", "3306")),
        "charset": "utf8mb4",
        # The C extension loads server authentication plugins from external DLLs.
        # Pure Python authentication is self-contained and works in the packaged app.
        "use_pure": True,
    }


def json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (datetime,)):
        return value.isoformat()
    if hasattr(value, "as_tuple"):
        return str(value)
    return value


def issue_is_untouched(
    issue: dict[str, Any],
    meaningful_comment_count: int,
    human_history_count: int,
) -> bool:
    return (
        str(issue.get("status") or "") == "new"
        and issue.get("assigned_to") is None
        and issue.get("claimed_by") is None
        and int(meaningful_comment_count or 0) == 0
        and int(human_history_count or 0) == 0
    )


def _codes_mentioned(text: str) -> list[str]:
    normalized = f" {str(text or '').upper()} "
    found = []
    aliases = {
        "UK": ("UK", "UNITED KINGDOM"),
        "US": ("US", "USA", "UNITED STATES"),
        "DE": ("DE", "GERMANY", "DUITSLAND"),
        "NL": ("NL", "NETHERLANDS", "NEDERLAND"),
        "BE": ("BE", "BELGIUM", "BELGIE", "BELGIË"),
        "FR": ("FR", "FRANCE"),
        "IT": ("IT", "ITALY"),
        "ES": ("ES", "SPAIN"),
        "SE": ("SE", "SWEDEN"),
        "PL": ("PL", "POLAND"),
        "TR": ("TR", "TURKEY"),
        "CA": ("CA", "CANADA"),
        "MX": ("MX", "MEXICO"),
    }
    for code, values in aliases.items():
        if any(re.search(rf"(?<![A-Z0-9]){re.escape(value)}(?![A-Z0-9])", normalized) for value in values):
            found.append(code)
    if (
        re.search(r"(?<![A-Z])EU(?![A-Z])", normalized)
        or "EUROPE" in normalized
    ):
        for code in ("DE", "FR", "IT", "ES", "NL", "BE", "SE", "PL"):
            if code not in found:
                found.append(code)
    return found


def candidate_marketplace_ids(
    issue: dict[str, Any],
    selected_ids: list[str],
    catalog_ids: list[str],
    sku_ids: list[str],
    limit: int = MAX_MARKETPLACES,
) -> list[str]:
    ordered = []

    def add(marketplace_id: str):
        if marketplace_id in MARKETPLACE_BY_ID and marketplace_id not in ordered:
            ordered.append(marketplace_id)

    for marketplace_id in selected_ids:
        add(marketplace_id)
    issue_text = " ".join(
        str(issue.get(name) or "")
        for name in ("title", "description", "next_action")
    )
    for code in _codes_mentioned(issue_text):
        add(MARKETPLACE_BY_CODE[code]["id"])
    for marketplace_id in sku_ids:
        add(marketplace_id)
    for marketplace_id in catalog_ids:
        add(marketplace_id)
    if not ordered:
        for code in DEFAULT_MARKETPLACE_CODES:
            add(MARKETPLACE_BY_CODE[code]["id"])
    return ordered[:limit]


def _fetchall(cursor, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cursor.execute(query, params)
    return list(cursor.fetchall())


def _fetchone(cursor, query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    cursor.execute(query, params)
    return cursor.fetchone()


def load_issue_evidence(connection, issue_id: int) -> dict[str, Any]:
    cursor = connection.cursor(dictionary=True)
    try:
        issue = _fetchone(
            cursor,
            """
            SELECT
                i.*,
                p.ASIN AS internal_asin,
                p.ASIN_US,
                p.ProductTitle,
                p.Manufacturer,
                p.Barcode,
                p.Country,
                p.Modelnumber,
                p.HSCode,
                p.Length,
                p.Width,
                p.Height,
                p.Weight,
                p.Image,
                p.inventory_item_id,
                inv.Importtoys,
                COALESCE(pi.GlobalUSA, 0) AS GlobalUSA,
                COALESCE(pi.Amazon, 0) AS Amazon,
                COALESCE(pi.Zapfilment, 0) AS Zapfilment,
                COALESCE(pi.outbound, 0) AS outbound,
                COALESCE(pi.printed_usa, 0) AS printed_usa
            FROM issues i
            LEFT JOIN ProductInfo p ON p.idProductInfo = i.idProductInfo
            LEFT JOIN Inventory inv ON inv.inventory_item_id = p.inventory_item_id
            LEFT JOIN ProductInventory pi ON pi.idProductInfo = p.idProductInfo
            WHERE i.issue_id = %s
            """,
            (issue_id,),
        )
        if not issue:
            raise RuntimeError(f"Issue {issue_id} does not exist")

        selected_marketplaces = _fetchall(
            cursor,
            "SELECT * FROM issue_marketplaces WHERE issue_id = %s ORDER BY marketplace_id",
            (issue_id,),
        )
        documents = _fetchone(
            cursor,
            "SELECT * FROM issue_documents WHERE issue_id = %s",
            (issue_id,),
        )
        product_documents = []
        locations = []
        if issue.get("idProductInfo"):
            product_documents = _fetchall(
                cursor,
                """
                SELECT doc_type, original_filename, filename, is_primary, uploaded_at
                FROM product_pdf_documents
                WHERE idProductInfo = %s
                ORDER BY doc_type, is_primary DESC, uploaded_at DESC
                """,
                (issue["idProductInfo"],),
            )
            locations = _fetchall(
                cursor,
                """
                SELECT s.Location, s.StellingNaam, si.Stickered, si.IsLarge
                FROM stellinginhoud si
                JOIN stellingen s ON s.StellingId = si.StellingId
                WHERE si.idProductInfo = %s
                ORDER BY s.Location, s.StellingNaam
                """,
                (issue["idProductInfo"],),
            )

        asins = {
            str(value).strip().upper()
            for value in (issue.get("asin"), issue.get("internal_asin"), issue.get("ASIN_US"))
            if str(value or "").strip()
        }
        if not asins:
            catalog_rows = []
            sku_rows = []
            image_rows = []
        else:
            placeholders = ", ".join(["%s"] * len(asins))
            asin_params = tuple(sorted(asins))
            catalog_rows = _fetchall(
                cursor,
                f"""
                SELECT asin, marketplace_id, item_name, brand, adult_product,
                       browse_node_name, item_length, length_unit, item_width,
                       width_unit, item_height, height_unit, item_weight,
                       weight_unit, last_refreshed, is_active
                FROM catalog
                WHERE asin IN ({placeholders})
                ORDER BY marketplace_id, asin
                """,
                asin_params,
            )
            sku_rows = _fetchall(
                cursor,
                f"""
                SELECT s.sku_id, s.seller_sku, s.asin, s.marketplace_id,
                       s.item_condition, s.is_active, s.report_updated_at,
                       ls.listing_status, ls.source_report, ls.last_seen_at
                FROM skus s
                LEFT JOIN listing_status_am ls
                  ON ls.sku_id = s.sku_id AND ls.marketplace_id = s.marketplace_id
                WHERE s.asin IN ({placeholders})
                ORDER BY s.marketplace_id, s.seller_sku
                """,
                asin_params,
            )
            image_rows = _fetchall(
                cursor,
                f"""
                SELECT ASIN, marketplaceId, variant, link, height, width
                FROM AmazonImages
                WHERE ASIN IN ({placeholders})
                ORDER BY marketplaceId, variant, width DESC, height DESC
                """,
                asin_params,
            )

        marketplace_ids = candidate_marketplace_ids(
            issue,
            [row["marketplace_id"] for row in selected_marketplaces],
            [row["marketplace_id"] for row in catalog_rows],
            [row["marketplace_id"] for row in sku_rows],
        )
        return json_safe(
            {
                "issue": issue,
                "selected_marketplaces": selected_marketplaces,
                "documents": documents or {},
                "product_documents": product_documents,
                "locations": locations,
                "cached_catalog": catalog_rows,
                "cached_skus": sku_rows,
                "cached_images": image_rows[:80],
                "candidate_marketplace_ids": marketplace_ids,
            }
        )
    finally:
        cursor.close()


def _api_for_marketplace(marketplace_id: str, eu_api, na_api):
    return na_api if MARKETPLACE_BY_ID[marketplace_id]["region"] == "NA" else eu_api


def _asin_for_marketplace(issue: dict[str, Any], marketplace_id: str) -> str:
    marketplace = MARKETPLACE_BY_ID[marketplace_id]
    if marketplace["region"] == "NA" and issue.get("ASIN_US"):
        return str(issue["ASIN_US"]).strip().upper()
    return str(issue.get("asin") or issue.get("internal_asin") or "").strip().upper()


def _summarize_catalog_item(payload: dict[str, Any]) -> dict[str, Any]:
    attributes = payload.get("attributes") or {}
    useful_attribute_names = (
        "item_name",
        "bullet_point",
        "product_description",
        "item_length_width_height",
        "item_package_dimensions",
        "item_package_weight",
        "brand",
        "manufacturer",
        "model_number",
        "part_number",
        "country_of_origin",
    )
    return {
        "asin": payload.get("asin"),
        "summaries": payload.get("summaries") or [],
        "dimensions": payload.get("dimensions") or [],
        "images": payload.get("images") or [],
        "productTypes": payload.get("productTypes") or [],
        "attributes": {
            name: attributes[name]
            for name in useful_attribute_names
            if name in attributes
        },
    }


def _summarize_listing_item(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "sku": payload.get("sku"),
        "summaries": payload.get("summaries") or [],
        "issues": payload.get("issues") or [],
        "offers": payload.get("offers") or [],
        "fulfillmentAvailability": payload.get("fulfillmentAvailability") or [],
    }


def collect_live_amazon_evidence(
    evidence: dict[str, Any],
    eu_api=None,
    na_api=None,
) -> dict[str, Any]:
    if eu_api is None or na_api is None:
        from amazon_api import amazon_api, amazon_api_na

        eu_api = eu_api or amazon_api
        na_api = na_api or amazon_api_na

    issue = evidence["issue"]
    sku_rows = evidence.get("cached_skus") or []
    live_rows = []
    for marketplace_id in evidence.get("candidate_marketplace_ids") or []:
        marketplace = MARKETPLACE_BY_ID[marketplace_id]
        asin = _asin_for_marketplace(issue, marketplace_id)
        if not asin:
            continue
        api = _api_for_marketplace(marketplace_id, eu_api, na_api)
        row: dict[str, Any] = {
            "marketplace": marketplace,
            "asin": asin,
            "catalog": None,
            "listing_items": [],
            "restrictions": None,
            "errors": [],
        }
        try:
            catalog = api.get(
                f"catalog/2022-04-01/items/{asin}",
                params={
                    "marketplaceIds": [marketplace_id],
                    "includedData": (
                        "attributes,dimensions,images,productTypes,summaries"
                    ),
                },
            )
            row["catalog"] = _summarize_catalog_item(catalog)
        except Exception as exc:
            row["errors"].append(f"catalog: {exc}")

        matching_skus = [
            sku
            for sku in sku_rows
            if sku.get("marketplace_id") == marketplace_id
            and str(sku.get("asin") or "").upper() == asin
        ][:10]
        for sku in matching_skus:
            seller_sku = str(sku.get("seller_sku") or "").strip()
            if not seller_sku:
                continue
            try:
                listing = api.get(
                    f"listings/2021-08-01/items/{api.seller_id}/{quote(seller_sku, safe='')}",
                    params={
                        "marketplaceIds": [marketplace_id],
                        "includedData": (
                            "summaries,issues,offers,fulfillmentAvailability"
                        ),
                    },
                )
                row["listing_items"].append(_summarize_listing_item(listing))
            except Exception as exc:
                row["errors"].append(f"listing {seller_sku}: {exc}")

        try:
            row["restrictions"] = api.get(
                "listings/2021-08-01/restrictions",
                params={
                    "asin": asin,
                    "sellerId": api.seller_id,
                    "marketplaceIds": marketplace_id,
                    "conditionType": "new_new",
                },
            )
        except Exception as exc:
            row["errors"].append(f"restrictions: {exc}")
        live_rows.append(row)

    evidence["live_amazon"] = json_safe(live_rows)
    return evidence


def _image_urls(evidence: dict[str, Any]) -> list[str]:
    urls = []
    for marketplace in evidence.get("live_amazon") or []:
        catalog = marketplace.get("catalog") or {}
        for group in catalog.get("images") or []:
            images = group.get("images") or []
            for image in sorted(
                images,
                key=lambda value: int(value.get("width") or 0) * int(value.get("height") or 0),
                reverse=True,
            ):
                url = str(image.get("link") or "").strip()
                if url and url not in urls:
                    urls.append(url)
    if not urls:
        for image in evidence.get("cached_images") or []:
            url = str(image.get("link") or "").strip()
            if url and url not in urls:
                urls.append(url)
    return urls[:MAX_IMAGE_INPUTS]


def diagnose_evidence(
    evidence: dict[str, Any],
    client=None,
    model: str = MODEL,
    browser_images: list[dict[str, str]] | None = None,
) -> IssueDiagnosisResult:
    client = client or OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    prompt = """
You diagnose newly created Importtoys issues. The creator usually reports only
what looked wrong; the title is a diagnostic lead, not a complete instruction.

Use the supplied internal and browser-observed Amazon evidence to identify the
actual problems. Seller Central and rendered customer-facing pages are primary
evidence. SP-API and cached database data are supporting evidence only. Inspect
all evidence before asking questions. When Seller Central diagnostic exploration
is present, follow the steps in order and treat the deepest Amazon explanation,
requirements, missing attributes, or policy message as stronger evidence than
the initial high-level status label. Examples:
- "Foto's" means inspect the actual image set for poor quality, backgrounds,
  damaged packaging, wrong variants, missing useful views, and bad ordering.
- "Inactive" is a symptom; identify listing issues, restrictions, missing
  offers, catalogue conflicts, or other concrete causes.
- "Fix listing" means inspect title, images, bullets, description, dimensions,
  attributes, status, offers, and policy issues.

GPSR/VAPV terminology:
- Treat GPSR and VAPV as localized labels for the same EU product-safety
  workflow.
- Normalize multilingual labels into three distinct requirement types:
  manufacturer_contact_details, responsible_person_contact_details, and
  warning_and_safety_information.
- A marketplace may have more than one simultaneous violation card. Report
  every distinct requirement; finding one does not end that marketplace check.
- Manufacturer and responsible-person contact requirements use the same
  operational path: identify the actual manufacturer (GS1 is a useful source),
  select it from Amazon's existing list, or add it if absent. The responsible
  person is normally populated with that manufacturer as well. This is workflow
  context, not proof of which company applies to a particular product.
- Warning/safety requirements can be satisfied with a genuine warning or
  instruction document, or with product/packaging images showing the warnings.
  For image-based evidence, Image Manager uses PS01, PS02, and PS03 according
  to how many relevant warning images exist. Do not claim such material exists
  unless the evidence proves it.

Rules:
- Diagnose only. Do not claim that any change was executed.
- Never invent missing Amazon errors, policies, product facts, or document
  coverage.
- Cite concrete evidence in every finding.
- A missing listing or API error is not proof of the underlying cause.
- marketplace_results must contain one entry for every marketplace present in
  browser_observations, including unaffected, out-of-stock, failed, and unclear
  checks. State exactly how each marketplace is affected and distinguish an
  inactive/compliance-blocked listing from a merely out-of-stock live listing.
- Include the Seller Central check, diagnostic-link exploration, and customer
  page check in checks_performed when they were actually completed.
- Ask at most three questions, and only for facts not discoverable from the
  evidence.
- If evidence is insufficient, say exactly what read-only check is still
  required.
- Priority: 1 low, 2 medium, 3 high, 4 critical.
- Keep the recommended next action concrete and concise.
""".strip()
    payload_text = json.dumps(evidence, ensure_ascii=False, separators=(",", ":"))
    content: list[dict[str, Any]] = [
        {"type": "input_text", "text": f"Issue evidence JSON:\n{payload_text}"}
    ]
    for image_input in browser_images or []:
        label = str(image_input.get("label") or "Browser screenshot")
        data_url = str(image_input.get("data_url") or "")
        if not data_url:
            continue
        content.append({"type": "input_text", "text": label})
        content.append({"type": "input_image", "image_url": data_url})
    if not browser_images:
        urls = _image_urls(evidence)
    else:
        urls = []
    for url in urls:
        content.append({"type": "input_image", "image_url": url})
    response = client.responses.parse(
        model=model,
        input=[
            {"role": "system", "content": [{"type": "input_text", "text": prompt}]},
            {"role": "user", "content": content},
        ],
        text_format=IssueDiagnosisResult,
    )
    if response.output_parsed is None:
        raise RuntimeError("OpenAI returned no structured issue diagnosis")
    return ensure_marketplace_coverage(response.output_parsed, evidence)


def _fallback_marketplace_diagnosis(row: dict[str, Any]) -> MarketplaceDiagnosis:
    marketplace = row.get("marketplace") or {}
    seller = row.get("seller_central") or {}
    customer = row.get("customer_page") or {}
    exploration = seller.get("diagnostic_exploration") or {}
    normalized = seller.get("normalized_gpsr_requirements") or []
    requirements = [
        str(item.get("type") or "")
        for item in normalized
        if str(item.get("type") or "") in {
            "manufacturer_contact_details",
            "responsible_person_contact_details",
            "warning_and_safety_information",
            "other",
        }
    ]
    checks = []
    if seller.get("search_submitted"):
        checks.append("Searched Manage All Inventory for the ASIN")
    step_count = len(exploration.get("steps") or [])
    if step_count:
        checks.append(f"Followed {step_count} read-only Seller Central diagnostic step(s)")
    if customer.get("url"):
        checks.append("Opened the customer-facing product page")
    errors = [str(value) for value in row.get("errors") or []]
    seller_text = str(seller.get("visible_text") or "").casefold()
    inactive = any(
        term in seller_text
        for term in (
            "inactive",
            "inactief",
            "inaktiv",
            "inactivo",
            "inactiva",
            "inactif",
            "blocked",
            "geblokkeerd",
            "bloqué",
            "gesperrt",
        )
    )
    customer_live = bool(customer.get("title") or customer.get("visible_text"))
    if requirements:
        status = "inactive or compliance-blocked" if inactive else "GPSR requirement shown"
        affected = "yes"
        summary = "Seller Central exposed: " + ", ".join(
            value.replace("_", " ") for value in requirements
        )
        evidence_text = "; ".join(
            str(item.get("evidence") or item.get("matched_label") or "")
            for item in normalized
        )
    else:
        status = "inactive or blocked" if inactive else "not conclusively classified"
        affected = "unclear" if errors or inactive else "no"
        summary = (
            "The browser check did not expose a normalized GPSR/VAPV requirement."
        )
        evidence_text = "; ".join(errors) or (
            "Seller Central inventory and customer-page evidence were captured."
        )
    return MarketplaceDiagnosis(
        marketplace_code=str(marketplace.get("code") or ""),
        marketplace_country=str(marketplace.get("country") or ""),
        asin=str(row.get("asin") or ""),
        seller_central_status=status,
        customer_page_status="live" if customer_live else "unavailable or unclear",
        affected_by_issue=affected,
        requirements=requirements,
        problem_summary=summary,
        evidence=evidence_text[:2000],
        checks_performed=checks,
        remaining_uncertainty="; ".join(errors),
    )


def ensure_marketplace_coverage(
    result: IssueDiagnosisResult,
    evidence: dict[str, Any],
) -> IssueDiagnosisResult:
    """Guarantee an auditable result row for every browser-checked marketplace."""
    by_code = {
        item.marketplace_code.strip().upper(): item
        for item in result.marketplace_results
        if item.marketplace_code.strip()
    }
    ordered = []
    for row in evidence.get("browser_observations") or []:
        marketplace = row.get("marketplace") or {}
        code = str(marketplace.get("code") or "").strip().upper()
        if not code:
            continue
        ordered.append(by_code.pop(code, None) or _fallback_marketplace_diagnosis(row))
    ordered.extend(by_code.values())
    result.marketplace_results = ordered
    return result


def diagnosis_as_text(result: IssueDiagnosisResult) -> str:
    lines = [
        f"Observed problem: {result.observed_problem}",
        "",
        f"Diagnosis: {result.diagnosis_summary}",
        f"Confidence: {result.confidence}",
        f"Intents: {', '.join(result.intents) or 'unknown'}",
    ]
    if result.findings:
        lines.extend(("", "Findings:"))
        for finding in result.findings:
            marketplaces = (
                f" [{', '.join(finding.marketplace_codes)}]"
                if finding.marketplace_codes else ""
            )
            lines.append(
                f"- {finding.category}{marketplaces}: {finding.evidence} "
                f"Impact: {finding.impact} Confidence: {finding.confidence}."
            )
    if result.marketplace_results:
        lines.extend(("", "Marketplace coverage:"))
        for marketplace in result.marketplace_results:
            requirements = ", ".join(marketplace.requirements) or "none identified"
            lines.append(
                f"- {marketplace.marketplace_code} ({marketplace.marketplace_country}) "
                f"[{marketplace.affected_by_issue}]: Seller Central: "
                f"{marketplace.seller_central_status}. Customer page: "
                f"{marketplace.customer_page_status}. Requirements: {requirements}. "
                f"{marketplace.problem_summary} Evidence: {marketplace.evidence}"
            )
    lines.extend(("", f"Recommended next action: {result.recommended_next_action}"))
    if result.clarification_questions:
        lines.extend(("", "Clarification still needed:"))
        lines.extend(f"- {question}" for question in result.clarification_questions)
    return "\n".join(lines)


def diagnosis_as_timeline_comment(result: IssueDiagnosisResult) -> str:
    lines = [
        "AI diagnosis worker completed a read-only investigation.",
        "",
        f"Overall diagnosis: {result.diagnosis_summary}",
        "",
        "Marketplace coverage:",
    ]
    for marketplace in result.marketplace_results:
        requirements = ", ".join(
            value.replace("_", " ") for value in marketplace.requirements
        ) or "none identified"
        lines.extend(
            (
                (
                    f"- {marketplace.marketplace_code} "
                    f"({marketplace.marketplace_country}) — "
                    f"{marketplace.affected_by_issue.upper()}"
                ),
                f"  Seller Central: {marketplace.seller_central_status}",
                f"  Customer page: {marketplace.customer_page_status}",
                f"  Requirements: {requirements}",
                f"  Found: {marketplace.problem_summary}",
                f"  Evidence: {marketplace.evidence}",
            )
        )
        if marketplace.checks_performed:
            lines.append(f"  Checked: {'; '.join(marketplace.checks_performed)}")
        if marketplace.remaining_uncertainty:
            lines.append(f"  Remaining uncertainty: {marketplace.remaining_uncertainty}")
    lines.extend(
        (
            "",
            f"Recommended next action: {result.recommended_next_action}",
            "",
            "No Amazon listing, offer, inventory, or compliance data was changed.",
        )
    )
    return "\n".join(lines)


def _meaningful_comment_count(cursor, issue_id: int) -> int:
    row = _fetchone(
        cursor,
        """
        SELECT COUNT(*) AS count
        FROM issue_comments
        WHERE issue_id = %s
          AND NOT (
              comment_type = 'comment'
              AND TRIM(comment_text) = 'Issue created.'
          )
        """,
        (issue_id,),
    )
    return int((row or {}).get("count") or 0)


def _human_history_count(cursor, issue_id: int) -> int:
    placeholders = ", ".join(["%s"] * len(CREATION_HISTORY_FIELDS))
    row = _fetchone(
        cursor,
        f"""
        SELECT COUNT(*) AS count
        FROM issue_history
        WHERE issue_id = %s
          AND field_name NOT IN ({placeholders})
        """,
        (issue_id, *sorted(CREATION_HISTORY_FIELDS)),
    )
    return int((row or {}).get("count") or 0)


def _current_issue(cursor, issue_id: int) -> dict[str, Any] | None:
    return _fetchone(
        cursor,
        """
        SELECT issue_id, status, assigned_to, claimed_by, created_by, updated_at
        FROM issues WHERE issue_id = %s
        """,
        (issue_id,),
    )


def still_safe_to_write(cursor, issue_id: int, source_updated_at: datetime) -> bool:
    issue = _current_issue(cursor, issue_id)
    if not issue or issue.get("updated_at") != source_updated_at:
        return False
    return issue_is_untouched(
        issue,
        _meaningful_comment_count(cursor, issue_id),
        _human_history_count(cursor, issue_id),
    )


def start_fresh_transaction(connection):
    if getattr(connection, "in_transaction", False):
        connection.commit()
    connection.start_transaction()


def _diagnosis_comment_user_id(cursor, issue: dict[str, Any]) -> int:
    configured = str(os.getenv("ISSUE_DIAGNOSIS_USER_ID") or "").strip()
    if configured.isdigit() and int(configured) > 0:
        return int(configured)
    system_user = _fetchone(
        cursor,
        """
        SELECT id
        FROM users
        WHERE LOWER(TRIM(username)) IN ('system', 'ai diagnosis worker')
        ORDER BY CASE WHEN LOWER(TRIM(username)) = 'system' THEN 0 ELSE 1 END
        LIMIT 1
        """,
    )
    if system_user and int(system_user.get("id") or 0) > 0:
        return int(system_user["id"])
    return int(issue["created_by"])


def start_manual_diagnosis(connection, issue_id: int) -> dict[str, Any]:
    """Create/replace a diagnosis run for an issue explicitly selected by the user."""
    cursor = connection.cursor(dictionary=True)
    try:
        start_fresh_transaction(connection)
        issue = _current_issue(cursor, issue_id)
        if not issue:
            raise RuntimeError(f"Issue {issue_id} does not exist")
        cursor.execute(
            """
            INSERT INTO issue_ai_diagnoses (
                issue_id, status, source_updated_at, attempt_count, started_at
            )
            VALUES (%s, 'running', %s, 1, NOW())
            ON DUPLICATE KEY UPDATE
                status = 'running',
                source_updated_at = VALUES(source_updated_at),
                model = NULL,
                diagnosis_json = NULL,
                diagnosis_text = NULL,
                error_message = NULL,
                attempt_count = attempt_count + 1,
                started_at = NOW(),
                completed_at = NULL
            """,
            (issue_id, issue["updated_at"]),
        )
        row = _fetchone(
            cursor,
            """
            SELECT id, issue_id, source_updated_at, attempt_count
            FROM issue_ai_diagnoses
            WHERE issue_id = %s
            """,
            (issue_id,),
        )
        connection.commit()
        return {"manual": True, **row}
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()


def claim_pending_diagnosis(connection) -> dict[str, Any] | None:
    cursor = connection.cursor(dictionary=True)
    try:
        connection.start_transaction()
        row = _fetchone(
            cursor,
            """
            SELECT d.id, d.issue_id, d.source_updated_at, d.attempt_count
            FROM issue_ai_diagnoses d
            WHERE d.status = 'pending'
            ORDER BY d.created_at, d.id
            LIMIT 1
            FOR UPDATE SKIP LOCKED
            """,
        )
        if not row:
            connection.commit()
            return None
        issue = _current_issue(cursor, row["issue_id"])
        if (
            not issue
            or issue.get("updated_at") != row["source_updated_at"]
            or not issue_is_untouched(
                issue,
                _meaningful_comment_count(cursor, row["issue_id"]),
                _human_history_count(cursor, row["issue_id"]),
            )
        ):
            cursor.execute(
                """
                UPDATE issue_ai_diagnoses
                SET status = 'skipped',
                    error_message = 'Issue was changed or worked on before diagnosis.',
                    completed_at = NOW()
                WHERE id = %s
                """,
                (row["id"],),
            )
            connection.commit()
            return {"skipped": True, **row}
        cursor.execute(
            """
            UPDATE issue_ai_diagnoses
            SET status = 'running',
                attempt_count = attempt_count + 1,
                started_at = NOW(),
                error_message = NULL
            WHERE id = %s
            """,
            (row["id"],),
        )
        connection.commit()
        return row
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()


def complete_diagnosis(
    connection,
    job: dict[str, Any],
    result: IssueDiagnosisResult,
    model: str = MODEL,
) -> bool:
    cursor = connection.cursor(dictionary=True)
    try:
        # Evidence SELECTs open an implicit read transaction with Connector/Python.
        # Close that snapshot before beginning the guarded write transaction.
        start_fresh_transaction(connection)
        issue = _current_issue(cursor, job["issue_id"])
        issue_unchanged = bool(
            issue and issue.get("updated_at") == job["source_updated_at"]
        )
        safe_to_write = (
            issue_unchanged
            if job.get("manual")
            else still_safe_to_write(cursor, job["issue_id"], job["source_updated_at"])
        )
        if not safe_to_write:
            cursor.execute(
                """
                UPDATE issue_ai_diagnoses
                SET status = 'skipped',
                    error_message = 'Issue changed while diagnosis was running.',
                    completed_at = NOW()
                WHERE id = %s
                """,
                (job["id"],),
            )
            connection.commit()
            return False
        payload = result.model_dump()
        text = diagnosis_as_text(result)
        timeline_comment = diagnosis_as_timeline_comment(result)
        cursor.execute(
            """
            UPDATE issue_ai_diagnoses
            SET status = 'completed',
                model = %s,
                diagnosis_json = %s,
                diagnosis_text = %s,
                error_message = NULL,
                completed_at = NOW()
            WHERE id = %s AND status = 'running'
            """,
            (model, json.dumps(payload, ensure_ascii=False), text, job["id"]),
        )
        cursor.execute(
            """
            UPDATE issues
            SET next_action = CASE
                    WHEN NULLIF(TRIM(next_action), '') IS NULL THEN %s
                    ELSE next_action
                END,
                suggested_priority = %s,
                suggestion_updated_at = NOW(),
                updated_at = NOW()
            WHERE issue_id = %s
            """,
            (result.recommended_next_action, result.suggested_priority, job["issue_id"]),
        )
        cursor.execute(
            """
            INSERT INTO issue_comments (
                issue_id, user_id, comment_text, comment_type, created_at
            )
            VALUES (%s, %s, %s, 'internal_note', NOW())
            """,
            (
                job["issue_id"],
                _diagnosis_comment_user_id(cursor, issue),
                timeline_comment,
            ),
        )
        connection.commit()
        return True
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()


def fail_diagnosis(connection, job: dict[str, Any], exc: Exception):
    cursor = connection.cursor()
    try:
        if job.get("manual"):
            cursor.execute(
                """
                UPDATE issue_ai_diagnoses
                SET status = 'failed',
                    error_message = %s,
                    completed_at = NOW()
                WHERE id = %s
                """,
                (str(exc)[:4000], job["id"]),
            )
        else:
            cursor.execute(
                """
                UPDATE issue_ai_diagnoses
                SET status = CASE WHEN attempt_count < 3 THEN 'pending' ELSE 'failed' END,
                    error_message = %s,
                    completed_at = CASE WHEN attempt_count < 3 THEN NULL ELSE NOW() END
                WHERE id = %s
                """,
                (str(exc)[:4000], job["id"]),
            )
        connection.commit()
    finally:
        cursor.close()


def process_pending(limit: int = 3) -> dict[str, int]:
    connection = mysql.connector.connect(**db_config_from_env())
    counts = {"completed": 0, "skipped": 0, "failed": 0}
    try:
        cursor = connection.cursor()
        try:
            cursor.execute(
                """
                UPDATE issue_ai_diagnoses
                SET status = 'pending',
                    error_message = 'Previous diagnosis worker stopped before completion.'
                WHERE status = 'running'
                  AND started_at < NOW() - INTERVAL 30 MINUTE
                  AND attempt_count < 3
                """
            )
            cursor.execute(
                """
                UPDATE issue_ai_diagnoses
                SET status = 'failed',
                    error_message = 'Diagnosis worker stopped repeatedly before completion.',
                    completed_at = NOW()
                WHERE status = 'running'
                  AND started_at < NOW() - INTERVAL 30 MINUTE
                  AND attempt_count >= 3
                """
            )
            connection.commit()
        finally:
            cursor.close()
        for _ in range(max(1, limit)):
            job = claim_pending_diagnosis(connection)
            if not job:
                break
            if job.get("skipped"):
                counts["skipped"] += 1
                continue
            try:
                evidence = load_issue_evidence(connection, job["issue_id"])
                evidence = collect_live_amazon_evidence(evidence)
                result = diagnose_evidence(evidence)
                if complete_diagnosis(connection, job, result):
                    counts["completed"] += 1
                else:
                    counts["skipped"] += 1
            except Exception as exc:
                LOGGER.exception("Diagnosis failed for issue %s", job["issue_id"])
                fail_diagnosis(connection, job, exc)
                counts["failed"] += 1
        return counts
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=3)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    counts = process_pending(args.limit)
    LOGGER.info("Issue diagnosis run finished: %s", counts)
    return 0 if counts["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
