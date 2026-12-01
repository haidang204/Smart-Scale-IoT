"""Synthetic SQLite rehearsal only. No production apply path or force flag."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from cart_service import DEFAULT_DB
import retired_orders


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()


def connect_clone(path):
    original=Path(path).absolute()
    if any(p.is_symlink() for p in (original,*original.parents)):
        raise ValueError('Symlink not allowed')
    path=original.resolve(strict=True)
    if path==DEFAULT_DB.resolve() or path.stat().st_nlink!=1 or 'smart-scale-synthetic-clones' not in path.parts:
        raise ValueError('Only dedicated synthetic clones allowed')
    if DEFAULT_DB.exists() and os.path.samefile(path,DEFAULT_DB):raise ValueError('Production alias')
    # Inspect marker read-only before opening writable. No CREATE on unknown DB.
    with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as check:
        try:marker=check.execute('SELECT environment FROM synthetic_clone_marker').fetchall()
        except sqlite3.Error:raise ValueError('Synthetic origin marker required') from None
        if marker!=[('SYNTHETIC_TEST_ONLY',)]:raise ValueError('Wrong clone origin')
    db=sqlite3.connect(path,isolation_level=None)
    db.execute('PRAGMA busy_timeout=3000')
    return db


def validate(db, manifest):
    if (manifest.get('schema')!='pi-retired-clone-synthetic/1' or manifest.get('environment')!='SYNTHETIC_TEST_ONLY'
            or manifest.get('status')!='VERIFIED_SYNTHETIC' or manifest.get('deletion_authorized') is not True):
        raise ValueError('Only authorized synthetic manifests; actual FINAL/HOLD rejected')
    if fingerprint({k:v for k,v in manifest.items() if k!='manifest_hash'})!=manifest.get('manifest_hash'):
        raise ValueError('Manifest fingerprint mismatch')
    from uuid import UUID
    if len({r['client_order_uuid'] for r in manifest['candidates']})!=len(manifest['candidates']):
        raise ValueError('Duplicate candidate')
    # UUIDs and fixture marker bind manifest to a generated dataset, not a copy.
    marker=db.execute('SELECT fixture_identity FROM synthetic_clone_marker').fetchone()[0]
    if manifest.get('fixture_identity')!=marker:raise ValueError('Fixture identity mismatch')
    for r in manifest['candidates']:
        if str(UUID(r['client_order_uuid']))!=r['client_order_uuid']:raise ValueError('UUID format')
    if db.execute("SELECT 1 FROM order_outbox WHERE lease_until>0 OR state!='SYNCED' LIMIT 1").fetchone():
        raise ValueError('Pending work/inflight lease')
    if db.execute("SELECT 1 FROM local_retired_orders WHERE classification!='APPROVED_MANIFEST' LIMIT 1").fetchone():
        raise ValueError('Identity conflict')
    if db.execute("SELECT 1 FROM payment_sessions WHERE json_extract(document,'$.phase')!='SUCCESS' OR json_extract(document,'$.sync_status')!='SYNCED' LIMIT 1").fetchone():
        raise ValueError('Pending payment')
    for (raw,) in db.execute('SELECT document FROM payment_sessions'):
        p=json.loads(raw)
        if p.get('phase')!='SUCCESS' or p.get('sync_status')!='SYNCED' or p.get('payment_status')!='paid':
            raise ValueError('Incomplete payment evidence')
    ensure_relations(db)
    current=db.execute('SELECT session_id FROM cart_current').fetchone()[0]
    for r in manifest['candidates']:
        row=db.execute('SELECT session_id,payload,response,state FROM order_outbox WHERE client_order_uuid=?',(r['client_order_uuid'],)).fetchone()
        if row is None or row[0]!=r['session_id'] or row[3]!='SYNCED':raise ValueError('Candidate identity/state mismatch')
        if row[0]==current or retired_orders.payment_linked(db,r['client_order_uuid'],row[0]):raise ValueError('Protected payment/current')
        if fingerprint(list(row[:3]))!=r['original_record_hash']:raise ValueError('Candidate bytes differ')
        if fingerprint(retired_orders.common_items(json.loads(row[2])['items']))!=r['item_fingerprint']:
            raise ValueError('Item fingerprint differs')
        cart=db.execute('SELECT document FROM carts WHERE session_id=?',(row[0],)).fetchone()
        if not cart or fingerprint(cart[0])!=r['cart_hash']:raise ValueError('Cart changed')
        if json.loads(cart[0]).get('status')!='COMPLETED':raise ValueError('Not historical closed cart')
        note=db.execute('SELECT id FROM ui_notifications WHERE client_order_uuid=?',(r['client_order_uuid'],)).fetchone()
        if not note or note[0]!=r['notification_id']:raise ValueError('Notification changed')
    if protected_fingerprint(db,manifest)!=manifest.get('protected_fingerprint'):
        raise ValueError('Protected records differ')


def protected_fingerprint(db,manifest):
    uids={r['client_order_uuid'] for r in manifest['candidates']}
    sids={r['session_id'] for r in manifest['candidates']}
    return fingerprint(dict(
        carts=sorted(r for r in db.execute('SELECT * FROM carts') if r[0] not in sids),
        outbox=sorted(r for r in db.execute('SELECT * FROM order_outbox') if r[0] not in uids),
        notifications=sorted(r for r in db.execute('SELECT * FROM ui_notifications') if r[1] not in uids),
        current=list(db.execute('SELECT * FROM cart_current')),
        sessions=sorted(db.execute('SELECT * FROM payment_sessions')),
        attempts=sorted(db.execute('SELECT * FROM payment_attempts')),
        sequence=list(db.execute('SELECT * FROM sqlite_sequence'))))


def counts(db):
    return {t:db.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in
            ('carts','order_outbox','ui_notifications','payment_sessions','payment_attempts','local_retired_orders')}


def ensure_relations(db):
    for query in (
        'SELECT 1 FROM order_outbox o LEFT JOIN carts c USING(session_id) WHERE c.session_id IS NULL',
        'SELECT 1 FROM cart_current p LEFT JOIN carts c USING(session_id) WHERE c.session_id IS NULL',
        'SELECT 1 FROM payment_sessions p LEFT JOIN carts c USING(session_id) LEFT JOIN order_outbox o USING(session_id) WHERE c.session_id IS NULL OR o.session_id IS NULL',
        'SELECT 1 FROM payment_attempts a LEFT JOIN payment_sessions p USING(session_id) WHERE p.session_id IS NULL',
        'SELECT 1 FROM ui_notifications n LEFT JOIN order_outbox o USING(client_order_uuid) WHERE o.client_order_uuid IS NULL',
    ):
        if db.execute(query+' LIMIT 1').fetchone():raise ValueError('Orphan relation')


def run(path,manifest,apply=False,failpoint=None):
    db=connect_clone(path)
    try:
        db.execute('BEGIN IMMEDIATE')
        validate(db,manifest)
        before=counts(db)
        if not apply:
            db.execute('ROLLBACK');return dict(mode='DRY_RUN',before=before,candidates=len(manifest['candidates']))
        protected=protected_fingerprint(db,manifest)
        for row in manifest['candidates']:
            retired_orders.record(db,row['client_order_uuid'],classification='APPROVED_MANIFEST',
                source='SYNTHETIC_CLONE_MANIFEST',reason='APPROVED_SYNTHETIC_CLEANUP',
                manifest=manifest['manifest_hash'],item_fingerprint=row['item_fingerprint'],quarantine=False)
            db.execute('DELETE FROM ui_notifications WHERE client_order_uuid=?',(row['client_order_uuid'],))
            db.execute('DELETE FROM order_outbox WHERE client_order_uuid=?',(row['client_order_uuid'],))
            db.execute('DELETE FROM carts WHERE session_id=?',(row['session_id'],))
        if failpoint:failpoint()
        # upsert during retirement increments meta, now publish removal as well.
        db.execute('UPDATE ui_notification_meta SET version=version+1 WHERE singleton=1')
        if protected_fingerprint(db,manifest)!=protected:raise ValueError('Protected data changed')
        if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('Integrity check failed')
        ensure_relations(db)
        after=counts(db);db.execute('COMMIT')
        return dict(mode='APPLIED_SYNTHETIC_ONLY',before=before,after=after,integrity='ok')
    except BaseException:
        if db.in_transaction:db.execute('ROLLBACK')
        raise
    finally:db.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode',choices=['inspect','validate','dry-run','apply'])
    parser.add_argument('--database',required=True,type=Path)
    parser.add_argument('--manifest',type=Path)
    args=parser.parse_args()
    if args.mode=='inspect':
        db=connect_clone(args.database)
        try:print(json.dumps(counts(db)))
        finally:db.close()
    else:
        if not args.manifest:parser.error('--manifest required')
        print(json.dumps(run(args.database,json.loads(args.manifest.read_text()),apply=args.mode=='apply')))


if __name__=='__main__':main()
