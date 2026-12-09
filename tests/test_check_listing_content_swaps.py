from check_listing_content_swaps import (
    ListingCopy,
    build_report,
    classify_copy,
    extract_listing_copy,
)


ASIN_A = "B0TEST0019"
ASIN_B = "B0TEST0020"
US_ID = "ATVPDKIKX0DER"
DE_ID = "A1PA6795UKMFR9"


def _attribute(value, marketplace_id):
    return {"value": value, "marketplace_id": marketplace_id, "language_tag": "en_US"}


def _payload(asin, marketplace_rows):
    attributes = {"item_name": [], "bullet_point": [], "product_description": []}
    for marketplace_id, title, bullets, description in marketplace_rows:
        attributes["item_name"].append(_attribute(title, marketplace_id))
        attributes["bullet_point"].extend(
            _attribute(bullet, marketplace_id) for bullet in bullets
        )
        attributes["product_description"].append(_attribute(description, marketplace_id))
    return {"asin": asin, "attributes": attributes, "summaries": []}


def test_extract_listing_copy_filters_values_by_marketplace():
    payload = _payload(
        ASIN_A,
        [
            (US_ID, "Red Dragon Figure", ["Includes red wings"], "A red dragon toy."),
            (DE_ID, "Rote Drachenfigur", ["Mit roten Fluegeln"], "Ein roter Drache."),
        ],
    )

    copy = extract_listing_copy(payload, ASIN_A, DE_ID)

    assert copy.found is True
    assert copy.title == "Rote Drachenfigur"
    assert copy.bullet_points == ["Mit roten Fluegeln"]
    assert copy.description == "Ein roter Drache."


def test_classify_copy_detects_copy_from_other_asin():
    expected = ListingCopy(
        ASIN_A,
        US_ID,
        "Red Dragon Collectible Figure",
        ["Includes red wings and flame accessory"],
        "A detailed red dragon figure.",
        True,
    )
    other = ListingCopy(
        ASIN_B,
        US_ID,
        "Blue Castle Playset",
        ["Includes blue towers and drawbridge"],
        "A large blue castle playset.",
        True,
    )
    candidate = ListingCopy(
        ASIN_A,
        DE_ID,
        other.title,
        list(other.bullet_points),
        other.description,
        True,
    )

    result = classify_copy(candidate, expected, other)

    assert result["verdict"] == "likely_swapped"
    assert result["other_score"] > result["expected_score"]


def test_build_report_detects_pair_swap():
    marketplaces = [
        {"id": US_ID, "country": "United States", "code": "US", "region": "NA"},
        {"id": DE_ID, "country": "Germany", "code": "DE", "region": "EU"},
    ]
    payloads = {
        f"{US_ID}:{ASIN_A}": _payload(
            ASIN_A,
            [(US_ID, "Red Dragon Collectible Figure", ["Red wings"], "Red dragon toy")],
        ),
        f"{US_ID}:{ASIN_B}": _payload(
            ASIN_B,
            [(US_ID, "Blue Castle Playset", ["Blue towers"], "Blue castle toy")],
        ),
        f"{DE_ID}:{ASIN_A}": _payload(
            ASIN_A,
            [(DE_ID, "Blue Castle Playset", ["Blue towers"], "Blue castle toy")],
        ),
        f"{DE_ID}:{ASIN_B}": _payload(
            ASIN_B,
            [(DE_ID, "Red Dragon Collectible Figure", ["Red wings"], "Red dragon toy")],
        ),
    }

    report = build_report([ASIN_A, ASIN_B], marketplaces, payloads, {})

    de = next(row for row in report["marketplaces"] if row["marketplace"]["code"] == "DE")
    assert de["verdict"] == "pair_likely_swapped"
