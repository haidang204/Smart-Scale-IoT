"""Bounded secret-free diagnostics and response boundary checks; temporary files only."""
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import operator_diagnostics as diag
from operator_access import OperatorAccess
from ui_server import send_ui_response
from backend_connection import atomic_json
from connection_http import ConnectionHTTP
from test_backend_connection import operator_request
import hashlib


@pytest.fixture
def diagnostic(tmp_path, monkeypatch):
    monkeypatch.setenv('SMART_SCALE_OPERATOR_DIAGNOSTICS', '1')
    monkeypatch.setattr(diag, 'LOG_PATH', tmp_path/'diagnostics.jsonl')
    monkeypatch.setattr(diag, '_count', 0)
    monkeypatch.setattr(diag, '_last_poll', 0.0)
    return diag.LOG_PATH


def handler(error=None, header_error=None):
    stream=Mock()
    if error:stream.write.side_effect=error
    h=SimpleNamespace(send_response=Mock(),send_header=Mock(),end_headers=Mock(),wfile=stream)
    if header_error:h.send_response.side_effect=header_error
    return h


@pytest.mark.parametrize('error',[BrokenPipeError(),ConnectionResetError()])
@pytest.mark.parametrize('stage',['body','headers'])
def test_peer_disconnect_boundary_only(diagnostic,error,stage):
    h=handler(error=error) if stage=='body' else handler(header_error=error)
    with diag.request('GET','/api/state','0123456789abcdef'):
        assert send_ui_response(h,200,'application/json',b'fixture') is False
    rows=[json.loads(x) for x in diagnostic.read_text().splitlines()]
    row=next(x for x in rows if x.get('client_disconnect'))
    assert row['path']=='/api/state' and row['request_id']=='0123456789abcdef' and row['status']==200


@pytest.mark.parametrize('error',[OSError('fixture disk/network error'),ValueError('fixture error')])
def test_other_errors_not_swallowed(diagnostic,error):
    with pytest.raises(type(error)):
        send_ui_response(handler(error=error),200,'application/json',b'fixture')


def test_query_headers_credentials_and_tokens_never_logged(diagnostic,tmp_path):
    password='not-for-log-fixture';salt=b'fixture-salt'
    path=tmp_path/'operator.json'
    value={'version':1,'salt':salt.hex(),'hash':hashlib.pbkdf2_hmac('sha256',password.encode(),salt,240000).hex()}
    atomic_json(path,value);clock=[100.0];access=OperatorAccess(path,clock=lambda:clock[0])
    with diag.request('POST','/api/operator/login?secret=NEVER_LOG_QUERY','NEVER_LOG_HEADER'):
        assert access.login('wrong-password') is None
        session=access.login(password)
    with diag.request('GET','/api/operator/connection','0123456789abcdef'):
        assert access.authorized(session)
        clock[0]=701;assert not access.authorized(session)
        access.logout(session)
    raw=diagnostic.read_text()
    for secret in [password,value['hash'],session,'NEVER_LOG_QUERY','NEVER_LOG_HEADER']:
        assert secret not in raw
    rows=[json.loads(x) for x in raw.splitlines()]
    assert {'PASSWORD_MISMATCH','SESSION_CREATED','SESSION_VALID','SESSION_EXPIRED','LOGOUT'} <= {r['reason'] for r in rows}
    assert all(set(r)<= {'method','path','request_id','reason','auth','status','client_disconnect'} for r in rows)
    assert diagnostic.stat().st_mode & 0o777==0o600


def test_local_guard_reports_reason_without_weakening(diagnostic,tmp_path):
    api=ConnectionHTTP(OperatorAccess(tmp_path/'not-enrolled'))
    for kwargs,reason in [({'peer':'192.168.137.240'},'LOCAL_PEER_REJECTED'),({'host':'evil.test:18080'},'LOCAL_HOST_REJECTED'),({'origin':False},'LOCAL_ORIGIN_REJECTED')]:
        with diag.request('POST','/api/operator/login'):
            assert operator_request(api,None,'/api/operator/login',{'password':'fixture-password'},**kwargs)[0]==403
        assert reason in diagnostic.read_text()
    assert not api.access.sessions


def test_log_budget_and_poll_sampling(diagnostic):
    for _ in range(30):
        with diag.request('GET','/api/state'):
            send_ui_response(handler(),200,'application/json',b'fixture')
    assert len(diagnostic.read_text().splitlines())==1
    for _ in range(500):
        with diag.request('GET','/api/operator/connection'):
            diag.record(reason='SESSION_MISSING',auth='denied')
    assert len(diagnostic.read_text().splitlines())==400


def test_diagnostics_disabled_by_default(tmp_path,monkeypatch):
    monkeypatch.delenv('SMART_SCALE_OPERATOR_DIAGNOSTICS',raising=False)
    path=tmp_path/'unused.jsonl';monkeypatch.setattr(diag,'LOG_PATH',path)
    with diag.request('GET','/api/operator/connection'):
        diag.record(reason='SESSION_MISSING',auth='denied')
    assert not path.exists()


def test_request_context_does_not_hide_business_failure(diagnostic):
    with pytest.raises(RuntimeError):
        with diag.request('GET','/api/state'):
            raise RuntimeError('fixture business failure')


def test_numeric_peer_observation_only(diagnostic):
    h = SimpleNamespace(client_address=('192.168.137.240', 54321), connection=SimpleNamespace(
        getpeername=lambda: ('192.168.137.240', 54321),
        getsockname=lambda: ('127.0.0.1', 8080)))
    with diag.request('POST', '/api/operator/login'):
        diag.peer(h)
    row = json.loads(diagnostic.read_text().splitlines()[1])
    assert row['reason'] == 'LOCAL_PEER_CHECK'
    assert row['peer']['handler'] == row['peer']['socket']
    assert row['peer']['handler'] == {'type': 'tuple', 'ip_type': 'str',
                                    'ip': '192.168.137.240', 'port': 54321, 'loopback': False}
    assert row['peer']['local']['loopback'] is True


def test_peer_diagnostic_never_logs_unparsed_string(diagnostic):
    h = SimpleNamespace(client_address=('NOT_A_NUMERIC_IP_OR_SECRET', 'SECRET_PORT'))
    diag.peer(h)
    raw = diagnostic.read_text()
    assert 'NOT_A_NUMERIC_IP_OR_SECRET' not in raw and 'SECRET_PORT' not in raw


def test_polling_responses_do_not_invalidate_operator_session(diagnostic,tmp_path):
    path=tmp_path/'operator.json';salt=b'poll-fixture-salt'
    atomic_json(path,{'version':1,'salt':salt.hex(),'hash':hashlib.pbkdf2_hmac('sha256',b'fixture-password',salt,240000).hex()})
    access=OperatorAccess(path,clock=lambda:100.0)
    with diag.request('POST','/api/operator/login'):
        session=access.login('fixture-password')
    for _ in range(20):
        with diag.request('GET','/api/state'):
            send_ui_response(handler(),200,'application/json',b'{"state":"IDLE"}')
    with diag.request('GET','/api/operator/connection'):
        assert access.authorized(session)
    assert 'SESSION_EXPIRED' not in diagnostic.read_text()
    assert 'LOGOUT' not in diagnostic.read_text()
