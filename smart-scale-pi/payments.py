"""Durable Pi checkout and payment outbox. No hardware or legacy Transactions calls.

SQLite leases serialize network work across connections/processes. Every mutation
of money/identity is committed with synchronous=FULL before any HTTP request.
"""
from datetime import datetime, timezone
import json
import logging
import re
import threading
import time
from urllib.parse import urlsplit, parse_qs
from uuid import uuid4

from backend_service import BackendService, BackendServiceError, BackendHTTPError
from cart_service import CartError
import notifications
from order_payload import amount, build_payload, validate_response, OrderContractError

STATUSES = {'unpaid', 'pending', 'paid', 'expired', 'cancelled', 'needs_review'}
WAITING = {'QR_REQUEST', 'POLL', 'CANCEL', 'SWITCH_CASH', 'CASH_SEND', 'RECREATE', 'CASH_READY'}


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed.timestamp()
    except (ValueError, TypeError, AttributeError) as exc:
        raise OrderContractError('Timestamp thanh toán không hợp lệ') from exc


class PaymentService:
    def __init__(self, cart, backend_factory=BackendService, clock=time.time):
        self.cart, self.backend_factory, self.clock = cart, backend_factory, clock
        self._wake, self._stop = threading.Event(), threading.Event()
        self._thread = None
        with cart._transaction():
            cart._db.execute('''CREATE TABLE IF NOT EXISTS payment_sessions (
                session_id TEXT PRIMARY KEY, document TEXT NOT NULL,
                next_retry_at REAL NOT NULL DEFAULT 0, lease_until REAL NOT NULL DEFAULT 0,
                lease_token TEXT, failures INTEGER NOT NULL DEFAULT 0)''')
            cart._db.execute('''CREATE TABLE IF NOT EXISTS payment_attempts (
                request_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                payment_method TEXT NOT NULL, response TEXT, created_at REAL NOT NULL)''')
            cart._db.execute('''CREATE TRIGGER IF NOT EXISTS payment_identity_immutable
                BEFORE UPDATE OF request_id, session_id, payment_method ON payment_attempts
                BEGIN SELECT RAISE(ABORT, 'Payment identity is immutable'); END''')
            cart._db.execute('''CREATE INDEX IF NOT EXISTS payment_work_due ON payment_sessions
                (json_extract(document,'$.phase'),next_retry_at,lease_until)''')

    def _read(self, sid):
        row = self.cart._db.execute('SELECT document FROM payment_sessions WHERE session_id=?', (sid,)).fetchone()
        return json.loads(row[0]) if row else None

    def _write(self, p):
        self.cart._db.execute('UPDATE payment_sessions SET document=? WHERE session_id=?',
                              (json.dumps(p, ensure_ascii=False), p['session_id']))

    def _request_id(self, p, method):
        rid = str(uuid4())
        self.cart._db.execute('INSERT INTO payment_attempts VALUES (?,?,?,?,?)',
                              (rid, p['session_id'], method, None, self.clock()))
        p.update(request_id=rid, payment_id=None)
        return rid

    def begin(self, sid, revision, method, products, device_id=None):
        if method not in {'cash', 'qr'}:
            raise CartError('Phương thức không hợp lệ')
        with self.cart._transaction():
            cart = self.cart._editable(sid, revision)
            uid = str(uuid4())
            payload = build_payload(cart, uid, products, device_id)
            p = dict(session_id=sid, client_order_uuid=uid, total_amount_vnd=amount(payload['items']),
                     item_count=len(cart['items']), payment_method=method, payment_status='unpaid',
                     phase='CASH_READY' if method == 'cash' else 'QR_REQUEST',
                     sync_status='PENDING_SYNC', request_id=None, payment_id=None,
                     payment_code=None, qr_url=None, expires_at=None, paid_at=None,
                     order=None, attempt=None, cash_received_at=None, had_qr=method == 'qr',
                     error=None, acknowledged=False)
            if method == 'qr':
                self._request_id(p, 'qr')
            self.cart._db.execute('''INSERT INTO order_outbox
                (client_order_uuid,session_id,payload,state,created_at)
                VALUES (?,?,?,'PAYMENT_MANAGED',?)''',
                (uid, sid, json.dumps(payload, sort_keys=True, separators=(',', ':')), self.clock()))
            self.cart._db.execute('INSERT INTO payment_sessions(session_id,document) VALUES (?,?)',
                                  (sid, json.dumps(p)))
            cart.update(status='PAYMENT', client_order_uuid=uid,
                        checkout_total_amount=p['total_amount_vnd'], sync_status='PENDING_SYNC')
            cart['revision'] += 1
            self.cart._write(cart)
        self.notify()
        return True

    def snapshot(self):
        with self.cart._lock:
            sid = self.cart._read()['session_id']
            p = self._read(sid)
            if p:
                lease = self.cart._db.execute('SELECT lease_until FROM payment_sessions WHERE session_id=?', (sid,)).fetchone()[0]
                p['busy'] = lease > self.clock()
            return p

    def pending_cash(self):
        with self.cart._lock:
            records = [json.loads(r[0]) for r in self.cart._db.execute('''SELECT document FROM payment_sessions
                WHERE json_extract(document,'$.cash_received_at') IS NOT NULL
                AND json_extract(document,'$.sync_status') != 'SYNCED' ''')]
            return [{k: p.get(k) for k in ('session_id', 'client_order_uuid', 'total_amount_vnd',
                    'sync_status', 'error', 'order')} for p in records
                    if p['cash_received_at'] and p['sync_status'] != 'SYNCED']

    def action(self, name, sid, revision, confirmed=False):
        with self.cart._transaction():
            cart = self.cart._read()
            if cart['session_id'] != sid or cart['revision'] != revision:
                return False
            p = self._read(sid)
            if not p:
                return False
            lease = self.cart._db.execute('SELECT lease_until FROM payment_sessions WHERE session_id=?', (sid,)).fetchone()[0]
            if lease > self.clock():
                return False
            phase = p['phase']
            if name == 'new_session' and (phase == 'SUCCESS' or (
                    phase == 'CASH_SEND' and p['cash_received_at'] and not p['had_qr'])):
                p['acknowledged'] = True
                self._write(p)
                if cart['status'] == 'COMPLETED':
                    self.cart._create()
                return True
            if p['sync_status'] == 'BLOCKED':
                return False
            if name == 'cash_confirm' and phase == 'CASH_READY' and confirmed is True:
                if p['had_qr'] and p.get('offline'):
                    return False
                self._request_id(p, 'cash')
                p.update(payment_method='cash', phase='CASH_SEND',
                         cash_received_at=datetime.now(timezone.utc).isoformat(), error=None)
                # Atomic durable receipt + close, only for cash without prior QR.
                # With prior QR we must recheck the backend before closing.
                if not p['had_qr']:
                    self._close_cart(p, local_cash=True)
            elif name == 'cancel_qr' and phase == 'POLL' and p.get('payment_id'):
                p['phase'] = 'CANCEL'
            elif name == 'choose_cash' and phase in {'POLL', 'TERMINAL', 'CASH_READY'}:
                if p['payment_status'] in {'paid', 'needs_review'}:
                    return False
                p['phase'] = 'SWITCH_CASH' if p['had_qr'] else 'CASH_READY'
            elif name == 'choose_qr' and phase == 'CASH_READY' and not p['had_qr']:
                p.update(had_qr=True, payment_method='qr', phase='QR_REQUEST')
                self._request_id(p, 'qr')
            elif name == 'recreate_qr' and phase == 'TERMINAL' and p['payment_status'] in {'expired', 'cancelled', 'unpaid'}:
                # Fresh GET is required before allocating a new request identity.
                p['phase'] = 'RECREATE'
            elif name == 'refresh' and phase in {'TERMINAL', 'REVIEW'}:
                p['phase'] = 'POLL'
            else:
                return False
            cart = self.cart._read()
            cart['revision'] += 1
            self.cart._write(cart)
            self._write(p)
            self.cart._db.execute('UPDATE payment_sessions SET next_retry_at=0 WHERE session_id=?', (sid,))
        self.notify()
        return True

    def _close_cart(self, p, local_cash=False):
        row = self.cart._db.execute('SELECT document FROM carts WHERE session_id=?', (p['session_id'],)).fetchone()
        cart = json.loads(row[0])
        if cart['status'] == 'PAYMENT' or cart['status'] == 'COMPLETED' and not local_cash:
            cart.update(status='COMPLETED', payment_status='CASH_RECEIVED_LOCAL' if local_cash else 'PAID',
                        sync_status='PENDING_SYNC' if local_cash else 'SYNCED')
            if p.get('order'):
                cart.update(order_id=p['order']['id'], order_code=p['order']['order_code'])
            cart['revision'] += 1
            self.cart._write(cart)

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name='payment-outbox', daemon=True)
            self._thread.start()

    def notify(self):
        self._wake.set()

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=25)
            if self._thread.is_alive():
                raise RuntimeError('Payment worker still running; keep database open')
            self._thread = None

    def _run(self):
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.sync_once()
            except Exception:
                logging.error('Payment local processing failed; durable state retained')
            self._wake.wait(.25)

    def _claim(self):
        now = self.clock()
        with self.cart._transaction():
            rows = self.cart._db.execute('''SELECT session_id,document,failures FROM payment_sessions
                WHERE next_retry_at<=? AND lease_until<=?
                AND json_extract(document,'$.phase') IN ('QR_REQUEST','POLL','CANCEL','SWITCH_CASH','CASH_SEND','RECREATE','CASH_READY')
                AND (json_extract(document,'$.phase') != 'CASH_READY' OR json_extract(document,'$.had_qr') = 1)
                AND json_extract(document,'$.sync_status') != 'BLOCKED'
                AND NOT EXISTS (SELECT 1 FROM local_retired_orders r WHERE r.session_id=payment_sessions.session_id
                    OR r.client_order_uuid=json_extract(payment_sessions.document,'$.client_order_uuid'))
                ORDER BY next_retry_at LIMIT 1''', (now, now)).fetchall()
            for sid, doc, failures in rows:
                p = json.loads(doc)
                if p['phase'] not in WAITING or p['sync_status'] == 'BLOCKED':
                    continue
                token = str(uuid4())
                self.cart._db.execute('''UPDATE payment_sessions SET lease_until=?,lease_token=?
                    WHERE session_id=?''', (now + 60, token, sid))
                payload = json.loads(self.cart._db.execute('SELECT payload FROM order_outbox WHERE session_id=?', (sid,)).fetchone()[0])
                return p, payload, token, failures

    def _save(self, p, token, *, delay=0, failures=0):
        with self.cart._transaction():
            row = self.cart._db.execute('SELECT lease_token FROM payment_sessions WHERE session_id=?', (p['session_id'],)).fetchone()
            if row[0] != token:
                return False
            self._write(p)
            self.cart._db.execute('''UPDATE payment_sessions SET lease_until=0,lease_token=NULL,
                next_retry_at=?,failures=? WHERE session_id=?''', (self.clock()+delay, failures, p['session_id']))
            order = p.get('order')
            previous = self.cart._db.execute('SELECT response FROM order_outbox WHERE session_id=?',
                                             (p['session_id'],)).fetchone()[0]
            changed = (json.loads(previous).get('payment_status') if previous else None) != (
                order.get('payment_status') if order else None)
            state = 'BLOCKED' if p['sync_status'] == 'BLOCKED' else 'SYNCED' if order else 'PAYMENT_MANAGED'
            self.cart._db.execute('''UPDATE order_outbox SET state=?,response=?,last_error=?
                WHERE session_id=?''', (state, json.dumps(order) if order else None, p.get('error'), p['session_id']))
            if p.get('attempt'):
                self.cart._db.execute('UPDATE payment_attempts SET response=? WHERE request_id=?',
                                      (json.dumps(p['attempt']), p['attempt']['request_id']))
            if order or p['sync_status'] == 'BLOCKED':
                notifications.upsert(self.cart._db, p['client_order_uuid'], changed=changed)
            if p['phase'] == 'SUCCESS':
                self._close_cart(p)
            return True

    def _order(self, b, p, payload):
        if self.cart.order_guarded(p['client_order_uuid']):
            raise OrderContractError('Order identity requires reconciliation')
        try:
            order = b.get_order(p['client_order_uuid'])
        except BackendHTTPError as exc:
            if exc.status != 404 or p.get('order'):
                raise
            if self.cart.order_guarded(p['client_order_uuid']):
                raise OrderContractError('Order identity requires reconciliation')
            order = b.create_order(payload)
        validate_response(order, payload)
        if order.get('payment_amount', order['total_amount_vnd']) != p['total_amount_vnd']:
            raise OrderContractError('Payment amount differs from order')
        p['order'] = order
        if order.get('payment_method') == 'qr' and order.get('qr_url'):
            self._validate_qr(order, p)
        for key in ('payment_status', 'payment_method', 'payment_code', 'qr_url', 'expires_at', 'paid_at'):
            if key in order:
                # An unpaid Order has no method; retain the chosen method.
                if key != 'payment_method' or order[key] is not None:
                    p[key] = order[key]
        return order

    def _validate_payment(self, r, p, *, rid=None, method=None):
        order = p['order']
        if (not isinstance(r, dict) or type(r.get('id')) is not int or r['id'] < 1
                or r.get('client_order_uuid') != p['client_order_uuid']
                or r.get('order_id') != order['id'] or r.get('order_code') != order['order_code']
                or type(r.get('total_amount_vnd')) is not int or r['total_amount_vnd'] != p['total_amount_vnd']
                or type(r.get('payment_amount')) is not int or r['payment_amount'] != p['total_amount_vnd']
                or r.get('payment_status') not in STATUSES - {'unpaid'}
                or r.get('payment_method') not in {'cash', 'qr'}
                or rid is not None and r.get('request_id') != rid
                or method is not None and r.get('payment_method') != method):
            raise OrderContractError('PaymentRead không khớp đơn/request')
        if r['payment_method'] == 'qr':
            self._validate_qr(r, p)
        if r['payment_status'] == 'paid':
            timestamp(r.get('paid_at'))
        return r

    def _validate_qr(self, r, p):
        """Check the returned contract without rebuilding/changing its URL."""
        if not re.fullmatch(r'SS[0-9]{24}', str(r.get('payment_code', ''))):
            raise OrderContractError('Payment code không hợp lệ')
        url = urlsplit(r.get('qr_url') or '')
        if url.scheme != 'https' or not url.hostname or url.username or url.password:
            raise OrderContractError('QR URL không hợp lệ')
        query = parse_qs(url.query)
        bank = query.get('bank', [''])[0].casefold()
        description = ('SEVQR ' if bank in {'vietinbank', 'icb', '970415'} else '') + r['payment_code']
        if query.get('amount') != [str(p['total_amount_vnd'])] or query.get('des') != [description]:
            raise OrderContractError('QR URL khác tổng tiền hoặc nội dung Backend đã xác nhận')
        timestamp(r.get('expires_at'))

    def _attempt(self, p, r):
        p['attempt'] = r
        p['payment_id'] = r['id']  # PaymentRead.id, never OrderRead.id.
        for key in ('payment_status', 'payment_method', 'payment_code', 'qr_url', 'expires_at', 'paid_at'):
            p[key] = r.get(key)

    def _terminal(self, p):
        status = p['payment_status']
        if status == 'paid':
            if p['cash_received_at'] and p['payment_method'] != 'cash':
                p.update(phase='REVIEW', sync_status='BLOCKED', error='Đơn đã trả QR nhưng có ghi nhận tiền mặt tại Pi. Cần nhân viên đối soát.')
            else:
                timestamp(p.get('paid_at'))
                p.update(phase='SUCCESS', sync_status='SYNCED')
            return True
        if status == 'needs_review' or p['order'].get('status') == 'cancelled':
            p.update(phase='REVIEW', error='Đơn cần nhân viên đối soát; không thu thêm tiền.')
            return True
        return False

    def _recover_paid_attempt(self, b, p):
        """Lost cash ACK must match our saved receipt identity, not another cash sale."""
        if p['payment_status'] != 'paid' or not p['request_id']:
            return
        if p.get('attempt') and p['attempt']['request_id'] == p['request_id'] and p['attempt']['payment_status'] == 'paid':
            return
        rows = b.get_payments(p['client_order_uuid'])
        if not isinstance(rows, list):
            raise OrderContractError('Payment history không hợp lệ')
        match = next((r for r in rows if isinstance(r, dict) and r.get('request_id') == p['request_id']
                      and r.get('payment_status') == 'paid'), None)
        if match:
            self._validate_payment(match, p, rid=p['request_id'])
            self._attempt(p, match)
        elif p['cash_received_at']:
            p.update(phase='REVIEW', sync_status='BLOCKED',
                     error='Backend đã paid bằng yêu cầu khác; tiền mặt nhận tại Pi cần đối soát, không thu thêm.')

    def sync_once(self):
        claimed = self._claim()
        if claimed is None:
            return False
        p, payload, token, failures = claimed
        phase = p['phase']
        try:
            b = self.backend_factory()
            self._order(b, p, payload)
            p.update(error=None, offline=False)
            self._recover_paid_attempt(b, p)
            if p['phase'] == 'REVIEW' and p['sync_status'] == 'BLOCKED':
                self._save(p, token)
                return True
            if self._terminal(p):
                self._save(p, token)
                return True
            uid = p['client_order_uuid']
            if phase == 'QR_REQUEST':
                # Order ACK is retained even if subsequent payment POST loses response.
                r = b.create_qr(uid, p['request_id'])
                self._validate_payment(r, p, rid=p['request_id'], method='qr')
                self._attempt(p, r)
                # QR success is only accepted after GET OrderRead.payment_status=paid.
                self._order(b, p, payload)
                p['phase'] = 'POLL' if p['payment_status'] == 'pending' else 'TERMINAL'
            elif phase in {'CANCEL', 'SWITCH_CASH', 'RECREATE'}:
                if p['payment_status'] == 'pending':
                    if phase == 'RECREATE':
                        p['phase'] = 'POLL'
                    else:
                        if not p.get('payment_id'):
                            raise OrderContractError('Thiếu PaymentRead.id; không hủy bằng order ID')
                        r = b.cancel_payment(uid, p['payment_id'])
                        self._validate_payment(r, p, rid=p['attempt']['request_id'], method='qr')
                        self._attempt(p, r)
                        self._order(b, p, payload)
                if not self._terminal(p) and p['payment_status'] in {'expired', 'cancelled', 'unpaid'}:
                    if phase == 'SWITCH_CASH':
                        p.update(phase='CASH_READY', payment_method='cash')
                    elif phase == 'RECREATE':
                        # Persist a NEW identity only after fresh non-pending status.
                        with self.cart._transaction():
                            self._request_id(p, 'qr')
                            p.update(phase='QR_REQUEST', attempt=None, qr_url=None, expires_at=None)
                            self._write(p)
                    else:
                        p['phase'] = 'TERMINAL'
            elif phase == 'CASH_SEND':
                # GET above prevents collecting again on paid/review/cancelled orders.
                r = b.confirm_cash(uid, p['request_id'])
                self._validate_payment(r, p, rid=p['request_id'], method='cash')
                self._attempt(p, r)
                self._order(b, p, payload)
                if p['payment_status'] != 'paid':
                    raise OrderContractError('Backend chưa xác nhận tiền mặt paid')
            elif phase == 'POLL':
                if p['payment_status'] != 'pending':
                    p['phase'] = 'TERMINAL'
            elif phase == 'CASH_READY' and p['payment_status'] == 'pending':
                p['phase'] = 'POLL'
            self._terminal(p)
            self._save(p, token, delay=2.5 if p['phase'] in {'POLL', 'CASH_READY'} else 0)
        except (BackendServiceError, OrderContractError, ValueError) as exc:
            if isinstance(exc,BackendHTTPError):
                from retired_orders import outcome
                terminal=outcome(exc,p['client_order_uuid'])
                if terminal:
                    self.cart.quarantine_order(p['client_order_uuid'],terminal)
                    return True
            permanent = isinstance(exc, (OrderContractError, ValueError)) or (
                isinstance(exc, BackendHTTPError) and 400 <= exc.status < 500 and exc.status not in {408, 429})
            if permanent:
                p.update(sync_status='BLOCKED', error='Lỗi giá/contract/quyền hoặc trạng thái đơn. Cần nhân viên đối soát; giữ nguyên UUID và payload.')
            else:
                p.update(offline=True, error='Chưa nhận xác nhận Backend. Giữ nguyên đơn và request; tự kết nối lại. Không chuyển tiền lần nữa.')
            failures += 1
            self._save(p, token, delay=min(60, 2.5 * 2 ** min(failures-1, 5)), failures=failures)
        return True
