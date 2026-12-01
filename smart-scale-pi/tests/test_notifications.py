"""Temporary SQLite and localhost only; no hardware or production writes."""
import json
import sqlite3
from urllib.request import Request, urlopen
from unittest.mock import patch
import pytest
from cart_service import CartService, CartError
from ui_server import UIState, UIServer
from test_order_sync import checkout, response_for


def resolve(cart, state, **kwargs):
    claim = cart.claim_outbox(now=10**12)
    assert claim
    cart.resolve_outbox(claim, state, **kwargs)
    return claim


def test_three_orders_one_entry_each_restart_and_read(tmp_path):
    path = tmp_path/'orders.db'
    cart = CartService(path)
    for _ in range(3):
        checkout(cart)
        resolve(cart, 'SYNCED', response=response_for(json.loads(cart.outbox_records()[0]['payload'])))
        cart.ensure_active()
    assert len(cart.notifications()['items']) == 3
    assert cart.notification_meta()['unread_count'] == 3
    entries = cart.notifications()['items']
    assert all(e['kind']=='SYNCED' and e['order_code']=='SS-'+'A'*32 and e['payment_label']=='Chưa thanh toán' for e in entries)
    assert all(e['time'].endswith('+07:00') for e in entries)
    assert not any('uuid' in k for e in entries for k in e)
    cart.read_notifications(entries)
    cart.close()
    cart = CartService(path)
    assert cart.notification_meta()['unread_count'] == 0
    assert len(cart.outbox_records()) == 3
    assert len(cart.notifications()['items']) == 3
    assert UIState(cart=cart).get_state()['items'] == []


def test_retry_dedup_and_read_revision_race():
    cart=CartService(':memory:'); checkout(cart)
    initial=cart.notifications()['items'][0]
    resolve(cart,'PENDING_SYNC',error='HTTP 500 private UUID secret')
    waiting=cart.notifications()['items'][0]; version=cart.notification_meta()['version']
    for _ in range(3):
        resolve(cart,'PENDING_SYNC',error='network retry')
    assert cart.notification_meta()['version']==version
    assert len(cart.notifications()['items'])==1
    cart.read_notifications([initial])
    assert cart.notification_meta()['unread_count']==1  # Old acknowledgement cannot hide a newer transition.
    cart.read_notifications([waiting]); assert cart.notification_meta()['unread_count']==0
    payload=cart.outbox_records()[0]['payload']
    resolve(cart,'SYNCED',response=response_for(json.loads(payload)))
    assert cart.notification_meta()['unread_count']==1
    assert cart.outbox_records()[0]['payload']==payload
    assert 'private' not in json.dumps(cart.notifications())


def test_sqlite_error_rolls_back_order_and_notification():
    cart=CartService(':memory:')
    with patch('notifications.upsert',side_effect=sqlite3.OperationalError('disk full')):
        with pytest.raises(sqlite3.Error): checkout(cart)
    assert cart.snapshot()['status']=='ACTIVE'
    assert not cart.outbox_records()
    assert not cart.notifications()['items']
    sid=cart.snapshot()['session_id']
    cart.finish(sid,products=__import__('test_order_sync').PRODUCTS,device_id='test')
    with pytest.raises(CartError): cart.finish(sid)
    assert len(cart.notifications()['items'])==1


def test_blocked_pagination_validation_and_cancellation():
    cart=CartService(':memory:')
    for _ in range(12):
        checkout(cart); resolve(cart,'BLOCKED',error='HTTP 409 conflict')
        cart.ensure_active()
    assert len(cart.notifications()['items'])==10
    assert cart.notifications()['has_more']
    assert len(cart.notifications(1)['items'])==2
    assert all(e['kind']=='BLOCKED' for e in cart.notifications()['items'])
    with pytest.raises(ValueError): cart.notifications(-1)
    with pytest.raises(ValueError): cart.read_notifications([{'id':True,'revision':1}])
    cart.finish(cart.snapshot()['session_id'],cancel=True)
    assert len(cart.outbox_records())==12


def test_notification_http_read_and_ui_clean():
    server=UIServer(port=0)
    checkout(server.cart); server.show_closed()
    server.start()
    try:
        with urlopen(server.url+'/api/notifications') as r: data=json.load(r)
        assert data['unread_count']==1
        entry=data['items'][0]
        request=Request(server.url+'/api/notifications/read',data=json.dumps({'entries':[entry]}).encode(),method='POST')
        with urlopen(request) as r: assert json.load(r)['unread_count']==0
        with urlopen(server.url) as r: html=r.read().decode()
        assert 'notification-bell' in html
        assert 'order-sync-panel' not in html and 'session-code' not in html
        assert server.get_state()['state']=='IDLE'
    finally: server.stop()


def test_migration_existing_outbox_is_one_time(tmp_path):
    path=tmp_path/'legacy.db'; cart=CartService(path); checkout(cart)
    # Simulate a database from before the additive notification migration, in a temporary fixture.
    cart._db.execute('DROP TABLE ui_notifications'); cart._db.execute('DROP TABLE ui_notification_meta'); cart.close()
    cart=CartService(path)
    assert len(cart.notifications()['items'])==1
    cart.read_notifications(cart.notifications()['items']); cart.close()
    cart=CartService(path)
    assert cart.notification_meta()['unread_count']==0
    assert len(cart.outbox_records())==1


@pytest.mark.parametrize('display', ['DH-000003', None, '', 'invalid', 'b0b4c414-31c5-4f91-9651-7753fbd0a642'])
def test_display_codes_are_read_only_and_keep_history(tmp_path, display):
    path=tmp_path/'codes.db'; cart=CartService(path)
    closed=checkout(cart)
    response=response_for(json.loads(cart.outbox_records()[0]['payload']))
    if display is not None: response['display_code']=display
    resolve(cart,'SYNCED',response=response)
    cart.read_notifications(cart.notifications()['items'])
    outbox=cart.outbox_records()
    notifications_before=cart._db.execute('SELECT * FROM ui_notifications').fetchall()
    meta=cart.notification_meta()
    for _ in range(3):
        note=cart.notifications()['items'][0]
        receipt=cart.notification_receipt(closed['session_id'])
        assert note['display_code']==('DH-000003' if display=='DH-000003' else None)
        assert note['order_code']==response['order_code']
        assert receipt['display_code']==note['display_code']
        assert receipt['order_code']==note['order_code']
    assert cart.outbox_records()==outbox  # Includes exact UUID, payload, response and attempts.
    assert cart._db.execute('SELECT * FROM ui_notifications').fetchall()==notifications_before
    assert cart.notification_meta()==meta
    cart.ensure_active(); assert cart.notification_receipt(closed['session_id'])==receipt
    cart.close();cart=CartService(path)
    assert cart.outbox_records()==outbox
    assert cart.notification_meta()==meta
    assert len(cart.notifications()['items'])==1
    assert cart.notifications()['items'][0]['read']


def test_order_codes_never_fallback_to_uuid_or_internal_id():
    from notifications import order_codes
    uid='b0b4c414-31c5-4f91-9651-7753fbd0a642'
    assert order_codes({'id':3,'client_order_uuid':uid})==dict(display_code=None,order_code=None)
    assert order_codes({'display_code':uid,'order_code':uid})==dict(display_code=None,order_code=None)
    assert order_codes({'display_code':'DH-1000000'})['display_code']=='DH-1000000'


def test_complete_api_receipt_includes_official_codes_without_changing_cart():
    from test_order_sync import PRODUCTS
    server=UIServer(port=0)
    sid=server.cart.snapshot()['session_id']
    server.cart.add(PRODUCTS[0],500,'one-cycle',sid)
    class Complete:
        def dispatch_action(self, action, payload):
            server.cart.finish(sid,payload['revision'],products=PRODUCTS,device_id='test')
            claim=server.cart.claim_outbox()
            response=response_for(claim['payload']);response['display_code']='DH-000003'
            server.cart.resolve_outbox(claim,'SYNCED',response=response)
            server.show_closed()
            return True
    server.set_action_handler(Complete());server.start()
    try:
        data=json.dumps({'session_id':sid,'revision':server.cart.snapshot()['revision']}).encode()
        with urlopen(Request(server.url+'/api/complete-session',data=data,method='POST')) as response:
            result=json.load(response)
        assert result['completed'] and result['sync_status']=='SYNCED'
        assert result['display_code']=='DH-000003'
        assert result['order_code']=='SS-'+'A'*32
        assert result['notification_id']==server.cart.notifications()['items'][0]['id']
        with urlopen(server.url+'/api/notifications') as response:
            assert json.load(response)['items'][0]['display_code']=='DH-000003'
        assert len(server.cart.outbox_records())==1
        assert 'display_code' not in json.loads(server.cart.outbox_records()[0]['payload'])
    finally:server.stop()
