from pathlib import Path
import sys


CURRENT_APP = Path(__file__).resolve().parents[1] / "current_app"
if str(CURRENT_APP) not in sys.path:
    sys.path.insert(0, str(CURRENT_APP))

from repair_swapped_listing_content import (  # noqa: E402
    add_source_attributes,
    build_content_patch,
    listing_asin,
    listing_product_type,
    preview_is_valid,
    required_attribute_names,
)


MARKETPLACE_ID = "A1RKKUPIHCS9HS"


def test_build_content_patch_preserves_localized_rows():
    attributes = {
        "item_name": [
            {"value": "Wrong market", "marketplace_id": "OTHER", "language_tag": "en_GB"},
            {"value": "Pythona", "marketplace_id": MARKETPLACE_ID, "language_tag": "es_ES"},
        ],
        "bullet_point": [
            {"value": "Bullet", "marketplace_id": MARKETPLACE_ID, "language_tag": "es_ES"}
        ],
        "product_description": [
            {"value": "Description", "marketplace_id": MARKETPLACE_ID, "language_tag": "es_ES"}
        ],
    }

    payload = build_content_patch("TOY_FIGURE", attributes, MARKETPLACE_ID)

    assert payload["productType"] == "TOY_FIGURE"
    assert [patch["path"] for patch in payload["patches"]] == [
        "/attributes/item_name",
        "/attributes/bullet_point",
        "/attributes/product_description",
    ]
    assert payload["patches"][0]["value"] == [
        {"value": "Pythona", "marketplace_id": MARKETPLACE_ID, "language_tag": "es_ES"}
    ]


def test_build_content_patch_refuses_partial_copy():
    attributes = {
        "item_name": [{"value": "Pythona", "marketplace_id": MARKETPLACE_ID}],
        "bullet_point": [{"value": "Bullet", "marketplace_id": MARKETPLACE_ID}],
    }

    try:
        build_content_patch("TOY_FIGURE", attributes, MARKETPLACE_ID)
    except ValueError as exc:
        assert "product_description" in str(exc)
    else:
        raise AssertionError("A partial content patch should have been rejected")


def test_listing_summary_helpers_and_preview_validation():
    listing = {
        "summaries": [
            {
                "marketplaceId": MARKETPLACE_ID,
                "asin": "B0TEST0019",
                "productType": "TOY_FIGURE",
            }
        ]
    }
    assert listing_asin(listing, MARKETPLACE_ID) == "B0TEST0019"
    assert listing_product_type(listing, MARKETPLACE_ID) == "TOY_FIGURE"
    assert preview_is_valid({"status": "VALID", "issues": []})
    assert not preview_is_valid(
        {"status": "VALID", "issues": [{"severity": "ERROR"}]}
    )


def test_required_attributes_are_added_from_the_matching_source():
    response = {
        "status": "INVALID",
        "issues": [
            {
                "severity": "ERROR",
                "attributeNames": ["manufacturer_minimum_age", "target_audience_keyword"],
            }
        ],
    }
    payload = {"productType": "TOY_FIGURE", "patches": []}
    source = {
        "manufacturer_minimum_age": [
            {"value": 4, "unit": "years", "marketplace_id": MARKETPLACE_ID}
        ],
        "target_audience_keyword": [
            {"value": "children", "marketplace_id": MARKETPLACE_ID}
        ],
    }

    names = required_attribute_names(response)
    added = add_source_attributes(payload, source, MARKETPLACE_ID, names)

    assert added == ["manufacturer_minimum_age", "target_audience_keyword"]
    assert [patch["path"] for patch in payload["patches"]] == [
        "/attributes/manufacturer_minimum_age",
        "/attributes/target_audience_keyword",
    ]
