import ast
import logging
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP_PATH = ROOT / "current_app" / "amazon_listing_data.py"
ROUTE_PATH = ROOT / "current_app" / "routes" / "legacy_amazon_listings.py"
TEMPLATE_PATH = ROOT / "current_app" / "templates" / "delete_listings.html"


def _load_functions(*names, extra_globals=None):
    tree = ast.parse(APP_PATH.read_text(encoding="utf-8"))
    selected = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    namespace = {"logging": logging}
    namespace.update(extra_globals or {})
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(APP_PATH), "exec"), namespace)
    return namespace


class FakeAmazonApi:
    seller_id = "SELLER"

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, endpoint, params=None):
        self.calls.append((endpoint, dict(params or {})))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class AmazonBulkDeleteTests(unittest.TestCase):
    def test_internal_inventory_is_found_from_sku_and_adjusted_for_sets(self):
        calls = []

        def fake_fetch_all(sql, params=()):
            calls.append((sql, params))
            if "FROM skus" in sql:
                return [{"asin": "B0TEST0006"}]
            return [{
                "idProductInfo": 10,
                "ASIN": "B0TEST0006",
                "ASIN_US": None,
                "ProductTitle": "Set product",
                "inventory_item_id": 20,
                "inventory_multiplier": 2,
                "Importtoys": 9,
                "GlobalUSA": 4,
                "Amazon": 2,
                "Zapfilment": 0,
                "outbound": 3,
                "printed_usa": 1,
                "stelling_count": 2,
            }]

        namespace = _load_functions(
            "_internal_inventory_for_listing_search",
            extra_globals={"fetch_all": fake_fetch_all},
        )

        products = namespace["_internal_inventory_for_listing_search"](
            "SELLER-SKU",
            "SKU",
            [],
        )

        self.assertEqual(len(calls), 2)
        self.assertEqual(products[0]["Importtoys"], 4)
        self.assertEqual(products[0]["GlobalUSA"], 4)
        self.assertEqual(products[0]["outbound"], 3)
        self.assertEqual(products[0]["printed_usa"], 1)
        self.assertEqual(products[0]["stelling_count"], 2)

    def test_internal_inventory_uses_live_amazon_asin_for_sku_lookup(self):
        calls = []

        def fake_fetch_all(sql, params=()):
            calls.append((sql, params))
            if "FROM skus" in sql:
                return []
            return []

        namespace = _load_functions(
            "_internal_inventory_for_listing_search",
            extra_globals={"fetch_all": fake_fetch_all},
        )

        namespace["_internal_inventory_for_listing_search"](
            "SELLER-SKU",
            "SKU",
            [{"asin": "B0TEST0006"}],
        )

        self.assertEqual(len(calls), 2)
        self.assertIn("B0TEST0006", calls[1][1])

    def test_listing_search_uses_live_amazon_pages_and_real_condition(self):
        marketplace_id = "ATVPDKIKX0DER"
        fake_api = FakeAmazonApi([
            {
                "items": [{
                    "sku": "USED-SKU-1",
                    "summaries": [{
                        "marketplaceId": marketplace_id,
                        "asin": "B0TEST0006",
                        "conditionType": "used_very_good",
                        "status": ["BUYABLE"],
                        "itemName": "Used product",
                    }],
                    "fulfillmentAvailability": [{"quantity": 0}],
                }],
                "pagination": {"nextToken": "NEXT"},
            },
            {
                "items": [{
                    "sku": "OPEN-BOX-SKU",
                    "summaries": [{
                        "marketplaceId": marketplace_id,
                        "asin": "B0TEST0006",
                        "conditionType": "new_open_box",
                        "status": [],
                        "itemName": "Open-box product",
                    }],
                    "fulfillmentAvailability": [{"quantity": 2}],
                }],
            },
        ])
        marketplaces = [{
            "id": marketplace_id,
            "code": "US",
            "country": "United States",
        }]

        namespace = _load_functions(
            "_amazon_safe_int",
            "_amazon_listing_search_row",
            "_amazon_bulk_delete_find_rows",
            extra_globals={
                "MARKETPLACES": marketplaces,
                "_mp_by_id": lambda value: marketplaces[0] if value == marketplace_id else None,
                "_api_for_marketplace_id": lambda _value: fake_api,
            },
        )
        rows, errors = namespace["_amazon_bulk_delete_find_rows"](
            "b0test0006",
            "ASIN",
        )

        self.assertEqual(errors, [])
        self.assertEqual([row["seller_sku"] for row in rows], ["OPEN-BOX-SKU", "USED-SKU-1"])
        self.assertEqual(rows[0]["item_condition"], "new_open_box")
        self.assertEqual(rows[0]["listing_quantity"], 2)
        self.assertEqual(rows[1]["item_condition"], "used_very_good")
        self.assertEqual(fake_api.calls[0][1]["identifiers"], "B0TEST0006")
        self.assertEqual(fake_api.calls[0][1]["identifiersType"], "ASIN")
        self.assertEqual(fake_api.calls[1][1]["pageToken"], "NEXT")

    def test_listing_search_returns_partial_marketplace_errors(self):
        marketplace_id = "A1PA6795UKMFR9"
        fake_api = FakeAmazonApi([RuntimeError("temporary Amazon failure")])
        marketplace = {"id": marketplace_id, "code": "DE", "country": "Germany"}
        namespace = _load_functions(
            "_amazon_safe_int",
            "_amazon_listing_search_row",
            "_amazon_bulk_delete_find_rows",
            extra_globals={
                "MARKETPLACES": [marketplace],
                "_mp_by_id": lambda _value: marketplace,
                "_api_for_marketplace_id": lambda _value: fake_api,
            },
        )

        rows, errors = namespace["_amazon_bulk_delete_find_rows"]("B0TEST0006", "ASIN")

        self.assertEqual(rows, [])
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["marketplace_id"], marketplace_id)

    def test_inventory_check_aggregates_every_returned_summary(self):
        fake_api = FakeAmazonApi([{
            "payload": {
                "inventorySummaries": [
                    {
                        "asin": "B0TEST0006",
                        "fnSku": "FNSKU1",
                        "totalQuantity": 1,
                        "inventoryDetails": {
                            "fulfillableQuantity": 1,
                            "inboundWorkingQuantity": 2,
                            "reservedQuantity": {"totalReservedQuantity": 3},
                        },
                    },
                    {
                        "asin": "B0TEST0006",
                        "totalQuantity": 4,
                        "inventoryDetails": {
                            "fulfillableQuantity": 4,
                            "inboundReceivingQuantity": 5,
                            "unfulfillableQuantity": {"totalUnfulfillableQuantity": 6},
                        },
                    },
                ]
            }
        }])
        namespace = _load_functions(
            "_amazon_safe_int",
            "_amazon_inventory_for_sku",
            extra_globals={"_api_for_marketplace_id": lambda _value: fake_api},
        )

        result = namespace["_amazon_inventory_for_sku"](
            "ATVPDKIKX0DER",
            "USED-SKU-1",
            fake_api,
        )

        self.assertEqual(result["total_quantity"], 5)
        self.assertEqual(result["fulfillable_quantity"], 5)
        self.assertEqual(result["reserved_quantity"], 3)
        self.assertEqual(result["inbound_total_quantity"], 7)
        self.assertEqual(result["unfulfillable_quantity"], 6)
        self.assertFalse(result["safe_to_delete"])

    def test_listing_availability_blocks_deletion(self):
        namespace = _load_functions("_amazon_safe_int", "_apply_listing_availability")
        result = namespace["_apply_listing_availability"](
            {"listing_quantity": 3},
            {"has_any_stock": False, "safe_to_delete": True, "note": ""},
        )
        self.assertTrue(result["has_any_stock"])
        self.assertFalse(result["safe_to_delete"])
        self.assertIn("availability is 3", result["note"])

    def test_local_row_is_marked_inactive_only_when_it_exists(self):
        calls = []
        namespace = _load_functions(
            "_mark_local_listing_inactive",
            extra_globals={
                "fetch_one": lambda _query, _params: {"sku_id": 123},
                "execute_query": lambda query, params: calls.append((query, params)) or True,
            },
        )

        result = namespace["_mark_local_listing_inactive"]("MARKET", "SKU")

        self.assertEqual(result, (True, True))
        self.assertEqual(calls[0][1], ("MARKET", "SKU"))
        self.assertIn("SET is_active = 0", calls[0][0])

    def test_live_amazon_rows_sync_actual_condition_into_skus(self):
        calls = []
        namespace = _load_functions(
            "_sync_local_amazon_listing_rows",
            extra_globals={
                "execute_query": lambda query, params: calls.append((query, params)) or True,
            },
        )

        errors = namespace["_sync_local_amazon_listing_rows"]([{
            "marketplace_id": "ATVPDKIKX0DER",
            "marketplace_label": "US - United States",
            "seller_sku": "USED-SKU-1",
            "asin": "B0TEST0006",
            "item_condition": "used_very_good",
        }])

        self.assertEqual(errors, [])
        self.assertEqual(
            calls[0][1],
            ("USED-SKU-1", "B0TEST0006", "ATVPDKIKX0DER", "used_very_good"),
        )
        self.assertIn("ON DUPLICATE KEY UPDATE", calls[0][0])
        self.assertIn("item_condition = VALUES(item_condition)", calls[0][0])
        self.assertIn("is_active = 1", calls[0][0])

    def test_route_requires_accepted_delete_and_template_uses_amazon_results(self):
        source = ROUTE_PATH.read_text(encoding="utf-8")
        template = TEMPLATE_PATH.read_text(encoding="utf-8")

        self.assertIn('response_status != "ACCEPTED"', source)
        self.assertIn("_mark_local_listing_inactive(", source)
        self.assertIn("Listing was not returned by the fresh Amazon search", source)
        self.assertIn("No matching listings were returned by Amazon.", template)
        self.assertIn("row.item_condition", template)
        self.assertNotIn("No matching SKU rows found", template)

        client_source = (APP_PATH.parent / 'amazon_web_client.py').read_text(encoding='utf-8')
        amazon_api_class = next(
            node
            for node in ast.parse(client_source).body
            if isinstance(node, ast.ClassDef) and node.name == "AmazonAPI"
        )
        amazon_api_source = ast.unparse(amazon_api_class)
        self.assertIn("def _retry_if_transient", amazon_api_source)
        self.assertNotIn("status_code in [401, 403]", amazon_api_source)


if __name__ == "__main__":
    unittest.main()
