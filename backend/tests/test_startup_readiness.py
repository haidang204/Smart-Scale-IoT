"""Startup-only mocks. No connection to PostgreSQL or application API."""
from types import SimpleNamespace

import pytest

from scripts import startup_readiness as startup


@pytest.fixture
def fake_database(monkeypatch):
    import sqlalchemy
    from app.core import config

    state = {"read_only": "on", "revisions": [startup.EXPECTED_REVISION],
             "missing_table": None, "queries": [], "disposed": False, "options": None,
             "raise_connect": False, "url": "postgresql+psycopg://synthetic:synthetic-password@invalid/startup_mock"}

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query):
            state["queries"].append(str(query))
            return SimpleNamespace(scalars=lambda: state["revisions"])

        def scalar(self, query, params=None):
            state["queries"].append(str(query))
            if str(query) == "SHOW transaction_read_only":
                return state["read_only"]
            return None if params["name"] == state["missing_table"] else "present"

        def rollback(self):
            state["rolled_back"] = True

    class Engine:
        def connect(self):
            if state["raise_connect"]:
                raise RuntimeError("Never export synthetic-password or raw database errors")
            return Connection()

        def dispose(self):
            state["disposed"] = True

    def create_engine(url, **kwargs):
        state["options"] = kwargs
        return Engine()

    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(database_url=state["url"]))
    monkeypatch.setattr(sqlalchemy, "create_engine", create_engine)
    return state


def test_ready_checks_revision_and_readonly_schema(fake_database):
    result = startup.probe()
    assert result["database_ready"] and result["revision"] == startup.EXPECTED_REVISION
    assert fake_database["queries"][0] == "SET TRANSACTION READ ONLY"
    assert fake_database["queries"][1] == "SHOW transaction_read_only"
    assert fake_database["disposed"] and fake_database["rolled_back"]
    assert fake_database["options"]["connect_args"]["connect_timeout"] == 3
    assert "default_transaction_read_only=on" in fake_database["options"]["connect_args"]["options"]
    assert "statement_timeout=3000" in fake_database["options"]["connect_args"]["options"]
    assert all(q.startswith(("SET TRANSACTION READ ONLY", "SHOW ", "SELECT ")) for q in fake_database["queries"])
    assert all("SELECT *" not in q and "payment_status" not in q for q in fake_database["queries"])


@pytest.mark.parametrize("revisions", [["0008_sepay_payments"], [], [startup.EXPECTED_REVISION, "other"]])
def test_wrong_revision_blocks_without_migration(fake_database, revisions):
    fake_database["revisions"] = revisions
    result = startup.probe()
    assert not result["database_ready"] and result["code"] == "MIGRATION_INCOMPATIBLE"
    assert len(fake_database["queries"]) == 3


def test_readonly_not_enforced_blocks_probe(fake_database):
    fake_database["read_only"] = "off"
    assert startup.probe()["code"] == "READ_ONLY_REQUIRED"
    assert len(fake_database["queries"]) == 2


def test_missing_retired_schema_blocks_probe(fake_database):
    fake_database["missing_table"] = "public.retired_orders"
    assert startup.probe()["code"] == "SCHEMA_INCOMPLETE"


def test_database_down_does_not_leak_credentials(fake_database):
    fake_database["raise_connect"] = True
    result = startup.probe()
    assert result["code"] == "DATABASE_OR_CONFIGURATION_UNAVAILABLE"
    assert "synthetic-password" not in str(result)
    assert fake_database["disposed"]


def test_sqlite_not_used_as_production_fallback(fake_database):
    fake_database["url"] = "sqlite://"
    assert startup.probe()["code"] == "POSTGRESQL_REQUIRED"
    assert fake_database["options"] is None


def test_identity_only_does_not_connect(fake_database):
    result = startup.probe(identity_only=True)
    assert result["code"] == "IDENTITY_ONLY" and result["interpreter_ready"]
    assert fake_database["options"] is None


def test_dependency_missing_does_not_connect(fake_database, monkeypatch):
    monkeypatch.setattr(startup.importlib.util, "find_spec", lambda _name: None)
    assert startup.probe()["code"] == "DEPENDENCY_UNAVAILABLE"
    assert fake_database["options"] is None
