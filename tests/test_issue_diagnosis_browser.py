from issue_diagnosis_browser import (
    customer_product_url,
    diagnostic_control_is_back,
    diagnostic_control_is_branch,
    navigation_control_is_safe,
    normalized_gpsr_requirements,
    prioritize_marketplace_screenshots,
    seller_inventory_url,
    seller_region_entry,
)


MARKETPLACE = {
    "id": "A1PA6795UKMFR9",
    "country": "Germany",
    "code": "DE",
    "domain": "sellercentral.amazon.de",
}


def test_seller_inventory_url_opens_stable_manage_products_page():
    url = seller_inventory_url(MARKETPLACE, "B0TEST0006")
    assert url == "https://sellercentral.amazon.de/amazonsell/manage-products"


def test_customer_product_url_uses_the_retail_domain():
    assert customer_product_url(MARKETPLACE, "B0TEST0006") == (
        "https://www.amazon.de/dp/B0TEST0006"
    )


def test_european_marketplaces_use_de_region_and_switcher():
    france = {
        "id": "A13V1IB3VIYZZH",
        "country": "France",
        "code": "FR",
        "domain": "sellercentral.amazon.fr",
    }
    region = seller_region_entry(france)
    assert region["code"] == "DE"
    assert seller_inventory_url(region, "B0TEST0006").startswith(
        "https://sellercentral.amazon.de/"
    )


def test_north_american_marketplaces_use_us_region_and_switcher():
    mexico = {
        "id": "A1AM78C64UM0Y8",
        "country": "Mexico",
        "code": "MX",
        "domain": "sellercentral.amazon.com.mx",
    }
    region = seller_region_entry(mexico)
    assert region["code"] == "US"
    assert seller_inventory_url(region, "B0TEST0006").startswith(
        "https://sellercentral.amazon.com/"
    )


def test_read_only_listing_controls_can_be_offered_to_ai():
    assert navigation_control_is_safe(
        {
            "label": "Review blocked reason",
            "href": "javascript:void(0)",
            "tag": "A",
            "in_target_context": True,
            "in_panel": False,
        }
    )
    assert navigation_control_is_safe(
        {
            "label": "Address listing violation",
            "href": "",
            "tag": "BUTTON",
            "in_target_context": True,
            "in_panel": True,
        }
    )
    assert navigation_control_is_safe(
        {
            "label": "Back",
            "href": "",
            "tag": "BUTTON",
            "in_target_context": True,
            "in_panel": True,
        }
    )


def test_state_changing_controls_are_never_followed():
    for label in (
        "Save and finish",
        "Submit appeal",
        "Activate listing",
        "Replenish inventory",
        "Delete listing",
        "Acknowledge violation",
    ):
        assert not navigation_control_is_safe(
            {
                "label": label,
                "href": "",
                "tag": "BUTTON",
                "in_target_context": True,
                "in_panel": True,
            }
        )
    assert not navigation_control_is_safe(
        {"label": "open drop-down", "href": "", "tag": "BUTTON"}
    )
    assert not navigation_control_is_safe(
        {
            "label": "Disney product title",
            "href": "https://www.amazon.de/dp/B0TEST0009",
            "tag": "A",
        }
    )


def test_multilingual_gpsr_labels_normalize_to_three_requirement_types():
    requirements = normalized_gpsr_requirements(
        "GPSR: Responsible Person contact details",
        "VAPV: contactgegevens fabrikant",
        "VAPV: waarschuwings- en veiligheidsinformatie",
    )
    assert [item["type"] for item in requirements] == [
        "manufacturer_contact_details",
        "responsible_person_contact_details",
        "warning_and_safety_information",
    ]


def test_generic_help_reference_does_not_create_extra_gpsr_requirements():
    requirements = normalized_gpsr_requirements(
        "Refer to our Submitting manufacturer, Responsible Person, "
        "and warning and safety information help page."
    )
    assert requirements == []


def test_violation_branches_and_back_controls_are_recognized():
    assert diagnostic_control_is_branch({"label": "Address listing violation"})
    assert diagnostic_control_is_branch({"label": "Warning and safety images"})
    assert diagnostic_control_is_back({"label": "Terug"})
    assert not diagnostic_control_is_branch({"label": "Asmodee Group"})


def test_screenshot_selection_reserves_one_diagnostic_view_per_marketplace():
    screenshots = [
        {"label": "DE Seller Central Manage Inventory", "data_url": "de-list"},
        {"label": "DE Seller Central diagnostic step 1", "data_url": "de-diag"},
        {"label": "DE customer-facing product page", "data_url": "de-customer"},
        {"label": "ES Seller Central Manage Inventory", "data_url": "es-list"},
        {"label": "ES Seller Central diagnostic step 1", "data_url": "es-diag"},
    ]
    selected = prioritize_marketplace_screenshots(
        screenshots,
        ["DE", "ES"],
        limit=2,
    )
    assert [item["data_url"] for item in selected] == ["de-diag", "es-diag"]
