"""Sanitized startup probe: enforced read-only PostgreSQL, no application writers."""
import importlib.util
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
EXPECTED_REVISION = "0009_retired_orders"


def probe(identity_only=False):
    result = {"interpreter_ready": False, "python_executable": sys.executable,
              "base_executable": getattr(sys, "_base_executable", sys.executable),
              "database_ready": False, "revision": None, "code": "DEPENDENCY_UNAVAILABLE"}
    if not all(importlib.util.find_spec(name) for name in ("uvicorn", "sqlalchemy", "psycopg", "pydantic_settings")):
        return result
    result["interpreter_ready"] = True
    if identity_only:
        result["code"] = "IDENTITY_ONLY"
        return result
    engine = None
    try:
        from sqlalchemy import create_engine, text
        from sqlalchemy.engine import make_url
        from app.core.config import get_settings

        url = make_url(get_settings().database_url)
        if url.get_backend_name() != "postgresql":
            result["code"] = "POSTGRESQL_REQUIRED"
            return result
        engine = create_engine(url, hide_parameters=True, connect_args={
            "connect_timeout": 3,
            "options": "-c default_transaction_read_only=on -c statement_timeout=3000 -c lock_timeout=3000",
        })
        with engine.connect() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            if connection.scalar(text("SHOW transaction_read_only")) != "on":
                result["code"] = "READ_ONLY_REQUIRED"
                return result
            revisions = list(connection.execute(text("SELECT version_num FROM alembic_version")).scalars())
            if revisions != [EXPECTED_REVISION]:
                result["code"] = "MIGRATION_INCOMPATIBLE"
                return result
            for table in ("orders", "order_items", "products", "payment_attempts", "sepay_bank_transactions", "retired_orders"):
                if connection.scalar(text("SELECT to_regclass(:name)"), {"name": "public." + table}) is None:
                    result["code"] = "SCHEMA_INCOMPLETE"
                    return result
            connection.rollback()
        result.update(database_ready=True, revision=EXPECTED_REVISION, code="READY")
    except Exception:
        result["code"] = "DATABASE_OR_CONFIGURATION_UNAVAILABLE"
    finally:
        if engine is not None:
            try:
                engine.dispose()
            except Exception:
                result.update(database_ready=False, code="DATABASE_OR_CONFIGURATION_UNAVAILABLE")
    return result


if __name__ == "__main__":
    outcome = probe(identity_only="--identity-only" in sys.argv)
    print(json.dumps(outcome))
    raise SystemExit(0 if outcome["code"] in {"READY", "IDENTITY_ONLY"} else 1)
