"""Keep Backend address persistence isolated from the Pi's private runtime config."""
import pytest
import backend_connection


@pytest.fixture(autouse=True)
def isolated_backend_connection_configuration(monkeypatch, tmp_path):
    # Legacy client tests can override BACKEND_BASE_URL without accidentally using
    # a persisted production address. Never read/promote production pending state.
    monkeypatch.setattr(backend_connection, 'CONFIG_PATH', tmp_path / 'backend-connection.json')
    monkeypatch.setattr(backend_connection, 'DB_PATH', tmp_path / 'no-production.sqlite3')
    monkeypatch.setattr(backend_connection, '_managers', {})
