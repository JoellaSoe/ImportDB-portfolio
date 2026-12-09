import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'current_app'))
from fba_planning import analyze, UK, DE, EU
from fba_shipment_model import recommendations
from fba_planning_view import product_tiles
from test_fba_shipment_model import market
from test_fba_planning import snapshot


class ProductTileTests(unittest.TestCase):
    def setUp(self):
        clock=patch('fba_planning.local_today',return_value=date(2026,6,15))
        clock.start();self.addCleanup(clock.stop)

    def test_one_tile_contains_all_marketplace_figures_even_if_one_pool_matched_filter(self):
        rows=recommendations(analyze({DE:market(fnsku='DE',sales=20),UK:market(fnsku='UK',sales=30)}))
        selected=[r for r in rows if r['pool']==UK]
        tiles=product_tiles(rows,selected)
        self.assertEqual(len(tiles),1);tile=tiles[0]
        self.assertEqual(len(tile['pools']),2);self.assertEqual(len(tile['countries']),5)
        countries={r['id']:r for r in tile['countries']}
        self.assertEqual(countries[UK]['sales30'],30)
        self.assertEqual(countries[DE]['sales30'],20)
        self.assertIsNone(countries['A13V1IB3VIYZZH']['sales30'])
        self.assertEqual(tile['stocks'],[{'units':33,'sku':tile['pools'][0]['sku']}])

    def test_shared_eu_views_are_labelled_and_not_combined_with_uk_stock(self):
        sources={m:market(fnsku='shared',sales=3) for m in EU}
        sources[UK]=market(fnsku='UK',sales=9)
        rows=recommendations(analyze(sources,snapshot({'shared':{'enrolled':True}})))
        tiles=product_tiles(rows,rows)
        self.assertEqual(len(tiles),1)
        self.assertEqual(len(tiles[0]['pools']),2)
        self.assertEqual(sum(c['shared'] for c in tiles[0]['countries']),4)
        self.assertEqual(next(r for r in tiles[0]['countries'] if r['id']==UK)['sales30'],9)

    def test_aliases_of_one_fnsku_are_not_counted_twice_inside_a_marketplace(self):
        source=market(sales=30)
        for kind in ['inventory','catalog','health']:source[kind]['items']['alias']=dict(source[kind]['items']['toy'])
        rows=recommendations(analyze({UK:source}))
        country=next(c for c in product_tiles(rows,rows)[0]['countries'] if c['id']==UK)
        self.assertEqual(country['sales30'],30)

    def test_different_products_or_pack_sizes_are_not_merged_by_asin(self):
        uk=market(fnsku='UK');eu=market(fnsku='DE')
        eu['catalog']['items']['toy']['productId']=99
        rows=recommendations(analyze({UK:uk,DE:eu}))
        self.assertEqual(len(product_tiles(rows,rows)),2)

    def test_product_pagination_order_is_preserved_without_splitting_its_pools(self):
        source=market(fnsku='UK');other=market(sku='other',fnsku='other',inventory_id=2)
        other['catalog']['items']['other']['productId']=99
        for kind in ['inventory','catalog','health']:source[kind]['items'].update(other[kind]['items'])
        rows=recommendations(analyze({UK:source}))
        tiles=product_tiles(rows,list(reversed(rows)))
        self.assertEqual(tiles[0]['title'],rows[-1]['title'])
        self.assertEqual(tiles[0]['pools'][0]['id'],rows[-1]['id'])


if __name__=='__main__':unittest.main()
