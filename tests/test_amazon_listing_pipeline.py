import io
import json
import sys
import unittest
import os
import re
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from flask import Flask
from flask_login import LoginManager, UserMixin
from itsdangerous import BadSignature


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "current_app"
sys.path.insert(0, str(APP_DIR))

from routes import amazon_listings


MARKETPLACE_DE = "A1PA6795UKMFR9"


def _listing_schema():
    localized_text = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "language_tag": {"type": "string"},
                "marketplace_id": {"type": "string"},
            },
        },
    }
    return {
        "properties": {
            "bullet_point": localized_text,
            "product_description": localized_text,
            "batteries_required": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "value": {"type": "boolean"},
                        "marketplace_id": {"type": "string"},
                    },
                },
            },
            "supplier_declared_dg_hz_regulation": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "value": {
                            "type": "string",
                            "enum": ["not_applicable", "ghs"],
                        },
                        "marketplace_id": {"type": "string"},
                    },
                },
            },
            "item_package_weight": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "value": {"type": "number"},
                        "unit": {
                            "type": "string",
                            "enum": ["grams", "kilograms"],
                            "enumNames": ["Grams", "Kilograms"],
                        },
                        "marketplace_id": {"type": "string"},
                    },
                },
            },
            "item_package_dimensions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        dimension: {
                            "type": "object",
                            "properties": {
                                "value": {"type": "number"},
                                "unit": {"type": "string", "enum": ["centimeters"]},
                            },
                        }
                        for dimension in ("length", "width", "height")
                    },
                },
            },
            "list_price": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "currency": {"type": "string", "enum": ["EUR"]},
                        "value_with_tax": {"type": "number"},
                        "marketplace_id": {"type": "string"},
                    },
                },
            },
            "pegi_rating": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "rating": {
                            "type": "string",
                            "enum": ["not_pegi_rated", "unknown"],
                        },
                        "descriptors": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "marketplace_id": {"type": "string"},
                    },
                },
            },
            "language": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {
                            "type": "string",
                            "enum": ["original", "unknown"],
                        },
                        "value": {
                            "type": "string",
                            "enum": ["english", "german"],
                        },
                        "marketplace_id": {"type": "string"},
                    },
                },
            },
            "material": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "value": {
                            "type": "string",
                            "anyOf": [
                                {"type": "string"},
                                {"type": "string", "enum": ["Polyester"]},
                            ],
                        },
                        "marketplace_id": {"type": "string"},
                    },
                },
            },
        },
    }


class _User(UserMixin):
    def __init__(self, user_id):
        self.id = str(user_id)


class AmazonListingPipelineTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.config.update(SECRET_KEY="listing-test-secret", TESTING=True)
        self.app.register_blueprint(amazon_listings.amazon_bp)

        login_manager = LoginManager(self.app)

        @login_manager.user_loader
        def load_user(user_id):
            return _User(user_id)

        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["_user_id"] = "7"
            session["_fresh"] = True

    def test_random_sku_uses_compact_amazon_style_format(self):
        with patch.object(
            amazon_listings.secrets,
            "choice",
            side_effect=list("NS3QVCRX4R"),
        ):
            sku = amazon_listings.generate_random_sku()

        self.assertEqual(sku, "NS3-QVCR-X4R")
        self.assertRegex(sku, r"^[A-Z0-9]{3}-[A-Z0-9]{4}-[A-Z0-9]{3}$")

    def test_sku_suggestion_does_not_require_a_product_name(self):
        response = self.client.get("/amazon/sku/suggest")

        self.assertEqual(response.status_code, 200)
        self.assertRegex(
            response.get_json()["sku"],
            r"^[A-Z0-9]{3}-[A-Z0-9]{4}-[A-Z0-9]{3}$",
        )

    def test_listing_review_refresh_preserves_multiple_marketplaces(self):
        markets = [MARKETPLACE_DE, "A1F83G8C2ARO7P"]
        with patch.object(amazon_listings, "review_directory"), patch.object(amazon_listings, "queue_refresh"):
            response = self.client.post("/amazon/gpsr/refresh", query_string={"market": markets, "view": "all"})

        self.assertEqual(response.status_code, 303)
        destination = urlsplit(response.location)
        self.assertEqual(destination.path, "/amazon/gpsr")
        self.assertEqual(parse_qs(destination.query), {"market": markets, "view": ["all"]})

    def test_payload_uses_schema_fields_without_inventing_safety_answers(self):
        payload = amazon_listings._build_listing_submission_payload(
            marketplace_id=MARKETPLACE_DE,
            region="EU",
            product_type="TOYS_AND_GAMES",
            base_data={
                "item_name": "Test product",
                "brand": "Test Brand",
                "manufacturer": "Test Maker",
                "external_id": "810087213480",
                "external_id_type": "upc",
                "price": "19.95",
            },
            dynamic_values={
                "bullet_point": ["First feature", "Second feature"],
            },
            definition={},
            schema=_listing_schema(),
        )

        attributes = payload["attributes"]
        self.assertEqual(payload["productType"], "TOYS_AND_GAMES")
        self.assertEqual(
            attributes["externally_assigned_product_identifier"][0]["value"],
            "810087213480",
        )
        self.assertEqual(attributes["item_name"][0]["language_tag"], "de_DE")
        self.assertEqual(
            [row["value"] for row in attributes["bullet_point"]],
            ["First feature", "Second feature"],
        )
        self.assertNotIn("batteries_required", attributes)
        self.assertNotIn("supplier_declared_dg_hz_regulation", attributes)

    def test_us_catalog_source_is_normalized_for_a_target_draft(self):
        catalog_item = {
            "asin": "B0TEST0016",
            "summaries": [{
                "itemName": "US source title",
                "brandName": "Source Brand",
            }],
            "attributes": {
                "manufacturer": [{"value": "Source Manufacturer"}],
                "batteries_required": [{"value": False}],
                "supplier_declared_dg_hz_regulation": [{"value": "not_applicable"}],
                "item_package_weight": [{"value": 0.431, "unit": "kilograms"}],
                "item_package_dimensions": [{
                    "length": {"value": 6.4, "unit": "centimeters"},
                    "width": {"value": 13.3, "unit": "centimeters"},
                    "height": {"value": 20.6, "unit": "centimeters"},
                }],
                "material": [{"value": "Plush"}],
                "manufacturer_minimum_age": [{"value": 36}],
                "bullet_point": [{"value": "Source bullet"}],
                "product_description": [{"value": "Source description"}],
            },
            "identifiers": [{
                "marketplaceId": amazon_listings.US_MARKETPLACE_ID,
                "identifiers": [
                    {"identifierType": "UPC", "identifier": "810087213480"},
                    {"identifierType": "EAN", "identifier": "0810087213480"},
                ],
            }],
            "productTypes": [{"productType": "TOYS_AND_GAMES"}],
            "images": [{
                "marketplaceId": amazon_listings.US_MARKETPLACE_ID,
                "images": [{
                    "variant": "MAIN",
                    "link": "https://example.test/main.jpg",
                    "width": 1000,
                    "height": 1000,
                }],
            }],
        }
        source = amazon_listings._normalize_catalog_source(catalog_item)

        self.assertEqual(source["asin"], "B0TEST0016")
        self.assertEqual(source["item_name"], "US source title")
        self.assertEqual(source["brand"], "Source Brand")
        self.assertEqual(source["manufacturer"], "Source Manufacturer")
        self.assertEqual(source["external_id_type"], "upc")
        self.assertEqual(source["external_id"], "810087213480")
        self.assertEqual(source["product_type"], "TOYS_AND_GAMES")
        self.assertEqual(source["image"], "https://example.test/main.jpg")
        self.assertIs(source["reusable_values"]["batteries_required"], False)
        self.assertEqual(
            source["reusable_values"]["item_package_weight"],
            {"value": 0.431, "unit": "kilograms"},
        )
        self.assertEqual(
            source["reusable_values"]["item_package_dimensions"]["height"],
            20.6,
        )
        self.assertEqual(source["reusable_values"]["material"], "Plush")
        self.assertEqual(source["reusable_values"]["manufacturer_minimum_age"], 36)
        self.assertEqual(source["source_content"]["bullet_point"], ["Source bullet"])

        with patch.object(
            amazon_listings.amazon_api_na,
            "get",
            return_value=catalog_item,
        ) as catalog_get:
            response = self.client.post(
                "/amazon/import-us-catalog-product",
                json={"asin": "B0TEST0016"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["source"]["external_id"], "810087213480")
        self.assertEqual(
            catalog_get.call_args.args[0],
            "catalog/2022-04-01/items/B0TEST0016",
        )
        self.assertEqual(
            catalog_get.call_args.kwargs["params"]["marketplaceIds"],
            [amazon_listings.US_MARKETPLACE_ID],
        )

    def test_payload_includes_explicit_safety_answers(self):
        payload = amazon_listings._build_listing_submission_payload(
            marketplace_id=MARKETPLACE_DE,
            region="EU",
            product_type="TOYS_AND_GAMES",
            base_data={},
            dynamic_values={
                "batteries_required": True,
                "supplier_declared_dg_hz_regulation": "not_applicable",
            },
            definition={},
            schema=_listing_schema(),
        )

        attributes = payload["attributes"]
        self.assertIs(attributes["batteries_required"][0]["value"], True)
        self.assertEqual(
            attributes["supplier_declared_dg_hz_regulation"][0]["value"],
            "not_applicable",
        )

    def test_complex_amazon_fields_keep_their_structured_types(self):
        schema = _listing_schema()
        required = set(schema["properties"])

        expected_types = {
            "batteries_required": "boolean_select_object",
            "item_package_weight": "measurement",
            "item_package_dimensions": "dimensions",
            "list_price": "money",
            "pegi_rating": "rating",
            "language": "language",
        }
        for name, expected_type in expected_types.items():
            config = amazon_listings._schema_field_config(
                name, schema, required, definition={}
            )
            self.assertEqual(config["ui_type"], expected_type, name)

        payload = amazon_listings._build_listing_submission_payload(
            marketplace_id=MARKETPLACE_DE,
            region="EU",
            product_type="PHYSICAL_VIDEO_GAME_SOFTWARE",
            base_data={},
            dynamic_values={
                "item_package_weight": {"value": "250", "unit": "grams"},
                "item_package_dimensions": {
                    "length": "10",
                    "width": "8",
                    "height": "12",
                    "unit": "centimeters",
                },
                "list_price": "24.99",
                "pegi_rating": "not_pegi_rated",
                "language": {"value": "english", "type": "original"},
                "material": "Plush",
            },
            definition={},
            schema=schema,
        )
        attributes = payload["attributes"]
        self.assertEqual(attributes["item_package_weight"][0]["unit"], "grams")
        self.assertEqual(
            attributes["item_package_dimensions"][0]["height"],
            {"value": 12.0, "unit": "centimeters"},
        )
        self.assertEqual(attributes["list_price"][0]["value_with_tax"], 24.99)
        self.assertEqual(
            attributes["pegi_rating"][0]["rating"],
            "not_pegi_rated",
        )
        self.assertEqual(
            attributes["language"][0],
            {
                "value": "english",
                "type": "original",
                "marketplace_id": MARKETPLACE_DE,
            },
        )
        material_config = amazon_listings._schema_field_config(
            "material", schema, required, definition={}
        )
        self.assertTrue(material_config["allow_custom_value"])

    def test_localization_returns_structured_copy_only(self):
        parsed = amazon_listings.LocalizedListingContent(
            item_name="Lokalisierter Titel",
            bullet_point=["FIRST POINT: Erster Punkt", "Zweiter Punkt"],
            product_description="Lokalisierte Beschreibung",
        )
        openai_client = Mock()
        openai_client.responses.parse.return_value = Mock(output_parsed=parsed)

        source = {
            "item_name": "Source title",
            "brand": "Source Brand",
            "source_content": {
                "bullet_point": ["First point", "Second point"],
                "product_description": "Source description",
            },
        }

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}), patch.object(
            amazon_listings,
            "OpenAI",
            return_value=openai_client,
        ):
            response = self.client.post(
                "/amazon/localize-listing-content",
                json={"marketplace_id": MARKETPLACE_DE, "source": source},
            )

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["target_language"], "German")
        self.assertEqual(data["content"]["item_name"], "Lokalisierter Titel")
        self.assertEqual(
            data["content"]["bullet_point"],
            ["Erster Punkt", "Zweiter Punkt"],
        )
        parse_call = openai_client.responses.parse.call_args
        self.assertEqual(parse_call.kwargs["model"], "gpt-5.4-mini")
        self.assertIs(
            parse_call.kwargs["text_format"],
            amazon_listings.LocalizedListingContent,
        )
        self.assertIn("do not add features", parse_call.kwargs["input"])

    def test_signed_preview_rejects_changes_and_other_users(self):
        claims = {
            "user_id": "7",
            "marketplace_id": MARKETPLACE_DE,
            "seller_id": "SELLER",
            "sku": "SKU-1",
            "payload": {"productType": "TOYS_AND_GAMES", "attributes": {}},
        }

        with self.app.app_context():
            token = amazon_listings._sign_listing_preview(claims)
            self.assertEqual(
                amazon_listings._load_listing_preview(token, "7"),
                claims,
            )
            with self.assertRaises(BadSignature):
                amazon_listings._load_listing_preview(token, "8")
            with self.assertRaises(BadSignature):
                amazon_listings._load_listing_preview(token + "changed", "7")

    def test_preview_requires_accepted_status_without_errors(self):
        self.assertTrue(amazon_listings._preview_can_submit({
            "status": "VALID",
            "issues": [],
        }))
        self.assertTrue(amazon_listings._preview_can_submit({
            "status": "ACCEPTED",
            "issues": [{"severity": "WARNING"}],
        }))
        self.assertFalse(amazon_listings._preview_can_submit({
            "status": "ACCEPTED",
            "issues": [{"severity": "ERROR"}],
        }))
        self.assertFalse(amazon_listings._preview_can_submit({
            "status": "INVALID",
            "issues": [],
        }))

    def test_offer_only_payload_matches_existing_asin(self):
        payload = amazon_listings._build_offer_only_submission_payload(
            marketplace_id=MARKETPLACE_DE,
            region="EU",
            source_asin="B0TEST0016",
            base_data={"price": 29.99},
            dynamic_values={
                "batteries_required": False,
                "supplier_declared_dg_hz_regulation": "not_applicable",
            },
        )

        self.assertEqual(payload["productType"], "PRODUCT")
        self.assertEqual(payload["requirements"], "LISTING_OFFER_ONLY")
        attributes = payload["attributes"]
        self.assertEqual(
            attributes["merchant_suggested_asin"][0]["value"],
            "B0TEST0016",
        )
        self.assertIs(attributes["batteries_required"][0]["value"], False)
        self.assertEqual(
            attributes["supplier_declared_dg_hz_regulation"][0]["value"],
            "not_applicable",
        )

    def test_product_type_conflict_is_detected_by_issue_code(self):
        preview = {
            "issues": [{
                "code": "101067",
                "message": (
                    "Le type de produit de l'ASIN PHYSICAL_VIDEO_GAME_SOFTWARE "
                    "ne correspond pas."
                ),
            }],
        }
        self.assertTrue(amazon_listings._preview_has_issue_code(preview, "101067"))
        self.assertEqual(
            amazon_listings._required_product_type_from_conflict(preview),
            "PHYSICAL_VIDEO_GAME_SOFTWARE",
        )
        self.assertFalse(amazon_listings._preview_has_issue_code({
            "issues": [{"code": "90220"}],
        }, "101067"))

    def test_final_submission_requires_preview_and_confirmation(self):
        missing_preview = self.client.post(
            "/amazon/final-submit-listing",
            json={"confirmed": True},
        )
        self.assertEqual(missing_preview.status_code, 400)

        with self.app.app_context():
            token = amazon_listings._sign_listing_preview({
                "user_id": "7",
                "marketplace_id": MARKETPLACE_DE,
                "seller_id": "SELLER",
                "sku": "SKU-1",
                "payload": {"productType": "TOYS_AND_GAMES", "attributes": {}},
            })

        missing_confirmation = self.client.post(
            "/amazon/final-submit-listing",
            json={"preview_token": token},
        )
        self.assertEqual(missing_confirmation.status_code, 400)

    def test_legacy_endpoint_cannot_submit_directly(self):
        response = self.client.post(
            "/amazon/create-new-catalog-product",
            json={
                "marketplace_id": MARKETPLACE_DE,
                "product_type": "TOYS_AND_GAMES",
                "sku": "LEGACY-SKU",
                "product_data": {"item_name": "Unsafe direct submission"},
                "mode": "submit",
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn("Direct submission", response.get_json()["error"])

    def test_gpsr_plan_counts_rows_with_missing_manufacturer(self):
        export = {
            "rows": [
                {
                    "marketplace_id": MARKETPLACE_DE,
                    "country": "Germany",
                    "code": "DE",
                    "asin": "B0TEST0001",
                    "sku": "GPSR-SKU-1",
                    "policy": "GPSR: manufacturer contact details",
                }
            ]
        }
        registry = {"manufacturer": [], "responsible_person": []}

        with (
            patch.object(amazon_listings, "_load_gpsr_registry", return_value=registry),
            patch.object(
                amazon_listings,
                "_gpsr_product_context_by_asin",
                return_value={},
            ),
        ):
            response = self.client.post(
                "/amazon/gpsr/plan",
                data={
                    "files": (
                        io.BytesIO(json.dumps(export).encode("utf-8")),
                        "policy_compliance_DE_latest.json",
                    )
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["counts"]["total"], 1)
        self.assertEqual(payload["counts"]["manufacturer_missing"], 1)
        self.assertEqual(payload["counts"]["contact_review_required"], 0)

    def test_final_submission_revalidates_and_sends_exact_signed_payload(self):
        payload = {
            "productType": "TOYS_AND_GAMES",
            "requirements": "LISTING",
            "attributes": {"item_name": [{"value": "Exact payload"}]},
        }
        with self.app.app_context():
            token = amazon_listings._sign_listing_preview({
                "user_id": "7",
                "marketplace_id": MARKETPLACE_DE,
                "region": "EU",
                "seller_id": "SELLER",
                "sku": "SKU-EXACT",
                "payload": payload,
            })

        api = Mock()
        api.seller_id = "SELLER"
        api.put.side_effect = [
            {"status": "ACCEPTED", "issues": []},
            {"status": "ACCEPTED", "submissionId": "submission-1"},
        ]

        with patch.object(
            amazon_listings,
            "_get_amazon_api_for_marketplace",
            return_value=api,
        ):
            response = self.client.post(
                "/amazon/final-submit-listing",
                json={"preview_token": token, "confirmed": True},
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["success"])
        self.assertEqual(api.put.call_count, 2)
        self.assertEqual(api.put.call_args_list[0].kwargs["json_data"], payload)
        self.assertEqual(api.put.call_args_list[1].kwargs["json_data"], payload)
        self.assertEqual(
            api.put.call_args_list[0].kwargs["params"]["mode"],
            "VALIDATION_PREVIEW",
        )
        self.assertNotIn("mode", api.put.call_args_list[1].kwargs["params"])


if __name__ == "__main__":
    unittest.main()
