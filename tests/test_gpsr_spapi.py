import json
from pathlib import Path

import pytest

from current_app.gpsr_spapi import (
    automatic_contact_match,
    build_gpsr_patch_payload,
    classify_contact_policy,
    contact_id,
    load_contact_registry,
    parse_compliance_exports,
    preview_is_valid,
    rank_contacts,
    save_contact_identifier,
    schema_supports_gpsr_attribute,
    validate_contact_identifier,
)


DE = "A1PA6795UKMFR9"


def _registry():
    return {
        "manufacturer": [
            {
                "name_company": "Funko LLC",
                "address_line_1": "2802 Wetmore Avenue",
                "city": "Everett",
                "country": "United States",
                "raw_label": "Funko LLC2802 Wetmore Avenue",
                "email_or_url": "manufacturer@example.com",
            }
        ],
        "responsible_person": [
            {
                "name_company": "Funko EU BV",
                "address_line_1": "Zuidplein 36",
                "city": "Amsterdam",
                "country": "Netherlands",
                "raw_label": "Funko EU BVZuidplein 36",
                "email_or_url": "",
            },
            {
                "name_company": "Unrelated Company",
                "address_line_1": "Other Street 1",
                "country": "Germany",
                "raw_label": "Unrelated CompanyOther Street 1",
                "email_or_url": "",
            },
        ],
    }


def test_policy_classification_supports_english_and_dutch():
    assert (
        classify_contact_policy("GPSR: manufacturer contact details")
        == "manufacturer"
    )
    assert (
        classify_contact_policy("VAPV: contactgegevens fabrikant")
        == "manufacturer"
    )
    assert (
        classify_contact_policy(
            "VAPV: contactgegevens van verantwoordelijke persoon"
        )
        == "responsible_person"
    )
    assert classify_contact_policy("GPSR: warning and safety information") is None


def test_compliance_exports_are_filtered_to_contact_rows_and_deduplicated():
    payload = {
        "rows": [
            {
                "marketplace_id": DE,
                "country": "Germany",
                "code": "DE",
                "asin": "b0test0008",
                "sku": "SKU-1",
                "policy": "GPSR: manufacturer contact details",
            },
            {
                "marketplace_id": DE,
                "country": "Germany",
                "code": "DE",
                "asin": "B0TEST0008",
                "sku": "SKU-1",
                "policy": "GPSR: manufacturer contact details",
            },
            {
                "marketplace_id": DE,
                "asin": "B0TEST0008",
                "sku": "SKU-1",
                "policy": "GPSR: warning and safety information",
            },
            {
                "marketplace_id": "A1F83G8C2ARO7P",
                "asin": "B0TEST0008",
                "sku": "SKU-UK",
                "policy": "GPSR: manufacturer contact details",
            },
        ]
    }

    rows = parse_compliance_exports([payload])

    assert rows == [
        {
            "marketplace_id": DE,
            "country": "Germany",
            "code": "DE",
            "asin": "B0TEST0008",
            "sku": "SKU-1",
            "kind": "manufacturer",
            "policy": "GPSR: manufacturer contact details",
            "product_title": "",
        }
    ]


def test_contact_matching_ignores_legal_suffixes_and_region_suffix():
    registry = _registry()

    manufacturer_ranked = rank_contacts(registry, "manufacturer", "Funko")
    responsible_ranked = rank_contacts(
        registry, "responsible_person", "Funko LLC"
    )

    assert automatic_contact_match(manufacturer_ranked)["name_company"] == "Funko LLC"
    assert automatic_contact_match(responsible_ranked)["name_company"] == "Funko EU BV"


def test_contact_identifier_is_saved_to_writable_registry(tmp_path: Path):
    seed = tmp_path / "seed.json"
    writable = tmp_path / "instance" / "gpsr.json"
    seed.write_text(json.dumps(_registry()), encoding="utf-8")
    registry = load_contact_registry(seed, writable)
    target = registry["responsible_person"][0]

    saved = save_contact_identifier(
        registry,
        writable,
        "responsible_person",
        contact_id("responsible_person", target),
        "responsible@example.com",
    )

    assert saved["email_or_url"] == "responsible@example.com"
    persisted = json.loads(writable.read_text(encoding="utf-8"))
    assert (
        persisted["responsible_person"][0]["email_or_url"]
        == "responsible@example.com"
    )


def test_gpsr_patch_payloads_match_amazon_product_type_schema():
    manufacturer = build_gpsr_patch_payload(
        "TABLETOP_GAME",
        "manufacturer",
        "manufacturer@example.com",
        DE,
    )
    responsible = build_gpsr_patch_payload(
        "TABLETOP_GAME",
        "responsible_person",
        "https://example.com/gpsr",
        DE,
    )

    assert manufacturer == {
        "productType": "TABLETOP_GAME",
        "patches": [
            {
                "op": "replace",
                "path": "/attributes/gpsr_manufacturer_reference",
                "value": [
                    {
                        "gpsr_manufacturer_email_address": "manufacturer@example.com",
                        "marketplace_id": DE,
                    }
                ],
            }
        ],
    }
    assert responsible["patches"][0]["value"] == [
        {"value": "https://example.com/gpsr", "marketplace_id": DE}
    ]


def test_schema_support_requires_editable_nested_gpsr_value():
    schema = {
        "properties": {
            "gpsr_manufacturer_reference": {
                "items": {
                    "properties": {
                        "gpsr_manufacturer_email_address": {"editable": True}
                    }
                }
            }
        }
    }

    assert schema_supports_gpsr_attribute(schema, "manufacturer") == (True, "")
    supported, reason = schema_supports_gpsr_attribute(
        schema, "responsible_person"
    )
    assert supported is False
    assert "dsa_responsible_party_address" in reason


def test_identifier_validation_and_preview_status():
    assert (
        validate_contact_identifier("contact@example.com", "manufacturer")
        == "contact@example.com"
    )
    assert (
        validate_contact_identifier("https://example.com/contact", "responsible_person")
        == "https://example.com/contact"
    )
    with pytest.raises(ValueError):
        validate_contact_identifier("not an identifier", "manufacturer")

    assert preview_is_valid({"status": "VALID", "issues": []})
    assert not preview_is_valid(
        {
            "status": "VALID",
            "issues": [{"severity": "ERROR", "message": "No"}],
        }
    )
    assert not preview_is_valid({"status": "ACCEPTED", "issues": []})
