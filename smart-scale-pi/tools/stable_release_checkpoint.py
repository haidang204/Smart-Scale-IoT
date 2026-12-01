"""Release backup only: read-only SQLite source, isolated restore, safe source archive.

Does not import application services, open hardware, use the network or stop processes.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / 'data/carts.sqlite3'


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def save(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as output:
        json.dump(value, output, ensure_ascii=False, indent=2)
        output.write('\n')


def connect_ro(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True,
                         isolation_level=None, timeout=3)
    db.execute('PRAGMA query_only=ON')
    return closing(db)


def logical(db):
    schema = list(db.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name'))
    tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return dict(schema=fingerprint(schema), tables={name: fingerprint(sorted(
        list(db.execute('SELECT * FROM "' + name.replace('"', '""') + '"')), key=repr)) for name in tables})


def check(db):
    assert db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'Integrity failure'
    assert not db.execute('PRAGMA foreign_key_check').fetchall(), 'Foreign key failure'
    for query in (
        'SELECT 1 FROM order_outbox o LEFT JOIN carts c USING(session_id) WHERE c.session_id IS NULL',
        'SELECT 1 FROM cart_current p LEFT JOIN carts c USING(session_id) WHERE c.session_id IS NULL',
        'SELECT 1 FROM payment_sessions p LEFT JOIN carts c USING(session_id) LEFT JOIN order_outbox o USING(session_id) WHERE c.session_id IS NULL OR o.session_id IS NULL',
        'SELECT 1 FROM payment_attempts a LEFT JOIN payment_sessions p USING(session_id) WHERE p.session_id IS NULL',
        'SELECT 1 FROM ui_notifications n LEFT JOIN order_outbox o USING(client_order_uuid) WHERE o.client_order_uuid IS NULL',
    ):
        assert db.execute(query + ' LIMIT 1').fetchone() is None, 'Orphan relation'


def copy_database(source, destination):
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(destination)) as output:
        source.backup(output, pages=64, sleep=0.01)


def inventory(db):
    tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    counts = {name: db.execute('SELECT count(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0] for name in tables}
    current = db.execute('SELECT document FROM carts JOIN cart_current USING(session_id)').fetchone()
    cart = json.loads(current[0]) if current else {}
    return dict(counts=counts, current_cart={k: cart.get(k) for k in
        ('status', 'pricing_policy', 'revision', 'item_count', 'total_amount', 'sync_status')},
        cart_states=list(db.execute("SELECT json_extract(document,'$.status'),count(*) FROM carts GROUP BY 1")),
        outbox_states=list(db.execute('SELECT state,count(*) FROM order_outbox GROUP BY state')),
        outbox_lease_rows=db.execute('SELECT count(*) FROM order_outbox WHERE lease_until!=0 OR lease_token IS NOT NULL').fetchone()[0],
        payment_states=list(db.execute("SELECT json_extract(document,'$.phase'),json_extract(document,'$.payment_status'),count(*) FROM payment_sessions GROUP BY 1,2")),
        payment_lease_rows=db.execute('SELECT count(*) FROM payment_sessions WHERE lease_until!=0 OR lease_token IS NOT NULL').fetchone()[0],
        paid_vnd=db.execute("SELECT sum(json_extract(document,'$.total_amount_vnd')) FROM payment_sessions WHERE json_extract(document,'$.payment_status')='paid'").fetchone()[0])


def environment():
    packages = sorted({(d.metadata['Name'], d.version) for d in importlib.metadata.distributions() if d.metadata['Name']})
    ai_env = Path('/home/pi/fruit_cam_test/.venv')
    ai_packages = sorted({(d.metadata['Name'], d.version) for site in ai_env.glob('lib/python*/site-packages')
        for d in importlib.metadata.distributions(path=[str(site)]) if d.metadata['Name']})
    result = dict(python=sys.version, executable=sys.executable, sqlite=sqlite3.sqlite_version,
        platform=platform.platform(), machine=platform.machine(), packages=packages,
        main_venv_config=(ROOT/'.venv/pyvenv.cfg').read_text(),
        ai_interpreter=str(ai_env/'bin/python'), ai_interpreter_visible=(ai_env/'bin/python').exists(),
        ai_venv_config=(ai_env/'pyvenv.cfg').read_text() if (ai_env/'pyvenv.cfg').exists() else None,
        ai_direct_site_packages=ai_packages,
        ai_environment_limit='Separate AI environment must be captured on host if not visible here; no inference was run')
    try:
        p = subprocess.run(['dpkg-query', '-W', '-f=${binary:Package}\t${Version}\n'], capture_output=True, text=True, check=True)
        result['system_packages'] = [line.split('\t', 1) for line in p.stdout.splitlines()]
    except (OSError, subprocess.CalledProcessError):
        result['system_packages'] = None
    return result


def snapshot(directory):
    directory = Path(directory).absolute()
    directory.mkdir(mode=0o700, parents=False, exist_ok=False)
    started = datetime.now(timezone.utc).isoformat()
    # Pin one read transaction: source fingerprints and Backup API see the same state,
    # including committed WAL. Later legitimate app writes are not called "drift".
    with connect_ro(DB) as source:
        source.execute('BEGIN')
        check(source)
        before = logical(source)
        summary = inventory(source)
        copy_database(source, directory/'production-backup.sqlite3')
        assert logical(source) == before
        source.execute('ROLLBACK')
    with connect_ro(directory/'production-backup.sqlite3') as backup:
        check(backup)
        assert logical(backup) == before
        copy_database(backup, directory/'restore-verification.sqlite3')
        cursor = backup.execute('SELECT * FROM local_retired_orders ORDER BY client_order_uuid')
        columns = [c[0] for c in cursor.description]
        ledger = dict(schema='pi-retirement-evidence/1', rows=[dict(zip(columns, r)) for r in cursor])
    with connect_ro(directory/'restore-verification.sqlite3') as restored:
        check(restored)
        assert logical(restored) == before
        assert inventory(restored) == summary
    save(directory/'retirement-evidence.json', ledger)
    report = dict(schema='smart-scale-stable-db-backup/1', started_at_utc=started,
        completed_at_utc=datetime.now(timezone.utc).isoformat(), source=str(DB),
        method='SQLite Backup API; read-only source in pinned read transaction',
        integrity='PASS', foreign_keys='PASS', restore_match=True, logical=before,
        full_logical_fingerprint=fingerprint(before), inventory=summary,
        files={p.name:sha(p) for p in directory.iterdir() if p.is_file()},
        source_writes_performed=False, live_writes_after_snapshot_not_compared=True)
    save(directory/'database-verification.json', report)
    save(directory/'environment.json', environment())
    print(json.dumps(dict(directory=str(directory), inventory=summary, restore_match=True), ensure_ascii=False))


def archive(directory, list_file):
    directory = Path(directory).absolute()
    names = json.loads(Path(list_file).read_text())
    excluded = {'RELEASE_MANIFEST.json', 'SHA256SUMS'}
    names = [n for n in names if Path(n).name not in excluded]
    hashes = {}
    output = directory/'smart-scale-v2.0.0-stable-source.tar.gz'
    assert not output.exists()
    with tarfile.open(output, 'x:gz') as tar:
        for name in names:
            p = ROOT/name
            assert not Path(name).is_absolute() and '..' not in Path(name).parts
            assert p.is_file() and not any(x.is_symlink() for x in (p,*p.parents))
            assert not any(x in ('data','backups','.git','.venv','private','__pycache__','learned_samples','calibration','cache') for x in Path(name).parts)
            assert p.name == '.env.example' or not p.name.startswith('.env')
            hashes[name] = sha(p)
            tar.add(p, arcname=name, recursive=False)
    os.chmod(output,0o600)
    with tarfile.open(output,'r:gz') as tar:
        assert set(tar.getnames()) == set(hashes)
        for member in tar:
            assert member.isfile()
            assert hashlib.sha256(tar.extractfile(member).read()).hexdigest() == hashes[member.name]
            assert sha(ROOT/member.name) == hashes[member.name], 'Source changed during archive'
    save(directory/'source-manifest.json', dict(archive=output.name,sha256=sha(output),files=hashes))
    manifest = {p.name:sha(p) for p in directory.iterdir() if p.is_file() and p.name!='SHA256SUMS'}
    fd=os.open(directory/'SHA256SUMS',os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w') as f:
        f.write(''.join(h+'  '+name+'\n' for name,h in sorted(manifest.items())))
    print(json.dumps(dict(archive=str(output),sha256=sha(output),files=len(hashes))))


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode',choices=['snapshot','archive'])
    parser.add_argument('--directory',required=True)
    parser.add_argument('--file-list')
    args=parser.parse_args()
    if args.mode=='snapshot': snapshot(args.directory)
    else:
        if not args.file_list:parser.error('archive requires --file-list')
        archive(args.directory,args.file_list)
