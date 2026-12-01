"""Retirement safety: injected HTTP/Bank, RAM/temp synthetic data only."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from backend_service import BackendService,BackendHTTPError
from cart_service import CartService
from order_sync import OrderSyncWorker
from payments import PaymentService
import retired_orders as guard
import retired_clone_cleanup as cleanup
from test_order_sync import checkout,response_for
from test_payments import MockBank,PRODUCTS


def make_order(path=':memory:'):
    c=CartService(path);checkout(c)
    return c,c.outbox_records()[0]


def error(uid,status=410,code='ORDER_RETIRED',retryable=False,reply_uid=None):
    return BackendHTTPError(status,code=code,client_order_uuid=reply_uid or uid,
                            retryable=retryable,order_uuid=uid)


@pytest.mark.parametrize('method,path_kind',[('GET','order'),('POST','orders'),('POST','payment')])
@pytest.mark.parametrize('bad',[False,True])
@pytest.mark.parametrize('status,code',[(410,'ORDER_RETIRED'),(409,'ORDER_IDENTITY_CONFLICT'),(503,'ORDER_GUARD_UNAVAILABLE')])
def test_http_whitelist_and_endpoint_scope(method,path_kind,bad,status,code,monkeypatch):
    uid='00000000-0000-0000-0000-000000000001'
    monkeypatch.setenv('BACKEND_BASE_URL','http://127.0.0.1:1');monkeypatch.setenv('DEVICE_API_KEY','fixture-only')
    body=dict(detail=dict(code=code,client_order_uuid='bad' if bad else uid,
                          retryable=status==503,secret='must not escape'))
    exc=HTTPError('http://127.0.0.1:1',status,'gone',{},BytesIO(json.dumps(body).encode()))
    path='/device/orders' if path_kind=='orders' else '/device/orders/'+uid+('/payments/qr' if path_kind=='payment' else '')
    with patch('backend_service.urlopen',side_effect=exc):
        with pytest.raises(BackendHTTPError) as caught:
            BackendService()._request(method,path,dict(client_order_uuid=uid))
    e=caught.value
    assert 'secret' not in vars(e) and 'must not escape' not in str(e)
    expected=None if path_kind=='payment' or status==503 else (
        ('MALFORMED_RETIREMENT' if bad else 'BACKEND_RETIRED') if status==410 else
        ('MALFORMED_IDENTITY_CONFLICT' if bad else 'IDENTITY_CONFLICT'))
    assert guard.outcome(e,uid)==expected


@pytest.mark.parametrize('status,code,retryable,wrong,expected',[
    (410,'ORDER_RETIRED',False,False,'BACKEND_RETIRED'),
    (410,None,None,False,'MALFORMED_RETIREMENT'),
    (410,'WRONG',False,False,'MALFORMED_RETIREMENT'),
    (410,'ORDER_RETIRED',False,True,'MALFORMED_RETIREMENT'),
    (409,'ORDER_IDENTITY_CONFLICT',False,False,'IDENTITY_CONFLICT'),
    (409,'ORDER_IDENTITY_CONFLICT',False,True,'MALFORMED_IDENTITY_CONFLICT'),
    (409,None,None,False,None),(503,'ORDER_GUARD_UNAVAILABLE',True,False,None),
])
def test_worker_terminal_preserves_identity_and_never_fake_paid(status,code,retryable,wrong,expected):
    cart,row=make_order();uid=row['client_order_uuid']
    class Fake:
        def create_order(self,payload):
            assert payload==json.loads(row['payload'])
            raise error(uid,status,code,retryable,'00000000-0000-0000-0000-000000000001' if wrong else None)
    try:
        worker=OrderSyncWorker(cart,backend_factory=Fake,clock=lambda:100)
        assert worker.sync_once()
        current=cart.outbox_records()[0]
        assert current['payload']==row['payload'] and current['client_order_uuid']==uid
        assert cart.history(row['session_id'])['payment_status']=='UNPAID'
        if expected:
            assert cart.order_guarded(uid) and not cart.resume_blocked(uid)
            assert not worker.sync_once()
            assert cart._db.execute('SELECT classification FROM local_retired_orders').fetchone()[0]==expected
        elif status==503:
            assert current['state']=='PENDING_SYNC' and current['next_retry_at']>100
            assert not cart.order_guarded(uid)
        else:
            assert current['state']=='BLOCKED' and not cart.order_guarded(uid)
            assert cart.resume_blocked(uid)
    finally:cart.close()


def test_migration_restart_preserves_money_and_quarantine(tmp_path):
    path=tmp_path/'cart.sqlite3';cart,row=make_order(path)
    original=cart.history(row['session_id']);cart.quarantine_order(row['client_order_uuid'],'BACKEND_RETIRED')
    after=cart.history(row['session_id'])
    assert all(after[k]==v for k,v in original.items() if k!='sync_status')
    before=list(cart._db.execute('SELECT * FROM local_retired_orders'));cart.close()
    for _ in range(2):
        cart=CartService(path)
        assert list(cart._db.execute('SELECT * FROM local_retired_orders'))==before
        assert cart.claim_outbox() is None and not cart.resume_blocked(row['client_order_uuid'])
        assert cart.outbox_records()[0]['payload']==row['payload']
        assert cart.notification_receipt(row['session_id'])['sync_status']=='BLOCKED'
        cart.close()


def test_migration_from_missing_ledger_preserves_existing_documents(tmp_path):
    path=tmp_path/'legacy.sqlite3';cart,row=make_order(path)
    before=list(cart._db.execute('SELECT * FROM carts'))
    outbox=list(cart._db.execute('SELECT * FROM order_outbox'))
    cart._db.execute('DROP TABLE local_retired_orders');cart.close()
    cart=CartService(path)
    try:
        assert list(cart._db.execute('SELECT * FROM carts'))==before
        assert list(cart._db.execute('SELECT * FROM order_outbox'))==outbox
        assert cart._db.execute('SELECT count(*) FROM local_retired_orders').fetchone()[0]==0
    finally:cart.close()


@pytest.mark.parametrize('body',[b'bad json',b'[]',b'{"detail":{}}',b'{"detail":{"code":"ORDER_RETIRED","retryable":0}}'])
def test_malformed_410_body_is_terminal_not_verified(body,monkeypatch):
    uid='00000000-0000-0000-0000-000000000001'
    monkeypatch.setenv('BACKEND_BASE_URL','http://127.0.0.1:1');monkeypatch.setenv('DEVICE_API_KEY','fixture-only')
    exc=HTTPError('http://127.0.0.1:1',410,'gone',{},BytesIO(body))
    with patch('backend_service.urlopen',side_effect=exc),pytest.raises(BackendHTTPError) as caught:
        BackendService().get_order(uid)
    assert guard.outcome(caught.value,uid)=='MALFORMED_RETIREMENT'


def test_transaction_rollback_does_not_leave_half_retirement():
    cart,row=make_order()
    try:
        with pytest.raises(RuntimeError),cart._transaction():
            guard.record(cart._db,row['client_order_uuid'],classification='BACKEND_RETIRED',source='TEST',reason='TEST')
            raise RuntimeError('injected rollback')
        assert not cart.order_guarded(row['client_order_uuid'])
        assert cart.outbox_records()[0]['state']=='PENDING_SYNC'
    finally:cart.close()


def test_concurrent_claim_and_retire_fail_closed_after_commit(tmp_path):
    path=tmp_path/'parallel.sqlite3';first,row=make_order(path);second=CartService(path)
    try:
        with ThreadPoolExecutor(2) as pool:
            results=[pool.submit(first.claim_outbox),pool.submit(second.quarantine_order,row['client_order_uuid'],'BACKEND_RETIRED')]
            for r in results:r.result()
        assert first.order_guarded(row['client_order_uuid'])
        assert first.claim_outbox() is None
        assert not first.resume_blocked(row['client_order_uuid'])
    finally:first.close();second.close()


@pytest.mark.parametrize('phase',['qr','cash'])
@pytest.mark.parametrize('status',[410,409,503])
def test_payment_recovery_order_guard_errors_keep_request_receipt(phase,status):
    cart=CartService(':memory:');sid=cart.snapshot()['session_id'];cart.add(PRODUCTS[0],396,'one',sid)
    bank=MockBank();service=PaymentService(cart,backend_factory=lambda:bank,clock=lambda:100)
    try:
        service.begin(sid,cart.snapshot()['revision'],phase,PRODUCTS,'synthetic')
        if phase=='cash':service.action('cash_confirm',sid,cart.snapshot()['revision'],confirmed=True)
        before=service.snapshot();uid=before['client_order_uuid']
        code={410:'ORDER_RETIRED',409:'ORDER_IDENTITY_CONFLICT',503:'ORDER_GUARD_UNAVAILABLE'}[status]
        bank.get_order=lambda _:(_ for _ in ()).throw(error(uid,status,code,status==503))
        assert service.sync_once()
        after=service.snapshot()
        for k in ('request_id','client_order_uuid','total_amount_vnd','cash_received_at','phase'):
            assert after[k]==before[k]
        assert after['payment_status']!='paid'
        if status!=503:
            assert after['sync_status']=='BLOCKED' and not service.sync_once()
            assert not cart.resume_blocked(uid)
            assert cart._db.execute('SELECT classification FROM local_retired_orders').fetchone()[0]=='PAYMENT_CONFLICT'
        else:assert not cart.order_guarded(uid) and after['offline']
    finally:cart.close()


def test_payment_guard_uses_uuid_even_if_restored_ledger_lacks_session():
    cart=CartService(':memory:');sid=cart.snapshot()['session_id']
    try:
        cart.add(PRODUCTS[0],396,'fixture',sid)
        service=PaymentService(cart,backend_factory=MockBank)
        service.begin(sid,cart.snapshot()['revision'],'qr',PRODUCTS,'synthetic')
        uid=service.snapshot()['client_order_uuid']
        cart._db.execute('''INSERT INTO local_retired_orders
            (client_order_uuid,retired_at,reason,evidence_source,classification)
            VALUES (?,0,'TEST','RESTORE','BACKEND_RETIRED')''',(uid,))
        before=service.snapshot()
        assert service._claim() is None
        assert service.snapshot()['request_id']==before['request_id']
        assert cart.claim_outbox() is None
    finally:cart.close()


def synthetic_clone(directory):
    path=directory/'smart-scale-synthetic-clones'/'rehearsal.sqlite3'
    path.parent.mkdir(parents=True,exist_ok=True)
    cart=CartService(path);bank=MockBank();service=PaymentService(cart,backend_factory=lambda:bank)
    candidates=[]
    legacy_product=dict(PRODUCTS[0],price_per_kg=25000)
    second_product=dict(legacy_product,id=19,product_code='second')
    for i in range(24):
        sid=cart.snapshot()['session_id']
        cart.add(legacy_product,100.1 if i in {0,1,11,18} else 100,'a',sid)
        if i<8:cart.add(second_product,100,'b',sid)
        cart.finish(sid,products=[legacy_product,second_product],device_id='synthetic')
        claim=cart.claim_outbox();cart.resolve_outbox(claim,'SYNCED',response=response_for(claim['payload']))
        if i in {0,1,11,18}:
            doc=cart.snapshot();doc['total_amount']+=1;doc['items'][0]['total_price']+=1
            cart._db.execute('UPDATE carts SET document=? WHERE session_id=?',(json.dumps(doc),sid))
        uid=claim['uuid'];o=cart._db.execute('SELECT session_id,payload,response FROM order_outbox WHERE client_order_uuid=?',(uid,)).fetchone()
        note=cart._db.execute('SELECT id FROM ui_notifications WHERE client_order_uuid=?',(uid,)).fetchone()[0]
        c=cart._db.execute('SELECT document FROM carts WHERE session_id=?',(sid,)).fetchone()[0]
        candidates.append(dict(client_order_uuid=uid,session_id=sid,original_record_hash=cleanup.fingerprint(list(o)),
            cart_hash=cleanup.fingerprint(c),notification_id=note,item_fingerprint=cleanup.fingerprint(guard.common_items(json.loads(o[2])['items']))))
        cart.ensure_active()
    for index,weight in enumerate([857.5,1370.4,2205.2]):
        sid=cart.snapshot()['session_id'];cart.add(PRODUCTS[0],weight,'paid',sid)
        method='qr' if index==0 else 'cash'
        service.begin(sid,cart.snapshot()['revision'],method,PRODUCTS,'synthetic')
        if method=='cash':service.action('cash_confirm',sid,cart.snapshot()['revision'],confirmed=True)
        service.sync_once()
        if method=='qr':
            bank.status(service.snapshot()['client_order_uuid'],'paid')
            cart._db.execute('UPDATE payment_sessions SET next_retry_at=0');service.sync_once()
        assert service.snapshot()['phase']=='SUCCESS'
        service.action('new_session',sid,cart.snapshot()['revision'])
    for i in range(17):
        sid=cart.snapshot()['session_id'];cart.finish(sid,cancel=True)
        if i==16:
            doc=cart.snapshot();doc['status']='COMPLETED'
            cart._db.execute('UPDATE carts SET document=? WHERE session_id=?',(json.dumps(doc),sid))
        cart.ensure_active()
    cart._db.execute('CREATE TABLE synthetic_clone_marker(environment TEXT,fixture_identity TEXT)')
    identity='generated-synthetic-fixture-v1'
    cart._db.execute('INSERT INTO synthetic_clone_marker VALUES (?,?)',('SYNTHETIC_TEST_ONLY',identity))
    manifest=dict(schema='pi-retired-clone-synthetic/1',environment='SYNTHETIC_TEST_ONLY',status='VERIFIED_SYNTHETIC',
                  fixture_identity=identity,deletion_authorized=True,candidates=candidates)
    manifest['protected_fingerprint']=cleanup.protected_fingerprint(cart._db,manifest)
    manifest['manifest_hash']=cleanup.fingerprint(manifest)
    cart.close()
    return path,manifest


def test_synthetic_exact_cleanup_and_protected_integrity(tmp_path):
    path,manifest=synthetic_clone(tmp_path)
    assert cleanup.run(path,manifest)['mode']=='DRY_RUN'
    result=cleanup.run(path,manifest,apply=True)
    assert result['before']==dict(carts=45,order_outbox=27,ui_notifications=27,payment_sessions=3,payment_attempts=3,local_retired_orders=0)
    assert result['after']==dict(carts=21,order_outbox=3,ui_notifications=3,payment_sessions=3,payment_attempts=3,local_retired_orders=24)
    with sqlite3.connect(path) as db:
        assert sum(json.loads(r[0])['total_amount_vnd'] for r in db.execute('SELECT document FROM payment_sessions'))==44331
        assert db.execute('SELECT count(*) FROM ui_notifications WHERE read_revision<revision').fetchone()[0]==3
        assert cleanup.protected_fingerprint(db,manifest)==manifest['protected_fingerprint']


@pytest.mark.parametrize('fault',['hold','false','hash','payment','lease','marker','path','symlink','hardlink'])
def test_clone_refusals_no_mutation(tmp_path,fault):
    path,m=synthetic_clone(tmp_path);m=deepcopy(m)
    if fault=='hold':m['status']='HOLD'
    if fault=='false':m['deletion_authorized']=False
    if fault=='hash':m['manifest_hash']='0'*64
    if fault in {'payment','lease','marker'}:
        with sqlite3.connect(path) as db:
            if fault=='payment':db.execute("UPDATE payment_sessions SET document=json_set(document,'$.phase','POLL')")
            if fault=='lease':db.execute('UPDATE order_outbox SET lease_until=99999999999')
            if fault=='marker':db.execute('DROP TABLE synthetic_clone_marker')
    if fault=='path':
        target=tmp_path/'unknown.sqlite3';path.rename(target);path=target
    if fault=='symlink':
        target=path.parent/'alias.sqlite3';target.symlink_to(path);path=target
    if fault=='hardlink':
        import os
        target=path.parent/'alias.sqlite3';os.link(path,target);path=target
    before=hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises((ValueError,sqlite3.Error)):cleanup.run(path,m,apply=True)
    assert hashlib.sha256(path.read_bytes()).hexdigest()==before


def test_cleanup_rollback(tmp_path):
    path,m=synthetic_clone(tmp_path)
    def fail():raise RuntimeError('rollback')
    with pytest.raises(RuntimeError):cleanup.run(path,m,apply=True,failpoint=fail)
    with sqlite3.connect(path) as db:
        assert cleanup.counts(db)['carts']==45 and cleanup.counts(db)['local_retired_orders']==0
    assert cleanup.run(path,m)['candidates']==24


def test_clone_rejects_production_identity_and_candidate_payment_link(tmp_path):
    path,m=synthetic_clone(tmp_path)
    with patch('retired_clone_cleanup.DEFAULT_DB',path),pytest.raises(ValueError):
        cleanup.run(path,m,apply=True)
    with sqlite3.connect(path) as db:
        document=json.loads(db.execute('SELECT document FROM payment_sessions LIMIT 1').fetchone()[0])
        document.update(session_id=m['candidates'][0]['session_id'],client_order_uuid=m['candidates'][0]['client_order_uuid'])
        db.execute('INSERT INTO payment_sessions(session_id,document) VALUES (?,?)',
                   (m['candidates'][0]['session_id'],json.dumps(document)))
        db.execute('INSERT INTO payment_attempts VALUES (?,?,?,?,?)',
                   ('synthetic-receipt',m['candidates'][0]['session_id'],'cash',None,100))
    with pytest.raises(ValueError,match='Protected payment/current'):cleanup.run(path,m,apply=True)


@pytest.mark.parametrize('state',['PENDING_SYNC','BLOCKED'])
def test_restore_reconciles_old_queue_before_any_network(tmp_path,state):
    cart,row=make_order(tmp_path/'old.sqlite3');uid=row['client_order_uuid']
    cart._db.execute('UPDATE order_outbox SET state=?',(state,))
    backup=tmp_path/'backup.sqlite3'
    with sqlite3.connect(backup) as dest:cart._db.backup(dest)
    try:
        cart.quarantine_order(uid,'BACKEND_RETIRED');bundle=guard.export_evidence(cart._db)
        digest=cleanup.fingerprint(bundle)
    finally:cart.close()
    cart=CartService(backup)
    try:
        assert not cart.order_guarded(uid)
        with pytest.raises(ValueError):guard.reconcile_restore(cart,bundle,'0'*64)
        guard.reconcile_restore(cart,bundle,digest)
        assert cart.claim_outbox() is None and not cart.resume_blocked(uid)
        def forbidden():raise AssertionError('No network for retired UUID')
        assert not OrderSyncWorker(cart,backend_factory=forbidden).sync_once()
        cart.ensure_active();checkout(cart)
        class Normal:
            last_http_status=201
            def create_order(self,payload):return response_for(payload)
        assert OrderSyncWorker(cart,backend_factory=Normal).sync_once()
        assert sum(r['state']=='SYNCED' for r in cart.outbox_records())==1
    finally:cart.close()
