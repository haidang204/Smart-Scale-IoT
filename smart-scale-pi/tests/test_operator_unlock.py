"""Focused real Python authentication/API tests with private temporary fixtures."""
import hashlib
import json
from unittest.mock import patch

import pytest

from backend_connection import atomic_json
from connection_http import ConnectionHTTP
from operator_access import OperatorAccess, OPERATOR_PATH
from test_backend_connection import operator_request


@pytest.fixture
def access(tmp_path):
    path = tmp_path / 'private-operator.json'
    salt = b'isolated-unlock-fixture'
    atomic_json(path, {'version': 1, 'salt': salt.hex(),
                      'hash': hashlib.pbkdf2_hmac('sha256', b'fixture-password', salt, 240000).hex()})
    clock = [100.0]
    result = OperatorAccess(path, clock=lambda: clock[0])
    result.test_clock = clock
    return result


def test_correct_password_session_and_expiration(access):
    session = access.login('fixture-password')
    assert session and access.authorized(session)
    access.test_clock[0] += 599
    assert access.authorized(session)
    access.test_clock[0] += 1
    assert not access.authorized(session)


def test_incorrect_password_and_logout(access):
    assert access.login('wrong-fixture-password') is None
    session = access.login('fixture-password')
    access.logout(session)
    assert not access.authorized(session)


def test_duplicate_login_invalidates_prior_session_as_designed(access):
    first = access.login('fixture-password')
    second = access.login('fixture-password')
    assert not access.authorized(first) and access.authorized(second)


def test_actual_api_response_matches_ui_contract_without_backend(access):
    api = ConnectionHTTP(access)
    status, response = operator_request(api, None, '/api/operator/login', {'password': 'fixture-password'})
    assert status == 200 and isinstance(response['token'], str) and response['token']
    # Local auth is independent of Backend; missing manager gives clear 503 after auth.
    code, body = operator_request(api, None, '/api/operator/connection', token=response['token'])
    assert code == 503 and 'Main' in body['message']
    operator_request(api, None, '/api/operator/logout', {}, response['token'])
    assert operator_request(api, None, '/api/operator/connection', token=response['token'])[0] == 401


@pytest.mark.parametrize('kwargs', [{'origin': False}, {'host': 'evil.test:18080'}, {'peer': '192.168.137.240'}])
def test_local_only_guard_unchanged(access, kwargs):
    code, response = operator_request(ConnectionHTTP(access), None, '/api/operator/login', {'password': 'fixture-password'}, **kwargs)
    assert code == 403 and response['code'] == 'LOCAL_ONLY'
    assert not access.sessions


def test_unreadable_operator_file_rejects_without_reset(access):
    before = access.path.read_bytes()
    with patch('operator_access.Path.read_text', side_effect=PermissionError('fixture-only')):
        assert access.login('fixture-password') is None
    assert access.path.read_bytes() == before
    assert access.path.stat().st_mode & 0o777 == 0o600
    assert OPERATOR_PATH.name == 'operator-access.json' and OPERATOR_PATH.parent.name == 'data'
