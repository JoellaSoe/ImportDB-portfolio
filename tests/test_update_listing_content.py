import json
from pathlib import Path
import sys


CURRENT_APP = Path(__file__).resolve().parents[1] / "current_app"
if str(CURRENT_APP) not in sys.path:
    sys.path.insert(0, str(CURRENT_APP))

from update_listing_content import (  # noqa: E402
    DEFAULT_CONTENT_FILE,
    MARKETPLACES,
    TITLE_LIMIT,
    build_content_patch,
    has_title_catalog_conflict,
    load_content,
    remove_title_patch,
)


def test_all_localized_titles_and_content_are_complete():
    config = load_content(DEFAULT_CONTENT_FILE)

    assert config["asin"] == "EXAMPLE001"
    for marketplace in MARKETPLACES:
        localized = config["content"][marketplace["content"]]
        assert len(localized["title"]) <= TITLE_LIMIT
        assert len(localized["bullet_points"]) == 5
        assert localized["description"]


def test_patch_uses_marketplace_locale_and_only_copy_attributes():
    config = load_content(DEFAULT_CONTENT_FILE)
    marketplace = next(row for row in MARKETPLACES if row["code"] == "DE")
    payload = build_content_patch(
        "TOY_FIGURE",
        marketplace,
        config["content"]["de"],
    )

    assert payload["productType"] == "TOY_FIGURE"
    assert [row["path"] for row in payload["patches"]] == [
        "/attributes/item_name",
        "/attributes/bullet_point",
        "/attributes/product_description",
    ]
    assert payload["patches"][0]["value"][0]["language_tag"] == "de_DE"
    assert payload["patches"][0]["value"][0]["marketplace_id"] == marketplace["id"]


def test_content_file_is_valid_json():
    data = json.loads(DEFAULT_CONTENT_FILE.read_text(encoding="utf-8"))
    assert data["content"]["en"]["title"].startswith("Example Toy")


def test_title_catalog_conflict_can_fall_back_to_body_copy():
    response = {
        "status": "INVALID",
        "issues": [
            {
                "code": "8541",
                "severity": "ERROR",
                "attributeNames": ["item_name"],
            }
        ],
    }
    payload = {
        "patches": [
            {"path": "/attributes/item_name"},
            {"path": "/attributes/bullet_point"},
            {"path": "/attributes/product_description"},
        ]
    }

    assert has_title_catalog_conflict(response)
    remove_title_patch(payload)
    assert [row["path"] for row in payload["patches"]] == [
        "/attributes/bullet_point",
        "/attributes/product_description",
    ]
