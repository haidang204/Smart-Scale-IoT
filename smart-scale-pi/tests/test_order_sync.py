"""Order API/outbox tests against localhost only; never production."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import sqlite3
import threading
import time
from urllib.request import Request, urlopen
from unittest.mock import patch

import pytest

from backend_service import BackendService
from cart_service import CartService, CartError
from order_payload import amount, validate_response, OrderContractError
from order_sync import OrderSyncWorker
from product_catalog import normalize_products
from kiosk_flow import KioskFlow
from ui_server import UIServer

CATALOG = [dict(product_id=101, product_code='chuoi', ai_label='banana', name='Chuối', price_per_kg_vnd=30000),
           dict(product_id=205, product_code='ca_rot', ai_label='carrot', name='Cà rốt', price_per_kg_vnd=20000)]
PRODUCTS = normalize_products(CATALOG)


def response_for(payload):
    return dict(id=77, order_code='SS-'+'A'*32, client_order_uuid=payload['client_order_uuid'],
        session_id=payload['session_id'], device_id=payload['device_id'], status='recorded', payment_status='unpaid',
        total_weight_g=float(sum(Decimal(i['weight_g']) for i in payload['items'])),
        total_amount_vnd=amount(payload['items']), created_at='2026-11-09T10:00:00Z',
        items=[dict(id=n+1, product_id=i['product_id'], product_code='sku', product_name_snapshot='Product',
                    weight_g=float(i['weight_g']), price_per_kg_snapshot=i['expected_price_per_kg_vnd'],
                    line_total_vnd=amount([i]), additions_count=i['additions_count']) for n,i in enumerate(payload['items'])])


@pytest.fixture
def api(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        orders, posts, gets = {}, [], []
        error = None
        lose_response = False
        display_code = None
        def log_message(self, *_):
            pass
        def reply(self, code, data):
            content=json.dumps(data).encode()
            self.send_response(code); self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(content))); self.end_headers(); self.wfile.write(content)
        def do_GET(self):
            self.gets.append(self.path)
            if self.path == '/device/order-products':
                return self.reply(200,CATALOG)
            uid=self.path.rsplit('/',1)[-1]
            self.reply(200,self.orders[uid]) if uid in self.orders else self.reply(404,{'detail':'not found'})
        def do_POST(self):
            assert self.path == '/device/orders'  # Any legacy POST fails the test.
            assert self.headers.get('X-Device-Key') == 'test-key'
            body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            self.posts.append(body)
            if self.error:
                return self.reply(self.error, {'detail':'deliberately private server details'})
            uid=body['client_order_uuid']
            if uid in self.orders:
                return self.reply(200,self.orders[uid])
            self.orders[uid]=response_for(body)
            if self.display_code is not None:
                self.orders[uid]["display_code"] = self.display_code
            if self.lose_response:
                self.connection.shutdown(socket.SHUT_RDWR); self.connection.close(); return
            self.reply(201,self.orders[uid])
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
    monkeypatch.setenv('BACKEND_BASE_URL',f'http://127.0.0.1:{server.server_port}')
    monkeypatch.setenv('DEVICE_API_KEY','test-key')
    try:
        yield Handler
    finally:
        server.shutdown(); server.server_close(); thread.join()


def checkout(cart, remove=False):
    sid=cart.snapshot()['session_id']
    for product,grams,token in [(PRODUCTS[0],500,'b1'),(PRODUCTS[1],1000,'c1'),(PRODUCTS[0],1000,'b2')]:
        cart.add(product,grams,token,sid)
    if remove:
        cart.remove('ca_rot',sid)
    return cart.finish(sid, products=PRODUCTS,device_id='scale-test')


def worker(cart, clock=None):
    return OrderSyncWorker(cart,backend_factory=lambda:BackendService(timeout=.5),clock=clock or time.time)


def test_catalog_contract_and_one_order_two_items_synced(api,tmp_path):
    assert normalize_products(BackendService().get_order_products()) == PRODUCTS
    cart=CartService(tmp_path/'cart.db'); closed=checkout(cart)
    row=cart.outbox_records()[0]; payload=json.loads(row['payload'])
    assert closed['sync_status']=='PENDING_SYNC'
    assert payload['items']==[dict(product_id=101,weight_g='1500',expected_price_per_kg_vnd=30000,additions_count=2),
                              dict(product_id=205,weight_g='1000',expected_price_per_kg_vnd=20000,additions_count=1)]
    assert set(payload)=={'client_order_uuid','session_id','device_id','items'}
    assert worker(cart).sync_once()
    assert len(api.posts)==len(api.orders)==1
    assert cart.outbox_records()[0]['state']=='SYNCED'
    assert cart.history(closed['session_id'])['order_id']==77
    assert cart.checkout_summary()[0]['payment_status']=='unpaid'
    # Direct backend retry demonstrates the mock's idempotent contract.
    BackendService().create_order(payload)
    assert len(api.orders)==1


def test_double_checkout_atomicity_and_immutable_payload(tmp_path):
    cart=CartService(tmp_path/'cart.db'); closed=checkout(cart)
    with pytest.raises(CartError): cart.finish(closed['session_id'])
    assert len(cart.outbox_records())==1
    with pytest.raises(sqlite3.IntegrityError):
        cart._db.execute("UPDATE order_outbox SET payload='{}'")
    assert json.loads(cart.outbox_records()[0]['payload'])['items'][0]['weight_g']=='1500'


def test_lost_post_response_then_lookup_after_restart(api,tmp_path):
    path=tmp_path/'cart.db'; cart=CartService(path); closed=checkout(cart)
    original=cart.outbox_records()[0]['payload']; api.lose_response=True
    now=[100.]; w=worker(cart,lambda:now[0]); w.sync_once()
    assert cart.outbox_records()[0]['state']=='PENDING_SYNC' and len(api.orders)==1
    cart.ensure_active() # Pending old order must not be overwritten by a new session.
    cart.close(); cart=CartService(path); now[0]=200.
    worker(cart,lambda:now[0]).sync_once()
    assert cart.outbox_records()[0]['state']=='SYNCED'
    assert cart.outbox_records()[0]['payload']==original
    assert len(api.posts)==1 and any(closed['client_order_uuid'] in p for p in api.gets)
    assert cart.snapshot()['status']=='ACTIVE'


@pytest.mark.parametrize('status',[400,401,403,404,409,422])
def test_permanent_errors_block_without_changing_payload(api,status):
    api.error=status; cart=CartService(':memory:'); checkout(cart)
    original=cart.outbox_records()[0]['payload']; w=worker(cart)
    assert w.sync_once() and not w.sync_once()
    row=cart.outbox_records()[0]
    assert row['state']=='BLOCKED' and row['last_http_status']==status
    assert row['payload']==original and 'private' not in row['last_error']
    assert len(api.posts)==1


@pytest.mark.parametrize('status',[429,500,503])
def test_transient_failure_then_get_404_and_retry_same_payload(api,status):
    api.error=status; cart=CartService(':memory:'); checkout(cart)
    now=[10.]; w=worker(cart,lambda:now[0]); w.sync_once()
    assert cart.outbox_records()[0]['state']=='PENDING_SYNC'
    assert not w.sync_once() # Backoff.
    api.error=None; now[0]=100.; w.sync_once()
    assert cart.outbox_records()[0]['state']=='SYNCED'
    assert api.posts[0]==api.posts[1] and len(api.orders)==1


def test_deleted_line_absent_and_half_even_checkout_matches_cart_math(api):
    cart=CartService(':memory:'); checkout(cart,remove=True); worker(cart).sync_once()
    assert len(api.posts[0]['items'])==1
    cart=CartService(':memory:'); sid=cart.snapshot()['session_id']
    cart.add({**PRODUCTS[0],'price_per_kg':5},500,'a',sid)
    assert cart.snapshot()['total_amount']==2 # Approved common half-even policy.
    closed=cart.finish(sid)
    assert closed['checkout_total_amount']==2 # Official API half-even.
    assert json.loads(cart.outbox_records()[0]['payload'])['items'][0]['expected_price_per_kg_vnd']==5


def test_no_guessing_id_and_no_silent_reprice():
    cart=CartService(':memory:'); sid=cart.snapshot()['session_id']
    cart.add({'id':None,'product_code':'old_banana','name':'Banana','price_per_kg':32000},500,'a',sid)
    with pytest.raises(OrderContractError): cart.finish(sid,products=PRODUCTS)
    assert cart.snapshot()['status']=='ACTIVE' and not cart.outbox_records()
    cart=CartService(':memory:'); sid=cart.snapshot()['session_id']
    cart.add(PRODUCTS[0],500,'a',sid)
    cart.finish(sid,products=[{**PRODUCTS[0],'price_per_kg':99999}])
    assert json.loads(cart.outbox_records()[0]['payload'])['items'][0]['expected_price_per_kg_vnd']==30000


def test_wrong_uuid_or_payload_response_never_synced(api):
    cart=CartService(':memory:'); checkout(cart)
    payload=json.loads(cart.outbox_records()[0]['payload'])
    wrong=response_for(payload); wrong['items'][0]['weight_g']=999
    api.orders[payload['client_order_uuid']]=wrong
    worker(cart).sync_once()
    assert cart.outbox_records()[0]['state']=='BLOCKED'


def test_outbox_and_cart_close_rollback_together(tmp_path,monkeypatch):
    cart=CartService(tmp_path/'atomic.db'); sid=cart.snapshot()['session_id']
    cart.add(PRODUCTS[0],500,'a',sid)
    original=cart._write
    def fail(document):
        original(document)
        raise RuntimeError('failure before commit')
    with monkeypatch.context() as scoped:
        scoped.setattr(cart,'_write',fail)
        with pytest.raises(RuntimeError): cart.finish(sid)
    assert cart.snapshot()['status']=='ACTIVE' and not cart.outbox_records()


def test_background_network_does_not_hold_ui_or_cart_lock():
    cart=CartService(':memory:'); checkout(cart)
    started,release=threading.Event(),threading.Event()
    class SlowBackend:
        def create_order(self,payload):
            started.set(); release.wait(2); return response_for(payload)
    w=OrderSyncWorker(cart,backend_factory=SlowBackend); w.start()
    try:
        assert started.wait(1)
        begin=time.monotonic(); cart.ensure_active(); assert cart.snapshot()['status']=='ACTIVE'
        assert time.monotonic()-begin<.2
    finally:
        release.set(); w.stop()
    assert cart.outbox_records()[0]['state']=='SYNCED'


def test_ui_status_is_persistent_and_matches_outbox_after_new_cart(api):
    from ui_server import UIState
    cart=CartService(':memory:'); ui=UIState(cart=cart)
    closed=checkout(cart); ui.show_closed()
    assert ui.get_state()['orders'][0]['sync_status']=='PENDING_SYNC'
    cart.ensure_active()
    assert ui.get_state()['orders'][0]['session_id']==closed['session_id']
    worker(cart).sync_once()
    shown=ui.get_state()['orders'][0]
    assert shown['sync_status']=='SYNCED' and shown['order_code']=='SS-'+'A'*32
    assert shown['payment_status']=='unpaid' and shown['total_amount_vnd']==65000
    assert cart.snapshot()['status']=='ACTIVE'


def test_offline_before_commit_recovers_without_new_uuid(api):
    from backend_service import BackendDeliveryUnknown
    cart=CartService(':memory:'); checkout(cart); now=[1.]
    class Offline:
        def create_order(self,_): raise BackendDeliveryUnknown('secret should never be logged')
    OrderSyncWorker(cart,backend_factory=Offline,clock=lambda:now[0]).sync_once()
    row=cart.outbox_records()[0]
    assert row['state']=='PENDING_SYNC' and 'secret' not in row['last_error']
    now[0]=100.; worker(cart,lambda:now[0]).sync_once()
    assert cart.outbox_records()[0]['state']=='SYNCED'
    assert api.posts[0]['client_order_uuid']==row['client_order_uuid']


def test_crashed_claim_recovers_after_lease_expiry(api,tmp_path):
    path=tmp_path/'crash.db'; cart=CartService(path); checkout(cart)
    claim=cart.claim_outbox(100.)
    BackendService().create_order(claim['payload']) # Commit succeeded, process "dies" before local ACK.
    cart.close(); cart=CartService(path)
    assert not worker(cart,lambda:110.).sync_once()
    assert worker(cart,lambda:131.).sync_once()
    assert cart.outbox_records()[0]['state']=='SYNCED' and len(api.posts)==1


def test_existing_legacy_history_is_not_auto_enqueued(tmp_path):
    path=tmp_path/'legacy.db'
    db=sqlite3.connect(path)
    db.execute('CREATE TABLE carts(session_id TEXT PRIMARY KEY,document TEXT NOT NULL)')
    db.execute('CREATE TABLE cart_current(singleton INTEGER PRIMARY KEY,session_id TEXT NOT NULL)')
    document={'session_id':'old-local-session','status':'COMPLETED','sync_status':'NOT_CONFIGURED','items':[]}
    original=json.dumps(document)
    db.execute('INSERT INTO carts VALUES (?,?)',('old-local-session',original))
    db.execute('INSERT INTO cart_current VALUES (1,?)',('old-local-session',))
    db.commit();db.close()
    cart=CartService(path)
    assert cart.snapshot()==document and not cart.outbox_records()
    assert cart._db.execute('SELECT document FROM carts').fetchone()[0]==original


def test_two_connections_checkout_once(tmp_path):
    path=tmp_path/'parallel.db'; a=CartService(path); b=CartService(path)
    sid=a.snapshot()['session_id']; a.add(PRODUCTS[0],500,'a',sid)
    def finish(c):
        try: c.finish(sid,revision=1); return True
        except CartError: return False
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(finish,[a,b]))==[False,True]
    assert len(a.outbox_records())==1


def test_new_display_code_response_preserves_request_and_idempotency(api, tmp_path):
    api.display_code='DH-000077'
    cart=CartService(tmp_path/'new-codes.db'); closed=checkout(cart)
    original=cart.outbox_records()[0]
    assert worker(cart).sync_once()
    saved=cart.outbox_records()[0]
    assert saved['payload']==original['payload']
    assert saved['client_order_uuid']==original['client_order_uuid']
    assert saved['state']=='SYNCED'
    assert json.loads(saved['response'])['display_code']=='DH-000077'
    note=cart.notifications()['items'][0]
    assert note['display_code']=='DH-000077' and note['order_code']=='SS-'+'A'*32
    assert cart.notification_receipt(closed['session_id'])['display_code']=='DH-000077'
    payload=json.loads(saved['payload'])
    reply=BackendService().create_order(payload)
    assert reply['display_code']=='DH-000077'
    assert len(api.orders)==1
    assert len(cart.notifications()['items'])==1
    assert all(set(p)=={'client_order_uuid','session_id','device_id','items'} for p in api.posts)
