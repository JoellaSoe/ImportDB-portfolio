"""GPSR contact matching and Listings Items patch payloads."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable


CONTACT_KINDS = ("manufacturer", "responsible_person")
KIND_ATTRIBUTES = {
    "manufacturer": "gpsr_manufacturer_reference",
    "responsible_person": "dsa_responsible_party_address",
}
GPSR_MARKETPLACE_IDS = {
    "A1RKKUPIHCS9HS",  # Spain
    "A13V1IB3VIYZZH",  # France
    "AMEN7PMS3EDWL",  # Belgium
    "A1805IZSGTT6HS",  # Netherlands
    "A1PA6795UKMFR9",  # Germany
    "APJ6JRA9NG5V4",  # Italy
    "A2NODRKZP88ZB9",  # Sweden
    "A1C3SOZRARQ6R3",  # Poland
}

_LEGAL_SUFFIXES = {
    "ag",
    "aps",
    "bv",
    "bva",
    "bvba",
    "co",
    "company",
    "corp",
    "corporation",
    "eu",
    "gmbh",
    "inc",
    "ireland",
    "ltd",
    "limited",
    "llc",
    "nv",
    "oy",
    "pty",
    "sa",
    "sarl",
    "sas",
    "se",
    "spa",
    "srl",
}


_REGIONAL_COMPANY_QUALIFIERS = {
    "europe",
    "european",
    "europa",
}

def normalize_text(value: Any) -> str:
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    unaccented = "".join(
        character
        for character in decomposed
        if not unicodedata.combining(character)
    )
    return re.sub(r"[^a-z0-9]+", " ", unaccented).strip()


def classify_contact_policy(policy: Any) -> str | None:
    normalized = normalize_text(policy)
    if (
        "manufacturer contact details" in normalized
        or "contactgegevens fabrikant" in normalized
    ):
        return "manufacturer"
    if (
        "responsible person contact details" in normalized
        or "contactgegevens verantwoordelijke persoon" in normalized
        or "contactgegevens van verantwoordelijke persoon" in normalized
    ):
        return "responsible_person"
    return None


def parse_compliance_exports(payloads: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    """Return unique manufacturer/responsible-person work rows from exports."""
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for payload in payloads:
        source_rows = payload.get("rows") if isinstance(payload, dict) else None
        if not isinstance(source_rows, list):
            raise ValueError("Each compliance JSON must contain a rows list")
        for row in source_rows:
            if not isinstance(row, dict):
                continue
            kind = classify_contact_policy(row.get("policy"))
            marketplace_id = str(row.get("marketplace_id") or "").strip()
            asin = str(row.get("asin") or "").strip().upper()
            sku = str(row.get("sku") or "").strip()
            if (
                kind not in CONTACT_KINDS
                or marketplace_id not in GPSR_MARKETPLACE_IDS
                or not asin
                or not sku
            ):
                continue
            key = (marketplace_id, sku.casefold(), asin, kind)
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                {
                    "marketplace_id": marketplace_id,
                    "country": str(row.get("country") or "").strip(),
                    "code": str(row.get("code") or "").strip().upper(),
                    "asin": asin,
                    "sku": sku,
                    "kind": kind,
                    "policy": str(row.get("policy") or "").strip(),
                    "product_title": str(row.get("product_title") or "").strip(),
                }
            )
    return rows


def load_json_exports(file_objects: Iterable[Any]) -> list[dict[str, Any]]:
    payloads = []
    for file_object in file_objects:
        raw = file_object.read()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8-sig")
        try:
            payload = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            name = getattr(file_object, "filename", "uploaded file")
            raise ValueError(f"{name} is not valid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("Compliance JSON must contain an object")
        payloads.append(payload)
    return payloads


def contact_id(kind: str, contact: dict[str, Any]) -> str:
    source = str(contact.get("raw_label") or contact.get("raw_text") or "")
    if not source:
        source = "|".join(
            str(contact.get(name) or "")
            for name in ("name_company", "address_line_1", "postal_code", "country")
        )
    # Amazon keeps two attribute types; internally both use one contact pool.
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return digest[:20]


def _prepare_registry(payload: dict[str, Any]) -> dict[str, Any]:
    for kind in CONTACT_KINDS:
        contacts = payload.get(kind)
        if not isinstance(contacts, list):
            contacts = []
            payload[kind] = contacts
        for contact in contacts:
            contact["contact_id"] = contact_id(kind, contact)
            contact.setdefault("email_or_url", "")
    return payload


def load_contact_registry(
    seed_path: str | Path,
    writable_path: str | Path,
) -> dict[str, Any]:
    seed = Path(seed_path)
    writable = Path(writable_path)
    source = writable if writable.is_file() else seed
    if not source.is_file():
        raise FileNotFoundError(f"GPSR contact registry not found: {source}")
    payload = json.loads(source.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("GPSR contact registry must contain an object")
    return _prepare_registry(payload)


def save_contact_identifier(
    registry: dict[str, Any],
    writable_path: str | Path,
    kind: str,
    selected_contact_id: str,
    identifier: str,
) -> dict[str, Any]:
    if kind not in CONTACT_KINDS:
        raise ValueError("Unsupported GPSR contact kind")
    identifier = validate_contact_identifier(identifier, kind)
    selected = None
    for registry_kind in CONTACT_KINDS:
        for contact in registry.get(registry_kind) or []:
            if contact_id(registry_kind, contact) == selected_contact_id:
                selected = contact
                break
        if selected is not None:
            break
    if selected is None:
        raise KeyError("GPSR contact not found")
    selected["email_or_url"] = identifier
    destination = Path(writable_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(
        json.dumps(registry, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(destination)
    return selected


def save_discovered_contact(
    registry: dict[str, Any],
    writable_path: str | Path,
    kind: str,
    contact: dict[str, Any],
) -> dict[str, Any]:
    """Persist an AI-researched contact, enriching an exact existing entry."""
    if kind not in CONTACT_KINDS:
        raise ValueError("Unsupported GPSR contact kind")

    name = str(contact.get("name_company") or "").strip()
    if not name:
        raise ValueError("A discovered GPSR contact requires a company name")
    identifier = validate_contact_identifier(contact.get("email_or_url"), kind)
    source_url = str(contact.get("source_url") or "").strip()
    if len(source_url) > 2000 or not re.fullmatch(
        r"https?://[^\s]+", source_url, flags=re.IGNORECASE
    ):
        raise ValueError(
            "A discovered GPSR contact requires a valid public source URL"
        )

    discovery_method = str(
        contact.get("discovery_method") or "ai_web_researched"
    ).strip()
    contacts = registry.setdefault(kind, [])
    normalized_name = normalize_text(name)
    existing_contacts = [
        existing
        for registry_kind in CONTACT_KINDS
        for existing in registry.get(registry_kind) or []
    ]
    selected = next(
        (
            existing
            for existing in existing_contacts
            if normalize_text(
                existing.get("name_company") or existing.get("name")
            )
            == normalized_name
        ),
        None,
    )
    if selected is None:
        selected = next(
            (
                existing
                for existing in existing_contacts
                if contact_match_score(
                    name,
                    existing.get("name_company") or existing.get("name"),
                )
                >= 0.94
            ),
            None,
        )
    if selected is None:
        selected = {
            "name_company": name,
            "address_line_1": "",
            "address_line_2": "",
            "city": "",
            "state_region": "",
            "postal_code": "",
            "country": "",
            "phone": "",
            "confidence": discovery_method,
            "notes": (
                f"Guessed manufacturer domain {source_url}."
                if discovery_method == "guessed_domain"
                else f"AI-researched from {source_url}; review before submission."
            ),
            "raw_label": f"ai_web_researched|{kind}|{name}|{source_url}",
            "source": source_url,
            "contact_type": kind,
        }
        contacts.append(selected)

    for field in (
        "address_line_1",
        "address_line_2",
        "city",
        "state_region",
        "postal_code",
        "country",
    ):
        value = str(contact.get(field) or "").strip()
        if value and not str(selected.get(field) or "").strip():
            selected[field] = value
    selected["email_or_url"] = identifier
    selected["contact_discovery_method"] = discovery_method
    if discovery_method == "guessed_domain":
        selected["guessed_contact_url"] = identifier
    else:
        selected["ai_source_url"] = source_url

    registry["counts"] = {
        registry_kind: len(registry.get(registry_kind) or [])
        for registry_kind in CONTACT_KINDS
    }
    registry["counts"]["total"] = sum(registry["counts"].values())
    destination = Path(writable_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(
        json.dumps(registry, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(destination)
    selected["contact_id"] = contact_id(kind, selected)
    return selected

def find_contact(
    registry: dict[str, Any],
    kind: str,
    selected_contact_id: str,
) -> dict[str, Any] | None:
    if kind not in CONTACT_KINDS:
        return None
    for registry_kind in CONTACT_KINDS:
        for contact in registry.get(registry_kind) or []:
            if contact_id(registry_kind, contact) == selected_contact_id:
                return contact
    return None


def _name_tokens(value: Any) -> list[str]:
    normalized = normalize_text(value)
    normalized = re.sub(
        r"\b(?:b\s+v|n\s+v|l\s+l\s+c|s\s+a|s\s+r\s+l|s\s+p\s+a|g\s+m\s+b\s+h)\b",
        lambda match: match.group(0).replace(" ", ""),
        normalized,
    )
    return [
        token
        for token in normalized.split()
        if token not in _LEGAL_SUFFIXES
        and token not in _REGIONAL_COMPANY_QUALIFIERS
    ]


def contact_match_score(manufacturer: str, contact_name: str) -> float:
    left = " ".join(_name_tokens(manufacturer))
    right = " ".join(_name_tokens(contact_name))
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    if min(len(left), len(right)) >= 5 and (left in right or right in left):
        return 0.94
    left_tokens = set(left.split())
    right_tokens = set(right.split())
    overlap = len(left_tokens & right_tokens) / max(len(left_tokens | right_tokens), 1)
    sequence = SequenceMatcher(None, left, right).ratio()
    return round((overlap * 0.62) + (sequence * 0.38), 4)


def guessed_contact_url(manufacturer: str) -> str:
    domain_label = "".join(_name_tokens(manufacturer))
    if not domain_label:
        raise ValueError("Cannot guess a contact URL without a manufacturer name")
    return f"https://{domain_label[:63]}.com"


def rank_contacts(
    registry: dict[str, Any],
    kind: str,
    manufacturer: str,
    limit: int = 8,
) -> list[dict[str, Any]]:
    ranked = []
    seen: set[str] = set()
    for registry_kind in CONTACT_KINDS:
        for contact in registry.get(registry_kind) or []:
            identifier = contact_id(registry_kind, contact)
            if identifier in seen:
                continue
            seen.add(identifier)
            name = str(
                contact.get("name_company") or contact.get("name") or ""
            ).strip()
            score = contact_match_score(manufacturer, name)
            ranked.append(
                {
                    "contact_id": identifier,
                    "name_company": name,
                    "address": contact_address(contact),
                    "email_or_url": str(
                        contact.get("email_or_url") or ""
                    ).strip(),
                    "score": score,
                    "_kind_priority": 0 if registry_kind == kind else 1,
                }
            )
    ranked.sort(
        key=lambda item: (
            -item["score"],
            item["_kind_priority"],
            normalize_text(item["name_company"]),
        )
    )
    selected = ranked[: max(1, int(limit))]
    for item in selected:
        item.pop("_kind_priority", None)
    return selected


def automatic_contact_match(ranked: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not ranked or ranked[0]["score"] < 0.82:
        return None
    return ranked[0]


def contact_address(contact: dict[str, Any]) -> str:
    values = [
        contact.get("address_line_1"),
        contact.get("address_line_2"),
        contact.get("postal_code"),
        contact.get("city"),
        contact.get("state_region"),
        contact.get("country"),
    ]
    return ", ".join(str(value).strip() for value in values if str(value or "").strip())


def validate_contact_identifier(identifier: Any, kind: str) -> str:
    value = str(identifier or "").strip()
    if not value:
        raise ValueError("Amazon requires the saved contact's email address or URL")
    maximum = 100 if kind == "manufacturer" else 1000
    if len(value) > maximum:
        raise ValueError(f"Contact identifier exceeds Amazon's {maximum}-character limit")
    is_email = bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value))
    is_url = bool(re.fullmatch(r"https?://[^\s]+", value, flags=re.IGNORECASE))
    if not is_email and not is_url:
        raise ValueError("Enter an email address or an http(s) URL")
    return value


def gpsr_attribute_name(kind: str) -> str:
    try:
        return KIND_ATTRIBUTES[kind]
    except KeyError as exc:
        raise ValueError("Unsupported GPSR contact kind") from exc


def schema_supports_gpsr_attribute(
    schema: dict[str, Any],
    kind: str,
) -> tuple[bool, str]:
    attribute_name = gpsr_attribute_name(kind)
    property_schema = (schema.get("properties") or {}).get(attribute_name)
    if not isinstance(property_schema, dict):
        return False, f"{attribute_name} is not available for this product type"
    item_properties = ((property_schema.get("items") or {}).get("properties") or {})
    value_name = (
        "gpsr_manufacturer_email_address"
        if kind == "manufacturer"
        else "value"
    )
    value_schema = item_properties.get(value_name)
    if not isinstance(value_schema, dict):
        return False, f"{attribute_name}.{value_name} is missing from Amazon's schema"
    if value_schema.get("editable") is False:
        return False, f"{attribute_name} is not editable for this listing"
    return True, ""


def build_gpsr_patch_payload(
    product_type: str,
    kind: str,
    identifier: str,
    marketplace_id: str,
) -> dict[str, Any]:
    identifier = validate_contact_identifier(identifier, kind)
    attribute_name = gpsr_attribute_name(kind)
    if kind == "manufacturer":
        value = [
            {
                "gpsr_manufacturer_email_address": identifier,
                "marketplace_id": marketplace_id,
            }
        ]
    else:
        value = [
            {
                "value": identifier,
                "marketplace_id": marketplace_id,
            }
        ]
    return {
        "productType": str(product_type or "").strip(),
        "patches": [
            {
                "op": "replace",
                "path": f"/attributes/{attribute_name}",
                "value": value,
            }
        ],
    }


def current_gpsr_values(attributes: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    value = (attributes or {}).get(gpsr_attribute_name(kind))
    return value if isinstance(value, list) else []


def preview_is_valid(response: dict[str, Any]) -> bool:
    issues = response.get("issues") or []
    has_errors = any(
        str(issue.get("severity") or "").upper() == "ERROR"
        for issue in issues
    )
    return str(response.get("status") or "").upper() == "VALID" and not has_errors
