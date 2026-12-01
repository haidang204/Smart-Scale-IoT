"""Durable terminal order evidence. Never authorizes deletion or creates sales."""
import hashlib
import json
import time
from decimal import Decimal
from uuid import UUID


def canonical_uuid(value):
    return str(UUID(str(value)))


def common_items(items):
    return sorted([dict(product_id=i['product_id'],weight_g=format(Decimal(str(i['weight_g'])),'.3f'),
        price_per_kg_snapshot=i['price_per_kg_snapshot'],line_total_vnd=i['line_total_vnd'],
        additions_count=i['additions_count']) for i in items],key=lambda i:i['product_id'])


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS local_retired_orders (
        client_order_uuid TEXT PRIMARY KEY, session_id TEXT, backend_order_id INTEGER,
        order_code TEXT, payload_fingerprint TEXT, payload_version TEXT,
        ack_fingerprint TEXT, item_fingerprint TEXT, item_version TEXT,
        manifest_identity TEXT, retired_at REAL NOT NULL, reason TEXT NOT NULL,
        evidence_source TEXT NOT NULL, classification TEXT NOT NULL,
        deletion_authorized INTEGER NOT NULL DEFAULT 0 CHECK(deletion_authorized=0))''')


def blocked(db, uid):
    return db.execute('SELECT 1 FROM local_retired_orders WHERE client_order_uuid=?',
                      (canonical_uuid(uid),)).fetchone() is not None


def payment_linked(db, uid, sid):
    row=db.execute('SELECT response FROM order_outbox WHERE client_order_uuid=?',(uid,)).fetchone()
    order=json.loads(row[0] or '{}') if row else {}
    if order.get('payment_status') not in (None,'unpaid') or order.get('paid_at') or order.get('payment_method'):
        return True
    row=db.execute('SELECT document FROM carts WHERE session_id=?',(sid,)).fetchone()
    cart=json.loads(row[0]) if row else {}
    if str(cart.get('payment_status','UNPAID')).upper() not in ('UNPAID','NONE'):
        return True
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ('payment_sessions','payment_attempts'):
        if table in tables and db.execute(f'SELECT 1 FROM {table} WHERE session_id=?',(sid,)).fetchone():
            return True
    return False


def record(db, uid, *, classification, source, reason, manifest=None,
           item_fingerprint=None, now=None, quarantine=True):
    """Caller owns an IMMEDIATE transaction. Preserve payload, ACK and receipt."""
    uid=canonical_uuid(uid)
    row=db.execute('SELECT session_id,payload,response FROM order_outbox WHERE client_order_uuid=?',(uid,)).fetchone()
    sid,payload,response=row if row else (None,None,None)
    order=json.loads(response or '{}')
    linked=payment_linked(db,uid,sid)
    if linked:classification='PAYMENT_CONFLICT'
    if item_fingerprint is None and order.get('items'):
        item_fingerprint=hashlib.sha256(json.dumps(common_items(order['items']),sort_keys=True,
            separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
    sha=lambda value:hashlib.sha256(value.encode()).hexdigest() if value is not None else None
    db.execute('''INSERT INTO local_retired_orders
        (client_order_uuid,session_id,backend_order_id,order_code,payload_fingerprint,payload_version,
         ack_fingerprint,item_fingerprint,item_version,manifest_identity,retired_at,reason,evidence_source,classification)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(client_order_uuid) DO NOTHING''',
        (uid,sid,order.get('id'),order.get('order_code'),sha(payload),'pi-order-payload-bytes/1',
         sha(response),item_fingerprint,'common-order-items/1' if item_fingerprint else None,
         manifest,time.time() if now is None else now,reason,source,classification))
    if linked:
        db.execute("UPDATE local_retired_orders SET classification='PAYMENT_CONFLICT' WHERE client_order_uuid=?",(uid,))
    if row and quarantine:
        message='Đơn hàng cần đối soát. Vui lòng nhờ nhân viên hỗ trợ.'
        db.execute("UPDATE order_outbox SET state='BLOCKED',lease_until=0,lease_token=NULL,last_error=? WHERE client_order_uuid=?",(message,uid))
        c=db.execute('SELECT document FROM carts WHERE session_id=?',(sid,)).fetchone()
        if c:
            cart=json.loads(c[0]);cart['sync_status']='BLOCKED'
            db.execute('UPDATE carts SET document=? WHERE session_id=?',(json.dumps(cart,ensure_ascii=False),sid))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='payment_sessions'").fetchone():
            p=db.execute('SELECT document FROM payment_sessions WHERE session_id=?',(sid,)).fetchone()
            if p:
                document=json.loads(p[0]);document.update(sync_status='BLOCKED',error=message)
                db.execute('UPDATE payment_sessions SET document=?,lease_until=0,lease_token=NULL WHERE session_id=?',(json.dumps(document,ensure_ascii=False),sid))
        import notifications
        notifications.upsert(db,uid,changed=True)


def outcome(error, uid):
    """Only errors from exact Order endpoints may carry retirement semantics."""
    if getattr(error,'order_uuid',None)!=canonical_uuid(uid):return None
    if error.status==410:
        if (error.code=='ORDER_RETIRED' and error.client_order_uuid==canonical_uuid(uid)
                and error.retryable is False):return 'BACKEND_RETIRED'
        return 'MALFORMED_RETIREMENT'
    if error.status==409 and error.code=='ORDER_IDENTITY_CONFLICT':
        return ('IDENTITY_CONFLICT' if error.client_order_uuid==canonical_uuid(uid) and error.retryable is False
                else 'MALFORMED_IDENTITY_CONFLICT')
    return None


def export_evidence(db):
    """Store this bundle/hash independently of rollback-able database backups."""
    cursor=db.execute('SELECT * FROM local_retired_orders ORDER BY client_order_uuid')
    columns=[c[0] for c in cursor.description]
    return dict(schema='pi-retirement-evidence/1',rows=[dict(zip(columns,r)) for r in cursor])


def reconcile_restore(cart, bundle, trusted_sha256):
    """Explicit offline reconciliation; caller must provide independently trusted hash."""
    encoded=json.dumps(bundle,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()
    if hashlib.sha256(encoded).hexdigest()!=trusted_sha256 or bundle.get('schema')!='pi-retirement-evidence/1':
        raise ValueError('Untrusted retirement bundle')
    with cart._transaction():
        columns=[r[1] for r in cart._db.execute('PRAGMA table_info(local_retired_orders)')]
        for row in bundle['rows']:
            if set(row)!=set(columns) or row['deletion_authorized']!=0:
                raise ValueError('Invalid retirement evidence schema')
            uid=canonical_uuid(row['client_order_uuid'])
            if uid!=row['client_order_uuid']:raise ValueError('Noncanonical UUID')
            # Keep imported original fingerprints, even if the old outbox is absent.
            cart._db.execute('INSERT INTO local_retired_orders ('+','.join(columns)+') VALUES ('+
                             ','.join('?' for _ in columns)+') ON CONFLICT(client_order_uuid) DO NOTHING',
                             tuple(row[c] for c in columns))
            record(cart._db,uid,classification=row['classification'],source='RESTORE_RECONCILIATION',reason=row['reason'])
