"""Exercise the read-only draft endpoint without the live Flask app or Amazon."""
import ast
import logging
import sys
import time
import unittest
from datetime import date
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'current_app'))
from fba_planning import analyze,UK,DE,EU,MARKETS
from fba_shipment_model import recommendations,build_drafts,mixed_box_suggestions
from fba_planning_view import destination_for,mixed_for_destinations
from test_fba_shipment_model import market


def handler(payload,rows):
    path=Path(__file__).resolve().parents[1]/'current_app/fba_planning_dashboard.py'
    node=next(n for n in ast.parse(path.read_text(encoding='utf-8')).body if isinstance(n,ast.FunctionDef) and n.name=='drafts')
    namespace={'request':SimpleNamespace(get_json=lambda **kw:payload),'jsonify':lambda x:x,
        'load_plan':lambda:{'rows':rows},'recommendations':recommendations,'build_drafts':build_drafts,
        'MARKETS':MARKETS,'DE':DE,'EU':EU,'destination_for':destination_for,'mixed_for_destinations':mixed_for_destinations,
        'mixed_box_suggestions':mixed_box_suggestions,'checked_preferences':lambda v:v,'logging':logging,'time':time}
    exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),'exec'),namespace)
    return namespace['drafts']()


class DraftEndpointTests(unittest.TestCase):
    def setUp(self):
        clock=patch('fba_planning.local_today',return_value=date(2026,6,15))
        clock.start();self.addCleanup(clock.stop)

    def test_explicit_selection_returns_editable_data_without_an_amazon_plan(self):
        rows=analyze({UK:market()})
        boxes=mixed_box_suggestions(recommendations(rows),UK)['boxes']
        result,status=handler({'ids':[rows[0]['id']],'boxIds':[boxes[0]['id']],'destination':UK},rows)
        self.assertEqual(status,200);self.assertEqual(len(result['drafts']),2)
        self.assertTrue(all('planId' not in d and 'checkpoints' not in d for d in result['drafts']))
        self.assertEqual(sum(i['quantity'] for d in result['drafts'] for i in d['shipmentItems']),33)

    def test_empty_and_overlarge_selection_or_invalid_rounding_are_rejected(self):
        for ids,rounding in [([],1),(['x']*101,1),(['x'],2),(['x'],5)]:
            with self.subTest(ids=len(ids),rounding=rounding):
                self.assertEqual(handler({'ids':ids,'destination':UK,'rounding':rounding},[])[1],400)

    def test_pre_made_box_can_be_selected_alone_and_stale_layout_is_rejected(self):
        rows=analyze({UK:market(sales=3,warehouse=100,carton=88)})
        box=mixed_box_suggestions(recommendations(rows),UK)['boxes'][0]
        result,status=handler({'boxIds':[box['id']],'destination':UK},rows)
        self.assertEqual(status,200);self.assertEqual(len(result['drafts']),1)
        self.assertEqual(result['drafts'][0]['shipmentItems'][0]['quantity'],3)
        self.assertEqual(handler({'boxIds':['outdated'],'destination':UK},rows)[1],409)

    def test_a_product_that_no_longer_needs_stock_cannot_be_imported(self):
        source=market();source['inventory']['items']['toy']['available']=100
        rows=analyze({UK:source})
        result,status=handler({'ids':[rows[0]['id']],'destination':UK},rows)
        self.assertEqual(status,409);self.assertNotIn('drafts',result)

    def test_unknown_ids_and_wrong_stock_pool_are_rejected_without_partial_drafts(self):
        rows=analyze({UK:market()})
        for ids,destination in [([rows[0]['id'],'unknown'],UK),([rows[0]['id']],DE)]:
            result,status=handler({'ids':ids,'destination':destination},rows)
            self.assertEqual(status,409);self.assertNotIn('drafts',result)

    def test_draft_endpoint_requires_admin_like_the_planning_page(self):
        path=Path(__file__).resolve().parents[1]/'current_app/shipments_blueprint.py'
        node=next(n for n in ast.parse(path.read_text(encoding='utf-8')).body if isinstance(n,ast.FunctionDef) and n.name=='fba_planning_drafts')
        self.assertTrue(any(ast.unparse(d)=='role_required_minimum(ROLE_ADMIN)' for d in node.decorator_list))

    def test_one_batch_creates_mixed_boxes_for_all_five_destinations(self):
        rows=analyze({m:market(sales=3,warehouse=100,carton=88,fnsku=m) for m in MARKETS})
        mixed=mixed_for_destinations(recommendations(rows))['boxes']
        self.assertEqual(len(mixed),5)
        result,status=handler({'boxIds':[b['id'] for b in mixed]},rows)
        self.assertEqual(status,200)
        self.assertEqual({d['destinationCountry'] for d in result['drafts']},set(MARKETS))
        self.assertEqual(sum(i['quantity'] for d in result['drafts'] for i in d['shipmentItems']),15)

    def test_full_cartons_for_different_countries_can_be_created_together(self):
        rows=analyze({m:market(sales=30,warehouse=1000,fnsku=m) for m in MARKETS})
        result,status=handler({'ids':[r['id'] for r in rows]},rows)
        self.assertEqual(status,200);self.assertEqual(len(result['drafts']),5)
        self.assertEqual({d['destinationCountry'] for d in result['drafts']},set(MARKETS))

    def test_shared_eu_box_is_not_duplicated_across_countries(self):
        from test_fba_planning import snapshot
        rows=analyze({m:market(sales=3,warehouse=100,carton=88,fnsku='shared') for m in EU},snapshot({'shared':{'enrolled':True}}))
        boxes=mixed_for_destinations(recommendations(rows))['boxes']
        self.assertEqual(len(boxes),1)
        self.assertEqual(boxes[0]['draft']['destinationCountry'],DE)
        result,status=handler({'boxIds':[boxes[0]['id']]},rows)
        self.assertEqual(status,200);self.assertEqual(len(result['drafts']),1)
        self.assertEqual(result['drafts'][0]['shipmentItems'][0]['quantity'],12)
        france='A13V1IB3VIYZZH'
        routed=mixed_for_destinations(recommendations(rows),france)['boxes']
        result,status=handler({'boxIds':[routed[0]['id']],'panDestination':france},rows)
        self.assertEqual(status,200);self.assertEqual(result['drafts'][0]['destinationCountry'],france)
        self.assertEqual(handler({'boxIds':[boxes[0]['id']],'panDestination':france},rows)[1],409)

    def test_full_cartons_and_loose_remainders_across_countries_are_not_duplicated(self):
        rows=analyze({UK:market(fnsku='UK',inventory_id=1),DE:market(fnsku='DE',inventory_id=2)})
        suggestions=recommendations(rows)
        boxes=mixed_for_destinations(suggestions)['boxes']
        result,status=handler({'ids':[r['id'] for r in rows],'boxIds':[b['id'] for b in boxes]},rows)
        self.assertEqual(status,200);self.assertEqual(len(result['drafts']),4)
        for country in [UK,DE]:
            units=sum(i['quantity'] for d in result['drafts'] if d['destinationCountry']==country for i in d['shipmentItems'])
            self.assertEqual(units,33)
        self.assertEqual(handler({'ids':[rows[0]['id']],'panDestination':UK},rows)[1],400)


if __name__=='__main__':unittest.main()
