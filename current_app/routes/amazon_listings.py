import json
import os
import re
import secrets
import string
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Literal
from urllib.parse import quote
import requests
from flask import Blueprint, request, jsonify, render_template, redirect, url_for, flash, current_app
from flask_login import login_required, current_user
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from openai import OpenAI, OpenAIError, RateLimitError
from pydantic import BaseModel, Field
import logging
import uuid
import db
from product_deletion import deleted_product_asins

logger = logging.getLogger(__name__)

from amazon_api import amazon_api, amazon_api_na
from listing_error_descriptions import (MAX_DESCRIPTION_LENGTH, error_description_code, read_error_descriptions,
                                        save_error_description)
from listing_review import (MARKETS as REVIEW_MARKETS, REVIEW_VIEWS, account_health_link, amazon_stock, inventory_link,
                            can_watch_listing, queue_refresh, refresh_state, relevant_listings, review_directory, review_listing,
                            review_snapshot, select_products, synced_inventory)
from listing_watchlist import add_watch, listing_key, read_watchlist, remove_watch, watch_recovery
from gpsr_spapi import (
    CONTACT_KINDS,
    automatic_contact_match,
    build_gpsr_patch_payload,
    contact_address,
    contact_id,
    current_gpsr_values,
    find_contact,
    guessed_contact_url,
    gpsr_attribute_name,
    load_contact_registry,
    load_json_exports,
    parse_compliance_exports,
    preview_is_valid,
    rank_contacts,
    save_discovered_contact,
    save_contact_identifier,
    schema_supports_gpsr_attribute,
)

amazon_bp = Blueprint("amazon", __name__)

US_MARKETPLACE_ID = "ATVPDKIKX0DER"
LISTING_PREVIEW_TOKEN_SALT = "amazon-listing-preview-v1"
LISTING_PREVIEW_MAX_AGE_SECONDS = 30 * 60
GPSR_WORK_TOKEN_SALT = "amazon-gpsr-work-v1"
GPSR_WORK_TOKEN_MAX_AGE_SECONDS = 12 * 60 * 60

NA_MARKETPLACES = {
    "ATVPDKIKX0DER",   # US
    "A2EUQ1WTGCTBG2",  # CA
    "A1AM78C64UM0Y8",  # MX
}

MARKETPLACE_DEFAULT_LOCALE = {
    "A28R8C7NBKEWEA": "en_IE",
    "A1PA6795UKMFR9": "de_DE",
    "A13V1IB3VIYZZH": "fr_FR",
    "APJ6JRA9NG5V4": "it_IT",
    "A1RKKUPIHCS9HS": "es_ES",
    "A1F83G8C2ARO7P": "en_GB",
    "A1805IZSGTT6HS": "nl_NL",
    "AMEN7PMS3EDWL": "fr_BE",
    "A1C3SOZRARQ6R3": "pl_PL",
    "A2NODRKZP88ZB9": "sv_SE",
    "ATVPDKIKX0DER": "en_US",
}

class GPSRResearchedContact(BaseModel):
    lookup_key: str
    kind: Literal["manufacturer", "responsible_person"]
    found: bool
    name_company: str = ""
    email_or_url: str = ""
    source_url: str = ""
    address_line_1: str = ""
    address_line_2: str = ""
    city: str = ""
    state_region: str = ""
    postal_code: str = ""
    country: str = ""
    confidence: float = Field(default=0, ge=0, le=1)


class GPSRContactResearchResult(BaseModel):
    contacts: list[GPSRResearchedContact]

def _marketplace_list(s: str):
    return [x.strip() for x in (s or "").split(",") if x.strip()]

def _get_amazon_api_for_marketplace(marketplace_id: str):
    return amazon_api_na if marketplace_id in NA_MARKETPLACES else amazon_api

def _default_locale_for_marketplace(marketplace_id: str) -> str:
    return MARKETPLACE_DEFAULT_LOCALE.get(marketplace_id, "en_GB")

def _marketplace_currency(marketplace_id: str) -> str:
    mapping = {
        "ATVPDKIKX0DER": "USD",   # US
        "A2NODRKZP88ZB9": "SEK",  # SE
        "A1C3SOZRARQ6R3": "PLN",  # PL
        "A1F83G8C2ARO7P": "GBP",  # UK
    }
    return mapping.get(marketplace_id, "EUR")

def _fba_fulfillment_channel_code(region: str) -> str:
    region = (region or "").strip().upper()
    mapping = {
        "EU": "AMAZON_EU",
        "NA": "AMAZON_NA",
    }
    if region not in mapping:
        raise ValueError(f"Unsupported region: {region}")
    return mapping[region]

def _download_schema(schema_url: str):
    resp = requests.get(schema_url, timeout=30)
    resp.raise_for_status()
    return resp.json()

def _collect_required(schema: dict) -> set[str]:
    required = set(schema.get("required", []))
    for block in schema.get("allOf", []):
        then_block = block.get("then") or {}
        required.update(then_block.get("required", []))
    return required

def _fetch_product_type_schema(marketplace_id: str, product_type: str, requirements: str = "LISTING"):
    api = _get_amazon_api_for_marketplace(marketplace_id)
    seller_id = api.seller_id

    definition = api.get(
        f"definitions/2020-09-01/productTypes/{product_type}",
        params={
            "marketplaceIds": [marketplace_id],
            "requirements": requirements,
            "sellerId": seller_id,
        },
    )
    logger.info(f"Fetch Product Type response: {definition}")

    schema_url = definition["schema"]["link"]["resource"]
    schema = _download_schema(schema_url)
    return definition, schema

def generate_random_sku() -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "-".join(
        "".join(secrets.choice(alphabet) for _ in range(length))
        for length in (3, 4, 3)
    )


def generate_unique_sku(sku_exists_fn) -> str:
    for _ in range(20):
        sku = generate_random_sku()
        if not sku_exists_fn(sku):
            return sku
    raise RuntimeError("Could not generate a unique SKU after many attempts")

# --------------------------------------------------
# ROUTES
# --------------------------------------------------
@amazon_bp.route("/amazon/definitions/product-type", methods=["POST"])
@login_required
def amazon_get_definitions_product_type():

    payload = request.get_json(silent=True) or request.form.to_dict(flat=True)

    product_type = (payload.get("product_type") or "").strip()
    requirements = (payload.get("requirements") or "LISTING").strip()
    region = (payload.get("region") or "eu").strip().lower()

    marketplace_ids = payload.get("marketplace_ids")

    if isinstance(marketplace_ids, str):
        marketplace_ids_list = [s.strip() for s in marketplace_ids.split(",") if s.strip()]
    elif isinstance(marketplace_ids, list):
        marketplace_ids_list = [str(x).strip() for x in marketplace_ids if str(x).strip()]
    else:
        marketplace_ids_list = []

    if not product_type:
        flash("Missing required field: product_type", "danger")
        return redirect(url_for("amazon_cases"))

    if not marketplace_ids_list:
        flash("Missing required field: marketplace_ids", "danger")
        return redirect(url_for("amazon_cases"))

    api = amazon_api_na if region in ("na", "us", "americas", "north_america", "north-america") else amazon_api

    endpoint = f"definitions/2020-09-01/productTypes/{product_type}"

    params = {
        "marketplaceIds": marketplace_ids_list,
        "requirements": requirements,
    }

    try:
        data = api.get(endpoint, params=params)
        return jsonify(data), 200

    except Exception as e:
        flash(f"Failed to fetch product type definition: {e}", "danger")
        return redirect(url_for("amazon_cases"))


@amazon_bp.route("/amazon/sku/suggest", methods=["GET"])
@login_required
def amazon_sku_suggest():
    return jsonify({"sku": generate_random_sku()})


@amazon_bp.route("/amazon/product-types/suggest", methods=["GET"])
@login_required
def amazon_product_types_suggest():

    region = (request.args.get("region") or "eu").strip().lower()
    marketplace_ids = (request.args.get("marketplace_ids") or "").strip()
    q = (request.args.get("q") or "").strip()

    if not q or not marketplace_ids:
        return jsonify({"productTypes": []})

    mkt = [x.strip() for x in marketplace_ids.split(",") if x.strip()]
    api = amazon_api_na if region in ("na", "us", "americas") else amazon_api

    result = api.get(
        "definitions/2020-09-01/productTypes",
        params={"keywords": q, "marketplaceIds": mkt},
    )

    pts = result.get("productTypes") or []

    return jsonify({
        "productTypes": [
            {"name": pt.get("name"), "displayName": pt.get("displayName")}
            for pt in pts
        ]
    })


@amazon_bp.route("/amazon/product-types/schema", methods=["GET"])
@login_required
def amazon_product_types_schema():

    region = (request.args.get("region") or "eu").strip().lower()
    marketplace_ids = (request.args.get("marketplace_ids") or "").strip()
    product_type = (request.args.get("product_type") or "").strip()
    requirements = (request.args.get("requirements") or "LISTING").strip()

    if not product_type or not marketplace_ids:
        return jsonify({"error": "product_type and marketplace_ids required"}), 400

    mkt = [x.strip() for x in marketplace_ids.split(",") if x.strip()]
    api = amazon_api_na if region in ("na", "us", "americas") else amazon_api

    try:

        definition = api.get(
            f"definitions/2020-09-01/productTypes/{product_type}",
            params={"marketplaceIds": mkt, "requirements": requirements},
        )

        schema_url = definition["schema"]["link"]["resource"]

        schema_resp = requests.get(schema_url, timeout=30)
        schema_resp.raise_for_status()

        schema = schema_resp.json()

        return jsonify({
            "productType": product_type,
            "required": schema.get("required", []),
            "properties": sorted((schema.get("properties") or {}).keys()),
        })

    except Exception as e:
        return jsonify({"error": str(e)}), 500

@amazon_bp.route("/amazon/listings", methods=["GET"])
@login_required
def amazon_listings():
    return render_template("amazon_listings.html")


def _gpsr_registry_paths() -> tuple[Path, Path]:
    seed_path = Path(current_app.root_path) / "data" / "gpsr_contact_registry.json"
    configured = str(os.getenv("GPSR_CONTACT_REGISTRY_PATH") or "").strip()
    writable_path = (
        Path(configured).expanduser()
        if configured
        else Path(current_app.instance_path) / "gpsr_contact_registry.json"
    )
    return seed_path, writable_path


def _load_gpsr_registry() -> dict:
    seed_path, writable_path = _gpsr_registry_paths()
    return load_contact_registry(seed_path, writable_path)


def _gpsr_work_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(
        current_app.secret_key,
        salt=GPSR_WORK_TOKEN_SALT,
    )


def _sign_gpsr_work_item(item: dict) -> str:
    return _gpsr_work_serializer().dumps(
        {
            "user_id": str(current_user.get_id()),
            "marketplace_id": item["marketplace_id"],
            "asin": item["asin"],
            "sku": item["sku"],
            "kind": item["kind"],
        }
    )


def _load_gpsr_work_item(token: str) -> dict:
    claims = _gpsr_work_serializer().loads(
        token,
        max_age=GPSR_WORK_TOKEN_MAX_AGE_SECONDS,
    )
    if str(claims.get("user_id")) != str(current_user.get_id()):
        raise BadSignature("GPSR work item belongs to another user")
    if claims.get("kind") not in CONTACT_KINDS:
        raise BadSignature("GPSR work item has an invalid contact kind")
    return claims


def _gpsr_product_context_by_asin(asins: list[str]) -> dict[str, dict[str, str]]:
    normalized = sorted({str(asin or "").strip().upper() for asin in asins if asin})
    if not normalized:
        return {}

    result: dict[str, dict[str, str]] = {}
    chunk_size = 400
    for offset in range(0, len(normalized), chunk_size):
        chunk = normalized[offset : offset + chunk_size]
        placeholders = ", ".join(["%s"] * len(chunk))
        rows = db.fetch_all(
            f"""
            SELECT
                UPPER(TRIM(COALESCE(ASIN, ''))) AS asin_eu,
                UPPER(TRIM(COALESCE(ASIN_US, ''))) AS asin_us,
                TRIM(COALESCE(Manufacturer, '')) AS manufacturer,
                TRIM(COALESCE(selling_party, '')) AS selling_party,
                TRIM(COALESCE(Barcode, '')) AS barcode,
                TRIM(COALESCE(Country, '')) AS origin_country,
                TRIM(COALESCE(Modelnumber, '')) AS model_number,
                TRIM(COALESCE(ProductTitle, '')) AS database_product_title
            FROM active_products AS ProductInfo
            WHERE UPPER(TRIM(COALESCE(ASIN, ''))) IN ({placeholders})
               OR UPPER(TRIM(COALESCE(ASIN_US, ''))) IN ({placeholders})
            ORDER BY idProductInfo
            """,
            tuple(chunk + chunk),
        )
        requested = set(chunk)
        for row in rows:
            context = {
                field: str(row.get(field) or "").strip()
                for field in (
                    "manufacturer",
                    "selling_party",
                    "barcode",
                    "origin_country",
                    "model_number",
                    "database_product_title",
                )
                if str(row.get(field) or "").strip()
            }
            for field in ("asin_eu", "asin_us"):
                asin = str(row.get(field) or "").strip().upper()
                if asin not in requested:
                    continue
                existing = result.setdefault(asin, {})
                for key, value in context.items():
                    existing.setdefault(key, value)
        catalog_rows = db.fetch_all(
            f"""
            SELECT
                UPPER(TRIM(asin)) AS asin,
                TRIM(COALESCE(brand, '')) AS catalog_brand,
                TRIM(COALESCE(item_name, '')) AS catalog_item_name,
                TRIM(COALESCE(browse_node_name, '')) AS catalog_category
            FROM catalog
            WHERE UPPER(TRIM(asin)) IN ({placeholders})
            ORDER BY last_refreshed DESC
            """,
            tuple(chunk),
        )
        for row in catalog_rows:
            asin = str(row.get("asin") or "").strip().upper()
            if asin not in requested:
                continue
            existing = result.setdefault(asin, {})
            for field in (
                "catalog_brand",
                "catalog_item_name",
                "catalog_category",
            ):
                value = str(row.get(field) or "").strip()
                if value:
                    existing.setdefault(field, value)
    return result


def _gpsr_manufacturers_by_asin(asins: list[str]) -> dict[str, str]:
    return {
        asin: context.get("manufacturer", "")
        for asin, context in _gpsr_product_context_by_asin(asins).items()
        if context.get("manufacturer")
    }


def _gpsr_contact_view(kind: str, contact: dict) -> dict:
    return {
        "contact_id": contact_id(kind, contact),
        "name_company": str(
            contact.get("name_company") or contact.get("name") or ""
        ).strip(),
        "address": contact_address(contact),
        "email_or_url": str(contact.get("email_or_url") or "").strip(),
    }


def _gpsr_shared_contact_views(registry: dict) -> list[dict]:
    contacts: list[dict] = []
    seen: set[str] = set()
    for registry_kind in CONTACT_KINDS:
        for contact in registry.get(registry_kind) or []:
            view = _gpsr_contact_view(registry_kind, contact)
            if view["contact_id"] in seen:
                continue
            seen.add(view["contact_id"])
            contacts.append(view)
    contacts.sort(key=lambda contact: contact["name_company"].casefold())
    return contacts


def _gpsr_ai_research_contacts(requests_to_research: list[dict]) -> tuple[dict[str, dict], str]:
    if not requests_to_research:
        return {}, ""

    api_key = str(os.getenv("OPENAI_API_KEY") or "").strip()
    if not api_key:
        return {}, "AI contact lookup skipped because OPENAI_API_KEY is not configured."

    prompt = f"""
Research the factual GPSR contact requested in every input row.

Rules:
- Return exactly one terse structured result for every lookup_key.
- Use every supplied product clue to disambiguate the company: manufacturer, selling party, titles, ASIN, SKU, barcode, model number, origin country, marketplace, and policy.
- Search thoroughly, using this fallback order:
  1. An explicitly documented EU Responsible Person.
  2. A verified EU branch, importer, authorised representative, or distributor for the manufacturer/product.
  3. The manufacturer's official published email or contact/support page.
  4. The manufacturer's verified official website homepage.
- Manufacturer and Responsible Person requirements share one internal contact pool, so return the best verified contact from that ladder for either kind.
- Prefer official company, product, government, or regulatory sources.
- Never invent, infer, transform, or guess an email address, company, relationship, country, or street address.
- email_or_url must be the exact published email or an http(s) URL suitable as Amazon's saved-contact identifier.
- source_url must be the public webpage that establishes the entity or contact.
- If only an official homepage is verifiable, use that homepage for both email_or_url and source_url.
- Set found=false only when no official web presence or other reliable public contact can be verified after trying the supplied identifiers.
- Include address fields only when explicitly published by the source. Do not add commentary.

Input:
{json.dumps(requests_to_research, ensure_ascii=False)}
""".strip()

    try:
        response = OpenAI(api_key=api_key).responses.parse(
            model=str(os.getenv("GPSR_AI_CONTACT_MODEL") or "gpt-5.4-nano").strip(),
            reasoning={"effort": "none"},
            tools=[{"type": "web_search", "search_context_size": "low"}],
            input=prompt,
            text_format=GPSRContactResearchResult,
            store=False,
        )
        parsed = response.output_parsed
        if parsed is None:
            return {}, "AI contact lookup returned no structured result."

        requested = {
            str(item["lookup_key"]): str(item["kind"])
            for item in requests_to_research
        }
        accepted: dict[str, dict] = {}
        for result in parsed.contacts:
            candidate = result.model_dump()
            lookup_key = str(candidate.get("lookup_key") or "")
            if (
                lookup_key not in requested
                or candidate.get("kind") != requested[lookup_key]
                or not candidate.get("found")
            ):
                continue
            accepted[lookup_key] = candidate
        logger.info(
            "GPSR AI contact research requested=%s returned=%s accepted=%s",
            len(requests_to_research),
            len(parsed.contacts),
            len(accepted),
        )
        return accepted, ""
    except RateLimitError:
        logger.exception("OpenAI quota/rate error during GPSR contact research")
        return {}, "AI contact lookup skipped because the OpenAI quota is unavailable."
    except OpenAIError as exc:
        logger.exception("OpenAI error during GPSR contact research")
        return {}, f"AI contact lookup failed: {exc}"
    except Exception as exc:
        logger.exception("GPSR contact research failed")
        return {}, f"AI contact lookup failed: {exc}"


def listing_review_time(value):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.fromisoformat(value).astimezone(ZoneInfo('Europe/Amsterdam')).strftime('%d %b %Y, %H:%M')


def listing_review_return(**destination):
    filters = {key: request.args[key] for key in ('view', 'sort', 'q', 'page') if key in request.args}
    filters['market'] = request.args.getlist('market')
    return redirect(url_for('amazon.amazon_gpsr', **filters, **destination), code=303)


@amazon_bp.app_template_global()
def listing_watchlist_ready_count():
    try:
        return sum(bool(watch_recovery(entry)) for entry in read_watchlist(review_directory()))
    except Exception:
        logger.debug('Could not load the watchlist count for the navigation menu', exc_info=True)
        return None


@amazon_bp.route("/amazon/gpsr", methods=["GET"])
@login_required
def amazon_gpsr():
    markets = set(request.args.getlist('market'))
    view = request.args.get('view', 'issues')
    sort = request.args.get('sort', 'local_desc')
    query = request.args.get('q', '').strip()[:160]
    filters = {'market': [market for market in REVIEW_MARKETS if market in markets],
               'view': view if view in REVIEW_VIEWS else 'issues',
               'sort': sort if sort in ('local_desc', 'local_asc', 'amazon_desc', 'amazon_asc', 'name') else 'local_desc',
               'q': query}
    snapshot, captured = None, None
    try:
        directory = review_directory()
        state = refresh_state(directory)
        snapshot = review_snapshot(directory)
        if snapshot:
            captured = listing_review_time(snapshot['capturedAt'])
    except Exception:
        logger.exception('Could not read listing review data')
        state = {'status': 'failed', 'message': 'Listing review data is unavailable. Try refreshing.'}
    try:
        watches = read_watchlist(review_directory())
    except Exception:
        logger.exception('Could not read listing watchlist')
        flash('The listing watchlist is unavailable.', 'listing-watch-error')
        watches = []
    try:
        descriptions = read_error_descriptions(review_directory())
    except Exception:
        logger.exception('Could not read listing error descriptions')
        flash('Shared error descriptions are unavailable.', 'listing-description-error')
        descriptions = {}
    checked_markets = snapshot.get('checkedMarkets', ()) if snapshot and snapshot.get('conditionsChecked') else ()
    unchecked_markets = [REVIEW_MARKETS[market][0] for market in filters['market'] if market not in checked_markets]
    deleted_asins = deleted_product_asins(db.fetch_all)
    snapshot_products = []
    for product in (snapshot or {}).get('products', []):
        listings = [row for row in product['listings'] if row['asin'].upper() not in deleted_asins]
        if listings:
            snapshot_products.append({**product, 'listings': listings})
    products = select_products(snapshot_products, filters['market'], filters['view'],
                               query.casefold(), filters['sort'],
                               inventory=synced_inventory(filters['market']) if snapshot else {},
                               watched={listing_key(entry) for entry in watches}, checked_markets=checked_markets)
    page_size = 25
    page_count = max(1, (len(products) + page_size - 1) // page_size)
    page = min(page_count, max(1, request.args.get('page', 1, type=int)))
    return render_template('amazon_listing_review.html', markets=REVIEW_MARKETS, views=REVIEW_VIEWS, filters=filters, state=state,
                           captured=captured, snapshot=snapshot, products=products[(page-1)*page_size:page*page_size],
                           total=len(products), page=page, page_count=page_count, inventory_link=inventory_link,
                           account_health_link=account_health_link, amazon_stock=amazon_stock,
                           watch_ready=sum(bool(watch_recovery(entry)) for entry in watches),
                           unchecked_markets=unchecked_markets,
                           descriptions=descriptions, error_description_code=error_description_code,
                           max_description_length=MAX_DESCRIPTION_LENGTH,
                           open_product=request.args.get('open_product', type=int))


@amazon_bp.post('/amazon/gpsr/error-description')
@login_required
def amazon_listing_error_description():
    remove = request.form.get('action') == 'remove'
    description = None if remove else request.form.get('description', '')
    try:
        save_error_description(review_directory(), request.form.get('code'), description)
    except ValueError as exc:
        flash(str(exc), 'listing-description-error')
    except Exception:
        logger.exception('Could not save listing error description')
        flash('Could not save the error description. Try again.', 'listing-description-error')
    else:
        flash('Shared error description removed.' if remove else 'Shared error description saved.',
              'listing-description-success')
    product = request.form.get('product_number', type=int)
    if product and product > 0:
        return listing_review_return(open_product=product, _anchor=f'listing-product-{product}')
    return listing_review_return()


@amazon_bp.get('/amazon/gpsr/watchlist')
@login_required
def amazon_listing_watchlist():
    try:
        entries = read_watchlist(review_directory())
    except Exception:
        logger.exception('Could not read listing watchlist')
        flash('The listing watchlist is unavailable.', 'listing-watch-error')
        entries = []
    watches = [{**entry, 'recovery': watch_recovery(entry)} for entry in reversed(entries)]
    watches.sort(key=lambda entry: not entry['recovery'])
    return render_template('amazon_listing_watchlist.html', watches=watches, markets=REVIEW_MARKETS,
                           inventory_link=inventory_link, listing_review_time=listing_review_time,
                           watch_ready=sum(bool(entry['recovery']) for entry in watches))


@amazon_bp.post('/amazon/gpsr/watchlist/add')
@login_required
def amazon_listing_watch_add():
    market, sku, asin = (request.form.get(field, '') for field in ('market', 'sku', 'asin'))
    try:
        directory = review_directory()
        snapshot = review_snapshot(directory) or {}
        match = next(((row, product['title']) for product in snapshot.get('products', [])
                      for row in relevant_listings(product['listings']) if listing_key(row) == (market, sku, asin)), None)
        if match and can_watch_listing(review_listing(match[0], synced_inventory(market))):
            add_watch(directory, *match)
            flash('Listing moved to the watchlist.', 'listing-watch-success')
        else:
            flash('This listing no longer needs a watch. Reload the page for its latest status.', 'listing-watch-error')
    except Exception:
        logger.exception('Could not add listing watch')
        flash('Could not add the listing to the watchlist. Try again.', 'listing-watch-error')
    return listing_review_return()


@amazon_bp.post('/amazon/gpsr/watchlist/remove')
@login_required
def amazon_listing_watch_remove():
    try:
        remove_watch(review_directory(), request.form.get('watch_id', ''))
    except Exception:
        logger.exception('Could not remove listing watch')
        flash('Could not remove the listing from the watchlist. Try again.', 'listing-watch-error')
    return redirect(url_for('amazon.amazon_listing_watchlist'), code=303)


@amazon_bp.post('/amazon/gpsr/refresh')
@login_required
def amazon_listing_review_refresh():
    try:
        queue_refresh(review_directory())
    except (OSError, ValueError):
        logger.exception('Could not queue listing review refresh')
        flash('Could not queue the listing review. Try again.', 'danger')
    return listing_review_return()


@amazon_bp.get('/amazon/gpsr/refresh-status')
@login_required
def amazon_listing_review_status():
    try:
        response = jsonify(refresh_state(review_directory()))
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception:
        logger.exception('Could not read listing review refresh status')
        return jsonify({'error': 'Refresh status is unavailable.'}), 503


@amazon_bp.get('/amazon/gpsr/contacts')
@login_required
def amazon_gpsr_contacts():
    registry = _load_gpsr_registry()
    counts = {
        kind: {
            "contacts": len(registry.get(kind) or []),
            "with_identifier": sum(
                bool(str(contact.get("email_or_url") or "").strip())
                for contact in registry.get(kind) or []
            ),
        }
        for kind in CONTACT_KINDS
    }
    return render_template("amazon_gpsr.html", registry_counts=counts)


@amazon_bp.route("/amazon/gpsr/plan", methods=["POST"])
@login_required
def amazon_gpsr_plan():
    uploaded = [file for file in request.files.getlist("files") if file.filename]
    if not uploaded:
        return jsonify({"error": "Select at least one policy compliance JSON file."}), 400

    try:
        work_items = parse_compliance_exports(load_json_exports(uploaded))
        registry = _load_gpsr_registry()
        product_contexts = _gpsr_product_context_by_asin(
            [item["asin"] for item in work_items]
        )
    except (FileNotFoundError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        logger.exception("Failed to build GPSR remediation plan")
        return jsonify({"error": str(exc)}), 500

    candidates = []
    research_requests: dict[str, dict] = {}
    for item in work_items:
        product_context = product_contexts.get(item["asin"], {})
        manufacturer = str(
            product_context.get("manufacturer")
            or product_context.get("catalog_brand")
            or product_context.get("selling_party")
            or ""
        ).strip()
        ranked = rank_contacts(registry, item["kind"], manufacturer)
        automatic = automatic_contact_match(ranked)
        lookup_identity = manufacturer.casefold() or item["asin"].casefold()
        lookup_key = f"{item['kind']}|{lookup_identity}"
        if not automatic or not automatic["email_or_url"]:
            research_requests.setdefault(
                lookup_key,
                {
                    "lookup_key": lookup_key,
                    "kind": item["kind"],
                    "manufacturer": manufacturer,
                    "asin": item["asin"],
                    "sku": item["sku"],
                    "product_title": item["product_title"],
                    "marketplace_country": item["country"],
                    "marketplace_id": item["marketplace_id"],
                    "policy": item["policy"],
                    "database_context": product_context,
                },
            )
        candidates.append((item, manufacturer, ranked, automatic, lookup_key))

    researched, ai_warning = _gpsr_ai_research_contacts(
        list(research_requests.values())
    )
    for request_item in research_requests.values():
        lookup_key = request_item["lookup_key"]
        manufacturer = str(request_item.get("manufacturer") or "").strip()
        if lookup_key in researched or not manufacturer:
            continue
        url = guessed_contact_url(manufacturer)
        researched[lookup_key] = {
            "lookup_key": lookup_key,
            "kind": request_item["kind"],
            "found": True,
            "name_company": manufacturer,
            "email_or_url": url,
            "source_url": url,
            "confidence": 0,
            "discovery_method": "guessed_domain",
        }
    ai_contacts: dict[str, dict] = {}
    _, writable_path = _gpsr_registry_paths()
    for lookup_key, candidate in researched.items():
        try:
            saved = save_discovered_contact(
                registry,
                writable_path,
                str(candidate["kind"]),
                candidate,
            )
            ai_contacts[lookup_key] = {
                **_gpsr_contact_view(str(candidate["kind"]), saved),
                "source_url": str(candidate.get("source_url") or "").strip(),
                "confidence": float(candidate.get("confidence") or 0),
                "discovery_method": str(
                    candidate.get("discovery_method") or "ai_web_researched"
                ),
            }
        except (KeyError, ValueError) as exc:
            logger.warning(
                "Rejected AI GPSR contact lookup_key=%s: %s",
                lookup_key,
                exc,
            )

    shared_contacts = _gpsr_shared_contact_views(registry)
    contacts = {
        kind: shared_contacts
        for kind in CONTACT_KINDS
    }
    planned = []
    for item, manufacturer, ranked, automatic, lookup_key in candidates:
        ai_contact = ai_contacts.get(lookup_key)
        selected = ai_contact or automatic
        ai_filled = bool(ai_contact)
        planned.append(
            {
                **item,
                "manufacturer": manufacturer,
                "work_token": _sign_gpsr_work_item(item),
                "suggested_contact_id": (
                    selected["contact_id"] if selected else ""
                ),
                "identifier": (
                    str(selected.get("email_or_url") or "").strip()
                    if selected
                    else ""
                ),
                "suggested_score": (
                    selected.get("score", selected.get("confidence", 0))
                    if selected
                    else 0
                ),
                "suggestions": ranked,
                "ai_filled": ai_filled,
                "guessed_domain": bool(
                    ai_contact
                    and ai_contact.get("discovery_method") == "guessed_domain"
                ),
                "ai_source_url": (
                    str(ai_contact.get("source_url") or "") if ai_filled else ""
                ),
                "statusDetail": (
                    f"Guessed fallback: {ai_contact['source_url']}"
                    if ai_contact
                    and ai_contact.get("discovery_method") == "guessed_domain"
                    else f"AI-researched from {ai_contact['source_url']}"
                    if ai_contact
                    else ""
                ),
                "state": (
                    "identifier_required"
                    if selected and not selected["email_or_url"]
                    else "ready"
                    if selected
                    else "manufacturer_missing"
                    if not manufacturer
                    else "contact_review_required"
                ),
            }
        )

    return jsonify(
        {
            "items": planned,
            "contacts": contacts,
            "counts": {
                "total": len(planned),
                "manufacturer": sum(
                    item["kind"] == "manufacturer" for item in planned
                ),
                "responsible_person": sum(
                    item["kind"] == "responsible_person" for item in planned
                ),
                "manufacturer_missing": sum(
                    not item["manufacturer"] for item in planned
                ),
                "contact_review_required": sum(
                    bool(item["manufacturer"])
                    and not item["suggested_contact_id"]
                    for item in planned
                ),
                "identifier_required": sum(
                    item["state"] == "identifier_required" for item in planned
                ),
                "ai_filled": sum(
                    bool(item.get("ai_filled")) for item in planned
                ),
                "ai_checked": len(research_requests),
                "guessed_domains": sum(
                    contact.get("discovery_method") == "guessed_domain"
                    for contact in ai_contacts.values()
                ),
                "ai_verified_contacts": sum(
                    contact.get("discovery_method") != "guessed_domain"
                    for contact in ai_contacts.values()
                ),
                "ready": sum(item["state"] == "ready" for item in planned),
            },
            "ai_warning": ai_warning,
        }
    )


def _gpsr_product_type(listing: dict, marketplace_id: str) -> str:
    summaries = listing.get("summaries") or []
    for summary in summaries:
        if summary.get("marketplaceId") in (None, marketplace_id):
            product_type = str(summary.get("productType") or "").strip()
            if product_type:
                return product_type
    return ""


def _gpsr_execute(
    claims: dict,
    selected_contact_id: str,
    identifier: str,
    submit: bool,
) -> dict:
    marketplace_id = str(claims["marketplace_id"]).strip()
    sku = str(claims["sku"]).strip()
    kind = str(claims["kind"]).strip()

    seed_path, writable_path = _gpsr_registry_paths()
    registry = load_contact_registry(seed_path, writable_path)
    contact = find_contact(registry, kind, selected_contact_id)
    if contact is None:
        raise ValueError("Select a valid GPSR contact.")
    selected = save_contact_identifier(
        registry,
        writable_path,
        kind,
        selected_contact_id,
        identifier,
    )
    identifier = str(selected["email_or_url"]).strip()

    api = _get_amazon_api_for_marketplace(marketplace_id)
    seller_id = str(api.seller_id or "").strip()
    if not seller_id:
        raise RuntimeError("Amazon seller ID is not configured.")

    encoded_sku = quote(sku, safe="")
    endpoint = f"listings/2021-08-01/items/{seller_id}/{encoded_sku}"
    listing = api.get(
        endpoint,
        params={
            "marketplaceIds": marketplace_id,
            "includedData": "summaries,attributes,issues",
            "issueLocale": "en_GB",
        },
    )
    product_type = _gpsr_product_type(listing, marketplace_id)
    if not product_type:
        raise RuntimeError("Amazon did not return this listing's product type.")

    existing = current_gpsr_values(listing.get("attributes") or {}, kind)
    if existing:
        return {
            "success": True,
            "status": "already_present",
            "product_type": product_type,
            "attribute": gpsr_attribute_name(kind),
            "current_value": existing,
        }

    definition, schema = _fetch_product_type_schema(
        marketplace_id,
        product_type,
        requirements="LISTING",
    )
    supported, reason = schema_supports_gpsr_attribute(schema, kind)
    if not supported:
        return {
            "success": False,
            "status": "unsupported",
            "product_type": product_type,
            "attribute": gpsr_attribute_name(kind),
            "error": reason,
        }

    payload = build_gpsr_patch_payload(
        product_type,
        kind,
        identifier,
        marketplace_id,
    )
    preview = api.patch(
        endpoint,
        params={
            "marketplaceIds": [marketplace_id],
            "mode": "VALIDATION_PREVIEW",
            "issueLocale": "en_GB",
        },
        json_data=payload,
    )
    if not preview_is_valid(preview):
        return {
            "success": False,
            "status": "invalid",
            "product_type": product_type,
            "attribute": gpsr_attribute_name(kind),
            "preview": preview,
        }
    if not submit:
        return {
            "success": True,
            "status": "valid",
            "product_type": product_type,
            "attribute": gpsr_attribute_name(kind),
            "preview": preview,
        }

    response = api.patch(
        endpoint,
        params={
            "marketplaceIds": [marketplace_id],
            "issueLocale": "en_GB",
        },
        json_data=payload,
    )
    accepted = str(response.get("status") or "").upper() == "ACCEPTED"
    return {
        "success": accepted,
        "status": "submitted" if accepted else "rejected",
        "product_type": product_type,
        "attribute": gpsr_attribute_name(kind),
        "preview": preview,
        "amazon_response": response,
    }


@amazon_bp.route("/amazon/gpsr/validate-item", methods=["POST"])
@login_required
def amazon_gpsr_validate_item():
    data = request.get_json(silent=True) or {}
    try:
        claims = _load_gpsr_work_item(str(data.get("work_token") or ""))
        result = _gpsr_execute(
            claims,
            str(data.get("contact_id") or "").strip(),
            str(data.get("identifier") or "").strip(),
            submit=False,
        )
        return jsonify(result), 200 if result.get("success") else 409
    except SignatureExpired:
        return jsonify({"error": "The GPSR plan expired. Upload the exports again."}), 409
    except BadSignature:
        return jsonify({"error": "The GPSR work item is invalid or was altered."}), 400
    except (KeyError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        logger.exception("GPSR validation failed")
        return jsonify({"error": str(exc)}), 500


@amazon_bp.route("/amazon/gpsr/submit-item", methods=["POST"])
@login_required
def amazon_gpsr_submit_item():
    data = request.get_json(silent=True) or {}
    if data.get("confirmed") is not True:
        return jsonify({"error": "Explicit GPSR submission confirmation is required."}), 400
    try:
        claims = _load_gpsr_work_item(str(data.get("work_token") or ""))
        logger.info(
            "GPSR patch requested marketplace=%s sku=%s kind=%s user=%s",
            claims.get("marketplace_id"),
            claims.get("sku"),
            claims.get("kind"),
            current_user.get_id(),
        )
        result = _gpsr_execute(
            claims,
            str(data.get("contact_id") or "").strip(),
            str(data.get("identifier") or "").strip(),
            submit=True,
        )
        return jsonify(result), 200 if result.get("success") else 409
    except SignatureExpired:
        return jsonify({"error": "The GPSR plan expired. Upload the exports again."}), 409
    except BadSignature:
        return jsonify({"error": "The GPSR work item is invalid or was altered."}), 400
    except (KeyError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        logger.exception("GPSR submission failed")
        return jsonify({"error": str(exc)}), 500


def _safe_search_catalog(params, source, marketplace_id):
    try:
        api = _get_amazon_api_for_marketplace(marketplace_id)

        response = api.get("catalog/2022-04-01/items", params)
        logger.info(response)
        items = response.get("items", []) if isinstance(response, dict) else []

        return {
            "source": source,
            "ok": True,
            "items": items,
            "raw_count": len(items),
        }

    except Exception as e:
        logger.warning(
            "Catalog search failed for source=%s: %s", source, str(e)
        )

        return {
            "source": source,
            "ok": False,
            "items": [],
            "error": str(e),
        }


def _normalize_identifier(value: str) -> str:
    return re.sub(r"[\s\-]", "", value or "").strip()


def _looks_like_asin(value: str) -> bool:
    value = (value or "").strip().upper()
    return bool(re.fullmatch(r"[A-Z0-9]{10}", value))


def _looks_like_ean(value: str) -> bool:
    value = _normalize_identifier(value)
    return value.isdigit() and len(value) in (8, 12, 13, 14)


def _dedupe_items(results: list[dict]) -> list[dict]:
    merged = {}

    for result in results:
        source = result["source"]

        for item in result.get("items", []):
            asin = item.get("asin")
            if not asin:
                continue

            if asin not in merged:
                merged[asin] = item.copy()
                merged[asin]["match_sources"] = [source]
            else:
                existing_sources = merged[asin].setdefault("match_sources", [])
                if source not in existing_sources:
                    existing_sources.append(source)

                if not merged[asin].get("summaries") and item.get("summaries"):
                    merged[asin]["summaries"] = item["summaries"]
                if not merged[asin].get("images") and item.get("images"):
                    merged[asin]["images"] = item["images"]
                if not merged[asin].get("salesRanks") and item.get("salesRanks"):
                    merged[asin]["salesRanks"] = item["salesRanks"]

    def sort_key(x: dict):
        sources = x.get("match_sources", [])
        summary = (x.get("summaries") or [{}])[0]
        title = (summary.get("itemName") or "").lower()

        exact_priority = 0
        if "asin" in sources:
            exact_priority = 3
        elif "ean" in sources:
            exact_priority = 2
        elif "keywords" in sources:
            exact_priority = 1

        return (-exact_priority, title)

    return sorted(merged.values(), key=sort_key)


def extract_main_image(item):
    image_groups = item.get("images") or []

    main_images = []
    fallback_images = []

    for group in image_groups:
        for img in group.get("images", []):
            link = img.get("link")
            if not link:
                continue

            if img.get("variant") == "MAIN":
                main_images.append(img)
            else:
                fallback_images.append(img)

    if main_images:
        # Prefer a non-thumbnail MAIN image
        best_main = max(main_images, key=lambda x: (x.get("width") or 0) * (x.get("height") or 0))
        return best_main.get("link")

    if fallback_images:
        best_fallback = max(fallback_images, key=lambda x: (x.get("width") or 0) * (x.get("height") or 0))
        return best_fallback.get("link")

    return None


def _first_catalog_attribute_value(attributes: dict, name: str):
    rows = attributes.get(name) or []
    if not isinstance(rows, list):
        return None

    for row in rows:
        if isinstance(row, dict) and not _is_blank(row.get("value")):
            return row.get("value")
        if not isinstance(row, dict) and not _is_blank(row):
            return row
    return None


def _catalog_attribute_rows(attributes: dict, name: str) -> list[dict]:
    rows = attributes.get(name) or []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _catalog_text_values(attributes: dict, name: str) -> list[str]:
    return [
        str(row["value"]).strip()
        for row in _catalog_attribute_rows(attributes, name)
        if not _is_blank(row.get("value"))
    ]


def _catalog_identifiers_by_type(catalog_item: dict) -> dict:
    identifiers = {}
    for group in catalog_item.get("identifiers") or []:
        for row in group.get("identifiers") or []:
            identifier_type = str(row.get("identifierType") or "").strip().upper()
            identifier = str(row.get("identifier") or "").strip()
            if identifier_type and identifier and identifier_type not in identifiers:
                identifiers[identifier_type] = identifier
    return identifiers


def _normalize_catalog_source(catalog_item: dict) -> dict:
    summaries = catalog_item.get("summaries") or []
    summary = summaries[0] if summaries else {}
    attributes = catalog_item.get("attributes") or {}
    product_types = catalog_item.get("productTypes") or []
    identifiers = _catalog_identifiers_by_type(catalog_item)

    item_name = (
        summary.get("itemName")
        or _first_catalog_attribute_value(attributes, "item_name")
        or ""
    )
    brand = (
        summary.get("brandName")
        or summary.get("brand")
        or _first_catalog_attribute_value(attributes, "brand")
        or ""
    )
    manufacturer = (
        summary.get("manufacturer")
        or _first_catalog_attribute_value(attributes, "manufacturer")
        or ""
    )

    external_id_type = ""
    external_id = ""
    for candidate in ("UPC", "EAN", "GTIN"):
        if identifiers.get(candidate):
            external_id_type = candidate.lower()
            external_id = identifiers[candidate]
            break

    image = extract_main_image(catalog_item)
    reusable_values = {}

    batteries_required = _first_catalog_attribute_value(attributes, "batteries_required")
    if batteries_required is not None:
        reusable_values["batteries_required"] = bool(batteries_required)

    dg_regulation = _first_catalog_attribute_value(
        attributes, "supplier_declared_dg_hz_regulation"
    )
    if dg_regulation:
        reusable_values["supplier_declared_dg_hz_regulation"] = dg_regulation

    package_weight_rows = _catalog_attribute_rows(attributes, "item_package_weight")
    if package_weight_rows:
        row = package_weight_rows[0]
        if not _is_blank(row.get("value")) and row.get("unit"):
            reusable_values["item_package_weight"] = {
                "value": row["value"],
                "unit": row["unit"],
            }

    package_dimension_rows = _catalog_attribute_rows(
        attributes, "item_package_dimensions"
    )
    if package_dimension_rows:
        row = package_dimension_rows[0]
        length = row.get("length") or {}
        width = row.get("width") or {}
        height = row.get("height") or {}
        unit = length.get("unit") or width.get("unit") or height.get("unit")
        if (
            not _is_blank(length.get("value"))
            and not _is_blank(width.get("value"))
            and not _is_blank(height.get("value"))
            and unit
        ):
            reusable_values["item_package_dimensions"] = {
                "length": length["value"],
                "width": width["value"],
                "height": height["value"],
                "unit": unit,
            }

    part_number = _first_catalog_attribute_value(attributes, "part_number")
    if part_number:
        reusable_values["part_number"] = str(part_number)

    for attr_name in (
        "country_of_origin",
        "material",
        "model_number",
        "manufacturer_minimum_age",
        "manufacturer_maximum_age",
        "unit_count",
        "is_assembly_required",
        "safety_warning",
        "language",
        "eu_toys_safety_directive_language",
        "eu_toys_safety_directive_warning",
        "eu_toys_safety_directive_age_warning",
        "warranty_description",
        "included_components",
    ):
        value = _first_catalog_attribute_value(attributes, attr_name)
        if value is not None:
            reusable_values[attr_name] = value

    item_dimension_rows = _catalog_attribute_rows(
        attributes, "item_length_width_height"
    )
    if item_dimension_rows:
        row = item_dimension_rows[0]
        length = row.get("length") or {}
        width = row.get("width") or {}
        height = row.get("height") or {}
        unit = length.get("unit") or width.get("unit") or height.get("unit")
        if (
            not _is_blank(length.get("value"))
            and not _is_blank(width.get("value"))
            and not _is_blank(height.get("value"))
            and unit
        ):
            reusable_values["item_length_width_height"] = {
                "length": length["value"],
                "width": width["value"],
                "height": height["value"],
                "unit": unit,
            }

    source_bullets = _catalog_text_values(attributes, "bullet_point")
    source_descriptions = _catalog_text_values(attributes, "product_description")
    source_list_prices = _catalog_attribute_rows(attributes, "list_price")

    return {
        "asin": str(catalog_item.get("asin") or "").strip(),
        "item_name": item_name,
        "brand": brand,
        "manufacturer": manufacturer,
        "external_id": external_id,
        "external_id_type": external_id_type,
        "product_type": (
            str(product_types[0].get("productType") or "").strip()
            if product_types else ""
        ),
        "image": image,
        "identifiers": identifiers,
        "reusable_values": reusable_values,
        "source_content": {
            "bullet_point": source_bullets,
            "product_description": source_descriptions[0] if source_descriptions else "",
        },
        "source_list_price": source_list_prices[0] if source_list_prices else None,
    }


@amazon_bp.route("/amazon/import-us-catalog-product", methods=["POST"])
@login_required
def amazon_import_us_catalog_product():
    data = request.get_json(silent=True) or {}
    asin = (data.get("asin") or "").strip().upper()

    if not _looks_like_asin(asin):
        return jsonify({"error": "Enter a valid 10-character US ASIN."}), 400

    try:
        catalog_item = amazon_api_na.get(
            f"catalog/2022-04-01/items/{asin}",
            params={
                "marketplaceIds": [US_MARKETPLACE_ID],
                "includedData": (
                    "attributes,classifications,dimensions,identifiers,"
                    "images,productTypes,summaries"
                ),
            },
        )
        source = _normalize_catalog_source(catalog_item)
        if not source.get("asin"):
            source["asin"] = asin
        return jsonify({"success": True, "source": source})
    except Exception as e:
        logger.exception("Failed to import US catalog product asin=%s", asin)
        return jsonify({"success": False, "error": str(e)}), 500


@amazon_bp.route("/amazon/localize-listing-content", methods=["POST"])
@login_required
def amazon_localize_listing_content():
    data = request.get_json(silent=True) or {}
    marketplace_id = (data.get("marketplace_id") or "").strip()
    source = data.get("source") or {}

    target_language = MARKETPLACE_CONTENT_LANGUAGE.get(marketplace_id)
    if not target_language:
        return jsonify({"error": "Unsupported target marketplace."}), 400

    item_name = str(source.get("item_name") or "").strip()
    brand = str(source.get("brand") or "").strip()
    source_content = source.get("source_content") or {}
    bullets = source_content.get("bullet_point") or []
    description = str(source_content.get("product_description") or "").strip()

    if not item_name or not bullets or not description:
        return jsonify({
            "error": "The US catalog source has insufficient title, bullet, or description content.",
        }), 400

    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return jsonify({"error": "OPENAI_API_KEY is not configured."}), 503

    source_payload = {
        "item_name": item_name,
        "brand": brand,
        "bullet_point": bullets,
        "product_description": description,
    }
    prompt = f"""
Create marketplace-ready Amazon listing copy in {target_language} from the source JSON below.

Rules:
- Preserve every factual claim and do not add features, contents, materials, dimensions, ages, safety claims, compatibility, certifications, or warranties.
- Preserve brand names, product names, trademarks, codes, and the distinction between a physical plush and its included mystery DLC code.
- Localize naturally for the target marketplace instead of translating word-for-word.
- Keep the title under 200 characters and avoid promotional claims, repeated words, decorative symbols, and all-caps phrases.
- Return the same number of bullet points as the source. Start each bullet directly with its sentence; never include label prefixes such as "MYSTERY PLUSH:" or "COLLECT THEM ALL:".
- Produce plain text only inside the structured fields.

Source JSON:
{json.dumps(source_payload, ensure_ascii=False)}
""".strip()

    try:
        client = OpenAI(api_key=api_key)
        response = client.responses.parse(
            model="gpt-5.4-mini",
            input=prompt,
            text_format=LocalizedListingContent,
        )
        localized = response.output_parsed
        if localized is None:
            raise ValueError("OpenAI returned no structured listing content")
        content = localized.model_dump()
        content["bullet_point"] = [
            _strip_shouty_bullet_prefix(value)
            for value in content.get("bullet_point") or []
        ]
        return jsonify({
            "success": True,
            "target_language": target_language,
            "content": content,
        })
    except RateLimitError:
        logger.exception("OpenAI quota or rate limit while localizing listing content")
        return jsonify({
            "success": False,
            "error": "OpenAI API quota is unavailable. Check billing and project limits.",
        }), 503
    except OpenAIError as e:
        logger.exception("OpenAI API error while localizing listing content")
        return jsonify({"success": False, "error": f"OpenAI API error: {e}"}), 502
    except Exception as e:
        logger.exception("Failed to localize listing content")
        return jsonify({"success": False, "error": str(e)}), 500

@amazon_bp.route("/amazon/search-catalog-items", methods=["POST"])
@login_required
def amazon_search_catalog_items():
    data = request.get_json(silent=True) or {}

    query = (data.get("query") or "").strip()
    marketplace_id = (data.get("marketplace_id") or "").strip()

    if not query:
        return jsonify({"error": "Missing query"}), 400

    if not marketplace_id:
        return jsonify({"error": "Missing marketplace_id"}), 400

    normalized = _normalize_identifier(query)
    search_jobs = []

    search_jobs.append((
        "keywords",
        {
            "marketplaceIds": [marketplace_id],
            "keywords": [query],
            "includedData": "summaries,images",
            "pageSize": 20,
        }
    ))

    if _looks_like_asin(query):
        search_jobs.append((
            "asin",
            {
                "marketplaceIds": [marketplace_id],
                "identifiers": [query.upper()],
                "identifiersType": "ASIN",
                "includedData": "summaries,images",
            }
        ))

    if _looks_like_ean(query):
        search_jobs.append((
            "ean",
            {
                "marketplaceIds": [marketplace_id],
                "identifiers": [normalized],
                "identifiersType": "EAN",
                "includedData": "summaries,images",
            }
        ))

    results = []
    errors = []

    with ThreadPoolExecutor(max_workers=len(search_jobs)) as executor:
        future_map = {
            executor.submit(_safe_search_catalog, params, source, marketplace_id): source
            for source, params in search_jobs
        }

        for future in as_completed(future_map):
            result = future.result()
            results.append(result)
            if not result.get("ok"):
                errors.append({
                    "source": result["source"],
                    "error": result.get("error", "Unknown error")
                })

    merged_items = _dedupe_items(results)

    for item in merged_items:
        item["image"] = extract_main_image(item)

    return jsonify({
        "query": query,
        "marketplace_id": marketplace_id,
        "searches_run": [source for source, _ in search_jobs],
        "items": merged_items,
        "errors": errors,
        "count": len(merged_items),
    })


@amazon_bp.route("/amazon/get-listing-restrictions", methods=["POST"])
@login_required
def amazon_get_listing_restrictions():
    data = request.get_json(silent=True) or {}

    asin = (data.get("asin") or "").strip().upper()
    marketplace_id = (data.get("marketplace_id") or "").strip()
    condition_type = (data.get("condition_type") or "new_new").strip().lower()

    if not asin:
        return jsonify({"error": "Missing asin"}), 400

    if not marketplace_id:
        return jsonify({"error": "Missing marketplace_id"}), 400

    api = _get_amazon_api_for_marketplace(marketplace_id)
    seller_id = api.seller_id

    endpoint = "listings/2021-08-01/restrictions"
    params = {
        "asin": asin,
        "marketplaceIds": marketplace_id,
        "sellerId": seller_id,
        "conditionType": condition_type,
    }

    logger.info(
        "getListingsRestrictions asin=%s marketplace=%s seller_id=%s",
        asin, marketplace_id, seller_id
    )

    try:
        response = api.get(endpoint, params)
        restrictions = response.get("restrictions", [])

        if not restrictions:
            return jsonify({
                "status": "ALLOWED"
            })

        reason = ((restrictions[0].get("reasons") or [{}])[0]) or {}
        reason_code = reason.get("reasonCode")

        approval_link = None
        links = reason.get("links") or []
        if links:
            approval_link = links[0].get("resource")

        logger.info("Listing restrictions response for %s/%s: %s", asin, marketplace_id, response)

        return jsonify({
            "status": "RESTRICTED",
            "reasonCode": reason_code,
            "approvalLink": approval_link
        })

    except Exception as e:
        logger.exception("Failed getListingsRestrictions for %s/%s", asin, marketplace_id)
        return jsonify({"error": str(e)}), 500

@amazon_bp.route("/amazon/get-product-type-definition", methods=["POST"])
@login_required
def get_product_type_definition():
    data = request.get_json(silent=True) or {}

    marketplace_id = (data.get("marketplace_id") or "").strip()

    if not marketplace_id:
        return jsonify({"error": "Missing marketplace_id"}), 400

    api = _get_amazon_api_for_marketplace(marketplace_id)
    seller_id = api.seller_id

    endpoint = "definitions/2020-09-01/productTypes/PRODUCT"
    params = {
        "marketplaceIds": [marketplace_id],
        "requirements": "LISTING_OFFER_ONLY",
        "sellerId": seller_id
    }

    try:
        response = api.get(endpoint, params=params)
        schema_url = response["schema"]["link"]["resource"]
        schema = _download_schema(schema_url)

        logger.info("ProductTypeDefinition response: %s", response)

        return jsonify({
            "definition": response,
            "schema": schema
        })

    except Exception as e:
        logger.exception("getDefinitionsProductType failed")
        return jsonify({"error": str(e)}), 500


def build_listing_payload(asin, region, price, marketplace_id, currency="EUR"):
    return {
        "productType": "PRODUCT",
        "requirements": "LISTING_OFFER_ONLY",
        "attributes": {
            "merchant_suggested_asin": [
                {
                    "marketplace_id": marketplace_id,
                    "value": asin
                }
            ],
            "condition_type": [
                {
                    "marketplace_id": marketplace_id,
                    "value": "new_new"
                }
            ],
            "purchasable_offer": [
                {
                    "marketplace_id": marketplace_id,
                    "currency": currency,
                    "audience": "ALL",
                    "our_price": [
                        {
                            "schedule": [
                                {
                                    "value_with_tax": float(price)
                                }
                            ]
                        }
                    ]
                }
            ],
            "fulfillment_availability": [
                {
                    "fulfillment_channel_code": _fba_fulfillment_channel_code(region)
                }
            ],
            "batteries_required": [
                {
                    "marketplace_id": marketplace_id,
                    "value": False
                }
            ],
            "supplier_declared_dg_hz_regulation": [
                {
                    "marketplace_id": marketplace_id,
                    "value": "not_applicable"
                }
            ]
        }
    }

@amazon_bp.route("/amazon/create-listing", methods=["POST"])
@login_required
def amazon_create_listing():
    data = request.get_json(silent=True) or {}

    asin = (data.get("asin") or "").strip().upper()
    marketplace_id = (data.get("marketplace_id") or "").strip()
    region = (data.get("region") or "").strip().upper()
    price_raw = str(data.get("price") or "").replace(",", ".").strip()

    if not asin:
        return jsonify({"error": "Missing asin"}), 400

    if not marketplace_id:
        return jsonify({"error": "Missing marketplace_id"}), 400

    if not price_raw:
        return jsonify({"error": "Missing price"}), 400

    try:
        price = float(price_raw)
    except ValueError:
        return jsonify({"error": "Invalid price"}), 400

    api = _get_amazon_api_for_marketplace(marketplace_id)
    seller_id = api.seller_id

    try:
        sku = f"IT-{asin[:5]}-{uuid.uuid4().hex[:4].upper()}"

        payload = build_listing_payload(
            asin=asin,
            region=region,
            price=price,
            marketplace_id=marketplace_id,
            currency=_marketplace_currency(marketplace_id)
        )

        endpoint = f"listings/2021-08-01/items/{seller_id}/{sku}"
        params = {
            "marketplaceIds": [marketplace_id]
        }

        logger.info("Creating listing: asin=%s sku=%s price=%s", asin, sku, price)
        logger.info("PUT listings payload: %s", json.dumps(payload, indent=2))
        logger.info("PUT listings params: %s", params)
        logger.info("PUT listings endpoint: %s", endpoint)

        response = api.put(endpoint, params=params, json_data=payload)
        logger.info("Response create listing: %s", response)

        readback = api.get(
            f"listings/2021-08-01/items/{seller_id}/{sku}",
            params={"marketplaceIds": marketplace_id, "includedData": "attributes,offers"}
        )

        logger.info("Readback listing item: %s", json.dumps(readback, indent=2))

        return jsonify({
            "success": True,
            "sku": sku,
            "amazon_response": response
        })

    except Exception as e:
        logger.exception("createListing failed")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@amazon_bp.route("/amazon/get-listing-item", methods=["POST"])
@login_required
def amazon_get_listing_item():
    data = request.get_json(silent=True) or {}

    sku = (data.get("sku") or "").strip()
    marketplace_id = (data.get("marketplace_id") or "").strip()

    if not sku or not marketplace_id:
        return jsonify({"error": "Missing sku or marketplace_id"}), 400

    api = _get_amazon_api_for_marketplace(marketplace_id)
    seller_id = api.seller_id

    endpoint = f"listings/2021-08-01/items/{seller_id}/{sku}"
    params = {
        "marketplaceIds": marketplace_id,
        "includedData": "summaries,attributes,issues,offers,fulfillmentAvailability"
    }

    try:
        response = api.get(endpoint, params=params)
        logger.info("GET listing item response: %s", json.dumps(response, indent=2))
        return jsonify(response)
    except Exception as e:
        logger.exception("get listing item failed")
        return jsonify({"error": str(e)}), 500

@amazon_bp.route("/amazon/listing/<sku>")
@login_required
def amazon_debug_listing(sku):

    marketplace_id = request.args.get("marketplace_id")

    api = _get_amazon_api_for_marketplace(marketplace_id)
    seller_id = api.seller_id

    endpoint = f"listings/2021-08-01/items/{seller_id}/{sku}"

    params = {
        "marketplaceIds": marketplace_id,
        "includedData": "attributes,offers"
    }

    response = api.get(endpoint, params=params)

    return jsonify(response)

def _build_text_attr(value, marketplace_id=None, language_tag=None):
    row = {"value": value}
    if marketplace_id:
        row["marketplace_id"] = marketplace_id
    if language_tag:
        row["language_tag"] = language_tag
    return [row]

def _build_bool_attr(value, marketplace_id=None):
    row = {"value": bool(value)}
    if marketplace_id:
        row["marketplace_id"] = marketplace_id
    return [row]

def _build_decimal_attr(value, marketplace_id=None, unit=None):
    row = {"value": float(value)}
    if marketplace_id:
        row["marketplace_id"] = marketplace_id
    if unit:
        row["unit"] = unit
    return [row]

def _build_select_attr(value, marketplace_id=None):
    row = {"value": value}
    if marketplace_id:
        row["marketplace_id"] = marketplace_id
    return [row]

def _build_price_attr(price, marketplace_id, currency):
    return [{
        "marketplace_id": marketplace_id,
        "currency": currency,
        "audience": "ALL",
        "our_price": [{
            "schedule": [{
                "value_with_tax": float(price)
            }]
        }]
    }]

@amazon_bp.route("/amazon/new-product-type-definition", methods=["POST"])
@login_required
def amazon_new_product_type_definition():
    data = request.get_json(silent=True) or {}

    marketplace_id = (data.get("marketplace_id") or "").strip()
    product_type = (data.get("product_type") or "").strip()
    requirements = (data.get("requirements") or "LISTING").strip()

    if not marketplace_id:
        return jsonify({"error": "Missing marketplace_id"}), 400

    if not product_type:
        return jsonify({"error": "Missing product_type"}), 400

    api = _get_amazon_api_for_marketplace(marketplace_id)
    seller_id = api.seller_id

    try:
        definition = api.get(
            f"definitions/2020-09-01/productTypes/{product_type}",
            params={
                "marketplaceIds": [marketplace_id],
                "requirements": requirements,
                "sellerId": seller_id,
            },
        )

        schema_url = definition["schema"]["link"]["resource"]
        schema = _download_schema(schema_url)

        return jsonify({
            "productType": product_type,
            "definition": definition,
            "required": sorted(_collect_required(schema)),
            "properties": schema.get("properties", {}),
            "schema": schema,
        })

    except Exception as e:
        logger.exception("Failed to fetch product type definition")
        return jsonify({"error": str(e)}), 500


@amazon_bp.route("/amazon/create-new-catalog-product", methods=["POST"])
@login_required
def amazon_create_new_catalog_product():
    data = request.get_json(silent=True) or {}

    marketplace_id = (data.get("marketplace_id") or "").strip()
    product_type = (data.get("product_type") or "").strip()
    sku = (data.get("sku") or "").strip()
    product_data = data.get("product_data") or {}
    mode = (data.get("mode") or "submit").strip().lower()

    if mode != "preview":
        return jsonify({
            "success": False,
            "error": (
                "Direct submission through this legacy endpoint is disabled. "
                "Use /amazon/auto-preview-listing followed by "
                "/amazon/final-submit-listing."
            ),
        }), 409

    if not marketplace_id:
        return jsonify({"error": "Missing marketplace_id"}), 400
    if not product_type:
        return jsonify({"error": "Missing product_type"}), 400
    if not sku:
        return jsonify({"error": "Missing sku"}), 400
    if not isinstance(product_data, dict):
        return jsonify({"error": "product_data must be an object"}), 400

    api = _get_amazon_api_for_marketplace(marketplace_id)
    seller_id = api.seller_id
    locale = _default_locale_for_marketplace(marketplace_id)
    currency = _marketplace_currency(marketplace_id)

    try:
        attributes = {}

        # ----- Common fields you can support first -----
        # Adjust these names based on the chosen product type schema.
        if product_data.get("item_name"):
            attributes["item_name"] = _build_text_attr(
                product_data["item_name"],
                marketplace_id=marketplace_id,
                language_tag=locale
            )

        if product_data.get("brand"):
            attributes["brand"] = _build_text_attr(
                product_data["brand"],
                marketplace_id=marketplace_id,
                language_tag=locale
            )

        if product_data.get("manufacturer"):
            attributes["manufacturer"] = _build_text_attr(
                product_data["manufacturer"],
                marketplace_id=marketplace_id,
                language_tag=locale
            )

        if product_data.get("condition_type"):
            attributes["condition_type"] = _build_select_attr(
                product_data["condition_type"],
                marketplace_id=marketplace_id
            )
        else:
            attributes["condition_type"] = _build_select_attr(
                "new_new",
                marketplace_id=marketplace_id
            )

        if product_data.get("externally_assigned_product_identifier"):
            attributes["externally_assigned_product_identifier"] = [{
                "type": product_data.get("external_id_type", "ean"),
                "value": str(product_data["externally_assigned_product_identifier"]),
                "marketplace_id": marketplace_id,
            }]

        if product_data.get("country_of_origin"):
            attributes["country_of_origin"] = _build_select_attr(
                product_data["country_of_origin"],
                marketplace_id=marketplace_id
            )

        if product_data.get("recommended_browse_node"):
            attributes["recommended_browse_nodes"] = [{
                "value": str(product_data["recommended_browse_node"]),
                "marketplace_id": marketplace_id,
            }]

        if product_data.get("batteries_required") is not None:
            attributes["batteries_required"] = _build_bool_attr(
                product_data["batteries_required"],
                marketplace_id=marketplace_id
            )

        if product_data.get("supplier_declared_dg_hz_regulation"):
            attributes["supplier_declared_dg_hz_regulation"] = _build_select_attr(
                product_data["supplier_declared_dg_hz_regulation"],
                marketplace_id=marketplace_id
            )

        if (
            product_data.get("item_length") is not None and
            product_data.get("item_width") is not None and
            product_data.get("item_height") is not None
        ):
            attributes["item_dimensions"] = [{
                "length": {
                    "value": float(product_data["item_length"]),
                    "unit": product_data.get("dimension_unit", "centimeters")
                },
                "width": {
                    "value": float(product_data["item_width"]),
                    "unit": product_data.get("dimension_unit", "centimeters")
                },
                "height": {
                    "value": float(product_data["item_height"]),
                    "unit": product_data.get("dimension_unit", "centimeters")
                },
                "marketplace_id": marketplace_id,
            }]

        if product_data.get("item_weight") is not None:
            attributes["item_weight"] = [{
                "value": float(product_data["item_weight"]),
                "unit": product_data.get("weight_unit", "grams"),
                "marketplace_id": marketplace_id,
            }]

        if product_data.get("price") is not None:
            attributes["purchasable_offer"] = _build_price_attr(
                product_data["price"],
                marketplace_id,
                currency
            )

        if product_data.get("fulfillment_channel_code"):
            attributes["fulfillment_availability"] = [{
                "fulfillment_channel_code": product_data["fulfillment_channel_code"]
            }]

        payload = {
            "productType": product_type,
            "requirements": "LISTING",
            "attributes": attributes,
        }

        params = {
            "marketplaceIds": [marketplace_id]
        }
        if mode == "preview":
            params["mode"] = "VALIDATION_PREVIEW"

        endpoint = f"listings/2021-08-01/items/{seller_id}/{sku}"

        logger.info("New catalog product PUT endpoint=%s", endpoint)
        logger.info("New catalog product payload=%s", json.dumps(payload, indent=2))

        response = api.put(endpoint, params=params, json_data=payload)

        return jsonify({
            "success": True,
            "mode": mode,
            "sku": sku,
            "payload": payload,
            "amazon_response": response,
        })

    except Exception as e:
        logger.exception("Failed to create new catalog product")
        return jsonify({
            "success": False,
            "error": str(e),
        }), 500

# --------------------------------------------------
# SCHEMA HELPERS
# --------------------------------------------------

FRIENDLY_LABELS = {
    "item_name": "Item name",
    "brand": "Brand",
    "manufacturer": "Manufacturer",
    "product_description": "Product description",
    "bullet_point": "Product highlights",
    "included_components": "Included components",
    "age_range_description": "Age range description",
    "language": "Language",
    "unit_count": "Unit count",
    "safety_warning": "Safety warning",
    "part_number": "Part number",
    "manufacturer_minimum_age": "Minimum age (months)",
    "target_audience_keyword": "Target audience",
    "model_number": "Model number",
    "material": "Material",
    "is_assembly_required": "Assembly required",
    "item_package_weight": "Package weight",
    "item_package_dimensions": "Package dimensions",
    "item_length_width": "Item dimensions (L x W)",
    "list_price": "List price",
    "recommended_browse_nodes": "Browse node",
    "recommended_browse_node": "Browse node",
    "country_of_origin": "Country of origin",
    "externally_assigned_product_identifier": "External product ID",
    "eu_toys_safety_directive_warning": "EU toy safety warning",
    "eu_toys_safety_directive_age_warning": "EU age warning",
    "eu_toys_safety_directive_language": "EU safety language",
}

AUTO_FIELDS = {
    "condition_type",
    "fulfillment_availability",
    "purchasable_offer",
    "merchant_suggested_asin",
}

MARKETPLACE_CONTENT_LANGUAGE = {
    "A28R8C7NBKEWEA": "English (Ireland)",
    "A1PA6795UKMFR9": "German",
    "A13V1IB3VIYZZH": "French",
    "APJ6JRA9NG5V4": "Italian",
    "A1RKKUPIHCS9HS": "Spanish",
    "A1F83G8C2ARO7P": "English (United Kingdom)",
    "A1805IZSGTT6HS": "Dutch",
    "AMEN7PMS3EDWL": "French (Belgium)",
    "A1C3SOZRARQ6R3": "Polish",
    "A2NODRKZP88ZB9": "Swedish",
}


class LocalizedListingContent(BaseModel):
    item_name: str = Field(min_length=1, max_length=200)
    bullet_point: list[str] = Field(min_length=1, max_length=10)
    product_description: str = Field(min_length=1, max_length=5000)


def _strip_shouty_bullet_prefix(value: str) -> str:
    text = str(value or "").strip()
    prefix, separator, remainder = text.partition(":")
    letters = [char for char in prefix if char.isalpha()]
    if separator and remainder.strip() and len(letters) >= 3 and prefix == prefix.upper():
        return remainder.strip()
    return text

def _friendly_label(attr_name: str) -> str:
    if attr_name in FRIENDLY_LABELS:
        return FRIENDLY_LABELS[attr_name]
    return attr_name.replace("_", " ").strip().title()

def _get_property_schema(schema: dict, attr_name: str) -> dict | None:
    return (schema.get("properties") or {}).get(attr_name)

def _build_options_from_enum_like(node) -> list[dict]:
    if not isinstance(node, dict):
        return []

    if node.get("enum"):
        enum_vals = node.get("enum") or []
        enum_names = node.get("enumNames") or []
        options = []

        for i, val in enumerate(enum_vals):
            label = enum_names[i] if i < len(enum_names) and enum_names[i] else str(val)
            options.append({
                "value": val,
                "label": label,
            })

        return options

    for key in ("oneOf", "anyOf"):
        variants = node.get(key) or []
        options = []

        for variant in variants:
            if not isinstance(variant, dict):
                continue

            if "const" in variant:
                options.append({
                    "value": variant["const"],
                    "label": variant.get("title") or str(variant["const"]),
                })
            elif variant.get("enum"):
                enum_vals = variant.get("enum") or []
                enum_names = variant.get("enumNames") or []
                for i, val in enumerate(enum_vals):
                    label = enum_names[i] if i < len(enum_names) and enum_names[i] else str(val)
                    options.append({
                        "value": val,
                        "label": label,
                    })

        if options:
            return options

    return []


def _find_attr_node_recursive(node, attr_name: str):
    if isinstance(node, dict):
        if attr_name in node:
            return node[attr_name]

        for value in node.values():
            found = _find_attr_node_recursive(value, attr_name)
            if found is not None:
                return found

    elif isinstance(node, list):
        for item in node:
            found = _find_attr_node_recursive(item, attr_name)
            if found is not None:
                return found

    return None


def _extract_browse_node_options_from_definition(definition: dict, attr_name: str) -> list[dict]:
    if not definition:
        return []

    attr_node = _find_attr_node_recursive(definition, attr_name)
    if attr_node is None:
        return []

    if isinstance(attr_node, dict):
        options = _build_options_from_enum_like(attr_node)
        if options:
            return options

        items = attr_node.get("items") or {}
        options = _build_options_from_enum_like(items)
        if options:
            return options

        value_prop = ((items.get("properties") or {}).get("value") or {})
        options = _build_options_from_enum_like(value_prop)
        if options:
            return options

    return []

def _detect_ui_type(attr_name: str, prop: dict) -> str:
    if not prop:
        return "text"

    prop_type = prop.get("type")

    if attr_name == "bullet_point":
        return "repeatable_text"

    if attr_name == "product_description":
        return "textarea"

    if attr_name in ("recommended_browse_nodes", "recommended_browse_node"):
        return "browse_node"

    if prop_type == "boolean":
        return "checkbox"

    if prop_type == "array":
        items = prop.get("items") or {}
        if "enum" in items:
            return "multi_select"
        if items.get("type") == "string":
            return "repeatable_text"
        if items.get("type") == "object":
            item_props = items.get("properties") or {}

            if attr_name == "language" and {"type", "value"}.issubset(item_props):
                return "language"

            if {"currency", "value_with_tax"}.issubset(item_props.keys()):
                return "money"

            if "value" in item_props and "unit" in item_props:
                return "measurement"

            if {"length", "width", "height"}.issubset(item_props.keys()):
                return "dimensions"

            if {"length", "width"}.issubset(item_props.keys()):
                return "dimensions_lw"

            if "rating" in item_props:
                return "rating"

            if "value" in item_props:
                value_prop = item_props.get("value") or {}
                if value_prop.get("type") == "boolean":
                    return "boolean_select_object"
                if _build_options_from_enum_like(value_prop):
                    return "select_object"
                if value_prop.get("type") in ("number", "integer"):
                    return "number_object"
                return "text_object"

            return "object_array"

    if prop_type in ("number", "integer"):
        return "number"

    if prop_type == "string":
        if "enum" in prop:
            return "select"
        return "text"

    return "text"

def _extract_enum_options(prop: dict) -> list[dict]:
    options = []

    if not prop:
        return options

    if prop.get("type") == "string" and prop.get("enum"):
        enum_vals = prop.get("enum") or []
        enum_names = prop.get("enumNames") or []
        for i, val in enumerate(enum_vals):
            label = enum_names[i] if i < len(enum_names) else str(val)
            options.append({"value": val, "label": label})
        return options

    if prop.get("type") == "array":
        items = prop.get("items") or {}
        if items.get("enum"):
            enum_vals = items.get("enum") or []
            enum_names = items.get("enumNames") or []
            for i, val in enumerate(enum_vals):
                label = enum_names[i] if i < len(enum_names) else str(val)
                options.append({"value": val, "label": label})
            return options

        item_props = items.get("properties") or {}
        value_prop = item_props.get("value") or {}
        options = _build_options_from_enum_like(value_prop)
        if options:
            return options

        rating_prop = item_props.get("rating") or {}
        options = _build_options_from_enum_like(rating_prop)
        if options:
            return options

    return options


def _allows_custom_value(prop: dict) -> bool:
    items = (prop or {}).get("items") or {}
    value_prop = (items.get("properties") or {}).get("value") or {}
    return any(
        isinstance(variant, dict)
        and variant.get("type") == "string"
        and not variant.get("enum")
        and "const" not in variant
        for variant in (value_prop.get("anyOf") or [])
    )


def _extract_language_type_options(prop: dict) -> list[dict]:
    items = (prop or {}).get("items") or {}
    type_prop = (items.get("properties") or {}).get("type") or {}
    return _build_options_from_enum_like(type_prop)


def _extract_unit_options(prop: dict) -> list[dict]:
    items = (prop or {}).get("items") or {}
    item_props = items.get("properties") or {}

    unit_prop = item_props.get("unit") or {}
    options = _build_options_from_enum_like(unit_prop)
    if options:
        return options

    for dimension_name in ("length", "width", "height"):
        dimension = item_props.get(dimension_name) or {}
        dimension_props = dimension.get("properties") or {}
        options = _build_options_from_enum_like(dimension_props.get("unit") or {})
        if options:
            return options

    return []

def _schema_field_config(attr_name: str, schema: dict, required_names: set[str], definition: dict | None = None) -> dict | None:
    if attr_name in AUTO_FIELDS:
        return None

    prop = _get_property_schema(schema, attr_name)

    browse_node_options = []
    if attr_name in ("recommended_browse_nodes", "recommended_browse_node"):
        browse_node_options = _extract_browse_node_options_from_definition(definition or {}, attr_name)

    if not prop:
        return {
            "name": attr_name,
            "label": _friendly_label(attr_name),
            "amazon_label": "",
            "required": attr_name in required_names,
            "ui_type": "browse_node" if browse_node_options else "unsupported",
            "help_text": "",
            "options": browse_node_options,
        }

    options = _extract_enum_options(prop)
    unit_options = _extract_unit_options(prop)
    if browse_node_options:
        options = browse_node_options

    return {
        "name": attr_name,
        "label": _friendly_label(attr_name),
        "amazon_label": prop.get("title") or "",
        "required": attr_name in required_names,
        "ui_type": _detect_ui_type(attr_name, prop),
        "help_text": "",
        "options": options,
        "unit_options": unit_options,
        "type_options": _extract_language_type_options(prop),
        "allow_custom_value": _allows_custom_value(prop),
    }

def _issues_to_dynamic_fields(issues: list[dict], schema: dict, definition: dict | None = None) -> tuple[list[dict], list[str]]:
    required_names = _collect_required(schema)
    wanted = []
    seen = set()
    unhandled = []

    for issue in issues:
        if issue.get("severity") != "ERROR":
            continue

        for attr_name in issue.get("attributeNames", []) or []:
            if not attr_name or attr_name in seen or attr_name in AUTO_FIELDS:
                continue
            seen.add(attr_name)

            cfg = _schema_field_config(attr_name, schema, required_names, definition=definition)
            if cfg is None:
                continue

            cfg["required"] = True

            if cfg["ui_type"] == "unsupported":
                unhandled.append(attr_name)
            wanted.append(cfg)

    return wanted, unhandled

# --------------------------------------------------
# ATTRIBUTE BUILDERS
# --------------------------------------------------

def _text_obj(value, marketplace_id=None, language_tag=None):
    row = {"value": value}
    if marketplace_id:
        row["marketplace_id"] = marketplace_id
    if language_tag:
        row["language_tag"] = language_tag
    return [row]

def _bool_obj(value, marketplace_id=None):
    row = {"value": bool(value)}
    if marketplace_id:
        row["marketplace_id"] = marketplace_id
    return [row]

def _num_obj(value, marketplace_id=None):
    row = {"value": float(value)}
    if marketplace_id:
        row["marketplace_id"] = marketplace_id
    return [row]

def _measurement_obj(value, unit, marketplace_id=None):
    row = {"value": float(value), "unit": unit}
    if marketplace_id:
        row["marketplace_id"] = marketplace_id
    return [row]

def _build_list_price(value, marketplace_id, currency):
    return [{
        "marketplace_id": marketplace_id,
        "currency": currency,
        "value_with_tax": float(value)
    }]

def _build_offer_price(value, marketplace_id, currency):
    return [{
        "marketplace_id": marketplace_id,
        "currency": currency,
        "audience": "ALL",
        "our_price": [{
            "schedule": [{
                "value_with_tax": float(value)
            }]
        }]
    }]

def _build_dimensions_lwh(length, width, height, unit, marketplace_id=None):
    row = {
        "length": {"value": float(length), "unit": unit},
        "width": {"value": float(width), "unit": unit},
        "height": {"value": float(height), "unit": unit},
    }
    if marketplace_id:
        row["marketplace_id"] = marketplace_id
    return [row]

def _build_dimensions_lw(length, width, unit, marketplace_id=None):
    row = {
        "length": {"value": float(length), "unit": unit},
        "width": {"value": float(width), "unit": unit},
    }
    if marketplace_id:
        row["marketplace_id"] = marketplace_id
    return [row]

def _coerce_bool(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in ("1", "true", "yes", "on")

def _is_blank(value):
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    if isinstance(value, list) and not value:
        return True
    if isinstance(value, dict) and not value:
        return True
    return False

def _tokenize_search_text(text: str) -> list[str]:
    text = (text or "").lower()
    parts = re.findall(r"[a-z0-9]+", text)
    seen = set()
    tokens = []

    for part in parts:
        if len(part) < 2:
            continue
        if part in seen:
            continue
        seen.add(part)
        tokens.append(part)

    return tokens


def _build_browse_node_suggestions_query(tokens: list[str], has_brand: bool) -> tuple[str, list]:
    where_parts = [
        "marketplace_id = %s",
        "browse_node_id IS NOT NULL",
        "browse_node_name IS NOT NULL",
        "browse_node_path IS NOT NULL",
    ]
    params = []

    score_parts = []
    token_match_parts = []

    for token in tokens:
        like = f"%{token}%"

        token_match_parts.append("""
            (
                LOWER(item_name) LIKE %s
                OR LOWER(brand) LIKE %s
                OR LOWER(browse_node_name) LIKE %s
                OR LOWER(browse_node_path) LIKE %s
            )
        """)
        params.extend([like, like, like, like])

        score_parts.append("""
            (
                CASE WHEN LOWER(browse_node_name) LIKE %s THEN 8 ELSE 0 END +
                CASE WHEN LOWER(browse_node_path) LIKE %s THEN 5 ELSE 0 END +
                CASE WHEN LOWER(item_name) LIKE %s THEN 3 ELSE 0 END +
                CASE WHEN LOWER(brand) LIKE %s THEN 2 ELSE 0 END
            )
        """)
        params.extend([like, like, like, like])

    if token_match_parts:
        where_parts.append("(" + " OR ".join(token_match_parts) + ")")

    if not score_parts:
        score_expr = "0"
    else:
        score_expr = " + ".join(score_parts)

    sql = f"""
        SELECT
            browse_node_id,
            browse_node_name,
            browse_node_path,
            COUNT(*) AS hits,
            MAX({score_expr}) AS score
        FROM catalog
        WHERE {" AND ".join(where_parts)}
        GROUP BY browse_node_id, browse_node_name, browse_node_path
        ORDER BY score DESC, hits DESC, browse_node_name ASC
        LIMIT 15
    """

    return sql, params


@amazon_bp.route("/amazon/suggest-browse-nodes", methods=["POST"])
@login_required
def amazon_suggest_browse_nodes():
    data = request.get_json(silent=True) or {}

    marketplace_id = (data.get("marketplace_id") or "").strip()
    item_name = (data.get("item_name") or "").strip()
    brand = (data.get("brand") or "").strip()

    if not marketplace_id:
        return jsonify({"error": "Missing marketplace_id"}), 400

    if not item_name and not brand:
        return jsonify({"suggestions": []}), 200

    search_text = f"{brand} {item_name}".strip()
    tokens = _tokenize_search_text(search_text)

    if not tokens:
        return jsonify({"suggestions": []}), 200

    sql, token_params = _build_browse_node_suggestions_query(tokens, bool(brand))
    params = [marketplace_id] + token_params

    conn = None
    cur = None
    try:
        rows = db.fetch_all(sql, params)


        suggestions = []
        seen = set()

        for row in rows:
            browse_node_id = row.get("browse_node_id")
            if not browse_node_id or browse_node_id in seen:
                continue
            seen.add(browse_node_id)

            suggestions.append({
                "browse_node_id": int(browse_node_id),
                "browse_node_name": row.get("browse_node_name") or "",
                "browse_node_path": row.get("browse_node_path") or "",
                "hits": int(row.get("hits") or 0),
                "score": int(row.get("score") or 0),
            })

        return jsonify({
            "suggestions": suggestions
        })

    except Exception as e:
        logger.exception("Failed to suggest browse nodes")
        return jsonify({"error": str(e)}), 500

    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()

def _build_dynamic_attribute(attr_name: str, raw_value, field_cfg: dict, marketplace_id: str, locale: str, currency: str):
    ui_type = field_cfg.get("ui_type")

    if _is_blank(raw_value):
        return None

    if ui_type in ("text", "text_object"):
        return _text_obj(str(raw_value).strip(), marketplace_id=marketplace_id, language_tag=locale)

    if ui_type == "textarea":
        return _text_obj(str(raw_value).strip(), marketplace_id=marketplace_id, language_tag=locale)

    if ui_type == "repeatable_text":
        values = []
        if isinstance(raw_value, list):
            values = [str(v).strip() for v in raw_value if str(v).strip()]
        else:
            values = [str(raw_value).strip()] if str(raw_value).strip() else []
        return [
            {
                "value": v,
                "marketplace_id": marketplace_id,
                "language_tag": locale,
            }
            for v in values
        ] or None

    if ui_type == "multi_select":
        values = raw_value if isinstance(raw_value, list) else [raw_value]
        return [
            {
                "value": str(value).strip(),
                "marketplace_id": marketplace_id,
            }
            for value in values
            if not _is_blank(value)
        ] or None

    if ui_type == "select":
        return _text_obj(str(raw_value).strip(), marketplace_id=marketplace_id)

    if ui_type == "select_object":
        return [{"value": str(raw_value).strip(), "marketplace_id": marketplace_id}]

    if ui_type == "boolean_select_object":
        return [{"value": _coerce_bool(raw_value), "marketplace_id": marketplace_id}]

    if ui_type == "checkbox":
        return _bool_obj(_coerce_bool(raw_value), marketplace_id=marketplace_id)

    if ui_type == "checkbox_object":
        return [{"value": _coerce_bool(raw_value), "marketplace_id": marketplace_id}]

    if ui_type == "number":
        return _num_obj(raw_value, marketplace_id=marketplace_id)

    if ui_type == "number_object":
        return [{"value": float(raw_value), "marketplace_id": marketplace_id}]

    if ui_type == "money":
        return _build_list_price(raw_value, marketplace_id, currency)

    if ui_type == "rating":
        if isinstance(raw_value, dict):
            rating = raw_value.get("rating")
            descriptors = raw_value.get("descriptors") or []
        else:
            rating = raw_value
            descriptors = []

        if _is_blank(rating):
            return None

        row = {
            "rating": str(rating).strip(),
            "marketplace_id": marketplace_id,
        }
        clean_descriptors = [
            str(value).strip()
            for value in descriptors
            if not _is_blank(value)
        ]
        if clean_descriptors:
            row["descriptors"] = clean_descriptors
        return [row]

    if ui_type == "language":
        if not isinstance(raw_value, dict):
            return None
        value = raw_value.get("value")
        language_type = raw_value.get("type") or "original"
        if _is_blank(value):
            return None
        return [{
            "value": str(value).strip(),
            "type": str(language_type).strip(),
            "marketplace_id": marketplace_id,
        }]

    if ui_type == "measurement":
        if not isinstance(raw_value, dict):
            return None
        value = raw_value.get("value")
        unit = raw_value.get("unit")
        if _is_blank(value) or _is_blank(unit):
            return None
        return _measurement_obj(value, unit, marketplace_id=marketplace_id)

    if ui_type == "dimensions":
        if not isinstance(raw_value, dict):
            return None
        if any(_is_blank(raw_value.get(key)) for key in ("length", "width", "height", "unit")):
            return None
        return _build_dimensions_lwh(
            raw_value.get("length"),
            raw_value.get("width"),
            raw_value.get("height"),
            raw_value.get("unit"),
            marketplace_id=marketplace_id
        )

    if ui_type == "dimensions_lw":
        if not isinstance(raw_value, dict):
            return None
        if any(_is_blank(raw_value.get(key)) for key in ("length", "width", "unit")):
            return None
        return _build_dimensions_lw(
            raw_value.get("length"),
            raw_value.get("width"),
            raw_value.get("unit"),
            marketplace_id=marketplace_id
        )

    if ui_type == "browse_node":
        if isinstance(raw_value, dict):
            value = raw_value.get("value")
        else:
            value = raw_value

        if _is_blank(value):
            return None

        return [{
            "value": str(value).strip(),
            "marketplace_id": marketplace_id
        }]

    return None


def _build_listing_submission_payload(
    marketplace_id: str,
    region: str,
    product_type: str,
    base_data: dict,
    dynamic_values: dict,
    definition: dict,
    schema: dict,
) -> dict:
    locale = (definition or {}).get("locale") or _default_locale_for_marketplace(marketplace_id)
    currency = _marketplace_currency(marketplace_id)
    attributes = {}

    if base_data.get("item_name"):
        attributes["item_name"] = _text_obj(
            str(base_data["item_name"]).strip(), marketplace_id, locale
        )

    if base_data.get("brand"):
        attributes["brand"] = _text_obj(
            str(base_data["brand"]).strip(), marketplace_id, locale
        )

    if base_data.get("manufacturer"):
        attributes["manufacturer"] = _text_obj(
            str(base_data["manufacturer"]).strip(), marketplace_id, locale
        )

    if base_data.get("external_id"):
        attributes["externally_assigned_product_identifier"] = [{
            "type": (base_data.get("external_id_type") or "ean").strip().lower(),
            "value": str(base_data["external_id"]).strip(),
            "marketplace_id": marketplace_id,
        }]

    if not _is_blank(base_data.get("price")):
        attributes["purchasable_offer"] = _build_offer_price(
            base_data["price"], marketplace_id, currency
        )

    attributes["condition_type"] = [{
        "value": "new_new",
        "marketplace_id": marketplace_id,
    }]
    attributes["fulfillment_availability"] = [{
        "fulfillment_channel_code": _fba_fulfillment_channel_code(region),
    }]

    required_names = _collect_required(schema)
    field_configs = {}
    for attr_name in (schema.get("properties") or {}).keys():
        cfg = _schema_field_config(
            attr_name, schema, required_names, definition=definition
        )
        if cfg:
            field_configs[attr_name] = cfg

    for attr_name, raw_value in dynamic_values.items():
        field_cfg = field_configs.get(attr_name)
        if not field_cfg:
            continue
        built = _build_dynamic_attribute(
            attr_name,
            raw_value,
            field_cfg,
            marketplace_id,
            locale,
            currency,
        )
        if built is not None:
            attributes[attr_name] = built

    return {
        "productType": product_type,
        "requirements": "LISTING",
        "attributes": attributes,
    }


def _build_offer_only_submission_payload(
    marketplace_id: str,
    region: str,
    source_asin: str,
    base_data: dict,
    dynamic_values: dict,
) -> dict:
    if not _looks_like_asin(source_asin):
        raise ValueError("A valid source ASIN is required for an offer-only listing")
    if _is_blank(base_data.get("price")):
        raise ValueError("Price is required for an offer-only listing")

    attributes = {
        "condition_type": [{
            "value": "new_new",
            "marketplace_id": marketplace_id,
        }],
        "merchant_suggested_asin": [{
            "value": source_asin.upper(),
            "marketplace_id": marketplace_id,
        }],
        "purchasable_offer": _build_offer_price(
            base_data["price"], marketplace_id, _marketplace_currency(marketplace_id)
        ),
        "fulfillment_availability": [{
            "fulfillment_channel_code": _fba_fulfillment_channel_code(region),
        }],
    }

    if "batteries_required" in dynamic_values:
        attributes["batteries_required"] = [{
            "value": _coerce_bool(dynamic_values["batteries_required"]),
            "marketplace_id": marketplace_id,
        }]

    dg_regulation = dynamic_values.get("supplier_declared_dg_hz_regulation")
    if not _is_blank(dg_regulation):
        attributes["supplier_declared_dg_hz_regulation"] = [{
            "value": str(dg_regulation).strip(),
            "marketplace_id": marketplace_id,
        }]

    return {
        "productType": "PRODUCT",
        "requirements": "LISTING_OFFER_ONLY",
        "attributes": attributes,
    }


def _preview_has_issue_code(preview: dict, code: str) -> bool:
    return any(str(issue.get("code")) == str(code) for issue in preview.get("issues") or [])


def _required_product_type_from_conflict(preview: dict) -> str:
    for issue in preview.get("issues") or []:
        if str(issue.get("code")) != "101067":
            continue
        match = re.search(
            r"\bASIN\s+([A-Z][A-Z0-9_]{2,})\b",
            str(issue.get("message") or ""),
        )
        if match:
            return match.group(1)
    return ""


def _listing_preview_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(
        current_app.secret_key,
        salt=LISTING_PREVIEW_TOKEN_SALT,
    )


def _sign_listing_preview(claims: dict) -> str:
    return _listing_preview_serializer().dumps(claims)


def _load_listing_preview(token: str, expected_user_id) -> dict:
    claims = _listing_preview_serializer().loads(
        token,
        max_age=LISTING_PREVIEW_MAX_AGE_SECONDS,
    )
    if str(claims.get("user_id")) != str(expected_user_id):
        raise BadSignature("Listing preview belongs to a different user")
    return claims


def _preview_can_submit(preview: dict) -> bool:
    issues = preview.get("issues") or []
    has_errors = any(issue.get("severity") == "ERROR" for issue in issues)
    return preview.get("status") in {"VALID", "ACCEPTED"} and not has_errors

@amazon_bp.route("/amazon/auto-preview-listing", methods=["POST"])
@login_required
def amazon_auto_preview_listing():
    data = request.get_json(silent=True) or {}

    marketplace_id = (data.get("marketplace_id") or "").strip()
    region = (data.get("region") or "").strip().upper()
    product_type = (data.get("product_type") or "").strip()
    sku = (data.get("sku") or "").strip()
    base_data = data.get("base_data") or {}
    dynamic_values = data.get("dynamic_values") or {}
    source_asin = str(data.get("source_asin") or "").strip().upper()

    if not marketplace_id:
        return jsonify({"error": "Missing marketplace_id"}), 400
    if not product_type:
        return jsonify({"error": "Missing product_type"}), 400
    if not sku:
        return jsonify({"error": "Missing sku"}), 400

    api = _get_amazon_api_for_marketplace(marketplace_id)
    seller_id = api.seller_id

    try:
        definition, schema = _fetch_product_type_schema(marketplace_id, product_type)
        payload = _build_listing_submission_payload(
            marketplace_id=marketplace_id,
            region=region,
            product_type=product_type,
            base_data=base_data,
            dynamic_values=dynamic_values,
            definition=definition,
            schema=schema,
        )

        endpoint = f"listings/2021-08-01/items/{seller_id}/{sku}"
        params = {
            "marketplaceIds": [marketplace_id],
            "mode": "VALIDATION_PREVIEW",
        }

        logger.info("Auto preview endpoint=%s", endpoint)
        logger.info("Auto preview payload=%s", json.dumps(payload, indent=2))

        preview = api.put(endpoint, params=params, json_data=payload)
        submission_mode = "full_listing"
        preview_notice = ""

        if _looks_like_asin(source_asin) and _preview_has_issue_code(preview, "101067"):
            required_product_type = _required_product_type_from_conflict(preview)
            if required_product_type and required_product_type != product_type:
                definition, schema = _fetch_product_type_schema(
                    marketplace_id, required_product_type
                )
                payload = _build_listing_submission_payload(
                    marketplace_id=marketplace_id,
                    region=region,
                    product_type=required_product_type,
                    base_data=base_data,
                    dynamic_values=dynamic_values,
                    definition=definition,
                    schema=schema,
                )
                preview = api.put(endpoint, params=params, json_data=payload)
                submission_mode = "catalog_type_override"
                preview_notice = (
                    f"Amazon matched the UPC to {source_asin} and requires product type "
                    f"{required_product_type}. The preview uses Amazon's catalog type."
                )
            else:
                payload = _build_offer_only_submission_payload(
                    marketplace_id=marketplace_id,
                    region=region,
                    source_asin=source_asin,
                    base_data=base_data,
                    dynamic_values=dynamic_values,
                )
                preview = api.put(endpoint, params=params, json_data=payload)
                submission_mode = "offer_only"
                preview_notice = (
                    "Amazon matched the source ASIN but did not expose its required catalog type. "
                    "This preview creates only your offer."
                )

        issues = preview.get("issues") or []

        dynamic_fields, unhandled = _issues_to_dynamic_fields(issues, schema, definition=definition)
        can_submit = _preview_can_submit(preview)
        preview_token = None
        if can_submit:
            preview_token = _sign_listing_preview({
                "user_id": str(current_user.get_id()),
                "marketplace_id": marketplace_id,
                "region": region,
                "seller_id": seller_id,
                "sku": sku,
                "payload": payload,
            })

        return jsonify({
            "success": True,
            "sku": sku,
            "payload": payload,
            "preview": preview,
            "dynamic_fields": dynamic_fields,
            "unhandled_attributes": unhandled,
            "can_submit": can_submit,
            "preview_token": preview_token,
            "preview_expires_in_seconds": LISTING_PREVIEW_MAX_AGE_SECONDS,
            "submission_mode": submission_mode,
            "preview_notice": preview_notice,
        })

    except Exception as e:
        logger.exception("Auto preview failed")
        return jsonify({
            "success": False,
            "error": str(e),
        }), 500

@amazon_bp.route("/amazon/final-submit-listing", methods=["POST"])
@login_required
def amazon_final_submit_listing():
    data = request.get_json(silent=True) or {}
    preview_token = (data.get("preview_token") or "").strip()

    if not preview_token:
        return jsonify({
            "success": False,
            "error": "A successful validation preview is required before submission.",
        }), 400

    if data.get("confirmed") is not True:
        return jsonify({
            "success": False,
            "error": "Explicit submission confirmation is required.",
        }), 400

    try:
        claims = _load_listing_preview(preview_token, current_user.get_id())
    except SignatureExpired:
        return jsonify({
            "success": False,
            "error": "The validation preview expired. Validate the listing again.",
        }), 409
    except BadSignature:
        return jsonify({
            "success": False,
            "error": "The validation preview is invalid or was altered.",
        }), 400

    marketplace_id = str(claims.get("marketplace_id") or "").strip()
    seller_id = str(claims.get("seller_id") or "").strip()
    sku = str(claims.get("sku") or "").strip()
    payload = claims.get("payload")

    if not marketplace_id or not seller_id or not sku or not isinstance(payload, dict):
        return jsonify({
            "success": False,
            "error": "The validation preview is incomplete. Validate the listing again.",
        }), 400

    api = _get_amazon_api_for_marketplace(marketplace_id)
    if str(api.seller_id) != seller_id:
        return jsonify({
            "success": False,
            "error": "The configured Amazon seller changed. Validate the listing again.",
        }), 409

    try:
        endpoint = f"listings/2021-08-01/items/{seller_id}/{sku}"
        validation = api.put(
            endpoint,
            params={
                "marketplaceIds": [marketplace_id],
                "mode": "VALIDATION_PREVIEW",
            },
            json_data=payload,
        )

        if not _preview_can_submit(validation):
            return jsonify({
                "success": False,
                "error": "Amazon no longer accepts this payload. Review the latest validation issues.",
                "preview": validation,
            }), 409

        logger.info(
            "Submitting validated listing marketplace=%s seller_id=%s sku=%s product_type=%s",
            marketplace_id,
            seller_id,
            sku,
            payload.get("productType"),
        )
        response = api.put(
            endpoint,
            params={"marketplaceIds": [marketplace_id]},
            json_data=payload,
        )

        return jsonify({
            "success": True,
            "sku": sku,
            "payload": payload,
            "validation": validation,
            "amazon_response": response,
        })

    except Exception as e:
        logger.exception("Final submit failed")
        return jsonify({
            "success": False,
            "error": str(e),
        }), 500
