import ast
import logging
from pathlib import Path
from types import SimpleNamespace

from flask import Flask, Response, render_template_string
from product_locations import resolve_location_groups, packing_location_lines, format_locations


def product(pid, inventory, multiplier=1):
    return dict(idProductInfo=pid, inventory_item_id=inventory, inventory_multiplier=multiplier)


def shelf(pid, sid, name=None, stickered=0):
    return dict(idProductInfo=pid, StellingId=sid, StellingNaam=name or f'1_A_{sid}',
                Location='Warehouse', Stickered=stickered, IsLarge=0, PalletType='EURO')


def test_us_single_and_base_share_live_locations_but_sets_keep_their_own():
    products = [product(1, 10), product(2, 10), product(3, 10, 5), product(4, 10, 10), product(5, 20)]
    rows = [shelf(1, 1), shelf(2, 2), shelf(3, 3), shelf(4, 4), shelf(5, 5)]
    groups = resolve_location_groups(products, rows)
    assert {row['StellingId'] for row in groups[1]['own']} == {1, 2}
    assert groups[1]['own'] == groups[2]['own']
    assert [row['StellingId'] for row in groups[3]['own']] == [3]
    assert {row['StellingId'] for row in groups[3]['singles']} == {1, 2}
    assert [row['StellingId'] for row in groups[4]['own']] == [4]
    rows[0]['StellingId'] = 6
    moved = resolve_location_groups(products, rows)
    assert {row['StellingId'] for row in moved[2]['own']} == {2, 6}
    assert {row['StellingId'] for row in moved[3]['singles']} == {2, 6}
    assert [row['StellingId'] for row in moved[3]['own']] == [3]


def test_duplicates_use_native_metadata_and_null_inventory_does_not_link_products():
    products = [product(1, 10), product(2, 10), product(3, None), product(4, None)]
    rows = [shelf(1, 1, stickered=1), shelf(2, 1, stickered=2), shelf(3, 3), shelf(4, 4)]
    groups = resolve_location_groups(products, rows)
    assert len(groups[1]['own']) == len(groups[2]['own']) == 1
    assert groups[1]['own'][0]['Stickered'] == 1
    assert groups[2]['own'][0]['Stickered'] == 2
    assert [row['StellingId'] for row in groups[3]['own']] == [3]
    assert [row['StellingId'] for row in groups[4]['own']] == [4]


def test_slip_has_one_line_for_singles_two_for_sets_and_explicit_missing_locations():
    groups = resolve_location_groups([product(1, 10), product(2, 10, 5)], [shelf(1, 1)])
    assert [line['label'] for line in packing_location_lines(groups[1])] == ['Singles']
    lines = packing_location_lines(groups[2])
    assert lines[0] == dict(label='Sets (×5)', text='Not assigned')
    assert lines[1]['label'] == 'Singles' and '1_A_1' in lines[1]['text']
    assert 'Sets' not in lines[1]['text']


def test_many_shelves_are_shortened_with_an_explicit_remaining_count():
    text = format_locations([shelf(1, i) for i in range(1, 7)])
    assert '1_A_1' in text and '1_A_3' in text
    assert '1_A_4' not in text and '+3 more' in text


def test_amazon_packing_route_renders_distinct_set_and_single_locations():
    root = Path(__file__).resolve().parents[1]
    source = (root / 'current_app/routes/fba_shipments.py').read_text(encoding='utf-8')
    tree = ast.parse(source)
    route = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'packing_slip')
    route.decorator_list = []
    template = next(node.value.value for node in tree.body if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == 'PACKING_SLIP_TEMPLATE' for target in node.targets))
    groups = resolve_location_groups([product(1, 10), product(2, 10, 5)], [shelf(1, 1), shelf(2, 2)])
    captured = {}
    def pdf(html, *args, **kwargs):
        captured['html'] = html
        return b'%PDF-test'
    namespace = dict(logging=logging, load_product_info=lambda: None,
                     load_location_groups=lambda fetch: groups, fetch_all=None,
                     get_shipments_from_db=lambda shipment: [dict(plan_id='plan', shipment_confirmation_id='FBA123',
                         boxes=[dict(count=2, items=[dict(asin='SETASIN', quantity=3, msku='sku', fnsku='fnsku')])])],
                     amazon_api=SimpleNamespace(get=lambda path: {'items': []}),
                     shipment_catalog=SimpleNamespace(product_info_cache={'SETASIN': dict(idProductInfo=2, ProductTitle='Set product')}),
                     packing_location_lines=packing_location_lines, render_template_string=render_template_string,
                     PACKING_SLIP_TEMPLATE=template, platform=SimpleNamespace(system=lambda: 'Linux'),
                     pdfkit=SimpleNamespace(configuration=lambda **kwargs: None, from_string=pdf),
                     datetime=__import__('datetime').datetime, Response=Response)
    exec(compile(ast.Module(body=[route], type_ignores=[]), str(root / 'current_app/routes/fba_shipments.py'), 'exec'), namespace)
    app = Flask(__name__)
    with app.test_request_context():
        response = namespace['packing_slip']('shipment')
    assert response.status_code == 200
    html = captured['html']
    assert '<strong>Sets (×5):</strong> Warehouse: 1_A_2' in html
    assert '<strong>Singles:</strong> Warehouse: 1_A_1' in html
    assert html.count('<th>Stelling Info</th>') == 1


def test_standalone_locations_have_no_singles_label_but_variants_do():
    products = [product(1, 10), product(2, 20), product(3, 20, 5),
                dict(product(4, 30), ASIN='BASE', ASIN_US='US'), product(5, None)]
    groups = resolve_location_groups(products, [shelf(1, 1), shelf(5, 5)])
    for pid in (1, 5):
        assert groups[pid]['has_variants'] is False
        assert packing_location_lines(groups[pid])[0]['label'] == ''
    for pid in (2, 3, 4):
        assert groups[pid]['has_variants'] is True
    assert packing_location_lines(groups[2])[0]['label'] == 'Singles'
    assert packing_location_lines(groups[4])[0]['label'] == 'Singles'
