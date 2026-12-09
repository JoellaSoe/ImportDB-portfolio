import sys
import unittest
from datetime import date
from unittest.mock import patch
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'current_app'))
from fba_planning import analyze,UK,DE
from fba_shipment_model import recommendations,build_drafts,nearest_full_quantity,mixed_box_suggestions,product_key,PackageSpaceEstimate
from test_fba_planning import data


def market(sku='toy',sales=27,warehouse=33,carton=10,weight=100,fnsku='F',inventory_id=1):
    result=data(UK,available=0,inbound=0,sales7=sales*7/30,sales30=sales,
                warehouse=warehouse,sku=sku,fnsku=fnsku,inventory_id=inventory_id)
    result['inventory']['items'][sku].update(transfer=0,processing=0)
    result['catalog']['items'][sku].update(asin='ASIN-'+sku,active=1,carton=carton,cartonType='Klein',unitWeight=weight,
                                          cartonWeight=weight*carton+1000,unitVolume=100)
    return result


class ShipmentModelTests(unittest.TestCase):
    def setUp(self):
        clock=patch('fba_planning.local_today',return_value=date(2026,6,15))
        clock.start();self.addCleanup(clock.stop)

    def test_volume_fitting_fillers_cannot_share_one_whiplash_package_space(self):
        source=market('whiplash',sales=32,warehouse=33,carton=17,weight=553)
        source['catalog']['items']['whiplash'].update(cartonType='Groot',unitVolume=8540,unitLength=30.5,unitWidth=17.5,unitHeight=16)
        for sku,sales,carton,weight,size in [('saber',2,48,369,(30.5,16,6.2)),('starscream',1,88,187,(16,11.5,9))]:
            other=market(sku,sales=sales,warehouse=100,carton=carton,weight=weight,fnsku=sku,inventory_id=carton)
            other['catalog']['items'][sku].update(cartonType='Groot',unitVolume=size[0]*size[1]*size[2],unitLength=size[0],unitWidth=size[1],unitHeight=size[2])
            for kind in ['inventory','health','catalog']:source[kind]['items'].update(other[kind]['items'])
        rows=recommendations(analyze({UK:source}))
        boxes=mixed_box_suggestions(rows,UK)['boxes']
        first=next(b['draft'] for b in boxes if any(i['sellerSku']=='whiplash' for i in b['draft']['shipmentItems']))
        self.assertEqual({i['sellerSku']:i['quantity'] for i in first['shipmentItems']},{'whiplash':16,'saber':2})
        self.assertIn('orientation and nesting',first['boxes'][0]['packingEstimate'])
        totals={}
        for b in boxes:
            for i in b['draft']['shipmentItems']:totals[i['sellerSku']]=totals.get(i['sellerSku'],0)+i['quantity']
        self.assertEqual(totals,{'whiplash':16,'saber':2,'starscream':1})

    def test_spare_package_space_allows_rotations_and_does_not_reuse_consumed_gaps(self):
        gaps=PackageSpaceEstimate((30.5,17.5,16),1)
        self.assertEqual(gaps.take((6.2,30.5,16),2),2)
        self.assertEqual(gaps.take((16,11.5,9),1),0)
        self.assertEqual(gaps.take((30.5,16,3),1),1)

    def test_separate_spare_package_spaces_are_not_combined_into_imaginary_long_gap(self):
        gaps=PackageSpaceEstimate((10,10,10),2)
        self.assertEqual(gaps.take((20,5,10),1),0)
        self.assertEqual(gaps.take((10,10,10),3),2)

    def test_unknown_dimensions_cannot_be_added_into_a_tight_estimated_gap(self):
        gaps=PackageSpaceEstimate((30.5,17.5,16),1)
        self.assertEqual(gaps.take((None,16,6.2),1),0)
        self.assertEqual(gaps.take((30.5,17.5,16),1),1)

    def test_existing_88_units_mean_no_11_unit_top_up_and_a_future_review(self):
        source=market(sales=100,warehouse=12752,carton=88)
        source['inventory']['items']['toy'].update(inbound=88,processing=1)
        row=recommendations(analyze({UK:source}))[0]
        self.assertEqual(row['need'],58);self.assertEqual(row['send'],0)
        self.assertEqual(row['action'],'Awaiting stock');self.assertIsNotNone(row['reviewDate'])

    def test_33_local_27_monthly_10_per_carton_becomes_three_cartons_and_three_loose(self):
        row=recommendations(analyze({UK:market()}))[0]
        self.assertEqual((row['send'],row['fullCartons'],row['looseUnits']),(33,3,3))
        drafts=build_drafts([row],UK)
        self.assertEqual(len(drafts),2)
        self.assertEqual(drafts[0]['boxes'][0]['count'],3)
        self.assertEqual(drafts[0]['boxes'][0]['weight'],2)
        self.assertEqual(drafts[1]['boxes'][0]['contents'],[{'msku':'toy','quantity':3}])

    def test_full_cartons_round_to_nearest_without_fractions(self):
        self.assertEqual(nearest_full_quantity(100,88,150),88)
        for need in [1,9,15,27,98]:
            quantity=nearest_full_quantity(need,10,33)
            self.assertEqual(quantity%10,0);self.assertLessEqual(quantity,33)

    def test_32_monthly_and_33_local_with_17_per_carton_includes_partial_box(self):
        row=recommendations(analyze({UK:market(sales=32,warehouse=33,carton=17)}))[0]
        self.assertEqual((row['send'],row['fullCartons'],row['looseUnits']),(33,1,16))
        drafts=build_drafts([row],UK)
        self.assertEqual(sum(i['quantity'] for d in drafts for i in d['shipmentItems']),33)
        self.assertEqual(drafts[0]['shipmentItems'][0]['quantity'],17)
        self.assertEqual(drafts[1]['shipmentItems'][0]['quantity'],16)

    def test_partial_monthly_top_up_cannot_reuse_stock_in_the_eu_pool(self):
        uk=market(sales=32,warehouse=33,carton=17,fnsku='UK')
        eu=market(sales=9,warehouse=33,carton=17,fnsku='EU')
        eu['inventory']['items']['toy']['available']=3
        rows=recommendations(analyze({UK:uk,DE:eu}))
        self.assertEqual(next(r for r in rows if r['pool']==UK)['send'],33)
        other=next(r for r in rows if r['pool']==DE)
        self.assertEqual(other['send'],0);self.assertIn('0 of 33',other['stockAllocationNote'])
        self.assertLessEqual(sum((r['send'] or 0)+r['fillerUnits'] for r in rows),33)

    def test_normal_nearest_carton_rounding_does_not_force_every_small_difference_into_loose_units(self):
        row=recommendations(analyze({UK:market(sales=100,warehouse=1000,carton=88)}))[0]
        self.assertEqual((row['send'],row['fullCartons'],row['looseUnits']),(88,1,0))

    def test_one_week_send_and_two_week_preparation_send_a_month_not_only_the_top_up(self):
        source=market(sales=30,warehouse=200,carton=10)
        source['inventory']['items']['toy']['available']=7
        row=recommendations(analyze({UK:source}))[0]
        self.assertEqual(row['send'],30);self.assertEqual(row['fullCartons'],3)
        source['inventory']['items']['toy']['available']=8
        row=recommendations(analyze({UK:source}))[0]
        self.assertEqual(row['send'],30);self.assertIn('Prepare soon',row['sendTiming'])
        source['inventory']['items']['toy']['available']=15
        self.assertEqual(recommendations(analyze({UK:source}))[0]['send'],0)

    def test_nearby_products_fill_a_due_box_but_never_start_their_own_box(self):
        source=market('due',sales=3,warehouse=100,carton=10)
        other=market('filler',sales=10,warehouse=100,carton=10,fnsku='filler',inventory_id=2)
        other['inventory']['items']['filler']['available']=6 # 18 days of supply
        for kind in ['inventory','health','catalog']:source[kind]['items'].update(other[kind]['items'])
        rows=recommendations(analyze({UK:source}))
        filler=next(r for r in rows if r['sku']=='filler')
        self.assertEqual(filler['action'],'Fill box');self.assertEqual(filler['send'],0)
        boxes=mixed_box_suggestions(rows,UK)['boxes']
        self.assertEqual(len(boxes),1)
        items=boxes[0]['draft']['shipmentItems']
        self.assertEqual(next(i['quantity'] for i in items if i['sellerSku']=='due'),3)
        self.assertGreater(next(i['quantity'] for i in items if i['sellerSku']=='filler'),0)
        self.assertTrue(any('planningTiming' in i for i in items))
        self.assertEqual(mixed_box_suggestions([filler],UK)['boxes'],[])

    def test_partial_box_shrinks_and_reports_estimated_utilization(self):
        source=market(sales=3,warehouse=100,carton=40)
        source['catalog']['items']['toy'].update(cartonType='Groot',unitVolume=3500,unitLength=32,unitWidth=11,unitHeight=10)
        box=mixed_box_suggestions(recommendations(analyze({UK:source})),UK)['boxes'][0]['draft']['boxes'][0]
        self.assertLess(box['length']*box['width']*box['height'],60*60*60)
        self.assertGreater(box['fillPercent'],0);self.assertLessEqual(box['fillPercent'],100)
        self.assertLessEqual(box['weight'],20)

    def test_filler_supply_beyond_three_weeks_is_not_pulled_forward(self):
        source=market(sales=30,warehouse=100,carton=10)
        source['inventory']['items']['toy']['available']=22
        row=recommendations(analyze({UK:source}))[0]
        self.assertEqual(row['send'],0);self.assertEqual(row['fillerUnits'],0)

    def test_slow_sellers_make_mixed_boxes_without_any_full_carton_leftovers(self):
        source=market('a',sales=3,warehouse=100,carton=88)
        other=market('b',sales=5,warehouse=100,carton=88,fnsku='b',inventory_id=2)
        for kind in ['inventory','health','catalog']:source[kind]['items'].update(other[kind]['items'])
        rows=recommendations(analyze({UK:source}))
        self.assertTrue(all(r['fullCartons']==0 for r in rows))
        mixed=mixed_box_suggestions(rows,UK)['boxes']
        self.assertEqual(len(mixed),1)
        self.assertEqual({i['sellerSku']:i['quantity'] for i in mixed[0]['draft']['shipmentItems']},{'a':3,'b':5})
        self.assertEqual(mixed[0]['id'],mixed_box_suggestions(rows,UK)['boxes'][0]['id'])

    def test_leftovers_mix_with_another_low_volume_seller_without_losing_units(self):
        first=market();second=market('slow',sales=3,warehouse=100,fnsku='slow',inventory_id=2)
        for kind in ['inventory','health','catalog']:first[kind]['items'].update(second[kind]['items'])
        rows=recommendations(analyze({UK:first}))
        drafts=build_drafts(rows,UK)
        mixed=[d for d in drafts if d['boxes'][0].get('contents')]
        self.assertEqual(len(mixed),1)
        self.assertEqual({i['sellerSku']:i['quantity'] for i in mixed[0]['shipmentItems']},{'toy':3,'slow':3})
        totals={}
        for draft in drafts:
            for item in draft['shipmentItems']:totals[item['sellerSku']]=totals.get(item['sellerSku'],0)+item['quantity']
        self.assertEqual(totals,{'toy':33,'slow':3})

    def test_weight_limit_splits_mixed_products_across_separate_box_drafts(self):
        source=market('a',sales=1,warehouse=10,carton=2,weight=8000)
        # Small monthly quantities go into mixed boxes without fraction settings.
        source['health']['items']['a'].update(sales30=1,sales7=1/30*7)
        for sku in ['b','c']:
            other=market(sku,sales=1,warehouse=10,carton=2,weight=8000,fnsku=sku,inventory_id=ord(sku))
            for kind in ['inventory','health','catalog']:source[kind]['items'].update(other[kind]['items'])
        rows=recommendations(analyze({UK:source}))
        drafts=build_drafts(rows,UK)
        self.assertEqual(len(drafts),2)
        self.assertTrue(all(d['boxes'][0]['weight']<=20 for d in drafts))
        self.assertEqual(sum(d['boxes'][0]['units'] for d in drafts),3)

    def test_rounding_and_remainders_do_not_double_allocate_shared_eu_uk_stock(self):
        first=market(sales=27,warehouse=33);second=market(sales=27,warehouse=33,fnsku='UK')
        rows=recommendations(analyze({DE:first,UK:second}))
        self.assertLessEqual(sum((r['send'] or 0)*r['multiplier'] for r in rows),33)

    def test_unknown_packing_and_wrong_destination_cannot_create_drafts(self):
        rows=recommendations(analyze({UK:market()}))
        with self.assertRaises(ValueError):build_drafts(rows,DE)
        rows[0]['members'][0]['catalog']['unitWeight']=None
        rows[0]['members'][0]['catalog']['cartonWeight']=None
        with self.assertRaises(ValueError):build_drafts(rows,UK)

    def test_stale_stock_remains_non_actionable_after_rounding(self):
        source=market();source['inventory']['capturedAt']='2020-01-01T00:00:00Z'
        row=recommendations(analyze({UK:source}))[0]
        self.assertFalse(row['draftable']);self.assertIsNone(row['send'])

    def test_best_selling_fnsku_is_preferred_and_test_override_uses_established_demand(self):
        source=market('best',sales=27,warehouse=100,fnsku='best')
        other=market('test',sales=0,warehouse=100,fnsku='test')
        other['catalog']['items']['test']['asin']='ASIN-best'
        for kind in ['inventory','health','catalog']:source[kind]['items'].update(other[kind]['items'])
        raw=analyze({UK:source})
        rows=recommendations(raw)
        self.assertEqual(sum(r['send'] or 0 for r in rows),30)
        self.assertEqual(next(r for r in rows if r['sku']=='test')['send'],0)
        preferred=recommendations(raw,{product_key(raw[0]):'test'})
        target=next(r for r in preferred if r['sku']=='test')
        self.assertEqual(target['send'],30);self.assertEqual(target['available'],0)
        self.assertEqual(next(r for r in preferred if r['sku']=='best')['send'],0)
        self.assertEqual(build_drafts([target],UK)[0]['shipmentItems'][0]['sellerSku'],'test')

    def test_new_active_test_listing_without_health_history_can_use_fresh_established_sales(self):
        source=market('best',sales=27,warehouse=100,fnsku='best')
        other=market('test',sales=0,warehouse=100,fnsku='test')
        other['catalog']['items']['test']['asin']='ASIN-best'
        for kind in ['inventory','catalog']:source[kind]['items'].update(other[kind]['items'])
        raw=analyze({UK:source});self.assertEqual(len(raw),2)
        row=next(r for r in recommendations(raw,{product_key(raw[0]):'test'}) if r['sku']=='test')
        self.assertEqual(row['send'],30);self.assertIsNone(row['sales30'])
        self.assertIn('established sales pace',row['listingNote'])

    def test_unknown_carton_type_can_choose_a_standard_mixed_box_from_known_size_and_weight(self):
        source=market(sales=3,warehouse=100,carton=88)
        source['catalog']['items']['toy']['cartonType']=None
        rows=recommendations(analyze({UK:source}))
        box=mixed_box_suggestions(rows,UK)['boxes'][0]['draft']['boxes'][0]
        self.assertEqual(box['units'],3);self.assertLessEqual(box['weight'],20)


if __name__=='__main__':unittest.main()
