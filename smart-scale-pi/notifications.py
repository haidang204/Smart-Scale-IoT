"""Customer notifications: one durable, revisioned entry per immutable Outbox order."""
from datetime import datetime, timedelta, timezone
import json
import re
import time
from order_payload import amount

TEXT = {
    'RECEIVED': ('Đơn hàng đã được ghi nhận', 'Đã lưu an toàn trên Pi, đang gửi đơn hàng.'),
    'WAITING': ('Đã lưu đơn, chờ đồng bộ', 'Hệ thống sẽ tự gửi lại khi có kết nối.'),
    'SYNCED': ('Đơn hàng đã đồng bộ', 'Đơn hàng đã được hệ thống ghi nhận.'),
    'ERROR': ('Đồng bộ chưa thành công', 'Vui lòng nhờ nhân viên kiểm tra.'),
    'BLOCKED': ('Đơn hàng cần kiểm tra', 'Không thể đồng bộ đơn. Vui lòng nhờ nhân viên hỗ trợ.'),
}


def order_codes(response):
    """Keep the two official code fields distinct; never use an ID or UUID."""
    response = response if isinstance(response, dict) else {}
    display, legacy = response.get('display_code'), response.get('order_code')
    return dict(display_code=display if isinstance(display, str) and re.fullmatch(r'DH-[0-9]{6,64}', display) else None,
                order_code=legacy if isinstance(legacy, str) and re.fullmatch(r'SS-[A-F0-9]{32}', legacy) else None)


def receipt(db, session_id):
    """Read the exact completed session, even after a new cart has started."""
    row = db.execute("""SELECT o.state,o.response,n.id FROM order_outbox o
        LEFT JOIN ui_notifications n USING(client_order_uuid) WHERE o.session_id=?""", (session_id,)).fetchone()
    if row is None:
        return {}
    state, response, notification_id = row
    return dict(sync_status=state, notification_id=notification_id,
                **order_codes(json.loads(response) if response else {}))


def upsert(db, uid, *, restored=False, changed=False):
    row = db.execute('SELECT state, last_error, created_at FROM order_outbox WHERE client_order_uuid=?', (uid,)).fetchone()
    state, error, created = row
    kind = {'SYNCED': 'SYNCED', 'BLOCKED': 'BLOCKED', 'SYNC_ERROR': 'ERROR'}.get(state, 'WAITING' if error else 'RECEIVED')
    old = db.execute('SELECT kind FROM ui_notifications WHERE client_order_uuid=?', (uid,)).fetchone()
    if old and old[0] == kind and not changed:
        return
    now = created if restored else time.time()
    db.execute('''INSERT INTO ui_notifications(client_order_uuid,kind,created_at,updated_at)
        VALUES(?,?,?,?) ON CONFLICT(client_order_uuid) DO UPDATE SET
        kind=excluded.kind, updated_at=excluded.updated_at, revision=revision+1''', (uid, kind, created, now))
    db.execute('UPDATE ui_notification_meta SET version=version+1 WHERE singleton=1')


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS ui_notifications(
        id INTEGER PRIMARY KEY AUTOINCREMENT, client_order_uuid TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1, read_revision INTEGER NOT NULL DEFAULT 0)''')
    db.execute('CREATE INDEX IF NOT EXISTS notification_recent ON ui_notifications(updated_at DESC,id DESC)')
    db.execute('CREATE INDEX IF NOT EXISTS notification_unread ON ui_notifications(id) WHERE read_revision<revision')
    db.execute('CREATE TABLE IF NOT EXISTS ui_notification_meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)')
    if db.execute('SELECT 1 FROM ui_notification_meta').fetchone() is None:
        db.execute('INSERT INTO ui_notification_meta VALUES(1,0)')
        for (uid,) in db.execute('SELECT client_order_uuid FROM order_outbox').fetchall():
            upsert(db, uid, restored=True)


def metadata(db):
    return dict(version=db.execute('SELECT version FROM ui_notification_meta').fetchone()[0],
                unread_count=db.execute('SELECT count(*) FROM ui_notifications WHERE read_revision<revision').fetchone()[0])


def listing(db, page=0):
    if type(page) is not int or not 0 <= page <= 1000000:
        raise ValueError('Trang thông báo không hợp lệ')
    rows = db.execute('''SELECT n.id,n.kind,n.revision,n.read_revision,n.updated_at,o.payload,o.response
        FROM ui_notifications n JOIN order_outbox o USING(client_order_uuid)
        ORDER BY n.updated_at DESC,n.id DESC LIMIT 11 OFFSET ?''', (page*10,)).fetchall()
    entries = []
    for nid, kind, revision, read_revision, updated, payload, response in rows[:10]:
        reply = json.loads(response) if response else {}
        title, description = TEXT[kind]
        entries.append(dict(id=nid, revision=revision, kind=kind, read=read_revision >= revision,
            title=title, description=description, **order_codes(reply),
            total_amount=amount(json.loads(payload)['items']),
            payment_label={'paid':'Đã thanh toán', 'pending':'QR đang chờ thanh toán',
                'expired':'QR hết hạn', 'cancelled':'Thanh toán đã hủy',
                'needs_review':'Cần đối soát'}.get(reply.get('payment_status'), 'Chưa thanh toán'),
            time=datetime.fromtimestamp(updated, timezone(timedelta(hours=7))).isoformat(timespec='seconds')))
    return dict(items=entries, page=page, has_more=len(rows)>10, **metadata(db))


def mark_read(db, entries):
    if not isinstance(entries, list) or not 1 <= len(entries) <= 10:
        raise ValueError('Danh sách thông báo không hợp lệ')
    for entry in entries:
        if not isinstance(entry, dict) or any(type(entry.get(k)) is not int or entry[k] < 1 for k in ('id','revision')):
            raise ValueError('Thông báo không hợp lệ')
    changed = 0
    for entry in entries:
        changed += db.execute('''UPDATE ui_notifications SET read_revision=revision
            WHERE id=? AND revision=? AND read_revision<revision''', (entry['id'],entry['revision'])).rowcount
    if changed:
        db.execute('UPDATE ui_notification_meta SET version=version+1 WHERE singleton=1')
    return metadata(db)
