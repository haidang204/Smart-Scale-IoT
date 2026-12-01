"""Real TCP, production UIServer handler/guard; private temporary fixtures only.

IPv4 positive test deliberately fails if host NAT rewrites loopback. Do not turn
it into an accepted 403 or replace the socket peer with a synthetic loopback.
IPv6 fixture exercises the same handler without changing production bindings.
"""
import hashlib
import http.client
import json
import socket
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

import operator_diagnostics as diag
import ui_server
from backend_connection import atomic_json
from cart_service import CartService
from connection_http import ConnectionHTTP
from operator_access import OperatorAccess


@pytest.fixture
def tcp_server(tmp_path, monkeypatch):
    servers = []
    monkeypatch.setenv('SMART_SCALE_OPERATOR_DIAGNOSTICS', '1')
    log = tmp_path / 'peer.jsonl'
    monkeypatch.setattr(diag, 'LOG_PATH', log)
    monkeypatch.setattr(diag, '_count', 0)
    salt = b'isolated-tcp-fixture'
    credential = tmp_path / 'operator.json'
    atomic_json(credential, {'version': 1, 'salt': salt.hex(),
                           'hash': hashlib.pbkdf2_hmac('sha256', b'fixture-password', salt, 240000).hex()})

    def start(ipv6=False):
        class IPv6Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6
        monkeypatch.setattr(ui_server, 'ThreadingHTTPServer', IPv6Server if ipv6 else ThreadingHTTPServer)
        cart = CartService(tmp_path / f'cart-{len(servers)}.sqlite3')
        app = ui_server.UIServer(host='::1' if ipv6 else '127.0.0.1', port=0, cart=cart)
        clock = [100.0]
        access = OperatorAccess(credential, clock=lambda: clock[0])
        app.connection_http = ConnectionHTTP(access)
        # No Backend HTTP, worker, camera or UART: only local settings status.
        app.connection_manager = SimpleNamespace(status=lambda: {
            'mode': 'AUTO', 'active_url': 'http://192.0.2.1:8000',
            'last_known_good_url': 'http://192.0.2.1:8000', 'config_valid': True})
        app.start()
        servers.append((app, cart))
        port = app._server.server_port

        def request(path, body=None, token=None, headers=None, source=None):
            h = {'Host': f'localhost:{port}', 'Origin': f'http://localhost:{port}',
                 'Sec-Fetch-Site': 'same-origin', 'Content-Type': 'application/json'}
            if token:
                h['Authorization'] = 'Bearer ' + token
            h.update(headers or {})
            c = http.client.HTTPConnection(app.host, port, timeout=5,
                                           source_address=(source, 0) if source else None)
            try:
                c.request('GET' if body is None else 'POST', '/api/operator/' + path,
                          None if body is None else json.dumps(body), h)
                response = c.getresponse()
                return response.status, json.loads(response.read())
            finally:
                c.close()

        return request, access, clock, log

    yield start
    for app, cart in servers:
        app.stop()
        cart.close()


def test_ipv4_loopback_must_login_over_real_tcp(tcp_server):
    request, access, _, log = tcp_server()
    status, result = request('login', {'password': 'fixture-password'})
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    peer = next(row['peer'] for row in rows if row['reason'] == 'LOCAL_PEER_CHECK')
    assert status == 200, f'Loopback path is broken; status={status}, numeric peer={peer}'
    assert peer['handler'] == peer['socket']
    assert peer['handler']['type'] == 'tuple' and peer['handler']['ip_type'] == 'str'
    assert access.authorized(result['token'])


def test_real_tcp_login_session_offline_logout_expiry(tcp_server):
    request, access, clock, _ = tcp_server(ipv6=True)
    assert request('login', {'password': 'wrong-fixture-password'})[0] == 403
    status, result = request('login', {'password': 'fixture-password'})
    assert status == 200
    token = result['token']
    assert request('connection', token=token)[1]['mode'] == 'AUTO'
    assert request('connection', token=token)[0] == 200
    assert request('logout', {}, token)[0] == 200
    assert request('connection', token=token)[0] == 401
    status, result = request('login', {'password': 'fixture-password'})
    assert status == 200
    clock[0] += 600
    assert request('connection', token=result['token'])[0] == 401
    assert not access.authorized(result['token'])


@pytest.mark.parametrize('headers', [
    {'Host': 'evil.example:8080'},
    {'Origin': 'http://evil.example'},
    {'Origin': ''},
    {'Sec-Fetch-Site': 'cross-site'},
])
def test_real_tcp_header_guards(tcp_server, headers):
    request, access, _, _ = tcp_server(ipv6=True)
    status, body = request('login', {'password': 'fixture-password'}, headers=headers)
    assert status == 403 and body['code'] == 'LOCAL_ONLY'
    assert not access.sessions


def test_real_tcp_rewritten_lan_peer_cannot_forge_loopback(tcp_server):
    request, access, _, log = tcp_server()
    status, body = request('login', {'password': 'fixture-password'}, headers={
        'X-Forwarded-For': '127.0.0.1', 'X-Real-IP': '127.0.0.1',
        'Forwarded': 'for=127.0.0.1;host=localhost'})
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    peer = next(row['peer']['socket'] for row in rows if row['reason'] == 'LOCAL_PEER_CHECK')
    if peer['loopback']:
        pytest.skip('Host does not rewrite this loopback socket; LAN rejection covered separately')
    assert status == 403 and body['code'] == 'LOCAL_ONLY'
    assert not access.sessions


def test_real_tcp_lan_source_rejected(tcp_server):
    route = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # UDP connect selects a local source without sending any packet.
        route.connect(('192.0.2.1', 9))
        source = route.getsockname()[0]
    finally:
        route.close()
    request, access, _, _ = tcp_server()
    status, body = request('login', {'password': 'fixture-password'}, source=source,
                           headers={'X-Forwarded-For': '127.0.0.1'})
    assert status == 403 and body['code'] == 'LOCAL_ONLY'
    assert not access.sessions
