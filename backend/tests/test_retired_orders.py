"""Replay contract and synthetic clone cleanup. PostgreSQL races use real connections."""
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import event, func, select, text
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from test_orders import orders_api, payload
from app.models import Order, PaymentAttempt, RetiredOrder, Transaction
from app.schemas.order import OrderCreate
from app.services.order_guard import lock_order_uuid
from app.services.orders import save_order

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from retired_clone_cleanup import (cleanup_on_clone, common_items, delete_on_clone, dry_run,
    load_manifest, order_record, require_clone, retire_on_clone, sha, transaction_record, validate_manifest)


@pytest.fixture
def retired_api(orders_api):
    client, engine, auth, device, ids = orders_api
    token=uuid4().hex
    with engine.begin() as c:
        c.execute(text('CREATE TABLE IF NOT EXISTS retired_clone_marker (token VARCHAR(64) NOT NULL, origin VARCHAR(40) NOT NULL)'))
        c.execute(text('DELETE FROM retired_clone_marker'))
        c.execute(text("INSERT INTO retired_clone_marker VALUES (:token,'SYNTHETIC_TEST_ONLY')"),{'token':token})
    return client,engine,auth,device,ids,token


def manifest_for(engine, order_ids, transaction_ids=()):
    with Session(engine) as db:
        all_orders=db.scalars(select(Order).order_by(Order.id)).all()
        result={'schema_revision':'retired-clone-synthetic/1','environment':'SYNTHETIC_TEST_ONLY',
                'deletion_authorized':True,'source_cohort_verified':True,
                'orders':[order_record(o) for o in all_orders if o.id in order_ids],
                'protected_orders':[order_record(o) for o in all_orders if o.id not in order_ids],
                'transactions':[transaction_record(t) for t in db.scalars(select(Transaction).where(Transaction.id.in_(transaction_ids)).order_by(Transaction.id))]}
        result['manifest_identity']=sha(result)
        return result


def tombstone(order):
    record=order_record(order)
    return RetiredOrder(client_order_uuid=order.client_order_uuid,request_fingerprint=order.request_fingerprint,
                        request_fingerprint_version='backend-order-request/1',common_item_fingerprint=common_items(record),
                        common_item_fingerprint_version='common-order-items/1',original_order_id=order.id,
                        original_order_code=order.order_code,manifest_identity='a'*64,original_record_hash=record['canonical_hash'],reason='SYNTHETIC_TEST')


def create(retired_api):
    client,engine,auth,device,ids,token=retired_api
    body=payload(ids)
    response=client.post('/device/orders',headers=device,json=body)
    assert response.status_code==201,response.text
    return body,response.json()


def test_normal_contract_and_unknown_404(retired_api):
    client,engine,auth,device,ids,token=retired_api
    body,row=create(retired_api)
    assert client.post('/device/orders',headers=device,json=body).status_code==200
    assert client.get('/device/orders/'+body['client_order_uuid'],headers=device).status_code==200
    assert client.post('/device/orders',headers=device,json={**body,'session_id':'other'}).status_code==409
    assert client.get('/device/orders/'+str(uuid4()),headers=device).status_code==404


def test_retired_backup_replay_get_post_and_changed_payload(retired_api):
    client,engine,auth,device,ids,token=retired_api
    body,row=create(retired_api)  # Represents an old Pi backup's original request.
    manifest=manifest_for(engine,[row['id']])
    with Session(engine) as db:
        cleanup_on_clone(db,manifest,token); db.commit()
    expected={'detail':{'code':'ORDER_RETIRED','client_order_uuid':body['client_order_uuid'],'retryable':False}}
    variants=[body,{**body,'session_id':'changed'}, {**body,'items':[{**body['items'][0],'expected_price_per_kg_vnd':1}]}]
    for changed in variants:
        r=client.post('/device/orders',headers=device,json=changed)
        assert r.status_code==410 and r.json()==expected and r.headers['cache-control']=='no-store'
    r=client.get('/device/orders/'+body['client_order_uuid'],headers=device)
    assert r.status_code==410 and r.json()==expected
    assert client.post('/device/orders',json=body).status_code==401
    with Session(engine) as db:
        assert db.scalar(select(Order.id).where(Order.client_order_uuid==body['client_order_uuid'])) is None
        assert db.get(RetiredOrder,body['client_order_uuid']) is not None


def test_live_tombstone_fail_closed(retired_api):
    client,engine,auth,device,ids,token=retired_api
    body,row=create(retired_api)
    with Session(engine) as db:
        db.add(tombstone(db.get(Order,row['id']))); db.commit()
    for method in ('get','post'):
        r=client.get('/device/orders/'+body['client_order_uuid'],headers=device) if method=='get' else client.post('/device/orders',headers=device,json=body)
        assert r.status_code==409
        assert r.json()=={'detail':{'code':'ORDER_IDENTITY_CONFLICT','client_order_uuid':body['client_order_uuid'],'retryable':False}}
    with Session(engine) as db:
        live=db.get(Order,row['id'])
        assert live is not None and live.payment_status=='unpaid'


def test_atomic_rollback_no_retirement_leak(retired_api):
    _,engine,_,_,_,token=retired_api
    body,row=create(retired_api)
    manifest=manifest_for(engine,[row['id']])
    with Session(engine) as db:
        with pytest.raises(RuntimeError,match='Injected rollback'):
            cleanup_on_clone(db,manifest,token,inject_failure=True)
        db.rollback()
    with Session(engine) as db:
        assert db.get(Order,row['id']) is not None
        assert db.get(RetiredOrder,body['client_order_uuid']) is None
        with pytest.raises(ValueError,match='same transaction'):
            delete_on_clone(db,manifest,token)


def test_integrity_rollback_rechecks_retired_ledger(retired_api):
    _,engine,_,_,ids,_=retired_api
    body=payload(ids)
    failed=[False]
    def fail_once(db):
        if not failed[0]:
            failed[0]=True
            raise IntegrityError('synthetic insert',{},Exception('synthetic constraint'))
    def retired_during_retry(db):
        if db.info.get('inject_retired_after_rollback'):
            db.info['inject_retired_after_rollback']=False
            with Session(engine) as other:
                other.add(RetiredOrder(client_order_uuid=body['client_order_uuid'],request_fingerprint='f'*64,
                          request_fingerprint_version='backend-order-request/1',common_item_fingerprint='c'*64,
                          common_item_fingerprint_version='common-order-items/1',original_order_id=999999,
                          original_order_code='SS-SYNTHETIC-RETRY',manifest_identity='a'*64,original_record_hash='b'*64,reason='SYNTHETIC_TEST'))
                other.commit()
    with Session(engine) as db:
        db.info['inject_retired_after_rollback']=True
        event.listen(db,'before_commit',fail_once)
        event.listen(db,'after_rollback',retired_during_retry)
        with pytest.raises(HTTPException) as caught:
            save_order(OrderCreate.model_validate(body),db)
        assert caught.value.status_code==410
        db.rollback()
    with Session(engine) as db:
        assert db.scalar(select(Order.id).where(Order.client_order_uuid==body['client_order_uuid'])) is None


@pytest.mark.parametrize('mode',['paid','pending','expired','cancelled','needs_review','cash','qr','attempt','unknown_origin','unknown_order','drift','bad_token','hold'])
def test_payment_and_identity_exclusions(retired_api,mode):
    client,engine,auth,device,ids,token=retired_api
    body,row=create(retired_api)
    with Session(engine) as db:
        order=db.get(Order,row['id'])
        if mode in ('paid','pending','expired','cancelled','needs_review'):
            order.payment_status=mode
            if mode=='paid': order.status='confirmed'
        if mode in ('cash','qr'): order.payment_method=mode
        if mode=='attempt':
            order.status='confirmed'; db.commit()
            r=client.post('/device/orders/'+body['client_order_uuid']+'/payments/cash/confirm',headers=device,json={'request_id':str(uuid4()),'confirmed':True})
            assert r.status_code==200,r.text
        db.commit()
    manifest=manifest_for(engine,[row['id']])
    if mode in ('hold','unknown_origin'):
        manifest['deletion_authorized' if mode=='hold' else 'source_cohort_verified']=False
    if mode=='unknown_order': create(retired_api)
    if mode=='drift': manifest['orders'][0]['total_amount_vnd']+=1
    if mode=='bad_token': token='wrong'
    if mode in ('hold','unknown_origin'):
        manifest['manifest_identity']=sha({k:v for k,v in manifest.items() if k!='manifest_identity'})
    with Session(engine) as db:
        with pytest.raises(ValueError): cleanup_on_clone(db,manifest,token)
        db.rollback()
        assert db.get(Order,row['id']) is not None
        assert db.get(RetiredOrder,body['client_order_uuid']) is None


def test_hold_windows_package_never_authorizes_mutation(retired_api):
    _,engine,_,_,_,token=retired_api
    # Public export: synthetic HOLD fixture, no production evidence required.
    manifest=manifest_for(engine, [])
    manifest['deletion_authorized']=False
    manifest['hold_package']=True
    assert manifest['deletion_authorized'] is False
    with Session(engine) as db:
        with pytest.raises(ValueError,match='HOLD'):
            cleanup_on_clone(db,manifest,token)


def test_hash_tamper_and_unknown_receipt_table_fail_closed(retired_api):
    _,engine,_,_,_,token=retired_api
    body,row=create(retired_api)
    manifest=manifest_for(engine,[row['id']])
    changed=json.loads(json.dumps(manifest)); changed['orders'][0]['total_amount_vnd']+=1
    with pytest.raises(ValueError,match='identity'): validate_manifest(changed)
    with engine.begin() as c:
        c.execute(text('CREATE TABLE unknown_cash_receipts (id INTEGER PRIMARY KEY)'))
    try:
        with Session(engine) as db:
            with pytest.raises(ValueError,match='Unknown tables'): cleanup_on_clone(db,manifest,token)
    finally:
        with engine.begin() as c: c.execute(text('DROP TABLE unknown_cash_receipts'))


def test_clone_exact_cohort_and_protected_money_sequence(retired_api):
    client,engine,auth,device,ids,token=retired_api
    body,row=create(retired_api)
    _,kept=create(retired_api)
    with Session(engine) as db:
        tx=Transaction(product_id=ids[0],product_code='synthetic',product_name='Synthetic',weight_g=100.0,price_per_kg=30000,total_price=3000,confidence=.9)
        db.add(tx); db.commit(); tx_id=tx.id
    manifest=manifest_for(engine,[row['id']],[tx_id])
    def money(db):
        return [list(r) for r in db.execute(text("SELECT payment_method, count(*), sum(total_amount_vnd) FROM orders WHERE payment_status='paid' GROUP BY payment_method ORDER BY payment_method"))]
    with Session(engine) as db:
        before_money=money(db)
        before_attempts=db.scalar(select(func.count(PaymentAttempt.id)))
        before_bank=db.scalar(text('SELECT count(*) FROM sepay_bank_transactions'))
        before_ledger=[list(r) for r in db.execute(text('SELECT id,payment_attempt_id,transfer_amount,outcome FROM sepay_bank_transactions ORDER BY id'))]
        seq=list(db.execute(text("SELECT last_value,is_called FROM orders_id_seq")).one()) if engine.dialect.name=='postgresql' else None
        plan=dry_run(db,manifest,token)
        assert plan=={'orders':1,'order_items':2,'transactions':1,'payment_attempts':0,'sepay_bank_transactions':0}
        db.rollback()
        cleanup_on_clone(db,manifest,token); db.commit()
        assert db.get(Order,row['id']) is None and db.get(Order,kept['id']) is not None
        assert db.get(Transaction,tx_id) is None
        assert money(db)==before_money
        assert db.scalar(select(func.count(PaymentAttempt.id)))==before_attempts
        assert db.scalar(text('SELECT count(*) FROM sepay_bank_transactions'))==before_bank
        assert [list(r) for r in db.execute(text('SELECT id,payment_attempt_id,transfer_amount,outcome FROM sepay_bank_transactions ORDER BY id'))]==before_ledger
        if seq is not None: assert list(db.execute(text('SELECT last_value,is_called FROM orders_id_seq')).one())==seq
    next_body,next_row=create(retired_api)
    assert next_row['id']>kept['id']


def test_full_synthetic_24_orders_32_items_97_transactions(retired_api):
    client,engine,auth,device,ids,token=retired_api
    candidates=[]; originals=[]
    for n in range(24):
        body=payload(ids,items=[{'product_id':ids[0],'weight_g':'100.100','expected_price_per_kg_vnd':30000}]+(
            [{'product_id':ids[1],'weight_g':'200.000','expected_price_per_kg_vnd':20000}] if n<8 else []))
        response=client.post('/device/orders',headers=device,json=body)
        assert response.status_code==201
        candidates.append(response.json()['id']); originals.append(body)
    keep=[]
    for n in range(5):
        body,row=create(retired_api); keep.append(row['id'])
        if n<2:
            assert client.post('/device/orders/'+body['client_order_uuid']+'/payments/cash/confirm',headers=device,
                               json={'request_id':str(uuid4()),'confirmed':True}).status_code==200
    with Session(engine) as db:
        rows=[Transaction(product_id=ids[0],product_code='synthetic-legacy',product_name='Synthetic only',weight_g=100.0,
                          price_per_kg=30000,total_price=3000,confidence=.9) for _ in range(97)]
        db.add_all(rows);db.commit(); tx_ids=[t.id for t in rows]
    manifest=manifest_for(engine,candidates,tx_ids)
    def state(db):
        return {'orders':db.scalar(select(func.count(Order.id))),
                'order_items':db.scalar(text('SELECT count(*) FROM order_items')),
                'transactions':db.scalar(select(func.count(Transaction.id))),
                'retired_orders':db.scalar(select(func.count(RetiredOrder.client_order_uuid))),
                'attempts':[list(r) for r in db.execute(text('SELECT id,order_id,request_id,payment_status,payment_amount FROM payment_attempts ORDER BY id'))],
                'ledger':[list(r) for r in db.execute(text('SELECT id,payment_attempt_id,transfer_amount,outcome FROM sepay_bank_transactions ORDER BY id'))],
                'revenue':int(db.scalar(text("SELECT coalesce(sum(total_amount_vnd),0) FROM orders WHERE status='confirmed' AND payment_status='paid'"))),
                'sequence':list(db.execute(text('SELECT last_value,is_called FROM orders_id_seq')).one()) if engine.dialect.name=='postgresql' else None}
    with Session(engine) as db:
        before=state(db)
        plan=dry_run(db,manifest,token);db.rollback()
        assert plan=={'orders':24,'order_items':32,'transactions':97,'payment_attempts':0,'sepay_bank_transactions':0}
        cleanup_on_clone(db,manifest,token);db.commit()
        after=state(db)
        assert before['orders']-after['orders']==24
        assert before['order_items']-after['order_items']==32
        assert before['transactions']-after['transactions']==97
        assert after['retired_orders']-before['retired_orders']==24
        assert all(before[k]==after[k] for k in ('attempts','ledger','revenue','sequence'))
        assert all(db.get(Order,i) is not None for i in keep)
    for body in originals:
        assert client.post('/device/orders',headers=device,json=body).status_code==410
    report_dir=os.environ.get('RETIRED_TEST_RESULTS_DIR')
    if report_dir:
        mode='postgres' if engine.dialect.name=='postgresql' else 'sqlite'
        (Path(report_dir)/(mode+'-synthetic-clone-manifest.json')).write_text(json.dumps(manifest,indent=2),encoding='utf-8')
        (Path(report_dir)/(mode+'-clone-cleanup.json')).write_text(json.dumps({'synthetic_only':True,'production_authorization':False,
            'manifest_identity':manifest['manifest_identity'],'dry_run':plan,'before':before,'after':after,'preserved_fixture_orders':keep,
            'restored_old_pi_requests_rejected':24,'result':'PASS'},indent=2),encoding='utf-8')


@pytest.mark.parametrize('winner',['retire','replay','payment'])
def test_postgres_actual_concurrency(retired_api,winner):
    client,engine,auth,device,ids,token=retired_api
    if engine.dialect.name!='postgresql': pytest.skip('Real PostgreSQL advisory/row locks required')
    body,row=create(retired_api)
    manifest=manifest_for(engine,[row['id']])
    acquired=Event(); release=Event(); entered=Event()
    def first():
        with Session(engine) as db:
            try:
                if winner=='retire':
                    retire_on_clone(db,manifest,token)
                elif winner=='replay':
                    saved,created=save_order(OrderCreate.model_validate(body),db)
                    assert not created
                else:
                    from app.services.payments import locked_order,start_payment
                    order=locked_order(db,client_uuid=body['client_order_uuid'])
                    acquired.set(); assert release.wait(10)
                    start_payment(db,order,'cash',str(uuid4()))
                    return 'paid'
                acquired.set(); assert release.wait(10)
                if winner=='retire': delete_on_clone(db,manifest,token)
                db.commit(); return 'ok'
            except Exception:
                db.rollback(); raise
    def second():
        entered.set()
        with Session(engine) as db:
            try:
                if winner=='retire':
                    save_order(OrderCreate.model_validate(body),db)
                    return 'unexpected'
                cleanup_on_clone(db,manifest,token); db.commit(); return 'retired'
            except HTTPException as exc:
                db.rollback(); return exc.status_code
            except ValueError:
                db.rollback(); return 'protected'
    with ThreadPoolExecutor(max_workers=2) as pool:
        one=pool.submit(first)
        assert acquired.wait(10)
        two=pool.submit(second)
        assert entered.wait(10)
        time.sleep(.2)
        assert not two.done(), 'Second real connection must block on UUID/Order lock'
        release.set()
        assert one.result(timeout=15) in ('ok','paid')
        assert two.result(timeout=15)=={'retire':410,'replay':'retired','payment':'protected'}[winner]


def test_postgres_unsafe_snapshot_isolation_fails_closed(retired_api):
    _,engine,_,_,_,_=retired_api
    if engine.dialect.name!='postgresql': pytest.skip('PostgreSQL snapshot isolation test')
    with engine.connect().execution_options(isolation_level='REPEATABLE READ') as c:
        with Session(c) as db:
            key=str(uuid4())
            with pytest.raises(HTTPException) as caught: lock_order_uuid(db,key)
            assert caught.value.status_code==503
            assert caught.value.detail=={'code':'ORDER_GUARD_UNAVAILABLE','client_order_uuid':key,'retryable':True}
