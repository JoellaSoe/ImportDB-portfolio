"""Exercise shipment handlers without importing the live app or connecting to Amazon."""
import ast
import logging
import json
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote


SOURCE = Path(__file__).resolve().parents[1] / "current_app" / "shipments_blueprint.py"


def load_handlers(api, data=None, args=None):
    names = {"_has_problem", "create_inbound_plan", "list_packing_options",
             "get_packing_group_items", "list_placement_options", "list_delivery_window_options",
             "check_listing_status", "box_specs", "resolve_clone_listings",
             "cancel_plan_for_replacement", "sync_replacement_cancellation", "_get_prep_details", "list_transportation_options"}
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    for node in functions:
        node.decorator_list = []
    namespace = {
        "current_app": SimpleNamespace(amazon_api=api),
        "request": SimpleNamespace(args=args or {}, get_json=lambda **kw: data),
        "jsonify": lambda value: value,
        "datetime": datetime,
        "json": json,
        "quote": quote,
        "fetch_all": Mock(return_value=[]),
        "fetch_one": Mock(return_value=None),
        "execute_query": Mock(return_value=True),
        "get_db": Mock(),
        "is_sku_viable": Mock(return_value=True),
        "_get_prep_details": Mock(side_effect=lambda market, skus: {'mskuPrepDetails': [
            {'msku': sku, 'prepOwnerConstraint': 'NONE_ONLY', 'labelOwnerConstraint': 'SELLER_ONLY'} for sku in skus]}),
        "FBA_NEW_MARKETPLACES": {'A1PA6795UKMFR9', 'A13V1IB3VIYZZH'},
        "log": logging.getLogger("fba-test"),
        "HTTPError": type("HTTPError", (Exception,), {}),
    }
    namespace['get_db'].return_value.cursor.return_value.fetchall.return_value = []
    prep_mock = namespace['_get_prep_details']
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(SOURCE), "exec"), namespace)
    namespace['_get_prep_details_real'] = namespace['_get_prep_details']
    namespace['_get_prep_details'] = prep_mock
    return namespace


class FbaNewBackendTests(unittest.TestCase):
    def test_legacy_partnered_spd_uses_the_app_client(self):
        from flask import Flask
        from routes.fba_shipments import v0_create_partnered_spd

        app = Flask(__name__)
        app.config["LOGIN_DISABLED"] = True
        app.amazon_api = Mock()
        app.amazon_api.post.return_value = {"Plans": []}
        app.add_url_rule("/api/v0/partnered-spd", view_func=v0_create_partnered_spd, methods=["POST"])
        response = app.test_client().post("/api/v0/partnered-spd", json={
            "marketplaceId": "A1PA6795UKMFR9",
            "items": [{"SellerSKU": "test-item", "QuantityShipped": 1}],
            "boxes": [{"WeightKg": 1, "LengthCm": 2, "WidthCm": 3, "HeightCm": 4}],
        })
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json(), {"error": "No plan returned from V0"})
        self.assertEqual(app.amazon_api.post.call_args.args[0], "fba/inbound/v0/plans")

    def test_partnered_ups_is_found_on_a_later_page_using_its_real_carrier_code(self):
        api=Mock()
        own={'shippingMode':'GROUND_SMALL_PARCEL','shippingSolution':'USE_YOUR_OWN_CARRIER','carrier':{'name':'UPS International','alphaCode':'UPSI'}}
        partnered={'shippingMode':'GROUND_SMALL_PARCEL','shippingSolution':'AMAZON_PARTNERED_CARRIER','carrier':{'name':'UNITED PARCEL SERVICE INC','alphaCode':'UPSN'},'transportationOptionId':'partnered'}
        api.get.side_effect=[{'transportationOptions':[own],'pagination':{'nextToken':'next'}},{'transportationOptions':[partnered],'pagination':{}}]
        result,code=load_handlers(api,args={'marketplaceId':'A1PA6795UKMFR9'})['list_transportation_options']('plan','shipment')
        self.assertEqual(code,200);self.assertEqual(result['transportationOptionId'],'partnered')
        self.assertEqual(api.get.call_args_list[0].kwargs['params'],{'shipmentId':'shipment','pageSize':20})
        self.assertEqual(api.get.call_args_list[1].kwargs['params']['paginationToken'],'next')

    def test_own_carrier_ups_and_partnered_freight_do_not_replace_partnered_parcels(self):
        api=Mock();api.get.return_value={'transportationOptions':[
            {'shippingMode':'GROUND_SMALL_PARCEL','shippingSolution':'USE_YOUR_OWN_CARRIER','carrier':{'name':'UPS International','alphaCode':'UPSI'}},
            {'shippingMode':'GROUND_SMALL_PARCEL','shippingSolution':'USE_YOUR_OWN_CARRIER','carrier':{'name':'UNITED PARCEL SERVICE INC','alphaCode':'UPSN'}},
            {'shippingMode':'FREIGHT_LTL','shippingSolution':'AMAZON_PARTNERED_CARRIER','carrier':{'name':'UPS'}},
        ]}
        result,code=load_handlers(api)['list_transportation_options']('plan','shipment')
        self.assertEqual(code,409);self.assertEqual(result['code'],'PREFERRED_TRANSPORT_UNAVAILABLE')
        self.assertEqual(result['transportSummary'],{'total':3,'partneredParcels':0,'ownCarrierParcels':2,'ownCarrierUps':True})
        self.assertIn('booking UPS yourself',result['error']);api.post.assert_not_called()

    def test_uk_still_selects_own_carrier_dpd_not_partnered_ups(self):
        api=Mock();dpd={'shippingMode':'GROUND_SMALL_PARCEL','shippingSolution':'USE_YOUR_OWN_CARRIER','carrier':{'name':'DPD','alphaCode':'DPDDE'},'transportationOptionId':'dpd'}
        api.get.return_value={'transportationOptions':[
            {'shippingMode':'GROUND_SMALL_PARCEL','shippingSolution':'AMAZON_PARTNERED_CARRIER','carrier':{'name':'UPS'}},dpd]}
        result,code=load_handlers(api,args={'marketplaceId':'A1F83G8C2ARO7P'})['list_transportation_options']('plan','shipment')
        self.assertEqual(code,200);self.assertEqual(result['transportationOptionId'],'dpd')

    def test_repeated_transport_pagination_does_not_claim_the_search_finished(self):
        api=Mock();api.get.return_value={'transportationOptions':[],'pagination':{'nextToken':'repeated'}}
        result,code=load_handlers(api)['list_transportation_options']('plan','shipment')
        self.assertEqual(code,502);self.assertEqual(result['code'],'TRANSPORT_PAGINATION_INCOMPLETE');self.assertEqual(api.get.call_count,2)

    def payload(self, owner="NONE"):
        return {"destinationMarketplace": "DE", "prepOwner": owner,
                "items": [{"msku": "example", "quantity": 6}]}

    def test_pagination_reaches_amazon_for_each_listing_handler(self):
        api = Mock()
        api.get.return_value = {"items": []}
        handlers = load_handlers(api, args={"paginationToken": "page-2"})
        for name, arguments in [("list_packing_options", ("plan",)),
                                ("get_packing_group_items", ("plan", "group")),
                                ("list_placement_options", ("plan",)),
                                ("list_delivery_window_options", ("plan", "shipment"))]:
            with self.subTest(handler=name):
                result, status = handlers[name](*arguments)
                self.assertEqual(status, 200)
                self.assertEqual(api.get.call_args.kwargs["params"], {"paginationToken": "page-2"})

    def test_prep_problem_does_not_race_an_automatic_second_creation(self):
        api = Mock()
        api.post.return_value = {"operationProblems": [{"code": "FBA_INB_0182", "message": "Missing prep"}]}
        result, status = load_handlers(api, self.payload())["create_inbound_plan"]()
        self.assertEqual(status, 400)
        self.assertIn("FBA_INB_0182", result["error"])
        self.assertEqual(api.post.call_count, 1)

    def test_prep_owner_rejection_is_explicit(self):
        api = Mock()
        api.post.return_value = {"errors": [{"message": "prepOwner cannot be NONE"}]}
        result, status = load_handlers(api, self.payload())["create_inbound_plan"]()
        self.assertEqual(status, 400)
        self.assertIn("NONE", result["error"])
        self.assertEqual(api.post.call_count, 1)

    def test_accepted_operation_is_returned_for_client_polling(self):
        api = Mock()
        api.post.return_value = {"inboundPlanId": "plan", "operationId": "op",
                                 "operationProblems": [{"code": "FBA_INB_0182", "message": "Missing prep"}]}
        result, status = load_handlers(api, self.payload())["create_inbound_plan"]()
        self.assertEqual(status, 200)
        self.assertEqual(result["operationId"], "op")
        self.assertEqual(api.post.call_count, 1)

    def test_stale_shipment_owner_cannot_override_amazon_none_only_requirement(self):
        api = Mock()
        api.post.return_value = {"inboundPlanId": "plan", "operationId": "op"}
        load_handlers(api, self.payload("SELLER"))["create_inbound_plan"]()
        self.assertEqual(api.post.call_args.kwargs["json_data"]["items"][0]["prepOwner"], "NONE")

    def test_mixed_prep_requirements_are_resolved_per_sku_and_returned_for_packing(self):
        api=Mock();api.post.return_value={'inboundPlanId':'plan','operationId':'op'}
        data={'destinationMarketplace':'UK','prepOwner':'SELLER','items':[
            {'msku':'no-prep','quantity':18},{'msku':'needs-prep','quantity':12}]}
        handlers=load_handlers(api,data)
        handlers['_get_prep_details'].side_effect=None
        handlers['_get_prep_details'].return_value={'mskuPrepDetails':[
            {'msku':'no-prep','prepOwnerConstraint':'NONE_ONLY','labelOwnerConstraint':'SELLER_ONLY'},
            {'msku':'needs-prep','prepOwnerConstraint':'SELLER_ONLY','labelOwnerConstraint':'NONE_ONLY'}]}
        result,status=handlers['create_inbound_plan']()
        self.assertEqual(status,200)
        items=api.post.call_args.kwargs['json_data']['items']
        self.assertEqual([(i['prepOwner'],i['labelOwner']) for i in items],[('NONE','SELLER'),('SELLER','NONE')])
        self.assertEqual(result['itemOwners']['no-prep'],{'prepOwner':'NONE','labelOwner':'SELLER'})

    def test_missing_prep_details_do_not_create_a_plan(self):
        api=Mock();handlers=load_handlers(api,self.payload())
        handlers['_get_prep_details'].side_effect=None
        handlers['_get_prep_details'].return_value={'mskuPrepDetails':[]}
        result,status=handlers['create_inbound_plan']()
        self.assertEqual(status,409);self.assertTrue(result['noMutation']);api.post.assert_not_called()

    def test_prep_lookup_failure_can_safely_be_retried_without_a_plan_post(self):
        api=Mock();handlers=load_handlers(api,self.payload())
        handlers['_get_prep_details'].side_effect=RuntimeError('Read failed')
        result,status=handlers['create_inbound_plan']()
        self.assertEqual(status,500);self.assertTrue(result['noMutation']);api.post.assert_not_called()

    def test_must_match_constraints_choose_a_common_owner_or_stop(self):
        for prep,label,expected in [('SELLER_ONLY',None,'SELLER'),('AMAZON_ONLY',None,'AMAZON'),('NONE_ONLY','SELLER_ONLY',None)]:
            api=Mock();api.post.return_value={'operationId':'op'}
            handlers=load_handlers(api,self.payload())
            handlers['_get_prep_details'].side_effect=None
            handlers['_get_prep_details'].return_value={'mskuPrepDetails':[{'msku':'example',
                'prepOwnerConstraint':prep,'labelOwnerConstraint':label,'allOwnersConstraint':'MUST_MATCH'}]}
            result,status=handlers['create_inbound_plan']()
            if expected:
                self.assertEqual(status,200)
                self.assertEqual(result['itemOwners']['example'],{'prepOwner':expected,'labelOwner':expected})
            else:
                self.assertEqual(status,409);api.post.assert_not_called()

    def test_prep_lookup_batches_over_one_hundred_skus_and_encodes_literal_separators(self):
        api=Mock();api.post.return_value={'operationId':'op'}
        data={'destinationMarketplace':'DE','items':[{'msku':f'sku-{i}','quantity':1} for i in range(101)]}
        handlers=load_handlers(api,data)
        result,status=handlers['create_inbound_plan']()
        self.assertEqual(status,200)
        self.assertEqual([len(c.args[1]) for c in handlers['_get_prep_details'].call_args_list],[100,1])
        handlers['_get_prep_details_real']('DE',['SKU%+,','another'])
        self.assertEqual(api.get.call_args.kwargs['params'],{'marketplaceId':'DE','mskus':'SKU%25%2B%2C,another'})

    def test_invalid_quantity_never_calls_amazon(self):
        api = Mock()
        data = self.payload()
        data["items"][0]["quantity"] = 1.5
        result, status = load_handlers(api, data)["create_inbound_plan"]()
        self.assertEqual(status, 400)
        api.post.assert_not_called()

    def test_reserved_sku_characters_are_encoded_in_listing_path(self):
        api = Mock()
        api.get.return_value = {"summaries": []}
        load_handlers(api)["check_listing_status"]("SKU /?#", "DE")
        endpoint = api.get.call_args.args[0]
        self.assertTrue(endpoint.endswith("SKU%20%2F%3F%23"))

    def test_box_specs_are_scoped_to_the_selected_marketplace(self):
        handlers = load_handlers(Mock(), {"mskus": ["shared-sku"], "marketplaceId": "DE"})
        handlers["box_specs"]()
        query, params = handlers["fetch_all"].call_args.args
        self.assertIn("AND s.marketplace_id = %s", query)
        self.assertEqual(params, ("shared-sku", "DE"))

    def clone_handlers(self, candidates):
        handlers = load_handlers(Mock(), {'sourceMarketplaceId': 'A1PA6795UKMFR9',
            'marketplaceId': 'A13V1IB3VIYZZH', 'items': [{'sellerSku': 'source'}]})
        handlers['fetch_one'].return_value = {'idProductInfo': 7, 'ASIN': 'ASIN', 'title': 'Toy', 'amountCarton': 6}
        handlers['fetch_all'].return_value = [{'seller_sku': sku} for sku in candidates]
        return handlers

    def test_clone_uses_the_destination_sku_for_the_same_asin(self):
        handlers = self.clone_handlers(['french-sku', 'amzn.gr.french'])
        result, status = handlers['resolve_clone_listings']()
        self.assertEqual(status, 200)
        self.assertEqual(result['items'][0]['listing']['sellerSku'], 'french-sku')
        self.assertEqual(result['items'][0]['sourceSku'], 'source')

    def test_clone_prefers_the_exact_source_sku_when_eligible_in_destination(self):
        handlers = self.clone_handlers(['another', 'source'])
        result, status = handlers['resolve_clone_listings']()
        self.assertEqual(status, 200)
        self.assertEqual(result['items'][0]['listing']['sellerSku'], 'source')

    def test_clone_rejects_ambiguous_and_missing_listings_before_creation(self):
        for candidates in ([], ['one', 'two']):
            with self.subTest(candidates=candidates):
                handlers = self.clone_handlers(candidates)
                result, status = handlers['resolve_clone_listings']()
                self.assertEqual(status, 409)
                handlers['current_app'].amazon_api.post.assert_not_called()

    def test_replacement_rejects_dispatched_or_unknown_statuses(self):
        for status in ('SHIPPED', 'IN_TRANSIT', 'RECEIVING', 'UNKNOWN'):
            with self.subTest(status=status):
                api = Mock()
                api.get.return_value = {'status': 'ACTIVE', 'shipments': [{'status': status}]}
                result, code = load_handlers(api)['cancel_plan_for_replacement']('plan')
                self.assertEqual(code, 409)
                api.put.assert_not_called()

    def test_replacement_cancels_only_a_preparation_plan(self):
        api = Mock()
        api.get.return_value = {'status': 'ACTIVE', 'shipments': [{'status': 'WORKING'}]}
        api.put.return_value = {'operationId': 'cancel-op'}
        result, code = load_handlers(api)['cancel_plan_for_replacement']('plan')
        self.assertEqual(code, 200)
        self.assertEqual(result['operationId'], 'cancel-op')

    def test_rejected_creation_with_no_plan_requires_a_verified_failed_create_operation(self):
        for status,name,allowed in [('FAILED','createInboundPlan',True),('SUCCESS','createInboundPlan',False),
                                    ('IN_PROGRESS','createInboundPlan',False),('FAILED','setPackingInformation',False)]:
            with self.subTest(status=status,name=name):
                api=Mock();handlers=load_handlers(api,{'failedCreateOperationId':'failed-create'})
                missing=handlers['HTTPError']('Missing plan');missing.response=SimpleNamespace(status_code=404)
                api.get.side_effect=[missing,{'operation':name,'operationStatus':status,'operationId':'failed-create'}]
                result,code=handlers['cancel_plan_for_replacement']('missing-plan')
                self.assertEqual(code,200 if allowed else 404)
                if allowed:self.assertTrue(result['replacementReady']);self.assertTrue(result['cancellationSynced'])
                api.put.assert_not_called()

    def test_a_missing_plan_alone_does_not_allow_a_new_plan(self):
        api=Mock();handlers=load_handlers(api)
        missing=handlers['HTTPError']('Missing plan');missing.response=SimpleNamespace(status_code=404)
        api.get.side_effect=missing
        result,code=handlers['cancel_plan_for_replacement']('missing-plan')
        self.assertEqual(code,404);self.assertTrue(result['noMutation']);self.assertEqual(api.get.call_count,1)

    def test_failed_create_does_not_bypass_local_shipment_processing(self):
        api=Mock();handlers=load_handlers(api,{'failedCreateOperationId':'failed-create'})
        handlers['get_db'].return_value.cursor.return_value.fetchall.return_value=[{'printed':1}]
        missing=handlers['HTTPError']('Missing plan');missing.response=SimpleNamespace(status_code=404)
        api.get.side_effect=missing
        result,code=handlers['cancel_plan_for_replacement']('missing-plan')
        self.assertEqual(code,404);self.assertEqual(api.get.call_count,1);api.put.assert_not_called()

    def test_errored_plan_without_shipments_or_local_processing_can_be_replaced(self):
        api=Mock();api.get.return_value={'status':'ERRORED','shipments':[]}
        result,code=load_handlers(api)['cancel_plan_for_replacement']('errored-plan')
        self.assertEqual(code,200);self.assertTrue(result['replacementReady']);api.put.assert_not_called()
        api.get.return_value={'status':'ERRORED','shipments':[{'status':'WORKING'}]}
        result,code=load_handlers(api)['cancel_plan_for_replacement']('errored-plan')
        self.assertEqual(code,409);api.put.assert_not_called()

    def test_local_cancellation_is_synced_only_after_amazon_voids_plan(self):
        api = Mock()
        api.get.return_value = {'status': 'ACTIVE'}
        handlers = load_handlers(api)
        result, code = handlers['sync_replacement_cancellation']('plan')
        self.assertEqual(code, 409)
        handlers['execute_query'].assert_not_called()
        api.get.return_value = {'status': 'VOIDED'}
        result, code = handlers['sync_replacement_cancellation']('plan')
        self.assertEqual(code, 200)
        self.assertEqual(handlers['execute_query'].call_args.args[1], ('plan',))

    def test_replacement_handlers_keep_existing_admin_requirement(self):
        tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
        for name in ('cancel_plan_for_replacement', 'sync_replacement_cancellation'):
            node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
            self.assertIn('role_required_minimum(ROLE_ADMIN)', [ast.unparse(d) for d in node.decorator_list])

    def test_replacement_does_not_repeat_stock_deduction_or_leave_carrier_labels(self):
        for local in ({'printed': 1}, {'subtracted': 1}, {'dpd_labels': '[{"trackingNumber":"existing"}]'}):
            with self.subTest(local=local):
                api = Mock()
                api.get.return_value = {'status': 'ACTIVE', 'shipments': [{'status': 'WORKING'}]}
                handlers = load_handlers(api)
                handlers['get_db'].return_value.cursor.return_value.fetchall.return_value = [local]
                result, code = handlers['cancel_plan_for_replacement']('plan')
                self.assertEqual(code, 409)
                api.put.assert_not_called()

    def test_replacement_fails_closed_when_label_stock_check_cannot_read_database(self):
        api = Mock()
        handlers = load_handlers(api)
        handlers['get_db'].return_value = None
        result, code = handlers['cancel_plan_for_replacement']('plan')
        self.assertEqual(code, 503)
        self.assertTrue(result['noMutation'])
        api.put.assert_not_called()


if __name__ == "__main__":
    unittest.main()
