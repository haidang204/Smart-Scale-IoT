"""F09 golden vectors and data preservation. RAM / test databases only."""
from copy import deepcopy
from decimal import Decimal, localcontext, ROUND_HALF_UP
import json
import sqlite3
from unittest.mock import patch

import pytest

from cart_service import CartService, CartError, FROZEN_MONEY_KEYS, preview_add
from money import POLICY, line_amount, basket_amount
from order_payload import amount, build_payload, validate_response, OrderContractError
from payments import PaymentService
from pricing_preflight import inspect_connection, convert_active_copy, copy_path
from ui_server import UIState
from test_payments import MockBank, EXAMPLES

PRODUCT = dict(id=18, product_code='ca_rot', name='Cà rốt', ai_label='carrot', price_per_kg=25000)
GOLDEN = [('100.1',25000,2502),('100.3',25000,2508),('100.5',25000,2512),
          ('1500',9999,14998),('396',9999,3960),('500',9999,5000),
          ('500',5,2),('500',3,2),('100.1',9999,1001),('123.456',12347,1524)]


class GoldenBank(MockBank):
    """Reply from independent fixed golden integer, never Pi's pricing helper."""
    def __init__(self, expected):
        super().__init__()
        self.expected = expected

    def create_order(self, payload):
        self.check('POST', '/device/orders', payload)
        uid = payload['client_order_uuid']
        if uid not in self.orders:
            item = payload['items'][0]
            order = deepcopy(EXAMPLES['create_order'])
            order.update(client_order_uuid=uid, session_id=payload['session_id'], device_id=payload['device_id'],
                total_amount_vnd=self.expected, payment_amount=self.expected, total_weight_g=item['weight_g'])
            order['items']=[dict(product_id=item['product_id'],weight_g=item['weight_g'],
                price_per_kg_snapshot=item['expected_price_per_kg_vnd'],line_total_vnd=self.expected,
                additions_count=item['additions_count'])]
            self.orders[uid] = order
        return deepcopy(self.orders[uid])


@pytest.fixture
def cart():
    c = CartService(':memory:')
    yield c
    c.close()


def add(cart, grams='100.1', product=PRODUCT, token='one'):
    s=cart.snapshot()
    return cart.add(product, grams, token, s['session_id'], s['revision'])


def frozen(cart, sid=None):
    s=cart.history(sid or cart.snapshot()['session_id'])
    return {k:s.get(k) for k in FROZEN_MONEY_KEYS}


def legacy(cart, status=None):
    # Exact old split-policy fixture: immutable financial facts, no live data.
    s=cart.snapshot();s.pop('pricing_policy',None)
    s['items'][0]['total_price']=2503;s['total_amount']=2503
    if status:s['status']=status
    cart._db.execute('UPDATE carts SET document=? WHERE session_id=?',(json.dumps(s),s['session_id']))
    return s


@pytest.mark.parametrize('grams,price,expected',GOLDEN)
def test_golden_all_layers(cart, grams, price, expected):
    p={**PRODUCT,'price_per_kg':price}
    quote=preview_add(cart.snapshot(),p,grams,'one')
    assert quote['preview_increment_amount_vnd']==expected
    s=add(cart,grams,p)
    ui=UIState(cart=cart).get_state()
    payload=build_payload(s,'00000000-0000-4000-8000-000000000001')
    assert s['items'][0]['total_price']==s['total_amount']==ui['grand_total']==amount(payload['items'])==expected
    assert line_amount(grams,price)==expected
    bank=GoldenBank(expected)
    payment=PaymentService(cart,backend_factory=lambda:bank,clock=lambda:100)
    payment.begin(s['session_id'],s['revision'],'qr',[p])
    assert payment.snapshot()['total_amount_vnd']==expected
    assert payment.sync_once()
    assert payment.snapshot()['phase']=='POLL'
    assert payment.snapshot()['order']['total_amount_vnd']==expected
    assert payment.snapshot()['attempt']['payment_amount']==expected
    assert 'amount='+str(expected)+'&' in payment.snapshot()['qr_url']
    assert 'total_amount_vnd' not in json.loads(cart.outbox_records()[0]['payload'])


def test_hostile_decimal_thread_context(cart):
    with localcontext() as ctx:
        ctx.prec=3;ctx.rounding=ROUND_HALF_UP
        for grams,price,expected in GOLDEN:
            assert line_amount(grams,price)==expected
        s=add(cart,'100.1')
        assert s['total_amount']==2502
        add(cart,'100.1',token='two')
        assert cart.snapshot()['total_amount']==5005
        payload=build_payload(cart.snapshot(),'00000000-0000-4000-8000-000000000001')
        assert amount(payload['items'])==5005


def test_marginal_preview_and_no_writes(cart):
    before=list(cart._db.iterdump());s=cart.snapshot()
    with patch('cart_service.uuid4',side_effect=AssertionError('No UUID for preview')):
        q=preview_add(s,PRODUCT,'100.1','one')
    assert q['preview_increment_amount_vnd']==2502
    assert list(cart._db.iterdump())==before and cart.snapshot()==s
    add(cart)
    before=list(cart._db.iterdump());s=cart.snapshot()
    q=preview_add(s,PRODUCT,'100.1','two')
    assert q['preview_increment_amount_vnd']==2503
    assert q['preview_sku_total_after_add_vnd']==q['preview_cart_total_after_add_vnd']==5005
    assert list(cart._db.iterdump())==before and cart.snapshot()==s
    add(cart,token='two')
    assert cart.snapshot()['total_amount']==5005
    with pytest.raises(CartError):cart.add(PRODUCT,'100.1','two',s['session_id'],s['revision'])


def test_two_skus_snapshot_remove_undo_readd(cart):
    add(cart)
    b={**PRODUCT,'id':19,'product_code':'other'}
    add(cart,product=b,token='b')
    assert cart.snapshot()['total_amount']==5004
    changed={**PRODUCT,'price_per_kg':99000}
    q=preview_add(cart.snapshot(),changed,'100.1','two')
    assert q['preview_increment_amount_vnd']==2503 and q['preview_context']['snapshot_price_per_kg']==25000
    add(cart,product=changed,token='two')
    s=cart.snapshot();cart.remove('ca_rot',s['session_id'],s['revision'],undo=True)
    assert cart.snapshot()['total_amount']==5004
    s=cart.snapshot();cart.remove('ca_rot',s['session_id'],s['revision'])
    assert preview_add(cart.snapshot(),changed,'100.1','three')['preview_increment_amount_vnd']==2502
    add(cart,product=changed,token='three')
    assert cart.snapshot()['total_amount']==5004 and cart.snapshot()['price_snapshots']['ca_rot']==25000


def test_legitimate_zero_increment(cart):
    p={**PRODUCT,'price_per_kg':1}
    assert preview_add(cart.snapshot(),p,'0.001','one')['preview_increment_amount_vnd']==0
    assert add(cart,'0.001',p)['total_amount']==0
    assert basket_amount([('100.1',25000),('100.1',25000)])==5004


def ui_quote(cart, product=PRODUCT, weight='100.1'):
    ui=UIState(cart=cart,clock=lambda:0);ui.set_catalog([product]);ui.set_cycle_token('one')
    ui.set_preview(product,weight,'fixture')
    return ui


def test_uistate_quote_readonly_context_and_staleness(cart):
    ui=ui_quote(cart)
    dump=list(cart._db.iterdump());state=ui.get_state()
    assert state['preview_increment_amount_vnd']==2502
    assert state['preview_context']==dict(session_id=state['session_id'],revision=0,cycle_token='one',
        product_code='ca_rot',weight_g='100.1',snapshot_price_per_kg=25000)
    assert not any(k.startswith('_preview') for k in state)
    assert list(cart._db.iterdump())==dump
    ui.set_cycle_token('two')
    assert ui.get_state()['preview_context'] is None
    ui.set_preview(PRODUCT,'100.1','fixture')
    old=ui.get_state()['preview_context'];add(cart,token='other')
    new=ui.get_state();assert new['preview_context']['revision']!=old['revision']
    assert new['preview_increment_amount_vnd']==2503
    changed={**PRODUCT,'product_code':'new','id':19,'price_per_kg':9999}
    ui.set_catalog([changed]);assert ui.get_state()['preview_context'] is None
    ui.set_preview(changed,'100.1','fixture');assert ui.get_state()['preview_increment_amount_vnd']==1001


@pytest.mark.parametrize('weight',['0','-1','0.0001','1000000.001','NaN','Infinity','bad'])
def test_preview_and_add_share_invalid_input_validation(cart,weight):
    s=cart.snapshot()
    with pytest.raises(CartError):preview_add(s,PRODUCT,weight,'one')
    with pytest.raises(CartError):add(cart,weight)
    assert cart.snapshot()==s


def test_uistate_invalid_missing_and_consumed_cycle(cart):
    ui=ui_quote(cart,weight='0.0001');assert ui.get_state()['preview_increment_amount_vnd'] is None
    ui=ui_quote(cart);add(cart)
    assert ui.get_state()['preview_context'] is None
    ui.set_cycle_token(None);assert ui.get_state()['preview_increment_amount_vnd'] is None


def test_active_legacy_requires_explicit_conversion(cart):
    add(cart);old=legacy(cart)
    assert cart.snapshot()==old and ui_quote(cart).get_state()['preview_context'] is None
    with pytest.raises(CartError):add(cart,token='two')
    p=PaymentService(cart,backend_factory=lambda:None)
    dump=list(cart._db.iterdump())
    with pytest.raises(CartError):p.begin(old['session_id'],old['revision'],'cash',[PRODUCT])
    assert cart.snapshot()==old and cart.outbox_records()==[]
    report=inspect_connection(cart._db)
    assert report['counts']['ACTIVE']==1 and report['differing_documents']==1
    assert report['documents'][0]['stored_total']==2503 and report['documents'][0]['half_even_total']==2502
    assert list(cart._db.iterdump())==dump
    with pytest.raises(CartError):convert_active_copy(cart._db,'stale')
    assert cart.snapshot()==old
    result=convert_active_copy(cart._db,report['fingerprint'])
    converted=cart.snapshot()
    assert converted['total_amount']==2502 and converted['revision']==old['revision']+1
    assert result['changes'][0]['before']==2503 and result['changes'][0]['after']==2502
    for key in ['session_id','price_snapshots','consumed_cycles']:
        assert converted[key]==old[key]
    assert converted['items'][0]['additions']==old['items'][0]['additions']
    with pytest.raises(CartError):cart.add(PRODUCT,'100.1','two',old['session_id'],old['revision'])
    assert add(cart,token='two')['total_amount']==5005


@pytest.mark.parametrize('status',['PAYMENT','COMPLETED','CANCELLED'])
def test_metadata_cannot_recompute_or_change_legacy_amount(cart,status):
    add(cart);old=legacy(cart,status);saved=frozen(cart)
    with cart._transaction():
        updated=cart.snapshot();updated['sync_status']='SYNCED';updated['revision']+=1;cart._write(updated)
    assert frozen(cart)==saved
    with cart._transaction():
        altered=cart.snapshot();altered['total_amount']=2502
        with pytest.raises(CartError):cart._write(altered)
    assert frozen(cart)==saved


def test_cancel_legacy_preserves_archive(cart):
    add(cart);old=legacy(cart)
    closed=cart.finish(old['session_id'],old['revision'],cancel=True)
    assert closed['total_amount']==2503 and closed['items']==old['items']
    assert cart.ensure_active()['pricing_policy']==POLICY


@pytest.mark.parametrize('stage',['ACTIVE','PAYMENT'])
def test_reopen_current_and_legacy_snapshots(tmp_path,stage):
    path=tmp_path/'copy.sqlite';cart=CartService(path);add(cart)
    payment=None
    if stage=='PAYMENT':
        payment=PaymentService(cart,backend_factory=lambda:None);s=cart.snapshot()
        payment.begin(s['session_id'],s['revision'],'qr',[PRODUCT])
    legacy(cart)
    saved=cart.snapshot();outbox=cart.outbox_records();ps=payment.snapshot() if payment else None
    cart.close();cart=CartService(path)
    try:
        assert cart.snapshot()==saved and cart.outbox_records()==outbox
        if ps:
            p=PaymentService(cart,backend_factory=lambda:None)
            assert p.snapshot()==ps and p.snapshot()['total_amount_vnd']==2502
    finally:cart.close()


def test_pending_qr_legacy_cancel_recreate_and_paid_history(cart):
    add(cart);bank=MockBank();now=[100.]
    p=PaymentService(cart,backend_factory=lambda:bank,clock=lambda:now[0]);s=cart.snapshot()
    p.begin(s['session_id'],s['revision'],'qr',[PRODUCT]);legacy(cart)
    baseline=frozen(cart);payload=cart.outbox_records()[0]['payload']
    p.sync_once();assert p.snapshot()['phase']=='POLL' and p.snapshot()['total_amount_vnd']==2502
    assert frozen(cart)==baseline
    q=p.snapshot();bank.status(q['client_order_uuid'],'expired');now[0]+=3;p.sync_once()
    s=cart.snapshot();p.action('recreate_qr',s['session_id'],s['revision']);p.sync_once();p.sync_once()
    assert p.snapshot()['request_id']!=q['request_id'] and p.snapshot()['total_amount_vnd']==2502
    s=cart.snapshot();p.action('cancel_qr',s['session_id'],s['revision']);p.sync_once()
    assert p.snapshot()['payment_status']=='cancelled' and frozen(cart)==baseline
    s=cart.snapshot();p.action('recreate_qr',s['session_id'],s['revision']);p.sync_once();p.sync_once()
    bank.status(q['client_order_uuid'],'paid');now[0]+=3;p.sync_once()
    assert p.snapshot()['phase']=='SUCCESS' and frozen(cart)==baseline
    assert cart.outbox_records()[0]['payload']==payload
    note=cart.notifications()['items'][0];assert note['total_amount']==2502 and note['payment_label']=='Đã thanh toán'
    before=cart.history(s['session_id']);p.sync_once();assert cart.history(s['session_id'])==before


def test_legacy_cash_offline_replay_preserves_history(cart):
    add(cart);bank=MockBank();now=[100.]
    p=PaymentService(cart,backend_factory=lambda:bank,clock=lambda:now[0]);s=cart.snapshot()
    p.begin(s['session_id'],s['revision'],'cash',[PRODUCT]);legacy(cart)
    baseline=frozen(cart);bank.offline=True;s=cart.snapshot()
    p.action('cash_confirm',s['session_id'],s['revision'],True)
    p.sync_once();assert p.snapshot()['offline'] and frozen(cart)==baseline
    rid=p.snapshot()['request_id'];bank.offline=False;now[0]+=5;p.sync_once()
    assert p.snapshot()['phase']=='SUCCESS' and p.snapshot()['request_id']==rid
    assert frozen(cart)==baseline and cart.notifications()['items'][0]['total_amount']==2502


@pytest.mark.parametrize('delta',[-1,1])
def test_exact_order_payment_and_qr_mismatch_still_rejected(cart,delta):
    add(cart);bank=MockBank();p=PaymentService(cart,backend_factory=lambda:bank,clock=lambda:100)
    s=cart.snapshot();p.begin(s['session_id'],s['revision'],'qr',[PRODUCT]);p.sync_once()
    q=p.snapshot();assert q['total_amount_vnd']==q['order']['total_amount_vnd']==2502
    assert 'amount=2502' in q['qr_url']
    payload=json.loads(cart.outbox_records()[0]['payload'])
    bad=deepcopy(q['order']);bad['total_amount_vnd']=2502+delta
    with pytest.raises(OrderContractError):validate_response(bad,payload)
    bad=deepcopy(q['attempt']);bad['payment_amount']=2502+delta
    with pytest.raises(OrderContractError):p._validate_payment(bad,q)
    bad=deepcopy(q['attempt']);bad['qr_url']=bad['qr_url'].replace('amount=2502','amount='+str(2502+delta))
    with pytest.raises(OrderContractError):p._validate_qr(bad,q)


def test_preflight_copy_refuses_operational_path_and_preserves_locked(cart,tmp_path):
    add(cart);legacy(cart,'COMPLETED');saved=frozen(cart)
    report=inspect_connection(cart._db)
    assert report['counts']['COMPLETED']==1 and report['locked_snapshots']==1
    result=convert_active_copy(cart._db,report['fingerprint'])
    assert not result['changes'] and frozen(cart)==saved
    fake=tmp_path/'operational.sqlite';sqlite3.connect(fake).close()
    with patch('pricing_preflight.DEFAULT_DB',fake):
        with pytest.raises(ValueError):copy_path(fake)
