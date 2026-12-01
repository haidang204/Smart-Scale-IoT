"""Payment safety regressions. Temporary SQLite + in-process mock only."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import threading
from uuid import UUID

import pytest

from backend_service import BackendDeliveryUnknown, BackendHTTPError, BackendServiceError
from cart_service import CartService, CartError
from order_payload import amount
from order_sync import OrderSyncWorker
from payments import PaymentService
from kiosk_flow import KioskFlow
from ui_server import UIServer

PRODUCTS = [dict(id=18, product_code='ca_rot', name='Cà rốt', price_per_kg=10000, ai_label='carrot')]
EXAMPLES = {c['label']: c['response'] for c in json.loads((Path(__file__).parents[1]/'SEPAY_API_EXAMPLES.json').read_text())['calls']}


class MockBank:
    """Idempotent API double using the copied Backend schemas, no webhook calls."""
    def __init__(self):
        self.orders, self.attempts, self.calls = {}, {}, []
        self.offline = False
        self.lose_order = self.lose_payment = self.lose_cancel = False
        self.error = None
        self.bad_response = None

    def check(self, method, path, body=None):
        self.calls.append((method, path, deepcopy(body)))
        if self.offline:
            raise BackendDeliveryUnknown('private network error')
        if self.error:
            raise BackendHTTPError(self.error)

    def get_order(self, uid):
        self.check('GET', f'/device/orders/{uid}')
        if uid not in self.orders:
            raise BackendHTTPError(404)
        return deepcopy(self.orders[uid])

    def create_order(self, payload):
        self.check('POST', '/device/orders', payload)
        uid = payload['client_order_uuid']
        if uid not in self.orders:
            o = deepcopy(EXAMPLES['create_order'])
            o.update(client_order_uuid=uid, session_id=payload['session_id'], device_id=payload['device_id'],
                     total_amount_vnd=amount(payload['items']), total_weight_g=float(payload['items'][0]['weight_g']))
            o['items'][0].update(product_id=18, weight_g=float(payload['items'][0]['weight_g']),
                price_per_kg_snapshot=payload['items'][0]['expected_price_per_kg_vnd'],
                line_total_vnd=o['total_amount_vnd'], additions_count=payload['items'][0]['additions_count'])
            o['payment_amount'] = o['total_amount_vnd']
            self.orders[uid] = o
        if self.lose_order:
            self.lose_order = False
            raise BackendDeliveryUnknown('response lost after commit')
        return deepcopy(self.orders[uid])

    def create_qr(self, uid, rid):
        self.check('POST', f'/device/orders/{uid}/payments/qr', {'request_id':rid})
        return self.payment(uid, rid, 'qr')

    def confirm_cash(self, uid, rid):
        self.check('POST', f'/device/orders/{uid}/payments/cash/confirm', {'request_id':rid, 'confirmed':True})
        return self.payment(uid, rid, 'cash')

    def get_payments(self, uid):
        self.check('GET', f'/device/orders/{uid}/payments')
        return [deepcopy(r) for r in self.attempts.values() if r['client_order_uuid'] == uid]

    def payment(self, uid, rid, method):
        if rid not in self.attempts:
            r = deepcopy(EXAMPLES['create_qr' if method == 'qr' else 'confirm_cash'])
            r.update(id=100+len(self.attempts), order_id=self.orders[uid]['id'],
                     order_code=self.orders[uid]['order_code'], client_order_uuid=uid, request_id=rid,
                     total_amount_vnd=self.orders[uid]['total_amount_vnd'], payment_amount=self.orders[uid]['total_amount_vnd'])
            if method == 'qr':
                r['expires_at'] = '2099-12-30T00:23:05Z'
                # The mock Backend generates its URL; the Pi must never rewrite it.
                r['qr_url'] = r['qr_url'].replace('amount=15000', 'amount='+str(r['payment_amount']))
            self.attempts[rid] = r
            self.orders[uid].update({k:r[k] for k in ['payment_status','payment_method','payment_code','qr_url','expires_at','paid_at']})
            self.orders[uid]['status'] = 'confirmed'
        if self.lose_payment:
            self.lose_payment = False
            raise BackendDeliveryUnknown('response lost after commit')
        r = deepcopy(self.attempts[rid])
        if self.bad_response:
            r.update(self.bad_response)
        return r

    def cancel_payment(self, uid, pid):
        self.check('POST', f'/device/orders/{uid}/payments/{pid}/cancel')
        r = next(r for r in self.attempts.values() if r['id'] == pid)
        if r['payment_status'] == 'pending':
            r['payment_status'] = 'cancelled'
            self.orders[uid]['payment_status'] = 'cancelled'
        if self.lose_cancel:
            self.lose_cancel = False
            raise BackendDeliveryUnknown('cancel committed')
        return deepcopy(r)

    def status(self, uid, status):
        self.orders[uid]['payment_status'] = status
        for r in self.attempts.values():
            if r['client_order_uuid'] == uid and r['payment_status'] == 'pending':
                r['payment_status'] = status
                if status == 'paid':r['paid_at'] = '2026-11-30T10:00:00Z'
        if status == 'paid':
            self.orders[uid]['paid_at'] = '2026-11-30T10:00:00Z'


@pytest.fixture
def setup(tmp_path):
    path = tmp_path/'cart.db'
    cart = CartService(path)
    sid = cart.snapshot()['session_id']
    cart.add(PRODUCTS[0],200,'cycle-1',sid)
    bank = MockBank()
    now = [100.]
    service = PaymentService(cart, backend_factory=lambda:bank, clock=lambda:now[0])
    return cart, service, bank, now, path


def begin(s, method='qr'):
    cart, p, bank, now, path = s
    c = cart.snapshot()
    assert p.begin(c['session_id'],c['revision'],method,PRODUCTS)
    return p.snapshot()['client_order_uuid']


def act(s, name, confirmed=False):
    cart, p, *_ = s
    c = cart.snapshot()
    return p.action(name, c['session_id'], c['revision'], confirmed)


def tick(s, count=1):
    for _ in range(count):
        s[3][0] += 100
        s[1].sync_once()


def test_cash_online_requires_explicit_confirm_and_paid(setup):
    uid=begin(setup,'cash'); cart,p,bank,*_=setup
    assert not p.sync_once() and not bank.calls
    assert not act(setup,'cash_confirm')
    assert act(setup,'cash_confirm',True)
    assert cart.snapshot()['payment_status']=='CASH_RECEIVED_LOCAL'
    assert not act(setup,'cash_confirm',True)
    tick(setup)
    assert p.snapshot()['phase']=='SUCCESS' and p.snapshot()['payment_status']=='paid'
    assert cart.snapshot()['payment_status']=='PAID'
    cash=[c for c in bank.calls if c[1].endswith('cash/confirm')]
    assert len(cash)==1 and cash[0][2]['confirmed'] is True
    UUID(cash[0][2]['request_id'])
    assert cart.snapshot()['items']  # historical receipt preserved
    cart.ensure_active()
    assert cart.snapshot()['status']=='COMPLETED' # receipt waits for explicit new cart
    assert act(setup,'new_session') and cart.snapshot()['items']==[]
    assert not p.sync_once()


def test_cash_offline_new_cart_restart_sync_same_ids(setup):
    uid=begin(setup,'cash');cart,p,bank,now,path=setup
    bank.offline=True; assert act(setup,'cash_confirm',True); rid=p.snapshot()['request_id']
    tick(setup);assert p.snapshot()['offline'] and len(p.pending_cash())==1
    assert act(setup,'new_session'); new_sid=cart.snapshot()['session_id']
    cart.close();cart=CartService(path);p=PaymentService(cart,lambda:bank,lambda:now[0])
    bank.offline=False;now[0]+=100;p.sync_once()
    assert cart.snapshot()['session_id']==new_sid and not cart.snapshot()['items']
    assert not p.pending_cash()
    assert list(bank.attempts)==[rid] and list(bank.orders)==[uid]
    assert cart.history(bank.orders[uid]['session_id'])['payment_status']=='PAID'


def test_qr_exact_amount_url_poll_paid_closes_once(setup):
    uid=begin(setup);cart,p,bank,now,_=setup
    assert cart.snapshot()['status']=='PAYMENT'
    assert not OrderSyncWorker(cart,lambda:bank).sync_once() # separate ownership
    tick(setup);q=p.snapshot()
    assert q['phase']=='POLL' and q['total_amount_vnd']==2000
    assert q['qr_url']==next(iter(bank.attempts.values()))['qr_url']
    from urllib.parse import parse_qs, urlsplit
    assert parse_qs(urlsplit(q['qr_url']).query)['amount']==['2000']
    assert q['payment_id']!=q['order']['id']
    assert not p.sync_once() # 2.5 second poll cadence
    now[0]+=2.5;p.sync_once();assert p.snapshot()['payment_status']=='pending'
    bank.status(uid,'paid');tick(setup)
    assert p.snapshot()['phase']=='SUCCESS'
    revision=cart.snapshot()['revision'];tick(setup,2)
    assert cart.snapshot()['revision']==revision
    assert not any('/transactions' in c[1] for c in bank.calls)


@pytest.mark.parametrize('status',['unpaid','pending','expired','cancelled','needs_review'])
def test_all_nonpaid_statuses_keep_cart(setup,status):
    uid=begin(setup);tick(setup);bank=setup[2];bank.status(uid,status);tick(setup)
    assert setup[0].snapshot()['status']=='PAYMENT'
    assert setup[0].snapshot()['items']
    expected='REVIEW' if status=='needs_review' else 'POLL' if status=='pending' else 'TERMINAL'
    assert setup[1].snapshot()['phase']==expected
    if status=='needs_review':
        assert not act(setup,'choose_cash') and not act(setup,'recreate_qr')


@pytest.mark.parametrize('lost',['lose_order','lose_payment'])
def test_lost_responses_replay_after_reopen(setup,lost):
    uid=begin(setup);cart,p,bank,now,path=setup
    rid=p.snapshot()['request_id'];setattr(bank,lost,True);tick(setup)
    assert p.snapshot()['offline'];cart.close()
    cart=CartService(path);p=PaymentService(cart,lambda:bank,lambda:now[0]);now[0]+=100;p.sync_once()
    assert p.snapshot()['phase']=='POLL' and p.snapshot()['request_id']==rid
    assert len(bank.orders)==len(bank.attempts)==1 and list(bank.orders)==[uid]


def test_restart_pending_no_new_attempt_and_lease_recovery(setup):
    begin(setup);tick(setup);cart,p,bank,now,path=setup;rid=p.snapshot()['request_id']
    now[0]+=100;assert p._claim();cart.close()
    cart=CartService(path);p=PaymentService(cart,lambda:bank,lambda:now[0])
    assert not p.sync_once();now[0]+=61;assert p.sync_once()
    assert p.snapshot()['request_id']==rid and len(bank.attempts)==1
    assert len([c for c in bank.calls if c[1].endswith('/qr')])==1


def test_cancel_uses_payment_id_recreate_new_rid_only_after_nonpending(setup):
    uid=begin(setup);tick(setup);cart,p,bank,*_=setup;old=p.snapshot()
    assert not act(setup,'recreate_qr')
    assert act(setup,'cancel_qr');tick(setup)
    assert p.snapshot()['phase']=='TERMINAL' and cart.snapshot()['status']=='PAYMENT'
    assert any(c[1].endswith(f"/payments/{old['payment_id']}/cancel") for c in bank.calls)
    assert bank.orders[uid]['status']=='confirmed'
    assert act(setup,'recreate_qr');tick(setup)
    assert p.snapshot()['request_id']!=old['request_id']
    assert len(bank.attempts)==1 # new identity committed, POST next turn
    tick(setup);assert len(bank.orders)==1 and len(bank.attempts)==2
    rows=cart._db.execute('SELECT request_id,response FROM payment_attempts').fetchall()
    assert len(rows)==2 and all(r[1] for r in rows)


def test_cancel_response_lost_never_creates_new_id(setup):
    begin(setup);tick(setup);rid=setup[1].snapshot()['request_id'];setup[2].lose_cancel=True
    assert act(setup,'cancel_qr');tick(setup);assert setup[1].snapshot()['offline']
    tick(setup);assert setup[1].snapshot()['payment_status']=='cancelled'
    assert setup[1].snapshot()['request_id']==rid and len(setup[2].attempts)==1


@pytest.mark.parametrize('status',['paid','needs_review'])
def test_switch_cash_rechecks_and_refuses_paid_review(setup,status):
    uid=begin(setup);tick(setup);assert act(setup,'choose_cash')
    setup[2].status(uid,status);tick(setup)
    assert not act(setup,'cash_confirm',True)
    assert not any(c[1].endswith('/cash/confirm') for c in setup[2].calls)


def test_switch_cash_network_failure_keeps_cart_and_retries_cancel(setup):
    begin(setup);tick(setup);assert act(setup,'choose_cash');setup[2].offline=True
    tick(setup);assert setup[0].snapshot()['status']=='PAYMENT'
    assert not act(setup,'cash_confirm',True)
    setup[2].offline=False;tick(setup);assert setup[1].snapshot()['phase']=='CASH_READY'
    assert act(setup,'cash_confirm',True);assert setup[0].snapshot()['status']=='PAYMENT'
    tick(setup);assert setup[1].snapshot()['phase']=='SUCCESS'


@pytest.mark.parametrize('lost',[False,True])
def test_cash_lost_ack_same_request(setup,lost):
    begin(setup,'cash');act(setup,'cash_confirm',True);rid=setup[1].snapshot()['request_id']
    setup[2].lose_payment=lost;tick(setup,2)
    assert setup[1].snapshot()['phase']=='SUCCESS' and list(setup[2].attempts)==[rid]


@pytest.mark.parametrize('code',[400,401,403,409,422])
def test_price_conflict_permanent_error_preserves_identity_and_cart(setup,code):
    begin(setup);cart,p,bank,*_=setup;old=p.snapshot();payload=cart.outbox_records()[0]['payload']
    bank.error=code;tick(setup)
    assert p.snapshot()['sync_status']=='BLOCKED' and not p.sync_once()
    assert cart.snapshot()['items'] and cart.snapshot()['status']=='PAYMENT'
    assert p.snapshot()['request_id']==old['request_id']
    assert cart.outbox_records()[0]['payload']==payload
    assert not act(setup,'recreate_qr')


@pytest.mark.parametrize('code',[408,429,500,503])
def test_retryable_http_backoff(setup,code):
    begin(setup);setup[2].error=code;tick(setup)
    assert setup[1].snapshot()['offline'] and not setup[1].sync_once()
    assert setup[1].snapshot()['sync_status']!='BLOCKED'
    setup[2].error=None;tick(setup);assert setup[1].snapshot()['phase']=='POLL'


@pytest.mark.parametrize('bad',[{'total_amount_vnd':1999},{'payment_amount':1999},{'order_id':999},{'request_id':'wrong'},
    {'qr_url':'javascript:alert(1)'},{'expires_at':'bad'},
    {'qr_url':EXAMPLES['create_qr']['qr_url']}, # 15,000 in URL differs from 2,000 order
    {'qr_url':EXAMPLES['create_qr']['qr_url'].replace('amount=15000','amount=2000').replace('SEVQR','WRONG')}])
def test_invalid_payment_ack_never_accepted(setup,bad):
    begin(setup);setup[2].bad_response=bad;tick(setup)
    assert setup[1].snapshot()['sync_status']=='BLOCKED'
    assert setup[0].snapshot()['status']=='PAYMENT'


def test_two_connections_and_double_click(setup):
    cart,p,bank,now,path=setup
    other=CartService(path);p2=PaymentService(other,lambda:bank,lambda:now[0])
    c=cart.snapshot()
    def start(service):
        try:return service.begin(c['session_id'],c['revision'],'qr',PRODUCTS)
        except CartError:return False
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(start,[p,p2]))==[False,True]
    assert len(cart.outbox_records())==1
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda service:service.sync_once(),[p,p2]))==[False,True]
    assert len(bank.orders)==len(bank.attempts)==1


def test_slow_network_does_not_hold_cart_lock(setup):
    begin(setup);cart,p,bank,*_=setup;entered=threading.Event();release=threading.Event();original=bank.get_order
    def slow(uid):
        entered.set();assert release.wait(3);return original(uid)
    bank.get_order=slow
    t=threading.Thread(target=p.sync_once);t.start()
    try:
        assert entered.wait(1)
        assert cart.snapshot()['items'] and p.snapshot()['busy']
        assert not p.sync_once() and not act(setup,'choose_cash')
    finally: release.set();t.join(4)
    assert p.snapshot()['phase']=='POLL'


def test_atomic_begin_and_cash_receipt_rollback(setup,monkeypatch):
    cart,p,*_=setup;original=cart._write
    def fail(c):original(c);raise sqlite3.OperationalError('disk failure')
    with monkeypatch.context() as m:
        m.setattr(cart,'_write',fail)
        with pytest.raises(sqlite3.Error):begin(setup,'cash')
    assert cart.snapshot()['status']=='ACTIVE' and not cart.outbox_records() and p.snapshot() is None
    begin(setup,'cash')
    with monkeypatch.context() as m:
        m.setattr(cart,'_write',fail)
        with pytest.raises(sqlite3.Error):act(setup,'cash_confirm',True)
    assert cart.snapshot()['status']=='PAYMENT' and not p.snapshot()['cash_received_at']
    assert not cart._db.execute('SELECT * FROM payment_attempts').fetchall()


def test_migration_preserves_old_orders_cart_and_memory_table(setup):
    cart,p,*_=setup
    cart._db.execute('CREATE TABLE product_memory_test (data TEXT)')
    cart._db.execute("INSERT INTO product_memory_test VALUES ('untouched')")
    before=cart.snapshot();PaymentService(cart)
    assert cart.snapshot()==before
    assert cart._db.execute('SELECT data FROM product_memory_test').fetchone()[0]=='untouched'
    assert not cart.outbox_records()


def test_checkout_freezes_add_delete_and_recognition(setup):
    cart,p,*_=setup;ui=UIServer(cart=cart);ui.payments=p
    flow=KioskFlow(ui,None,PRODUCTS,cart=cart,save_samples=False)
    ui.set_action_handler(flow);c=cart.snapshot()
    assert flow.dispatch_action('payment_start',dict(session_id=c['session_id'],revision=c['revision'],payment_method='qr'))
    assert flow.begin(200) is None
    assert ui.get_state()['items'] and ui.get_state()['payment']
    with pytest.raises(CartError):cart.remove('ca_rot',c['session_id'])
    with pytest.raises(CartError):cart.add(PRODUCTS[0],200,'new-cycle',c['session_id'])
    with pytest.raises(CartError):cart.finish(c['session_id'],cancel=True)


def test_paid_notification_updates_same_entry_and_read_revision(setup):
    uid=begin(setup);tick(setup);cart,p,bank,*_=setup
    note=cart.notifications()['items'][0]
    assert 'chờ' in note['payment_label']
    cart.read_notifications([{'id':note['id'],'revision':note['revision']}])
    bank.status(uid,'paid');tick(setup)
    paid=cart.notifications()['items'][0]
    assert paid['id']==note['id'] and paid['revision']>note['revision'] and not paid['read']
    assert paid['payment_label']=='Đã thanh toán'


def test_additive_migration_preserves_legacy_outbox_and_notifications(tmp_path):
    cart=CartService(tmp_path/'legacy.db');sid=cart.snapshot()['session_id']
    cart.add(PRODUCTS[0],200,'one',sid);cart.finish(sid,products=PRODUCTS)
    before={t:cart._db.execute('SELECT * FROM '+t).fetchall() for t in ['carts','cart_current','order_outbox','ui_notifications','ui_notification_meta']}
    PaymentService(cart)
    assert before=={t:cart._db.execute('SELECT * FROM '+t).fetchall() for t in before}


def test_cash_after_qr_cannot_close_locally_on_network_loss(setup):
    begin(setup);tick(setup);assert act(setup,'choose_cash');tick(setup)
    assert act(setup,'cash_confirm',True);setup[2].offline=True;tick(setup)
    assert setup[0].snapshot()['status']=='PAYMENT'
    assert not act(setup,'new_session')


def test_delayed_qr_paid_during_cash_confirmation_requires_review(setup):
    uid=begin(setup);tick(setup);act(setup,'choose_cash');tick(setup)
    act(setup,'cash_confirm',True);setup[2].status(uid,'paid');tick(setup)
    assert setup[1].snapshot()['phase']=='REVIEW'
    assert setup[1].snapshot()['cash_received_at']
    assert setup[0].snapshot()['status']=='PAYMENT'
    assert not any(c[1].endswith('cash/confirm') for c in setup[2].calls)


@pytest.fixture
def http_bank(monkeypatch):
    """Exercise the real urllib client without any production host access."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    bank=MockBank()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*_):pass
        def serve(self,method):
            assert self.headers['X-Device-Key']=='mock-device-key'
            length=int(self.headers.get('Content-Length','0'))
            data=json.loads(self.rfile.read(length)) if length else None
            parts=self.path.strip('/').split('/')
            try:
                if self.path=='/device/orders':result=bank.create_order(data)
                elif len(parts)==3:result=bank.get_order(parts[2])
                elif len(parts)==4:
                    result=[deepcopy(a) for a in bank.attempts.values() if a['client_order_uuid']==parts[2]]
                elif parts[-1]=='qr':result=bank.create_qr(parts[2],data['request_id'])
                elif parts[-1]=='confirm':
                    assert data['confirmed'] is True
                    result=bank.confirm_cash(parts[2],data['request_id'])
                elif parts[-1]=='cancel':result=bank.cancel_payment(parts[2],int(parts[-2]))
                else:raise AssertionError('Unexpected endpoint')
                status=200
            except BackendHTTPError as exc:status=exc.status;result={'detail':'mock only'}
            body=json.dumps(result).encode();self.send_response(status)
            self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(body)))
            self.end_headers();self.wfile.write(body)
        def do_GET(self):self.serve('GET')
        def do_POST(self):self.serve('POST')
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
    monkeypatch.setenv('BACKEND_BASE_URL',f'http://127.0.0.1:{server.server_port}')
    monkeypatch.setenv('DEVICE_API_KEY','mock-device-key')
    try:yield bank
    finally:server.shutdown();server.server_close();t.join()


def test_real_device_client_qr_cancel_history_cash(http_bank,setup):
    from backend_service import BackendService
    cart,p,*_=setup;p.backend_factory=lambda:BackendService(timeout=.5)
    uid=begin(setup);tick(setup)
    assert p.snapshot()['phase']=='POLL'
    history=BackendService().get_payments(uid)
    assert history[0]['id']==p.snapshot()['payment_id']
    assert act(setup,'choose_cash');tick(setup)
    assert p.snapshot()['phase']=='CASH_READY'
    assert act(setup,'cash_confirm',True);tick(setup)
    assert p.snapshot()['phase']=='SUCCESS'
    assert len(http_bank.orders)==1 and len(http_bank.attempts)==2
    assert cart.snapshot()['payment_status']=='PAID'


def test_local_http_double_submit_cash_explicit_and_restore(http_bank,setup):
    from backend_service import BackendService
    from test_cart_http import post, context
    cart,p,*_=setup;p.backend_factory=lambda:BackendService(timeout=.5)
    ui=UIServer(port=0,cart=cart);ui.payments=p
    flow=KioskFlow(ui,None,PRODUCTS,cart=cart,save_samples=False);ui.set_action_handler(flow);ui.start()
    try:
        body={**context(ui),'payment_method':'cash'}
        assert post(ui,'payment/start',body)[0]==200
        assert post(ui,'payment/start',body)[0]==409
        assert not p.sync_once() and not http_bank.calls
        body=context(ui)
        assert post(ui,'payment/cash-confirm',body)[0]==409
        assert post(ui,'payment/cash-confirm',{**body,'confirmed':True})[0]==200
        assert post(ui,'payment/cash-confirm',{**body,'confirmed':True})[0]==409
        tick(setup)
        assert ui.get_state()['payment']['phase']=='SUCCESS'
        assert post(ui,'payment/new-session',context(ui))[0]==200
        assert not ui.get_state()['items'] and ui.get_state()['payment'] is None
    finally:ui.stop()


def test_cash_ready_after_qr_detects_late_review_before_receipt(setup):
    uid=begin(setup);tick(setup);act(setup,'choose_cash');tick(setup)
    assert setup[1].snapshot()['phase']=='CASH_READY'
    setup[2].status(uid,'needs_review');tick(setup)
    assert setup[1].snapshot()['phase']=='REVIEW'
    assert not act(setup,'cash_confirm',True)
    assert not setup[1].snapshot()['cash_received_at']


def test_cash_ready_after_qr_offline_refuses_receipt_until_reconnected(setup):
    begin(setup);tick(setup);act(setup,'choose_cash');tick(setup)
    setup[2].offline=True;tick(setup)
    assert setup[1].snapshot()['phase']=='CASH_READY'
    assert not act(setup,'cash_confirm',True)
    setup[2].offline=False;tick(setup)
    assert act(setup,'cash_confirm',True)
