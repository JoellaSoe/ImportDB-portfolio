"""Opt-in HTTP and MySQL rehearsal; all fixtures are rolled back.

Run with RUN_CLONE_INVENTORY_TESTS=1, USE_CLONE=1, and DB_*/CLONE_DB_*
pointing to the same local lightsail_clone database. External APIs are mocked.
"""
import os
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get('RUN_CLONE_INVENTORY_TESTS') != '1',
    reason='Requires explicit opt-in to the local migrated clone',
)


class TransactionCursor:
    """Let route transaction setup use the fixture's existing transaction."""

    def __init__(self, cursor):
        self.cursor = cursor

    def execute(self, operation, *args, **kwargs):
        statement = operation.strip().rstrip(";").upper()
        if statement == "SET TRANSACTION ISOLATION LEVEL READ COMMITTED":
            # The outer fixture transaction already uses this isolation level.
            return None
        return self.cursor.execute(operation, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.cursor, name)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.cursor.close()


class TransactionConnection:
    """Keep real route SQL inside one rollback-only fixture transaction."""
    def __init__(self, conn):
        self.conn = conn

    @property
    def autocommit(self):
        return False

    @autocommit.setter
    def autocommit(self, value):
        pass

    def cursor(self, **kwargs):
        return TransactionCursor(self.conn.cursor(**kwargs))

    def commit(self):
        pass

    def rollback(self):
        cur = self.conn.cursor()
        cur.execute('ROLLBACK TO SAVEPOINT rehearsal_request')
        cur.close()

    def close(self):
        pass

    def is_connected(self):
        return self.conn.is_connected()


@pytest.fixture
def clone(monkeypatch):
    import mysql.connector
    import app as module
    import db
    import product_inventory
    import container_reservations
    from routes import container_lines, container_queue, container_uploads, fba_usa, issues, product_admin
    flask_app = module.app
    cfg = flask_app.config['CLONE_DB']
    assert flask_app.config['USE_CLONE']
    assert cfg['database'] == 'lightsail_clone'
    assert cfg['host'] in ('localhost', '127.0.0.1') and cfg['port'] == 3306
    assert flask_app.config['NEW_DB'] == cfg
    conn = mysql.connector.connect(**cfg)
    cur = conn.cursor(dictionary=True)
    cur.execute('SELECT DATABASE() name')
    assert cur.fetchone()['name'] == 'lightsail_clone'
    conn.start_transaction(isolation_level='READ COMMITTED')
    wrapper = TransactionConnection(conn)
    monkeypatch.setattr(db, 'get_db', lambda: wrapper)
    monkeypatch.setattr(product_inventory, 'get_db', lambda: wrapper)
    monkeypatch.setattr(product_admin, 'get_db', lambda: wrapper)
    for module_with_connection in (container_reservations, container_lines, container_queue, container_uploads, fba_usa, issues):
        monkeypatch.setattr(module_with_connection, 'get_db', lambda: wrapper)
    monkeypatch.setitem(flask_app.config, 'TESTING', True)
    monkeypatch.setitem(flask_app.config, 'WTF_CSRF_ENABLED', False)
    cur.execute('SELECT id FROM users ORDER BY id LIMIT 1')
    uid = cur.fetchone()['id']
    monkeypatch.setattr(module.login_manager, '_user_callback', lambda ident: module.User(uid, 'Clone rehearsal', 2))
    client = flask_app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(uid)
        session['_fresh'] = True
        session['two_factor_verified'] = True
        session['auth_time'] = int(time.time())
    cur.execute('INSERT INTO Inventory (Importtoys) VALUES (1000)')
    inv_id = cur.lastrowid
    pids = []
    asins = []
    for multiplier in (1, 5, 10):
        asin = f'CLONETEST{multiplier}'
        cur.execute('INSERT INTO ProductInfo (inventory_item_id,ASIN,ASIN_US,ProductTitle,inventory_multiplier,usa_carton) VALUES (%s,%s,%s,%s,%s,1)',
                    (inv_id, asin, asin, 'Clone rehearsal', multiplier))
        pid = cur.lastrowid
        cur.execute('INSERT INTO ProductInventory (idProductInfo) VALUES (%s)', (pid,))
        pids.append(pid)
        asins.append(asin)
    cur.execute("INSERT INTO container_uploads (original_name,stored_name) VALUES ('Clone rehearsal','Clone rehearsal')")
    upload = cur.lastrowid

    class Rehearsal:
        module = None

        def rows(self, sql, args=()):
            cur.execute(sql, args)
            return cur.fetchall()

        def request(self, method, url, **kwargs):
            cur.execute('SAVEPOINT rehearsal_request')
            return client.open(url, method=method, **kwargs)

        def post(self, url, **kwargs):
            response = self.request('POST', url, **kwargs)
            assert response.status_code == 200, (response.status_code, response.get_json())
            data = response.get_json()
            assert data['ok'], data
            return data

        def line(self, index, quantity):
            created = self.post(f'/container_import/ui/{upload}/lines', json={'ASIN': asins[index]})
            line = created['line']['line_id']
            self.post(f'/container_import/ui/{upload}/lines/{line}', json={'items': quantity})
            return line

        def stock(self, index):
            return self.rows('SELECT * FROM ProductInventory WHERE idProductInfo=%s', (pids[index],))[0]

        def shared(self):
            return self.rows('SELECT Importtoys FROM Inventory WHERE inventory_item_id=%s', (inv_id,))[0]['Importtoys']

    context = Rehearsal()
    context.module, context.cur = module, cur
    context.pids, context.asins, context.inv_id, context.upload = pids, asins, inv_id, upload
    try:
        yield context
    finally:
        conn.rollback()
        cur.close()
        conn.close()


def test_set_reserve_print_revert_delete_and_audit(clone):
    line = clone.line(2, 3)
    base = f'/container_import/ui/{clone.upload}/lines/{line}'
    assert clone.shared() == 970
    assert clone.stock(2)['reserved_usa'] == 3
    assert clone.stock(0)['reserved_usa'] == clone.stock(1)['reserved_usa'] == 0
    clone.post(base+'/transfer', json={'amount': 3})
    assert clone.stock(2)['reserved_usa'] == 0
    assert clone.stock(2)['printed_usa'] == 3
    clone.post(base+'/transfer', json={'amount': 3})
    assert clone.stock(2)['printed_usa'] == 3
    clone.post(base+'/revert_printed')
    assert clone.stock(2)['reserved_usa'] == 3 and clone.shared() == 970
    clone.post(base+'/delete')
    assert clone.shared() == 1000 and clone.stock(2)['reserved_usa'] == 0
    assert len(clone.rows('SELECT audit_id FROM Inventory_Audit WHERE inventory_item_id=%s',(clone.inv_id,))) == 2
    assert len(clone.rows('SELECT audit_id FROM ProductInventory_Audit WHERE idProductInfo=%s',(clone.pids[2],))) == 4


def test_single_and_sets_ship_in_product_quantities(clone):
    lines = [clone.line(index, qty) for index, qty in enumerate((2, 3, 4))]
    assert clone.shared() == 943
    response = clone.request('POST', f'/container_import/ui/{clone.upload}/status', data={'shipping_status': 'outbound'})
    assert response.status_code == 409 and response.get_json()['code'] == 'NOT_ALL_PRINTED'
    for line, qty in zip(lines, (2, 3, 4)):
        clone.post(f'/container_import/ui/{clone.upload}/lines/{line}/transfer', json={'amount': qty})
    clone.post(f'/container_import/ui/{clone.upload}/status', data={'shipping_status': 'outbound'})
    assert [clone.stock(i)['outbound'] for i in range(3)] == [2, 3, 4]
    clone.post(f'/container_import/ui/{clone.upload}/status', data={'shipping_status': 'arrived_global'})
    assert [clone.stock(i)['GlobalUSA'] for i in range(3)] == [2, 3, 4]
    assert all(clone.stock(i)['outbound'] == clone.stock(i)['printed_usa'] == 0 for i in range(3))
    assert clone.shared() == 943


def test_mixed_box_cartons_and_print_reversal(clone):
    lines = [clone.line(0, 2), clone.line(1, 3)]
    data = clone.post(f'/container_import/ui/{clone.upload}/mixed_boxes', json={'line_ids': lines, 'mix_sku': 'CLONE-MIX', 'cartons': 4, 'palletletter': 'A'})
    mix = data['mixed_box_id']
    base = f'/container_import/ui/{clone.upload}/mixed_boxes/{mix}'
    assert [clone.stock(i)['reserved_usa'] for i in (0,1)] == [8,12]
    assert clone.shared() == 932
    clone.post(base+'/transfer')
    assert [clone.stock(i)['printed_usa'] for i in (0,1)] == [8,12]
    clone.post(base+'/revert_printed')
    assert [clone.stock(i)['reserved_usa'] for i in (0,1)] == [8,12]
    clone.post(base+'/delete')
    # Dissolving a mix retains its children as ordinary reserved lines.
    assert clone.shared() == 983
    assert [clone.stock(i)['reserved_usa'] for i in (0,1)] == [2,3]
    for line in lines:
        clone.post(f'/container_import/ui/{clone.upload}/lines/{line}/delete')
    assert clone.shared() == 1000
    assert all(clone.stock(i)['reserved_usa'] == clone.stock(i)['printed_usa'] == 0 for i in (0,1))


def test_manual_inventory_adjustment_is_product_specific(clone):
    with clone.module.app.test_request_context('/'):
        ok, message = clone.module.update_all_inventories(clone.inv_id, {'Importtoys': 900, 'GlobalUSA': 17, 'Amazon': 5}, product_id=clone.pids[1])
    assert ok, message
    assert clone.shared() == 900
    assert clone.stock(1)['GlobalUSA'] == 17 and clone.stock(1)['Amazon'] == 5
    assert clone.stock(0)['GlobalUSA'] == clone.stock(2)['GlobalUSA'] == 0


def test_fba_set_deduction_and_repeat_protection(clone, monkeypatch):
    clone.cur.execute('UPDATE ProductInventory SET GlobalUSA=7 WHERE idProductInfo=%s',(clone.pids[1],))
    clone.cur.execute("INSERT INTO fba_usa_shipments (amazon_shipment_id,status) VALUES ('CLONE-FBA','draft')")
    shipment = clone.cur.lastrowid
    clone.cur.execute('INSERT INTO fba_usa_shipment_items (shipment_id,idProductInfo,inventory_item_id,asin,sku,quantity,inventory_multiplier) VALUES (%s,%s,%s,%s,%s,3,5)',(shipment,clone.pids[1],clone.inv_id,clone.asins[1],'CLONE-SKU'))
    from routes import fba_usa

    monkeypatch.setattr(fba_usa, 'fetch_fba_usa_current_amazon_shipment', lambda *a,**k: {'fresh_status': 'WORKING'})
    monkeypatch.setattr(fba_usa, 'refresh_fba_usa_shipment_from_amazon', lambda *a,**k: None)
    for _ in range(2):
        response = clone.request('POST', f'/fba/usa/{shipment}/deduct')
        assert response.status_code == 302
        assert clone.stock(1)['GlobalUSA'] == 4
    assert clone.shared() == 1000
    assert clone.stock(0)['GlobalUSA'] == clone.stock(2)['GlobalUSA'] == 0
    assert clone.rows('SELECT deducted_quantity FROM fba_usa_shipment_items WHERE shipment_id=%s',(shipment,))[0]['deducted_quantity'] == 3


def test_search_detail_history_csv_and_live_fba_matching(clone, caplog):
    clone.line(1, 3)
    for url in ['/', f'/?query={clone.asins[1]}', f'/product/{clone.pids[1]}', f'/product/{clone.pids[1]}/history', f'/container_import/ui/{clone.upload}', '/fba/usa?status=all']:
        response = clone.request('GET', url)
        assert response.status_code == 200, (url, response.status_code)
        assert b'Traceback' not in response.data
    query, headers = clone.module.build_multiple_csv_export_query(['ProductInfo','Inventory','ProductInventory','ProductInventory_Audit'], ['ProductInfo.ASIN','Inventory.Importtoys','ProductInventory.reserved_usa','ProductInventory_Audit.action'])
    rows = clone.rows(query + ' WHERE pr.idProductInfo=%s', (clone.pids[1],))
    assert rows and rows[0]['pinv_reserved_usa'] == 3
    assert not [r for r in caplog.records if r.levelname in ('ERROR','CRITICAL')]


def test_linked_us_and_set_locations_stay_live_and_separate(clone):
    from product_locations import load_location_groups, packing_location_lines
    cur = clone.cur
    cur.execute('SELECT StellingId FROM stellingen ORDER BY StellingId LIMIT 4')
    shelves = [row['StellingId'] for row in cur.fetchall()]
    assert len(shelves) == 4
    for pid, sid in zip(clone.pids, shelves):
        cur.execute('INSERT INTO stellinginhoud (idProductInfo,StellingId,Stickered,IsLarge) VALUES (%s,%s,0,0)', (pid, sid))
    response = clone.request('POST', f'/product/{clone.pids[0]}/add_set',
                             data={'set_asin': 'CLONELOCATIONUS', 'set_amount': '1'})
    assert response.status_code == 302
    us = clone.rows('SELECT idProductInfo FROM ProductInfo WHERE ASIN=%s', ('CLONELOCATIONUS',))[0]['idProductInfo']
    with clone.module.app.app_context():
        groups = load_location_groups(clone.module.fetch_all, [us, *clone.pids])
    assert [row['StellingId'] for row in groups[us]['own']] == [shelves[0]]
    assert [row['StellingId'] for row in groups[clone.pids[1]]['own']] == [shelves[1]]
    assert [row['StellingId'] for row in groups[clone.pids[1]]['singles']] == [shelves[0]]
    cur.execute('UPDATE stellinginhoud SET StellingId=%s WHERE idProductInfo=%s', (shelves[3], clone.pids[0]))
    with clone.module.app.app_context():
        moved = load_location_groups(clone.module.fetch_all, [us, clone.pids[1]])
    assert [row['StellingId'] for row in moved[us]['own']] == [shelves[3]]
    assert [row['StellingId'] for row in moved[clone.pids[1]]['singles']] == [shelves[3]]
    assert [row['StellingId'] for row in moved[clone.pids[1]]['own']] == [shelves[1]]
    line = clone.line(1, 2)
    payload = clone.request('GET', f'/container_import/{clone.upload}').get_json()
    row = next(row for row in payload['lines'] if row.get('line_id') == line)
    assert 'stelling_lines' not in row
    locations = clone.request('GET', f'/api/stellingen/{clone.asins[1]}?grouped=1').get_json()
    assert locations['multiplier'] == 5
    assert [r['StellingId'] for r in locations['own']] == [shelves[1]]
    assert [r['StellingId'] for r in locations['singles']] == [shelves[3]]
    us_locations = clone.request('GET', '/api/stellingen/CLONELOCATIONUS?grouped=1').get_json()
    assert [r['StellingId'] for r in us_locations['own']] == [shelves[3]]
    legacy = clone.request('GET', '/api/stellingen/CLONELOCATIONUS').get_json()
    assert isinstance(legacy, list) and legacy[0]['StellingId'] == shelves[3]
    front = clone.request('POST', '/frontpage', data={'asin': clone.asins[1], 'amount': '6', 'container': 'Clone rehearsal'})
    assert front.status_code == 302
    page = clone.request('GET', front.headers['Location'])
    assert page.status_code == 200 and b'renderLocationGroupsHTML' in page.data
    for url in [f'/product/{us}', f'/product/{clone.pids[1]}', f'/product/{clone.pids[1]}/manage',
                f'/product_voorraad?product_ids={us}&product_ids={clone.pids[1]}']:
        response = clone.request('GET', url)
        assert response.status_code == 200, (url, response.status_code)

def test_issue_comment_and_edit_update_activity_with_field_history(clone):
    from datetime import datetime
    uid = clone.rows('SELECT id FROM users ORDER BY id LIMIT 1')[0]['id']
    clone.cur.execute("INSERT INTO issues (issue_type,title,created_by,status,priority,description,worth_solving,updated_at) VALUES ('listing','Clone activity rehearsal',%s,'new',3,'Before',1,'2020-01-01')", (uid,))
    issue_id = clone.cur.lastrowid
    response = clone.request('POST', f'/issues/{issue_id}/comment', data={'comment_text': 'Comment activity'})
    assert response.status_code == 302
    issue = clone.rows('SELECT * FROM issues WHERE issue_id=%s', (issue_id,))[0]
    assert issue['updated_at'] > datetime(2020, 1, 1)
    comment = clone.rows('SELECT * FROM issue_comments WHERE issue_id=%s', (issue_id,))[0]
    assert comment['user_id'] == uid and comment['comment_text'] == 'Comment activity'
    data = dict(issue_type='listing', status='in_progress', priority='3', description='After',
                worth_solving='1', amazon_case_id='CLONECASE')
    assert clone.request('POST', f'/issues/{issue_id}/update', data=data).status_code == 302
    issue = clone.rows('SELECT * FROM issues WHERE issue_id=%s', (issue_id,))[0]
    assert issue['description'] == 'After' and issue['status'] == 'in_progress'
    updates = clone.rows("SELECT * FROM issue_comments WHERE issue_id=%s AND comment_type='internal_note'", (issue_id,))
    assert len(updates) == 1 and updates[0]['user_id'] == uid
    assert 'Omschrijving: Before → After' in updates[0]['comment_text']
    assert 'Status: Nieuw → In behandeling' in updates[0]['comment_text']
    assert 'Prioriteit:' not in updates[0]['comment_text']
    history = clone.rows("SELECT * FROM issue_history WHERE issue_id=%s AND field_name IN ('description','amazon_case_id')", (issue_id,))
    assert {row['field_name'] for row in history} == {'description', 'amazon_case_id'}
    assert all(row['changed_by'] == uid for row in history)
    before = issue['updated_at']
    assert clone.request('POST', f'/issues/{issue_id}/update', data=data).status_code == 302
    assert clone.rows('SELECT updated_at FROM issues WHERE issue_id=%s', (issue_id,))[0]['updated_at'] == before
    assert len(clone.rows('SELECT * FROM issue_comments WHERE issue_id=%s', (issue_id,))) == 2



def test_emptying_warehouse_location_removes_products_and_audits_the_change(clone):
    clone.cur.execute("INSERT INTO stellingen (Location, StellingNaam) VALUES ('Clone rehearsal', '1_A_1')")
    shelf_id = clone.cur.lastrowid
    product_id = clone.pids[0]
    clone.cur.execute(
        'INSERT INTO stellinginhoud (idProductInfo, StellingId, Stickered) VALUES (%s, %s, 1)',
        (product_id, shelf_id),
    )
    row_id = clone.cur.lastrowid

    response = clone.request('POST', '/empty_stelling', data={'stelling_id': str(shelf_id)})
    assert response.status_code == 302
    assert response.location == '/search'
    assert clone.rows('SELECT id FROM stellinginhoud WHERE id=%s', (row_id,)) == []
    assert clone.rows(
        'SELECT action FROM stellinginhoud_audit WHERE stellinginhoud_id=%s AND action=%s',
        (row_id, 'DELETE'),
    ) == [{'action': 'DELETE'}]


def test_shipment_detail_deletion_redirects_and_preserves_the_shipment(clone):
    clone.cur.execute("INSERT INTO Shipments (supplier_name, shipment_date) VALUES ('Clone rehearsal', CURRENT_DATE)")
    shipment_id = clone.cur.lastrowid
    clone.cur.execute(
        'INSERT INTO ShipmentDetails (shipment_id, idProductInfo, quantity_on_packing_slip) VALUES (%s, %s, 4)',
        (shipment_id, clone.pids[0]),
    )
    detail_id = clone.cur.lastrowid

    response = clone.request('POST', '/edit_item', data={
        'action': 'delete', 'entity_type': 'shipment_detail', 'item_id': str(detail_id),
    })
    assert response.status_code == 302
    assert response.location == '/purchase_management'
    assert clone.rows('SELECT shipment_detail_id FROM ShipmentDetails WHERE shipment_detail_id=%s', (detail_id,)) == []
    assert clone.rows('SELECT shipment_id FROM Shipments WHERE shipment_id=%s', (shipment_id,)) == [
        {'shipment_id': shipment_id},
    ]
