import os
from uuid import uuid4

os.environ["DATABASE_URL"] = "sqlite+pysqlite:///:memory:"
os.environ["JWT_SECRET_KEY"] = "test-secret-only-32-bytes-minimum-123"
os.environ["DEVICE_API_KEY"] = "test-device-key"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.core.security import create_access_token
from app.main import app
from app.models import Admin, Product, Transaction


@pytest.fixture
def sale_api():
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        admin = Admin(username="checkout-admin", password_hash="unused")
        db.add_all([admin, Product(code="banana", name="Banana", price_per_kg=32000)])
        db.commit()
        admin_headers = {"Authorization": f"Bearer {create_access_token(admin.id)}"}

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = test_db
    try:
        with TestClient(app) as client:
            yield client, engine, admin_headers, {"X-Device-Key": "test-device-key"}
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def completed_sale(**changes):
    return {
        "client_transaction_id": str(uuid4()), "sale_confirmed": True,
        "product_code": "banana", "weight_g": 160, "confidence": 0.9,
        "expected_price_per_kg": 32000, **changes,
    }



def seed_history(engine, body, total=5120):
    # Explicit historical fixture; never enables the disabled writer.
    with Session(engine) as db:
        product=db.scalar(select(Product).where(Product.code==body['product_code'].strip().lower()))
        row=Transaction(client_transaction_id=body['client_transaction_id'],sale_confirmed=True,
            product_id=product.id,product_code=product.code,product_name=product.name,
            weight_g=body['weight_g'],price_per_kg=body['expected_price_per_kg'],total_price=total,
            confidence=body['confidence'],image_path=body.get('image_path'))
        db.add(row);db.commit();return row.id

@pytest.mark.parametrize('path',['/device/transactions','/transactions'])
def test_old_replay_new_and_changed_payloads_terminal_without_db_write(sale_api,path):
    from sqlalchemy import event,text
    client,engine,admin,device=sale_api;body=completed_sale();identity=seed_history(engine,body)
    before=client.get(f'/transactions/{identity}',headers=admin).json()
    headers=device if path.startswith('/device') else admin
    statements=[]
    def capture(c,cu,statement,parameters,context,many):statements.append(statement)
    event.listen(engine,'before_cursor_execute',capture)
    try:
        for payload in (body,{**body,'client_transaction_id':str(uuid4())},{**body,'weight_g':200},{**body,'product_code':'unknown'},{**body,'weight_g':1e300}):
            result=client.post(path,headers=headers,json=payload)
            assert result.status_code==410
            assert result.json()=={'detail':{'code':'LEGACY_TRANSACTION_DISABLED','retryable':False}}
    finally:event.remove(engine,'before_cursor_execute',capture)
    assert not any(x.lstrip().upper().startswith(('INSERT','UPDATE','DELETE')) or 'nextval(' in x.lower() for x in statements)
    if path.startswith('/device'):assert statements==[]
    assert client.get(f'/transactions/{identity}',headers=admin).json()==before
    assert client.get('/transactions',headers=admin).json()['total']==1
    summary=client.get('/dashboard/summary',headers=admin).json()
    assert summary['total_revenue']==0 and summary['legacy_amount_vnd']==5120

@pytest.mark.parametrize('path',['/transactions','/device/transactions'])
def test_requires_checkout_identity_confirmation_and_price(sale_api,path):
    client,engine,admin,device=sale_api;headers=admin if path=='/transactions' else device;payload=completed_sale()
    for field in ('client_transaction_id','sale_confirmed','expected_price_per_kg'):
        assert client.post(path,headers=headers,json={k:v for k,v in payload.items() if k!=field}).status_code==422
    for changes in ({'sale_confirmed':False},{'sale_confirmed':1},{'client_transaction_id':''},{'expected_price_per_kg':-1},{'weight_g':0},{'state':'STABLE'}):
        assert client.post(path,headers=headers,json={**payload,**changes}).status_code==422
    assert client.post(path,json=payload).status_code==401
    assert client.post(path,headers={'X-Device-Key':'wrong','Authorization':'Bearer wrong'},json=payload).status_code==401
    with Session(engine) as db:assert db.scalar(select(func.count(Transaction.id)))==0

def test_direct_service_never_touches_database():
    from app.services.transactions import save_transaction
    from app.schemas.transaction import TransactionCreate
    from fastapi import HTTPException
    class Poison:
        def __getattr__(self,name):raise AssertionError('Database accessed')
    with pytest.raises(HTTPException) as e:save_transaction(TransactionCreate(**completed_sale()),Poison())
    assert e.value.status_code==410

def test_openapi_terminal_contract(sale_api):
    client,*_=sale_api;schema=client.get('/openapi.json').json()
    assert schema['info']['x-legacy-write-gate']['version']=='legacy-write-disabled/1'
    for path in ('/transactions','/device/transactions'):
        op=schema['paths'][path]['post'];assert op['deprecated'] is True
        assert '410' in op['responses'] and '201' not in op['responses'] and '200' not in op['responses']
    assert 'get' in schema['paths']['/transactions']

@pytest.mark.parametrize("http_status,state", [(401, "blocked"), (409, "blocked"), (410, "blocked"), (422, "blocked"), (429, "pending"), (503, "pending")])
def test_outbox_http_failure_policy(tmp_path, monkeypatch, http_status, state):
    from scripts.transaction_outbox import TransactionOutbox
    from urllib.error import HTTPError

    outbox = TransactionOutbox(tmp_path / "checkout.sqlite3", "http://backend.invalid", "test-device-key")
    outbox.enqueue(completed_sale())

    def failed(payload):
        raise HTTPError("http://backend.invalid/device/transactions", http_status, "test", {}, None)

    monkeypatch.setattr(outbox, "_send", failed)
    counts = outbox.flush()
    assert counts[state] == 1
    assert outbox.entries()[0]["state"] == state
    assert outbox.entries()[0]["last_status"] == http_status
