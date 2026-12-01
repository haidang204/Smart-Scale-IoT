"""Guarded local Windows preflight, full backup/restore proof and 0008 migration.

Prints only sanitized status/count/hash metadata. No credentials or row data.
Backup files contain private business data and must stay outside version control.
"""
import argparse
from collections import Counter
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

from dotenv.parser import parse_stream
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from app.core.config import get_settings

ROOT = Path(__file__).resolve().parents[2]
EXPECTED_BEFORE = "0007_catalog_revision"
EXPECTED_AFTER = "0008_sepay_payments"
ENV_KEYS = ("SEPAY_ENABLED", "SEPAY_BANK", "SEPAY_ACCOUNT_NUMBER", "SEPAY_WEBHOOK_API_KEY", "SEPAY_PAYMENT_TIMEOUT_SECONDS")


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def settings_check():
    with (ROOT / "backend/.env").open(encoding="utf-8-sig") as stream:
        bindings = list(parse_stream(stream))
    if any(binding.error for binding in bindings):
        raise RuntimeError("Environment file syntax error; values withheld")
    counts = Counter(binding.key.upper() for binding in bindings if binding.key)
    duplicate_names = sorted(key for key, count in counts.items() if count > 1)
    if duplicate_names:
        raise RuntimeError("Duplicate environment variable names: " + ", ".join(duplicate_names))
    values = {binding.key.upper(): binding.value for binding in bindings if binding.key}
    settings = get_settings()
    checks = {
        "required_keys_present_in_file": all(key in values for key in ENV_KEYS),
        "sepay_enabled_true": settings.sepay_enabled is True,
        "bank_vietinbank": settings.sepay_bank == "VietinBank",
        "account_configured": bool(re.fullmatch(r"[0-9]+", settings.sepay_account_number)),
        "webhook_key_configured": bool(settings.sepay_webhook_api_key.strip()),
        "timeout_300": settings.sepay_payment_timeout_seconds == 300,
        "device_key_configured": bool(settings.device_api_key.strip()),
        "jwt_secret_configured": bool(settings.jwt_secret_key.strip()),
        "no_duplicate_keys": True,
    }
    process_env = {key.upper(): value for key, value in os.environ.items()}
    checks["no_process_environment_conflict"] = all(
        key not in process_env or process_env[key] == values.get(key)
        for key in (*ENV_KEYS, "DATABASE_URL", "DEVICE_API_KEY", "JWT_SECRET_KEY")
    )
    print(json.dumps({"environment_checks": checks}, ensure_ascii=False), flush=True)
    if not all(checks.values()):
        raise RuntimeError("Environment validation failed; no environment values changed")
    return settings, checks


def connect_engine(url):
    return create_engine(url, connect_args={"connect_timeout": 5}, pool_pre_ping=True)


def snapshot(engine, columns=None, connection_override=None):
    result = {"tables": {}, "sequences": {}}
    with (nullcontext(connection_override) if connection_override is not None else engine.connect()) as connection:
        if connection_override is None:
            connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        inspector = inspect(connection)
        names = sorted(columns) if columns else sorted(inspector.get_table_names(schema="public"))
        quote = connection.dialect.identifier_preparer.quote
        for name in names:
            fields = columns[name] if columns else [column["name"] for column in inspector.get_columns(name, schema="public")]
            pk = inspector.get_pk_constraint(name, schema="public")["constrained_columns"]
            assert pk, "Every backed-up table must have an ordering key"
            selected = ",".join(quote(field) for field in fields)
            ordering = ",".join(quote(field) for field in pk)
            query = f"SELECT row_to_json(r)::text FROM (SELECT {selected} FROM public.{quote(name)} ORDER BY {ordering}) r"
            digest = hashlib.sha256()
            count = 0
            for row in connection.execute(text(query)):
                digest.update(json.dumps(json.loads(row[0]), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())
                digest.update(b"\n")
                count += 1
            result["tables"][name] = {"columns": fields, "count": count, "sha256": digest.hexdigest()}
        for schema, sequence in connection.execute(text("SELECT schemaname,sequencename FROM pg_sequences WHERE schemaname='public' ORDER BY sequencename")):
            value, called = connection.execute(text(f"SELECT last_value,is_called FROM {quote(schema)}.{quote(sequence)}")).one()
            result["sequences"][sequence] = {"last_value": value, "is_called": called}
        result["revision"] = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        result["foreign_keys_validated"] = connection.execute(text("SELECT count(*) FROM pg_constraint WHERE contype='f' AND connamespace='public'::regnamespace AND NOT convalidated")).scalar_one() == 0
        result["business_totals"] = dict(connection.execute(text("""SELECT
            (SELECT coalesce(sum(total_amount_vnd),0) FROM orders) AS order_value_vnd,
            (SELECT coalesce(sum(total_amount_vnd),0) FROM orders WHERE status='confirmed' AND payment_status='paid') AS paid_revenue_vnd,
            (SELECT coalesce(sum(line_total_vnd),0) FROM order_items) AS item_value_vnd,
            (SELECT coalesce(sum(total_price),0) FROM transactions) AS legacy_value_vnd,
            (SELECT revision FROM catalog_state WHERE id=1) AS catalog_revision""")).mappings().one())
        result["business_totals"] = {key: int(value) for key, value in result["business_totals"].items()}
    return result


def target():
    settings, checks = settings_check()
    url = make_url(settings.database_url)
    if url.get_backend_name() != "postgresql" or not url.database or "_test_" in url.database:
        raise RuntimeError("Configured database is not the expected operating PostgreSQL database")
    engine = connect_engine(url)
    return settings, url, engine, checks


def pg_tools(engine):
    with engine.connect() as connection:
        major = int(connection.execute(text("SHOW server_version_num")).scalar_one()) // 10000
    bin_dir = Path(f"C:/Program Files/PostgreSQL/{major}/bin")
    tools = {tool: bin_dir / f"{tool}.exe" for tool in ("pg_dump", "pg_restore")}
    if not all(path.is_file() for path in tools.values()):
        raise RuntimeError("Matching PostgreSQL backup/restore binaries unavailable")
    return tools, major


def pg_env(url):
    return {**os.environ, "PGHOST": url.host or "localhost", "PGPORT": str(url.port or 5432),
            "PGUSER": url.username or "postgres", "PGPASSWORD": url.password or "", "PGCONNECT_TIMEOUT": "5"}


def preflight():
    _, url, engine, checks = target()
    tools, major = pg_tools(engine)
    before = snapshot(engine)
    with engine.connect() as connection:
        sessions = connection.execute(text("SELECT state,application_name,count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() GROUP BY state,application_name")).all()
    print(json.dumps({"database_name": url.database, "postgresql_major": major, "revision": before["revision"],
                      "record_counts": {table: data["count"] for table, data in before["tables"].items()},
                      "other_database_sessions": [{"state": s, "application": a, "count": n} for s, a, n in sessions],
                      "backup_tools_found": True}, ensure_ascii=False), flush=True)
    engine.dispose()


def backup():
    _, url, engine, checks = target()
    tools, major = pg_tools(engine)
    before = snapshot(engine)
    if before["revision"] != EXPECTED_BEFORE:
        raise RuntimeError("Unexpected operating revision; refusing backup/migration workflow")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = ROOT / "backups" / ("sepay_pre_0008_" + stamp + "_" + uuid4().hex[:6])
    directory.mkdir(parents=True, exist_ok=False)
    dump = directory / "operating_full.dump"
    command = subprocess.run([str(tools["pg_dump"]), "--format=custom", "--no-password", "--file", str(dump), "--dbname", url.database], env=pg_env(url), capture_output=True, timeout=180)
    if command.returncode or not dump.is_file() or dump.stat().st_size == 0:
        raise RuntimeError("pg_dump failed; output withheld to protect credentials; no migration")
    current = snapshot(engine)
    if current != before:
        raise RuntimeError("Operating data changed during backup; stop writers and repeat backup, no migration")
    name = "smart_scale_restore_test_" + uuid4().hex[:12]
    assert name != url.database and re.fullmatch(r"smart_scale_restore_test_[0-9a-f]{12}", name)
    maintenance = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with maintenance.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    maintenance.dispose()
    restored = subprocess.run([str(tools["pg_restore"]), "--exit-on-error", "--single-transaction", "--no-owner", "--no-privileges", "--no-password", "--dbname", name, str(dump)], env=pg_env(url), capture_output=True, timeout=180)
    if restored.returncode:
        raise RuntimeError("Restore failed in separate test database; no migration")
    restored_engine = connect_engine(url.set(database=name))
    restored_snapshot = snapshot(restored_engine)
    restored_engine.dispose()
    if restored_snapshot != before:
        raise RuntimeError("Restore row hashes/counts/sequences do not match backup baseline; no migration")
    manifest = {"environment_checks": checks, "operating_database_name": url.database, "postgresql_major": major,
                "created_at_utc": stamp, "backup_file": str(dump), "backup_bytes": dump.stat().st_size,
                "backup_sha256": hashlib.sha256(dump.read_bytes()).hexdigest(), "restore_database": name,
                "restore_verified": True, "before": before}
    manifest_file = directory / "verification.json"
    save(manifest_file, manifest)
    print(json.dumps({"backup_file": str(dump), "backup_bytes": dump.stat().st_size, "manifest": str(manifest_file),
                      "restore_database": name, "restore_verified": True, "revision": before["revision"],
                      "counts": {table: data["count"] for table, data in before["tables"].items()}}, ensure_ascii=False), flush=True)
    engine.dispose()


def migrate(manifest_path):
    _, url, engine, _ = target()
    manifest_file = Path(manifest_path).resolve()
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if not manifest["restore_verified"] or manifest["operating_database_name"] != url.database:
        raise RuntimeError("Verified backup target mismatch; migration refused")
    dump = Path(manifest["backup_file"])
    if hashlib.sha256(dump.read_bytes()).hexdigest() != manifest["backup_sha256"]:
        raise RuntimeError("Backup checksum mismatch; migration refused")
    before = snapshot(engine)
    if before != manifest["before"]:
        raise RuntimeError("Operating baseline changed since verified backup; migration refused")
    with engine.connect() as connection:
        others = connection.execute(text("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend'")).scalar_one()
    if others:
        raise RuntimeError("Other client sessions still connected; stop writers/close DB clients before migration")
    # Application writers are stopped externally. Hold locks across precheck and DDL
    # on the SAME connection so no background writer can interleave with migration.
    from alembic import command
    from alembic.config import Config
    config = Config(str(ROOT / "backend/alembic.ini"))
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL lock_timeout='10s'"))
        tables = ",".join('public."' + table + '"' for table in before["tables"] if table != "alembic_version")
        connection.execute(text("LOCK TABLE " + tables + " IN ACCESS EXCLUSIVE MODE"))
        if snapshot(engine, connection_override=connection) != before:
            raise RuntimeError("Operating baseline changed before migration locks; migration refused")
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
    config.attributes.pop("connection", None)
    command.check(config)
    columns = {table: data["columns"] for table, data in before["tables"].items() if table != "alembic_version"}
    after = snapshot(engine, columns)
    preserved = all(after["tables"][table] == before["tables"][table] for table in columns)
    preserved = preserved and all(after["sequences"].get(name) == value for name, value in before["sequences"].items())
    preserved = preserved and after["business_totals"] == before["business_totals"] and after["foreign_keys_validated"]
    with engine.connect() as connection:
        empty_payments = all(connection.execute(text(f'SELECT count(*) FROM "{table}"')).scalar_one() == 0 for table in ("payment_attempts", "sepay_bank_transactions"))
        methods_unknown = connection.execute(text("SELECT count(*) FROM orders WHERE payment_method IS NOT NULL")).scalar_one() == 0
    if after["revision"] != EXPECTED_AFTER or not preserved or not empty_payments or not methods_unknown:
        raise RuntimeError("Post-migration verification failed; stop services and inspect verified backup")
    manifest.update(after=after, migration_complete=True, business_data_preserved=True, payment_tables_empty=True, legacy_methods_unknown=True, alembic_check_passed=True)
    save(manifest_file, manifest)
    print(json.dumps({"revision_before": before["revision"], "revision_after": after["revision"], "alembic_check": "PASS",
                      "business_data_preserved": preserved, "payment_tables_empty": empty_payments, "legacy_methods_unknown": methods_unknown}, ensure_ascii=False), flush=True)
    engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["preflight", "backup", "migrate"])
    parser.add_argument("--manifest")
    args = parser.parse_args()
    try:
        if args.phase == "preflight":
            preflight()
        elif args.phase == "backup":
            backup()
        elif not args.manifest:
            parser.error("migrate requires --manifest from a verified backup")
        else:
            migrate(args.manifest)
    except Exception as exc:
        # Never print third-party exceptions: they may embed DSNs or row values.
        safe = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__ + "; sensitive details withheld"
        print("STOP: " + safe, file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
