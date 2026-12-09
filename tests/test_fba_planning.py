import sys
import unittest
from datetime import date,datetime,timezone
from pathlib import Path
from unittest.mock import patch
import tempfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'current_app'))
from fba_planning import analyze,parse_report,inventory_rows,MARKETS,DE,UK,EU
from fba_planning_worker import refresh_inventory
import fba_planning


def snapshot(items):
    return {'capturedAt':datetime.now(timezone.utc).isoformat(),'date':fba_planning.local_today().isoformat(),'items':items}


def data(market,available=50,inbound=20,sales7=14,sales30=60,warehouse=500,fnsku='FNSKU',sku='toy',inventory_id=1):
    return {'inventory':snapshot({sku:{'fnsku':fnsku,'available':available,'inbound':inbound,'transfer':5,'processing':5,'customerReserved':9,'unfulfillable':2}}),
            'health':snapshot({sku:{'fnsku':fnsku,'sales7':sales7,'sales30':sales30,'sales60':120,'sales90':180,'agedUnits':20,'agedFeeEstimate':3,'pendingRemoval':0}}),
            'catalog':snapshot({sku:{'title':'Toy','asin':'ASIN','productId':42,'inventoryId':inventory_id,'multiplier':1,
                                   'warehousePieces':warehouse,'catalogMatches':1,'buybox':1,'offerFound':True,'offerAgeHours':0}})}


class PlanningTests(unittest.TestCase):
    def setUp(self):
        clock=patch('fba_planning.local_today',return_value=date(2026,6,15))
        clock.start();self.addCleanup(clock.stop)

    def test_pan_eu_stock_is_counted_once_and_demand_is_combined(self):
        markets={m:data(m) for m in EU}
        rows=analyze(markets,snapshot({'FNSKU':{'enrolled':True}}))
        self.assertEqual(len(rows),1);row=rows[0]
        self.assertEqual(row['available'],50);self.assertEqual(row['inbound'],20)
        self.assertEqual(row['sales30'],240);self.assertEqual(row['target'],240)
        self.assertEqual(row['need'],272) # 30 days after the 14-day planning lead
        self.assertEqual(row['effective'],80) # customer-reserved and unfulfillable not added

    def test_uk_does_not_share_pan_eu_pool_even_with_identical_fnsku(self):
        markets={m:data(m) for m in MARKETS}
        rows=analyze(markets,snapshot({'FNSKU':{'enrolled':True}}))
        self.assertEqual(len(rows),2)
        self.assertEqual({r['pool'] for r in rows},{'PAN-EU',UK})

    def test_missing_eu_health_report_disables_pooled_action(self):
        markets={m:data(m) for m in EU}
        markets[next(m for m in EU if m!=DE)]['health']=None
        row=analyze(markets,snapshot({'FNSKU':{'enrolled':True}}))[0]
        self.assertEqual(row['action'],'Review data');self.assertIsNone(row['send'])

    def test_unknown_eu_sharing_blocks_duplicate_shipping_recommendations(self):
        rows=analyze({DE:data(DE),next(m for m in EU if m!=DE):data(DE)})
        self.assertTrue(all(r['action']=='Review data' and r['send'] is None for r in rows))
        self.assertTrue(all(any('enrollment' in reason for reason in r['reasons']) for r in rows))

    def test_warehouse_budget_is_shared_between_eu_uk_and_respects_sets(self):
        eu=data(DE,available=0,inbound=0,warehouse=100);uk=data(UK,available=0,inbound=0,warehouse=100,fnsku='UK-FNSKU')
        uk['catalog']['items']['toy']['multiplier']=2
        rows=analyze({DE:eu,UK:uk})
        self.assertLessEqual(sum((r['send'] or 0)*r['multiplier'] for r in rows),100)
        self.assertTrue(any(any('shared local' in s for s in r['signals']) for r in rows))

    def test_warehouse_refreshes_with_different_counts_use_the_conservative_shared_budget(self):
        eu=data(DE,available=0,inbound=0,sales7=70,sales30=300,warehouse=200)
        uk=data(UK,available=0,inbound=0,sales7=70,sales30=300,warehouse=100,fnsku='UK-FNSKU')
        rows=analyze({DE:eu,UK:uk})
        self.assertLessEqual(sum(r['send'] or 0 for r in rows),100)

    def test_missing_sales_are_not_zero_and_stale_inventory_is_not_actionable(self):
        market=data(UK);market['health']['items']['toy']['sales30']=None
        row=analyze({UK:market})[0]
        self.assertIsNone(row['send']);self.assertEqual(row['trend'],'Unknown')
        market=data(UK);market['inventory']['capturedAt']='2020-01-01T00:00:00Z'
        self.assertIsNone(analyze({UK:market})[0]['send'])

    def test_started_and_stopped_selling_are_demand_signals_not_causal_claims(self):
        row=analyze({UK:data(UK,sales7=7,sales30=7)})[0]
        self.assertEqual(row['trend'],'Started selling')
        row=analyze({UK:data(UK,sales7=0,sales30=60)})[0]
        self.assertEqual(row['trend'],'Stopped selling');self.assertEqual(row['action'],'Investigate')

    def test_remove_only_excess_and_keep_30_day_target(self):
        row=analyze({UK:data(UK,available=300)})[0]
        self.assertEqual(row['target'],60);self.assertEqual(row['removal'],240)
        self.assertEqual(row['action'],'Review removal')
        market=data(UK,available=300);market['health']['items']['toy']['pendingRemoval']=30
        self.assertEqual(analyze({UK:market})[0]['removal'],210)

    def test_empty_fba_and_warehouse_are_stockouts_instead_of_sales_mysteries(self):
        for recent,total in [(0,18),(1,98)]:
            with self.subTest(sales7=recent):
                market=data(UK,available=0,inbound=0,warehouse=0,sales7=recent,sales30=total)
                market['inventory']['items']['toy'].update(transfer=0,processing=0)
                market['catalog']['items']['toy']['buybox']=0
                row=analyze({UK:market})[0]
                self.assertEqual(row['action'],'Out of stock');self.assertEqual(row['send'],0)
                self.assertEqual((row['sales7'],row['sales30']),(recent,total))
                self.assertIn('no local stock',row['signals'][0])

    def test_empty_shelves_with_incoming_stock_wait_for_amazon(self):
        for field in ['inbound','transfer','processing']:
            market=data(UK,available=0,inbound=0,warehouse=0,sales7=0,sales30=18)
            market['inventory']['items']['toy'].update(inbound=0,transfer=0,processing=0)
            market['inventory']['items']['toy'][field]=6
            self.assertEqual(analyze({UK:market})[0]['action'],'Awaiting stock')

    def test_zero_warehouse_does_not_hide_unexplained_sales_falls_when_fba_has_stock(self):
        market=data(UK,available=50,warehouse=0,sales7=0,sales30=60)
        self.assertEqual(analyze({UK:market})[0]['action'],'Investigate')

    def test_stockout_with_local_supply_still_recommends_replenishment(self):
        market=data(UK,available=0,inbound=0,warehouse=100,sales7=0,sales30=18)
        market['inventory']['items']['toy'].update(transfer=0,processing=0)
        row=analyze({UK:market})[0]
        self.assertEqual(row['action'],'Send');self.assertEqual(row['send'],18)

    def test_stockout_status_requires_fresh_unambiguous_data(self):
        for missing in ['inventory','catalog']:
            market=data(UK,available=0,inbound=0,warehouse=0,sales7=0,sales30=18)
            market['inventory']['items']['toy'].update(transfer=0,processing=0)
            market[missing]['capturedAt']='2020-01-01T00:00:00Z'
            self.assertEqual(analyze({UK:market})[0]['action'],'Review data')

    def test_stale_local_warehouse_stock_does_not_authorize_ship_quantity(self):
        market=data(UK,available=0,inbound=0);market['catalog']['capturedAt']='2020-01-01T00:00:00Z'
        self.assertIsNone(analyze({UK:market})[0]['send'])

    def test_same_fnsku_aliases_do_not_duplicate_stock_or_health_sales(self):
        market=data(UK)
        for kind in ['inventory','health','catalog']:
            market[kind]['items']['second-sku']=dict(market[kind]['items']['toy'])
        row=analyze({UK:market})[0]
        self.assertEqual(row['available'],50);self.assertEqual(row['sales30'],60)

    def test_all_country_charged_report_is_deduplicated_and_uk_currency_is_separate(self):
        charges=[{'sku':'toy','fnsku':'FNSKU','country':'DE','currency':'EUR','charged':3,'quantity':2,'chargeDate':'2026-09-15','ageTier':'181-210'},
                 {'sku':'toy','fnsku':'FNSKU','country':'FR','currency':'EUR','charged':4,'quantity':2,'chargeDate':'2026-09-15','ageTier':'181-210'},
                 {'sku':'toy','fnsku':'FNSKU','country':'GB','currency':'GBP','charged':5,'quantity':2,'chargeDate':'2026-09-15','ageTier':'181-210'}]
        markets={m:data(m) for m in MARKETS}
        for m in markets:markets[m]['charges']=snapshot(charges)
        rows=analyze(markets,snapshot({'FNSKU':{'enrolled':True}}))
        eu=next(r for r in rows if r['pooled']);uk=next(r for r in rows if r['pool']==UK)
        self.assertEqual(eu['chargedSurcharge'],7);self.assertEqual(eu['chargeCurrency'],'EUR')
        self.assertEqual(uk['chargedSurcharge'],5);self.assertEqual(uk['chargeCurrency'],'GBP')

    def test_pan_eligibility_or_opt_in_does_not_equal_enrollment(self):
        report=b'FNSKU\tPan-EU status\tEnrol\nFNSKU\tEligible\tYes\n'
        self.assertFalse(parse_report('pan',report)['FNSKU']['enrolled'])

    def test_actual_german_pan_report_statuses_distinguish_active_eligible_and_expired(self):
        payload=('FnSKU\tPan-EU-Status\tPAN-EU-Ablaufdatum\n'
                 'active\tRegistriert\t\nsoon\tProduktregistrierung endet bald\t2026-10-24\n'
                 'eligible\tBerechtigt\t\nexpired\tRegistrierung abgelaufen\t\n').encode()
        rows=parse_report('pan',payload)
        self.assertTrue(rows['active']['enrolled']);self.assertTrue(rows['soon']['enrolled'])
        self.assertFalse(rows['eligible']['enrolled']);self.assertFalse(rows['expired']['enrolled'])
        self.assertEqual(rows['soon']['expires'],'2026-10-24')

    def test_health_fees_blank_are_unknown_and_disjoint_bands_are_added(self):
        report=b'sku\tunits-shipped-t7\tunits-shipped-t30\testimated-ais-181-210-days\testimated-ais-211-240-days\nblank\t\t\t\t\ntoy\t7\t30\t1.5\t2.5\n'
        rows=parse_report('health',report)
        self.assertIsNone(rows['blank']['sales30']);self.assertIsNone(rows['blank']['agedFeeEstimate'])
        self.assertEqual(rows['toy']['agedFeeEstimate'],4)

    def test_inventory_api_uses_fulfillable_inbound_and_reserved_breakdown(self):
        rows=inventory_rows([{'condition':'NewItem','sellerSku':'toy','fnSku':'F','inventoryDetails':{
            'fulfillableQuantity':4,'inboundWorkingQuantity':2,'inboundShippedQuantity':3,'inboundReceivingQuantity':1,
            'reservedQuantity':{'pendingCustomerOrderQuantity':9,'pendingTransshipmentQuantity':7,'fcProcessingQuantity':2}}}])
        self.assertEqual(rows['toy']['available'],4);self.assertEqual(rows['toy']['inbound'],6)
        self.assertEqual(rows['toy']['transfer'],7);self.assertEqual(rows['toy']['customerReserved'],9)

    def test_inventory_refresh_uses_bounded_sku_batches(self):
        catalog={'items':{f'sku{i}':{'active':True} for i in range(75)}}
        saved=[];calls=[]
        class API:
            def call(self,path,params):
                skus=params['sellerSkus'].split(',');calls.append(skus)
                return {'payload':{'inventorySummaries':[{'sellerSku':sku,'condition':'NewItem','fnSku':sku,'inventoryDetails':{'fulfillableQuantity':1}} for sku in skus]}}
        with patch('fba_planning_worker.latest_snapshot',side_effect=lambda kind,*args:catalog if kind=='catalog' else None),patch('fba_planning_worker.snapshot',side_effect=lambda *args:saved.append(args)),patch('fba_planning_worker.time.sleep'):
            refresh_inventory(API(),Path('.'),DE)
        self.assertEqual([len(c) for c in calls],[50,25]);self.assertEqual(len(saved[0][3]),75)

    def test_partial_inventory_batch_failure_never_replaces_last_snapshot(self):
        catalog={'items':{f'sku{i}':{'active':True} for i in range(75)}}
        class API:
            calls=0
            def call(self,path,params):
                self.calls+=1
                if self.calls==2:raise TimeoutError('Temporary network failure')
                return {'payload':{'inventorySummaries':[]}}
        with patch('fba_planning_worker.latest_snapshot',side_effect=lambda kind,*args:catalog if kind=='catalog' else None),patch('fba_planning_worker.snapshot') as publish,patch('fba_planning_worker.time.sleep'):
            with self.assertRaises(TimeoutError):refresh_inventory(API(),Path('.'),DE)
            publish.assert_not_called()


if __name__=='__main__':unittest.main()
