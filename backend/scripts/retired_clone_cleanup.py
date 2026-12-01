"""Synthetic test/clone ONLY. No production cleanup mode or HTTP endpoint.

Actual Windows HOLD packages can be inspected/validated but never written with
this tool. A clone marker AND explicit synthetic authorization are required.
"""
import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from sqlalchemy import delete, inspect, select, text
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.models import Order, OrderItem, PaymentAttempt, RetiredOrder, Transaction
from app.services.order_guard import check_order_uuid

CLONE_PREFIX = 'smart_scale_orders_test_retired_'


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def sha(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def signed(value):
    return dict(value, canonical_hash=sha(value))


def timestamp(value):
    # SQLite stores timestamptz as naive; only synthetic SQLite clone fixtures
    # use this adaptation. PostgreSQL must return aware timestamps.
    return value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def order_record(order):
    return signed({
        'backend_order_id': order.id, 'client_order_uuid': str(UUID(order.client_order_uuid)),
        'session_id': order.session_id, 'order_code': order.order_code,
        'display_code': order.display_code, 'status': order.status,
        'payment_status': order.payment_status, 'payment_method': order.payment_method,
        'total_amount_vnd': order.total_amount_vnd,
        'total_weight_g': format(Decimal(order.total_weight_g), '.3f'),
        'created_at': timestamp(order.created_at), 'paid_at': timestamp(order.paid_at) if order.paid_at else None,
        'backend_request_fingerprint': order.request_fingerprint,
        'items': [signed({'item_id': i.id, 'order_id': i.order_id, 'product_id': i.product_id,
                         'weight_g': format(Decimal(i.weight_g), '.3f'),
                         'price_per_kg_snapshot': i.price_per_kg_snapshot,
                         'line_total_vnd': i.line_total_vnd, 'additions_count': i.additions_count})
                  for i in sorted(order.items, key=lambda x: (x.product_id, x.id))],
    })


def common_items(record):
    # IDs identify backend product, not local SQLite line IDs. No float/money recomputation.
    return sha([{k: i[k] for k in ('product_id', 'weight_g', 'price_per_kg_snapshot', 'line_total_vnd', 'additions_count')}
                for i in sorted(record['items'], key=lambda x: x['product_id'])])


def transaction_record(row):
    # Only clone comparison hashes: never export image paths or secret content.
    return {'id': row.id, 'row_hash': sha({c.name: timestamp(v) if isinstance(v := getattr(row, c.name), datetime) else v
                                          for c in Transaction.__table__.columns})}


def load_manifest(path):
    path = Path(path)
    if path.is_dir():
        meta = json.loads((path/'MANIFEST_METADATA.json').read_text('utf-8'))
        for name, expected in meta['files'].items():
            if name not in {'WINDOWS_LEGACY_ORDERS_MANIFEST.json', 'WINDOWS_LEGACY_TRANSACTIONS_MANIFEST.json', 'WINDOWS_PAYMENT_PRESERVE_MANIFEST.json'}:
                raise ValueError('Unexpected manifest filename')
            raw = (path/name).read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected['sha256'] or sha(json.loads(raw)) != expected['canonical_sha256']:
                raise ValueError('Manifest hash mismatch')
        if (sha(meta['manifest_identity_input']) != meta['manifest_identity'] or
            set(meta['files']) != set(meta['manifest_identity_input']['canonical_manifest_hashes']) or
            any(v['canonical_sha256'] != meta['manifest_identity_input']['canonical_manifest_hashes'][k] for k,v in meta['files'].items())):
            raise ValueError('Manifest identity mismatch')
        # This implementation deliberately has NO route to clean actual packages.
        return {'schema_revision': meta['schema_revision'], 'manifest_identity': meta['manifest_identity'],
                'deletion_authorized': False, 'counts': meta['counts'], 'hold_package': True}
    manifest = json.loads(path.read_text('utf-8'))
    validate_manifest(manifest)
    return manifest


def validate_manifest(manifest):
    if manifest.get('hold_package'):
        return
    if manifest.get('schema_revision') != 'retired-clone-synthetic/1':
        raise ValueError('Only synthetic clone manifests supported for mutation')
    if sha({k: v for k, v in manifest.items() if k != 'manifest_identity'}) != manifest['manifest_identity']:
        raise ValueError('Manifest identity mismatch')
    uuids = []
    ids = []
    for row in manifest['orders'] + manifest['protected_orders']:
        if row['canonical_hash'] != sha({k: v for k, v in row.items() if k != 'canonical_hash'}):
            raise ValueError('Record hash mismatch')
        for item in row['items']:
            if item['canonical_hash'] != sha({k: v for k, v in item.items() if k != 'canonical_hash'}):
                raise ValueError('Item hash mismatch')
        uuids.append(str(UUID(row['client_order_uuid'])))
        ids.append(row['backend_order_id'])
    if len(set(uuids)) != len(uuids) or len(set(ids)) != len(ids):
        raise ValueError('Duplicate or overlapping identities')
    if len({t['id'] for t in manifest['transactions']}) != len(manifest['transactions']):
        raise ValueError('Duplicate transaction identity')


def require_clone(db, token):
    bind = db.get_bind()
    dialect = bind.dialect.name
    if dialect == 'postgresql':
        name = db.scalar(text('SELECT current_database()'))
        if not name.startswith(CLONE_PREFIX) or len(name[len(CLONE_PREFIX):]) != 12:
            raise ValueError('Refusing database outside dedicated retired clone namespace')
    elif dialect == 'sqlite':
        name = bind.url.database or ''
        if name != ':memory:':
            allowed = Path(__file__).resolve().parents[1]/'.runtime/replay_guard_clones'
            if not Path(name).resolve().is_relative_to(allowed.resolve()):
                raise ValueError('Refusing SQLite outside dedicated clone directory')
    else:
        raise ValueError('Unsupported clone dialect')
    marker = db.execute(text('SELECT token, origin FROM retired_clone_marker')).one_or_none()
    if marker is None or marker.token != token or marker.origin != 'SYNTHETIC_TEST_ONLY':
        raise ValueError('Missing/mismatched synthetic clone marker')
    # Unknown/new receipt tables mean this tool needs a dependency review first.
    known = {'admins','alembic_version','catalog_state','orders','order_items','products','transactions',
             'payment_attempts','sepay_bank_transactions','retired_orders','retired_clone_marker'}
    if set(inspect(db.connection()).get_table_names()) - known:
        raise ValueError('Unknown tables; payment/receipt dependency audit required')


def require_authorization(manifest):
    validate_manifest(manifest)
    if (manifest.get('deletion_authorized') is not True or
        manifest.get('environment') != 'SYNTHETIC_TEST_ONLY' or
        manifest.get('source_cohort_verified') is not True or manifest.get('hold_package')):
        raise ValueError('HOLD: no synthetic clone deletion authorization')


def validate_database(db, manifest):
    candidates = {o['client_order_uuid']: o for o in manifest['orders']}
    protected = {o['client_order_uuid']: o for o in manifest['protected_orders']}
    live = db.scalars(select(Order).order_by(Order.client_order_uuid).with_for_update()).all()
    if {o.client_order_uuid for o in live} != set(candidates) | set(protected):
        raise ValueError('Unknown/missing Order identity: HOLD')
    for order in live:
        expected = candidates.get(order.client_order_uuid) or protected[order.client_order_uuid]
        if order_record(order) != expected:
            raise ValueError('Order snapshot drift: HOLD')
        if order.client_order_uuid in candidates:
            # Cash receipts currently are cash PaymentAttempts. All attempts, even
            # cancelled/expired, disqualify; ledger rows have restrictive attempt FK.
            linked = db.scalar(select(PaymentAttempt.id).where(PaymentAttempt.order_id == order.id).limit(1))
            if (linked is not None or order.paid_at is not None or order.payment_status != 'unpaid' or
                order.payment_method is not None or order.status != 'recorded'):
                raise ValueError('Payment-era/receipt/payment-linked Order is protected')
    txs = db.scalars(select(Transaction).where(Transaction.id.in_([t['id'] for t in manifest['transactions']])).order_by(Transaction.id)).all()
    if [transaction_record(t) for t in txs] != manifest['transactions']:
        raise ValueError('Legacy transaction snapshot drift: HOLD')


def dry_run(db, manifest, token):
    require_clone(db, token)
    require_authorization(manifest)
    # Same lock order as API. Lock all UUIDs deterministically BEFORE Order rows.
    from app.services.order_guard import lock_order_uuid
    for uuid in sorted(o['client_order_uuid'] for o in manifest['orders'] + manifest['protected_orders']):
        lock_order_uuid(db, uuid)
    validate_database(db, manifest)
    return {'orders': len(manifest['orders']), 'order_items': sum(len(o['items']) for o in manifest['orders']),
            'transactions': len(manifest['transactions']), 'payment_attempts': 0, 'sepay_bank_transactions': 0}


def retire_on_clone(db, manifest, token):
    counts = dry_run(db, manifest, token)
    for row in sorted(manifest['orders'], key=lambda x: x['client_order_uuid']):
        order = check_order_uuid(db, row['client_order_uuid'])
        if order is None:
            raise ValueError('Missing live candidate')
        db.add(RetiredOrder(client_order_uuid=order.client_order_uuid,
                           request_fingerprint=order.request_fingerprint, request_fingerprint_version='backend-order-request/1',
                           common_item_fingerprint=common_items(row), common_item_fingerprint_version='common-order-items/1',
                           original_order_id=order.id, original_order_code=order.order_code,
                           manifest_identity=manifest['manifest_identity'], original_record_hash=row['canonical_hash'],
                           retired_at=datetime.now(timezone.utc), reason='SYNTHETIC_CLONE_CLEANUP'))
    db.flush()
    db.info['retired_clone_transaction'] = db.get_transaction()
    db.info['retired_clone_manifest'] = manifest['manifest_identity']
    # No commit: caller must delete in this SAME transaction or rollback. A
    # persisted live+tombstone pair is never an accepted intermediate state.
    return counts


def delete_on_clone(db, manifest, token):
    require_clone(db, token)
    require_authorization(manifest)
    if (db.info.get('retired_clone_transaction') is not db.get_transaction() or
        db.info.get('retired_clone_manifest') != manifest['manifest_identity']):
        raise ValueError('Retirement and deletion must share the same transaction')
    ids = []
    for row in manifest['orders']:
        retired = db.get(RetiredOrder, row['client_order_uuid'])
        if retired is None or retired.manifest_identity != manifest['manifest_identity'] or retired.original_record_hash != row['canonical_hash']:
            raise ValueError('Atomic retirement evidence missing')
        live = db.get(Order, row['backend_order_id'], populate_existing=True)
        if live is None or order_record(live) != row:
            raise ValueError('Candidate changed between retire/delete')
        if db.scalar(select(PaymentAttempt.id).where(PaymentAttempt.order_id == live.id).limit(1)) is not None:
            raise ValueError('Payment attempt appeared before delete')
        ids.append(row['backend_order_id'])
    db.execute(delete(OrderItem).where(OrderItem.order_id.in_(ids)))
    db.execute(delete(Order).where(Order.id.in_(ids)))
    db.execute(delete(Transaction).where(Transaction.id.in_([t['id'] for t in manifest['transactions']])))
    db.flush()


def cleanup_on_clone(db, manifest, token, *, inject_failure=False):
    counts = retire_on_clone(db, manifest, token)
    if inject_failure:
        raise RuntimeError('Injected rollback after retirement, before deletion')
    delete_on_clone(db, manifest, token)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('step', choices=['inspect','validate','dry-run','apply'])
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--clone-name')
    parser.add_argument('--clone-token')
    args = parser.parse_args()
    manifest = load_manifest(args.manifest)
    if args.step in ('inspect','validate'):
        print(json.dumps({'identity':manifest['manifest_identity'], 'deletion_authorized':manifest['deletion_authorized'],
                          'hold':manifest.get('hold_package', False)}))
        return
    require_authorization(manifest)  # Reject real HOLD packages before any DB connection.
    if not args.clone_name or not args.clone_name.startswith(CLONE_PREFIX) or not args.clone_token:
        raise ValueError('Explicit dedicated clone name and token required')
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url
    from app.core.config import get_settings
    source = make_url(get_settings().database_url)
    if source.get_backend_name() != 'postgresql' or source.database == args.clone_name:
        raise ValueError('Refusing configured operating database')
    engine = create_engine(source.set(database=args.clone_name), hide_parameters=True)
    try:
        with Session(engine) as db:
            try:
                result = dry_run(db,manifest,args.clone_token) if args.step=='dry-run' else cleanup_on_clone(db,manifest,args.clone_token)
                if args.step=='apply': db.commit()
                else: db.rollback()
                print(json.dumps(result))
            except Exception:
                db.rollback()
                raise
    finally: engine.dispose()


if __name__=='__main__':
    try: main()
    except Exception as exc:
        print('Clone tool refused/failed: '+type(exc).__name__+'; sensitive details withheld',file=sys.stderr)
        sys.exit(1)
