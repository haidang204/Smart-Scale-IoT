"""V2 reports exercised through real HTTP/SQL; no running services or production DB."""
import csv
import io
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import event, select, delete
from sqlalchemy.orm import Session
from test_orders import orders_api
from app.api import dashboard, admin_reports
from app.models import Order, OrderItem, PaymentAttempt, BankTransaction, Product
from app.core.database import get_db
from app.main import app


@pytest.fixture
def reports_api(orders_api):
    client, engine, auth, device, ids = orders_api
    previous = app.dependency_overrides[get_db]
    with engine.connect() as connection:
        transaction = connection.begin()
        # Only our own synthetic report rows, inside a rollback-only test transaction.
        # This also permits reruns against a test DB used by an interrupted prior run.
        synthetic = select(Order.id).where(Order.session_id == 'report-test', Order.order_code.like('REPORT-%'))
        attempts = select(PaymentAttempt.id).where(PaymentAttempt.order_id.in_(synthetic))
        connection.execute(delete(BankTransaction).where(BankTransaction.payment_attempt_id.in_(attempts)))
        connection.execute(delete(PaymentAttempt).where(PaymentAttempt.order_id.in_(synthetic)))
        connection.execute(delete(OrderItem).where(OrderItem.order_id.in_(synthetic)))
        connection.execute(delete(Order).where(Order.id.in_(synthetic)))
        def test_db():
            with Session(connection, join_transaction_mode='create_savepoint') as db:
                yield db
        app.dependency_overrides[get_db] = test_db
        try:
            yield client, connection, auth, device, ids
        finally:
            app.dependency_overrides[get_db] = previous
            transaction.rollback()


def add_order(engine, product_id, paid_at, *, status='confirmed', payment='paid', method='cash', amount=2502, created=None):
    with Session(engine) as db:
        order = Order(order_code='REPORT-' + uuid4().hex, client_order_uuid=str(uuid4()), request_fingerprint='f' * 64, session_id='report-test', status=status, payment_status=payment, payment_method=method,
                      total_weight_g=Decimal('100.100'), total_amount_vnd=amount, created_at=created or datetime(2199, 2, 15, tzinfo=timezone.utc), paid_at=paid_at,
                      items=[OrderItem(product_id=product_id, product_code='SKU-REPORT', product_name_snapshot='Tên lịch sử, "đúng giá"', ai_label_snapshot='banana', weight_g=Decimal('100.100'), price_per_kg_snapshot=25000, line_total_vnd=amount, additions_count=2)])
        db.add(order); db.commit(); return order.id


def test_sales_ranges_timezone_snapshot_and_legacy_contract(reports_api, monkeypatch):
    client, engine, auth, device, ids = reports_api
    monkeypatch.setattr(admin_reports, 'vietnam_today', lambda: date(2199, 2, 15))
    midnight = datetime(2199, 2, 14, 17, tzinfo=timezone.utc)
    add_order(engine, ids[0], midnight - timedelta(microseconds=1), amount=3)
    add_order(engine, ids[0], midnight, amount=2502)
    add_order(engine, ids[0], midnight + timedelta(days=1) - timedelta(microseconds=1), method='qr', amount=5005)
    add_order(engine, ids[0], midnight + timedelta(days=1), amount=7)
    add_order(engine, ids[0], midnight, method=None, amount=11)
    for payment in ('unpaid', 'pending', 'expired', 'cancelled', 'needs_review'):
        add_order(engine, ids[0], None, status='cancelled' if payment == 'cancelled' else 'confirmed', payment=payment, amount=999999)
    with Session(engine) as db:
        p = db.get(Product, ids[0]); p.price_per_kg = 999999; p.name = 'Tên catalog mới'; db.commit()
    for period in ('today', 'yesterday', '7days', '30days', 'month', 'all'):
        response = client.get('/admin-reports/sales-summary', params={'period': period}, headers=auth)
        assert response.status_code == 200, response.text
    data = client.get('/admin-reports/sales-summary', headers=auth).json()
    assert data['total_revenue'] == 7518 and data['paid_orders'] == 3
    assert data['revenue_by_method'] == {'cash': 2502, 'qr': 5005}
    assert data['unclassified_paid_revenue'] == 11
    assert data['average_order_vnd'] == 2506
    assert data['sold_weight_g'] == pytest.approx(300.3)
    assert sum(p['revenue'] for p in data['daily_revenue']) == 7518
    assert sum(p['orders'] for p in data['daily_revenue']) == 3
    top = data['top_products'][0]
    assert top['revenue'] == 7518 and top['product_name'] == 'Tên lịch sử, "đúng giá"'
    custom = client.get('/admin-reports/sales-summary', headers=auth, params={'period': 'custom', 'date_from': '2199-02-15', 'date_to': '2199-02-15'}).json()
    assert custom['total_revenue'] == data['total_revenue']
    yesterday = client.get('/admin-reports/sales-summary?period=yesterday', headers=auth).json()
    assert yesterday['total_revenue'] == 3
    empty = client.get('/admin-reports/sales-summary?period=custom&date_from=2198-01-01&date_to=2198-01-02', headers=auth).json()
    assert empty['paid_orders'] == empty['total_revenue'] == empty['average_order_vnd'] == 0
    assert empty['top_products'] == [] and len(empty['daily_revenue']) == 2
    for query in ('period=custom', 'period=custom&date_from=2199-02-16&date_to=2199-02-15', 'period=today&date_from=2199-01-01', 'period=invalid', 'period=custom&date_from=2199-02-29&date_to=2199-03-01', 'period=custom&date_from=0001-01-01&date_to=0001-01-02', 'period=custom&date_from=9999-12-30&date_to=9999-12-31'):
        assert client.get('/admin-reports/sales-summary?' + query, headers=auth).status_code == 422
    assert client.get('/admin-reports/sales-summary').status_code == 401
    assert client.get('/admin-reports/sales-summary', headers=device).status_code == 401
    legacy = client.get('/dashboard/summary', headers=auth).json()
    assert all(key in legacy for key in ('legacy_transactions', 'total_orders', 'daily_revenue', 'today_revenue', 'unclassified_paid_revenue'))


def test_month_bucket_undated_and_readonly_requests(reports_api):
    client, engine, auth, _, ids = reports_api
    identity = add_order(engine, ids[0], datetime(2199, 1, 1, tzinfo=timezone.utc), payment='pending', method='qr')
    with Session(engine) as db:
        db.add(PaymentAttempt(order_id=identity, request_id=str(uuid4()), payment_method='qr', payment_status='pending', payment_code='SS' + uuid4().hex[:24], payment_amount=2502, created_at=datetime(2000, 1, 1, tzinfo=timezone.utc), expires_at=datetime(2000, 1, 2, tzinfo=timezone.utc)))
        db.commit()
    add_order(engine, ids[0], datetime(2199, 1, 1, tzinfo=timezone.utc), amount=17)
    add_order(engine, ids[0], None, amount=13)
    writes = []
    def observe(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().split()[0].upper() in ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'ALTER', 'CREATE', 'DROP'):
            writes.append(statement.split()[0])
    event.listen(engine, 'before_cursor_execute', observe)
    try:
        report = client.get('/admin-reports/sales-summary?period=custom&date_from=2199-01-01&date_to=2199-12-31', headers=auth).json()
        assert report['bucket'] == 'month' and len(report['daily_revenue']) == 12
        assert sum(p['revenue'] for p in report['daily_revenue']) == report['total_revenue'] == 17
        all_time = client.get('/admin-reports/sales-summary?period=all', headers=auth).json()
        assert all_time['undated_paid_revenue'] >= 13
        assert sum(p['revenue'] for p in all_time['daily_revenue']) + all_time['undated_paid_revenue'] == all_time['total_revenue']
        assert client.get('/admin-reports/orders', headers=auth).status_code == 200
        assert client.get('/admin-reports/orders.csv', headers=auth).status_code == 200
        assert client.get(f'/admin-reports/orders/{identity}/receipts', headers=auth).status_code == 200
    finally:
        event.remove(engine, 'before_cursor_execute', observe)
    assert writes == []
    with Session(engine) as db:
        assert db.get(Order, identity).payment_status == 'pending'


def test_csv_full_filtered_results_and_formula_safety(reports_api):
    client, engine, auth, _, ids = reports_api
    created = datetime(2197, 1, 1, 17, tzinfo=timezone.utc)
    for i in range(23):
        add_order(engine, ids[0], created if i % 2 else None, payment='paid' if i % 2 else 'unpaid', amount=2502, created=created)
    filters = {'date_from': '2197-01-02T00:00:00+07:00', 'date_to': '2197-01-02T23:59:59.999+07:00', 'product_id': ids[0]}
    listed = client.get('/admin-reports/orders', headers=auth, params={**filters, 'page_size': 20}).json()
    assert listed['total'] == 23 and len(listed['items']) == 20
    response = client.get('/admin-reports/orders.csv', headers=auth, params={**filters, 'page': 2, 'page_size': 1})
    assert response.content.startswith(b'\xef\xbb\xbf') and response.headers['cache-control'] == 'no-store'
    rows = list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
    assert len(rows) == 24 and sum(int(row[8]) for row in rows[1:]) == 11 * 2502
    assert sum(int(row[9]) for row in rows[1:]) == 12 * 2502
    assert all('02/01/2197' in row[1] for row in rows[1:])
    assert 'UUID' not in rows[0] and 'request_id' not in response.text
    waiting = client.get('/admin-reports/orders', headers=auth, params={**filters, 'payment_group': 'waiting'}).json()
    assert waiting['total'] == 12 and all(o['payment_status'] == 'unpaid' for o in waiting['items'])
    for q in ({'page': 0}, {'page_size': 101}, {'date_from': '2197-01-01'}, {'date_from': '2197-02-01T00:00:00Z', 'date_to': '2197-01-01T00:00:00Z'}):
        assert client.get('/admin-reports/orders', headers=auth, params=q).status_code == 422
    for value in ('=1+1', '+cmd', '-cmd', '@SUM(A1)', ' \t=1+1', '\v=1+1', '\f@SUM(A1)', '\ntext', '\rtext', '\ttext'):
        assert admin_reports.safe_csv_text(value).startswith("'")
    assert admin_reports.safe_csv_text('Chuối, "tươi"') == 'Chuối, "tươi"'
    stream = io.StringIO(newline=''); writer = csv.writer(stream); writer.writerow([admin_reports.safe_csv_text('Chuối, "tươi"\nkg')]); assert list(csv.reader(io.StringIO(stream.getvalue())))[0][0] == 'Chuối, "tươi"\nkg'
    assert client.get('/admin-reports/orders.csv').status_code == 401


def test_receipts_actual_ledger_amounts_and_unmatched_visibility(reports_api):
    client, engine, auth, device, ids = reports_api
    identity = add_order(engine, ids[0], None, payment='needs_review', method='qr', amount=19500)
    with Session(engine) as db:
        attempt = PaymentAttempt(order_id=identity, request_id=str(uuid4()), payment_method='qr', payment_status='needs_review', payment_code='SS' + uuid4().hex[:24], payment_amount=19500)
        db.add(attempt); db.flush()
        for amount, outcome, link in [(18000, 'underpaid', attempt.id), (1000, 'double_payment', attempt.id), (500, 'unknown_code', None)]:
            db.add(BankTransaction(sepay_transaction_id=uuid4().int % 2**50, payment_attempt_id=link, account_number='test-only', transfer_type='in', transfer_amount=amount, content='test-only', reference_code='REF-TEST', transaction_date=datetime.now(timezone.utc), outcome=outcome, raw_payload='{}'))
        db.commit()
    response = client.get(f'/admin-reports/orders/{identity}/receipts', headers=auth)
    assert response.status_code == 200
    receipt = response.json()
    assert receipt['received_amount_vnd'] == 19000 and len(receipt['items']) == 2
    assert all('raw_payload' not in r and 'account_number' not in r for r in receipt['items'])
    unmatched = client.get('/payments/reconciliation', headers=auth).json()
    assert any(r['order_id'] is None and r['outcome'] == 'unknown_code' for r in unmatched['items'])
    assert client.get(f'/admin-reports/orders/{identity}/receipts').status_code == 401
    assert client.get(f'/admin-reports/orders/{identity}/receipts', headers=device).status_code == 401
    assert client.get('/admin-reports/orders/2147483647/receipts', headers=auth).status_code == 404
