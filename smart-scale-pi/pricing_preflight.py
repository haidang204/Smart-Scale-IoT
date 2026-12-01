"""Pricing preflight / explicit ACTIVE conversion on an approved DB COPY only.

Never instantiated by the kiosk. No network, no credentials and no bank data output.
"""
import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3

from cart_service import DEFAULT_DB, totals, CartError
from money import POLICY


def _tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def fingerprint(db):
    parts = []
    for table in ('carts', 'cart_current', 'order_outbox', 'payment_sessions', 'payment_attempts',
                  'ui_notifications', 'ui_notification_meta'):
        if table in _tables(db):
            parts.append((table, sorted(db.execute('SELECT * FROM '+table).fetchall(), key=repr)))
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def converted_active(document):
    if (document.get('status') != 'ACTIVE' or document.get('payment_status') != 'UNPAID'
            or document.get('client_order_uuid') or document.get('order_id')
            or document.get('checkout_total_amount') is not None):
        raise CartError('Only an unlocked, unpaid ACTIVE cart can be converted')
    if document.get('pricing_policy') == POLICY:
        return deepcopy(document)
    if document.get('pricing_policy') is not None:
        raise CartError('Unknown pricing policy; manual review required')
    result = totals(deepcopy(document))
    result['pricing_policy'] = POLICY
    result['pricing_conversion'] = dict(from_policy='LEGACY_HALF_UP',
        previous_revision=document['revision'], previous_total_amount=document['total_amount'],
        previous_line_totals=[i['total_price'] for i in document['items']])
    result['revision'] += 1  # Invalidate any existing browser/action context.
    return result


def inspect_connection(db):
    counts = dict(ACTIVE=0, PAYMENT=0, COMPLETED=0, CANCELLED=0)
    entries = []
    for index, (raw,) in enumerate(db.execute('SELECT document FROM carts ORDER BY session_id')):
        cart = json.loads(raw)
        counts[cart['status']] = counts.get(cart['status'], 0) + 1
        candidate = totals(deepcopy(cart))
        before = [i['total_price'] for i in cart['items']]
        after = [i['total_price'] for i in candidate['items']]
        entry = dict(row=index+1, status=cart['status'], policy=cart.get('pricing_policy', 'LEGACY'),
                     stored_total=cart['total_amount'], half_even_total=candidate['total_amount'],
                     differs=before != after or cart['total_amount'] != candidate['total_amount'],
                     locked=cart['status'] != 'ACTIVE', convertible=False)
        if cart['status'] == 'ACTIVE' and cart.get('pricing_policy') != POLICY:
            try:
                converted_active(cart)
                linked = any(db.execute('SELECT 1 FROM '+t+' WHERE session_id=?',
                    (cart['session_id'],)).fetchone() for t in ('order_outbox','payment_sessions') if t in _tables(db))
                entry['convertible'] = not linked
            except CartError:
                pass
        entries.append(entry)
    return dict(fingerprint=fingerprint(db), counts=counts, documents=entries,
                differing_documents=sum(e['differs'] for e in entries),
                locked_snapshots=sum(e['locked'] for e in entries),
                pending_payment_sessions=db.execute("SELECT count(*) FROM payment_sessions WHERE json_extract(document,'$.phase') NOT IN ('SUCCESS','TERMINAL')").fetchone()[0]
                    if 'payment_sessions' in _tables(db) else 0,
                pending_recovery='Preserve payload/request/amount; verify with mock before deployment')


def convert_active_copy(db, expected_fingerprint):
    db.execute('BEGIN IMMEDIATE')
    try:
        report = inspect_connection(db)
        if report['fingerprint'] != expected_fingerprint:
            raise CartError('Copy changed since preflight; inspect again')
        changes = []
        for raw, in db.execute('SELECT document FROM carts').fetchall():
            cart = json.loads(raw)
            if cart['status'] != 'ACTIVE' or cart.get('pricing_policy') == POLICY:
                continue
            if any(db.execute('SELECT 1 FROM '+t+' WHERE session_id=?', (cart['session_id'],)).fetchone()
                   for t in ('order_outbox','payment_sessions') if t in _tables(db)):
                raise CartError('ACTIVE cart has order/payment linkage; manual review required')
            candidate = converted_active(cart)
            db.execute('UPDATE carts SET document=? WHERE session_id=?',
                       (json.dumps(candidate, ensure_ascii=False), cart['session_id']))
            changes.append(dict(before=cart['total_amount'], after=candidate['total_amount'],
                                revision_before=cart['revision'], revision_after=candidate['revision']))
        db.execute('COMMIT')
        return dict(changes=changes, after=inspect_connection(db))
    except Exception:
        db.execute('ROLLBACK')
        raise


def copy_path(value):
    path = Path(value).resolve(strict=True)
    production = DEFAULT_DB.resolve()
    if path == production or (production.exists() and path.samefile(production)):
        raise ValueError('Refusing the operational database; provide an approved standalone copy')
    if not path.is_file():
        raise ValueError('Expected a standalone database copy')
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database-copy', required=True, help='Approved standalone SQLite backup, never production')
    parser.add_argument('--convert-active', action='store_true')
    parser.add_argument('--expected-fingerprint')
    args = parser.parse_args()
    if args.convert_active and not args.expected_fingerprint:
        parser.error('--convert-active requires --expected-fingerprint from a reviewed preflight report')
    path = copy_path(args.database_copy)
    mode = 'rw' if args.convert_active else 'ro'
    with sqlite3.connect(path.as_uri()+'?mode='+mode, uri=True, isolation_level=None) as db:
        if args.convert_active:
            result = convert_active_copy(db, args.expected_fingerprint)
        else:
            db.execute('BEGIN')
            result = inspect_connection(db)
            db.execute('ROLLBACK')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
