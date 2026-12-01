"""Backup/restore checks on temporary SQLite only; no application or hardware."""
import importlib.util
import json
from pathlib import Path
import sqlite3

import pytest

spec = importlib.util.spec_from_file_location('release_checkpoint',
    Path(__file__).resolve().parents[1] / 'tools/stable_release_checkpoint.py')
checkpoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checkpoint)


def test_backup_includes_committed_wal_without_touching_source(tmp_path, monkeypatch):
    path = tmp_path / 'live.sqlite3'
    writer = sqlite3.connect(path)
    writer.execute('PRAGMA journal_mode=WAL')
    writer.executescript('''
        CREATE TABLE carts(session_id TEXT PRIMARY KEY,document TEXT);
        CREATE TABLE cart_current(singleton INTEGER,session_id TEXT);
        CREATE TABLE order_outbox(client_order_uuid TEXT,session_id TEXT,state TEXT,lease_until REAL,lease_token TEXT);
        CREATE TABLE payment_sessions(session_id TEXT,document TEXT,lease_until REAL,lease_token TEXT);
        CREATE TABLE payment_attempts(request_id TEXT,session_id TEXT);
        CREATE TABLE ui_notifications(client_order_uuid TEXT);
        CREATE TABLE local_retired_orders(client_order_uuid TEXT PRIMARY KEY);
        INSERT INTO carts VALUES('active','{"status":"ACTIVE","item_count":0,"total_amount":0}');
        INSERT INTO cart_current VALUES(1,'active');
        INSERT INTO local_retired_orders VALUES('retired-identity-must-survive');
    ''')
    writer.execute("UPDATE carts SET document=json_set(document,'$.total_amount',12345)")
    writer.commit()
    wal = Path(str(path) + '-wal')
    before = (checkpoint.sha(path), checkpoint.sha(wal))
    monkeypatch.setattr(checkpoint, 'DB', path)
    monkeypatch.setattr(checkpoint, 'environment', lambda: {'test_only': True})
    output = tmp_path / 'private'
    checkpoint.snapshot(output)
    assert (checkpoint.sha(path), checkpoint.sha(wal)) == before
    report = json.loads((output / 'database-verification.json').read_text())
    assert report['restore_match'] and report['inventory']['current_cart']['total_amount'] == 12345
    with checkpoint.connect_ro(output / 'restore-verification.sqlite3') as restored:
        assert restored.execute('SELECT * FROM local_retired_orders').fetchall() == [('retired-identity-must-survive',)]
    assert output.stat().st_mode & 0o777 == 0o700
    assert (output / 'production-backup.sqlite3').stat().st_mode & 0o777 == 0o600
    writer.close()


def test_source_archive_verified_and_secret_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(checkpoint, 'ROOT', tmp_path)
    (tmp_path / 'main.py').write_text('print("fixture")\n')
    files = tmp_path / 'list.json'
    files.write_text(json.dumps(['main.py']))
    output = tmp_path / 'private'
    output.mkdir()
    checkpoint.archive(output, files)
    manifest = json.loads((output / 'source-manifest.json').read_text())
    assert manifest['files'] == {'main.py': checkpoint.sha(tmp_path / 'main.py')}
    (tmp_path / '.env').write_text('SAMPLE_SECRET=fixture-only')
    files.write_text(json.dumps(['.env']))
    refused = tmp_path / 'refused'
    refused.mkdir()
    with pytest.raises(AssertionError):
        checkpoint.archive(refused, files)
