"""Isolated connection tests: no production SQLite, keys, hardware or real Backend."""
import errno
import io
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, ProxyHandler, build_opener

import pytest

import backend_connection as bc
from backend_connection import ConnectionManager, ConnectionError, manual_url
from operator_access import OperatorAccess
from ui_server import UIServer
from connection_http import ConnectionHTTP

urlopen = build_opener(ProxyHandler({})).open

OLD = 'http://192.168.137.1:8000'
NEW = 'http://192.168.50.1:8000'
ROUTES = [{'gateway': '192.168.50.1', 'interface': 'wlan0', 'metric': 600}]


@pytest.fixture
def state(tmp_path):
    path = tmp_path / 'isolated.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript('''CREATE TABLE carts(session_id TEXT,document TEXT);
          CREATE TABLE cart_current(session_id TEXT);
          CREATE TABLE order_outbox(state TEXT,lease_until REAL,lease_token TEXT);
          CREATE TABLE payment_sessions(document TEXT,lease_until REAL,lease_token TEXT);
          CREATE TABLE local_retired_orders(uuid TEXT);''')
        db.execute('INSERT INTO carts VALUES (?,?)', ('fixture', json.dumps({'status': 'ACTIVE', 'items': []})))
        db.execute('INSERT INTO cart_current VALUES (?)', ('fixture',))
        db.execute('INSERT INTO order_outbox VALUES (?,?,?)', ('SYNCED', 0, None))
        db.execute('INSERT INTO payment_sessions VALUES (?,?,?)', (json.dumps({'phase': 'SUCCESS', 'payment_status': 'paid', 'sync_status': 'SYNCED'}), 0, None))
        db.executemany('INSERT INTO local_retired_orders VALUES (?)', [(f'synthetic-{i}',) for i in range(24)])
    return path


@pytest.fixture
def manager(tmp_path, state):
    clock = [1000.0]
    prober = Mock(return_value={'reachable': True, 'code': 'IDENTITY_UNVERIFIED', 'message': 'test'})
    m = ConnectionManager(OLD, path=tmp_path/'connection.json', db_path=state,
                          routes=lambda: list(ROUTES), prober=prober, clock=lambda: clock[0])
    m.test_clock = clock
    return m


def approve(m, ip='192.168.50.1', mode='MANUAL', owner='operator'):
    result = m.check(ip, owner=owner) if mode == 'MANUAL' else m.check_url(manual_url(ip), mode, owner)
    return m.save(result['check_id'], mode, True, ip=ip, owner=owner)


def restart(m, **kwargs):
    return ConnectionManager(OLD, path=m.path, db_path=m.db_path, routes=m.routes,
                             prober=m.prober, clock=m.clock, **kwargs)


def test_saved_candidate_remains_pinned_until_restart(manager):
    before = manager.db_path.read_bytes()
    result = approve(manager)
    assert result['restart_required'] and manager.active_url == OLD
    assert restart(manager).active_url == NEW
    assert restart(manager).active_url == NEW
    assert manager.db_path.read_bytes() == before
    assert manager.path.stat().st_mode & 0o777 == 0o600
    assert 'DEVICE_API_KEY' not in manager.path.read_text()


def test_hotspot_unchanged_and_gateway_changed_are_only_suggestions(manager):
    manager.routes = lambda: [{'gateway': '192.168.137.1', 'interface': 'wlan0', 'metric': 0}]
    assert len(manager.discover()['candidates']) == 1
    manager.routes = lambda: ROUTES
    found = manager.discover()['candidates']
    assert [x['url'] for x in found] == [OLD, NEW]
    assert not any(x['identity_verified'] for x in found)
    assert manager.active_url == OLD
    # Both discovery check results survive; not only the final probe.
    manager.save(found[0]['check_id'], 'AUTO', True, ip='192.168.137.1')


def test_no_default_gateway_still_allows_known_candidate(manager):
    manager.routes = lambda: []
    result = manager.discover()
    assert result['network'] == 'NO_DEFAULT_GATEWAY'
    assert [x['url'] for x in result['candidates']] == [OLD]


def test_route_selection_prefers_wifi_without_fixed_gateway():
    rows = [{'gateway': '10.4.0.1', 'dev': 'eth0', 'metric': 1}, {'gateway': '172.20.8.1', 'dev': 'wlan0', 'metric': 600}]
    with patch.object(bc.subprocess, 'run', return_value=SimpleNamespace(stdout=json.dumps(rows))) as run:
        assert bc.network_routes()[0]['gateway'] == '172.20.8.1'
        assert run.call_args.args[0] == ['ip', '-j', '-4', 'route', 'show', 'default']


@pytest.mark.parametrize('ip,port', [('192.168.1.999',8000),('http://1.2.3.4',8000),('a@1.2.3.4',8000),('1.2.3.4/a',8000),('1.2.3.4?q=1',8000),('1.2.3.4#x',8000),('01.2.3.4',8000),('0.0.0.0',8000),('224.0.0.1',8000),('1.2.3.4',0),('1.2.3.4',65536),('1.2.3.4',True),('1.2.3.4','8e3')])
def test_manual_validation(ip, port):
    with pytest.raises(ConnectionError): manual_url(ip, port)


@pytest.mark.parametrize('change', ['ip','port','mode','owner','expired','future','network'])
def test_check_result_cannot_authorize_new_address_or_stale_context(manager, change):
    check = manager.check('192.168.50.1', owner='one')
    ip, port, mode, owner = '192.168.50.1', 8000, 'MANUAL', 'one'
    if change == 'ip': ip = '192.168.50.2'
    if change == 'port': port = 8001
    if change == 'mode': mode = 'AUTO'
    if change == 'owner': owner = 'two'
    if change == 'expired': manager.test_clock[0] += 121
    if change == 'future': manager.test_clock[0] -= 1
    if change == 'network': manager.routes = lambda: []
    with pytest.raises(ConnectionError): manager.save(check['check_id'], mode, True, ip=ip, port=port, owner=owner)
    assert not manager.path.exists() and manager.active_url == OLD


def test_failed_recheck_invalidates_older_success(manager):
    first = manager.check('192.168.50.1')
    manager.prober.return_value = {'code': 'TIMEOUT'}
    assert 'check_id' not in manager.check('192.168.50.1')
    manager.prober.return_value = {'reachable': True}
    with pytest.raises(ConnectionError): manager.save(first['check_id'], 'MANUAL', True, ip='192.168.50.1')


def test_fake_health_without_trusted_operator_attestation_never_saves(manager):
    result = manager.check('192.168.50.1')
    assert not result['identity_verified']
    with pytest.raises(ConnectionError, match='cùng Backend'):
        manager.save(result['check_id'], 'MANUAL', False, ip='192.168.50.1')
    assert manager.active_url == OLD and not manager.path.exists()


def test_offline_at_save_preserves_last_known_good(manager):
    approve(manager)
    original = manager.path.read_bytes()
    check = manager.check('192.168.50.2')
    manager.prober.return_value = {'code': 'TIMEOUT'}
    with pytest.raises(ConnectionError): manager.save(check['check_id'], 'MANUAL', True, ip='192.168.50.2')
    assert manager.path.read_bytes() == original


@pytest.mark.parametrize('blocker', ['checkout','pending','review','outbox_retry','outbox_lease','payment_lease'])
def test_transaction_guards_read_only(manager, blocker):
    with sqlite3.connect(manager.db_path) as db:
        if blocker == 'checkout': db.execute('UPDATE carts SET document=?', (json.dumps({'status':'PAYMENT','items':[]}),))
        if blocker in ('pending','review'): db.execute('UPDATE payment_sessions SET document=?', (json.dumps({'phase':'POLL' if blocker=='pending' else 'REVIEW','payment_status':'pending','sync_status':'BLOCKED'}),))
        if blocker == 'outbox_retry': db.execute("UPDATE order_outbox SET state='PENDING_SYNC'")
        if blocker == 'outbox_lease': db.execute("UPDATE order_outbox SET lease_token='fixture',lease_until=9999")
        if blocker == 'payment_lease': db.execute("UPDATE payment_sessions SET lease_token='fixture',lease_until=9999")
    before = manager.db_path.read_bytes()
    with pytest.raises(ConnectionError): approve(manager)
    assert manager.db_path.read_bytes() == before and not manager.path.exists()


def test_restart_rechecks_guards_expiry_and_network(manager):
    approve(manager)
    with sqlite3.connect(manager.db_path) as db: db.execute("UPDATE order_outbox SET state='PENDING_SYNC'")
    assert restart(manager).active_url == OLD
    with sqlite3.connect(manager.db_path) as db: db.execute("UPDATE order_outbox SET state='SYNCED'")
    manager.test_clock[0] += 601
    assert restart(manager).active_url == OLD


def test_corrupt_config_recovers_lkg_without_replacing_it(manager):
    approve(manager)
    lkg = manager.path.with_suffix('.lkg.json'); before = lkg.read_bytes()
    manager.path.write_text('{broken')
    recovered = restart(manager)
    assert recovered.active_url == OLD and not recovered.config_valid
    assert lkg.read_bytes() == before
    recovered.repair_lkg()
    assert recovered.config_valid and restart(recovered).active_url == OLD


@pytest.mark.parametrize('broken', [[],None,{'version':1,'active':None}, {'version':True}])
def test_malformed_config_does_not_crash_startup(manager, broken):
    manager.path.write_text(json.dumps(broken))
    assert restart(manager).active_url == OLD


def test_disk_failure_preserves_active_file(manager):
    approve(manager); before = manager.path.read_bytes()
    check = manager.check('192.168.50.2')
    with patch.object(bc, 'atomic_json', side_effect=OSError('isolated disk error')):
        with pytest.raises(OSError): manager.save(check['check_id'],'MANUAL',True,ip='192.168.50.2')
    assert manager.path.read_bytes() == before and manager.active_url == OLD


@pytest.mark.parametrize('error,expected', [(TimeoutError(),'TIMEOUT'),(URLError(TimeoutError()),'TIMEOUT'),(URLError(OSError(errno.ECONNREFUSED,'fixture')),'BACKEND_NOT_RUNNING'),(URLError(OSError(errno.ENETUNREACH,'fixture')),'NO_NETWORK')])
def test_probe_errors_are_distinct(error, expected):
    opener = Mock(); opener.open.side_effect = error
    with patch.object(bc,'build_opener',return_value=opener): assert bc.probe(NEW)['code']==expected


def test_health_ok_never_authenticates_or_sends_key(monkeypatch):
    monkeypatch.setenv('DEVICE_API_KEY','isolated-secret-not-for-discovery')
    response = Mock(); response.status=200; response.read.return_value=b'{"status":"ok"}'
    response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
    opener = Mock(); opener.open.return_value=response
    with patch.object(bc,'build_opener',return_value=opener):
        result=bc.probe(NEW)
    request=opener.open.call_args.args[0]
    assert result['code']=='IDENTITY_UNVERIFIED' and 'X-device-key' not in request.headers
    assert 'isolated-secret' not in str(request.headers)


def operator_request(api, manager, path, body=None, token='', origin=True, peer='127.0.0.1', host='127.0.0.1:18080'):
    headers={'Host':host}
    if origin: headers['Origin']='http://'+host
    if token: headers['Authorization']='Bearer '+token
    raw=b'' if body is None else json.dumps(body).encode()
    if body is not None: headers.update({'Content-Type':'application/json','Content-Length':str(len(raw))})
    captured=[]
    handler=SimpleNamespace(headers=headers,client_address=(peer,1),server=SimpleNamespace(server_port=18080),
                            rfile=io.BytesIO(raw),_send=lambda code,kind,data:captured.append((code,json.loads(data))))
    api.handle(handler,manager,'GET' if body is None else 'POST',path)
    return captured[0]


def test_offline_local_ui_operator_access_and_save_binding(manager,tmp_path):
    import hashlib
    credentials=tmp_path/'operator.json'; salt=b'isolated-test-salt'
    bc.atomic_json(credentials,{'version':1,'salt':salt.hex(),'hash':hashlib.pbkdf2_hmac('sha256',b'operator-fixture',salt,240000).hex()})
    api=ConnectionHTTP(OperatorAccess(credentials))
    def request(path,body=None,token='',**kwargs):return operator_request(api,manager,path,body,token,**kwargs)
    assert request('/api/operator/connection')[0]==401
    assert request('/api/operator/login',{'password':'operator-fixture'},origin=False)[0]==403
    assert request('/api/operator/login',{'password':'operator-fixture'},peer='192.168.137.240')[0]==403
    assert request('/api/operator/login',{'password':'operator-fixture'},host='evil.test:18080')[0]==403
    code,login=request('/api/operator/login',{'password':'operator-fixture'});assert code==200
    token=login['token']; manager.prober.return_value={'code':'BACKEND_NOT_RUNNING'}
    assert request('/api/operator/connection',token=token)[0]==200
    assert request('/api/operator/connection/check',{'ip':'192.168.50.1'},token)[1]['code']=='BACKEND_NOT_RUNNING'
    manager.prober.return_value={'reachable':True,'message':'fixture'}
    check=request('/api/operator/connection/check',{'ip':'192.168.50.1'},token)[1]
    body={'ip':'192.168.50.2','mode':'MANUAL','check_id':check['check_id'],'same_backend_confirmed':True}
    assert request('/api/operator/connection/save',body,token)[0]==409
    body['ip']='192.168.50.1';assert request('/api/operator/connection/save',body,token)[0]==200
    assert request('/api/operator/logout',{},token)[0]==200
    assert request('/api/operator/connection',token=token)[0]==401


def test_ui_static_assets_and_http_boundary(manager):
    # Socket tests may be source-NATed by the tool host. Such a peer must be denied,
    # never treated as a local operator. Loopback adapter branches are tested above.
    ui=UIServer(port=0);ui.connection_manager=manager;ui.start()
    try:
        for path in ['/','/connection.js','/connection.css']:
            with urlopen(ui.url+path,timeout=2) as response:assert response.status==200
        try:
            urlopen(Request(ui.url+'/api/operator/connection'),timeout=2)
            pytest.fail('Unauthenticated access accepted')
        except HTTPError as exc:
            with exc:
                body=json.load(exc)
                assert exc.code==401 or exc.code==403 and body['code']=='LOCAL_ONLY'
    finally:ui.stop();ui.cart.close()


def test_operator_rate_limit_and_expiry(tmp_path):
    access=OperatorAccess(tmp_path/'missing',clock=lambda:100)
    for _ in range(7): assert access.login('incorrect-pass') is None
    assert len(access.failures)==5
    access.sessions={'fixture':99};assert not access.authorized('fixture')


@pytest.mark.parametrize("apply_new", [False, True])
def test_all_device_api_paths_share_pinned_base_url(manager,monkeypatch,apply_new):
    import backend_service as bs
    monkeypatch.setenv('DEVICE_API_KEY','isolated-test-key')
    if apply_new:
        approve(manager); manager=restart(manager)
    expected_base=manager.active_url
    factory=lambda:bs.BackendService(base_url=manager.active_url)
    calls=[]
    def send(request,**_):
        calls.append(request.full_url)
        response=Mock();response.status=200;response.headers.get.return_value='etag'
        response.headers.get_content_type.return_value='text/event-stream'
        response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
        if request.full_url.endswith('/device/products'): value=[]
        elif request.full_url.endswith('/device/order-products'): value=[]
        else: value={}
        response.read.return_value=json.dumps(value).encode()
        return response
    uid='00000000-0000-4000-8000-000000000001'
    with patch.object(bs,'urlopen',side_effect=send):
        factory().get_products();factory().get_order_products();factory().get_catalog()
        factory().open_catalog_events('1');factory().open_catalog_events('2')
        factory().create_order({'client_order_uuid':uid});factory().get_order(uid)
        factory().confirm_cash(uid,'synthetic');factory().create_qr(uid,'synthetic')
        factory().get_payments(uid);factory().cancel_payment(uid,1)
        approve(manager)
        monkeypatch.setenv('BACKEND_BASE_URL','http://198.51.100.99:8000')
        factory().get_payments(uid)
    assert len(calls)==12 and all(url.startswith(expected_base+'/device/') for url in calls)
    assert any('/catalog/events' in url for url in calls)


def test_corruption_repair_and_cancel_keep_running_url(manager):
    approve(manager); manager.cancel_pending()
    assert not manager.status()['restart_required'] and manager.active_url==OLD
    assert restart(manager).active_url==OLD


def test_restart_network_change_and_failed_probe_keep_original(manager):
    approve(manager)
    manager.routes=lambda:[]
    assert restart(manager).active_url==OLD
    manager.routes=lambda:ROUTES
    manager.prober.return_value={'code':'TIMEOUT'}
    assert restart(manager).active_url==OLD


def test_non_main_client_does_not_activate_pending(manager):
    approve(manager)
    diagnostic=restart(manager,activate_pending=False)
    assert diagnostic.active_url==OLD and diagnostic.status()['restart_required']


def test_missing_database_fails_closed_without_creating_file(tmp_path):
    target=tmp_path/'nonexistent.sqlite3'
    assert bc.safety_check(target)=='STATE_UNAVAILABLE'
    assert not target.exists()


def test_health_other_service_or_invalid_body_is_rejected():
    for raw in [b'{"status":"ok","service":"other"}', b'[]', b'{broken', b'x'*4097]:
        response=Mock();response.status=200;response.read.return_value=raw
        response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
        opener=Mock();opener.open.return_value=response
        with patch.object(bc,'build_opener',return_value=opener): assert bc.probe(NEW)['code']=='WRONG_SERVICE'


def test_redirect_refused_for_authenticated_catalog_sse_and_order(monkeypatch):
    import backend_service as bs
    monkeypatch.setenv('DEVICE_API_KEY','synthetic-api-key')
    assert bc.NoRedirect().redirect_request(None,None,302,'fixture',{},'http://untrusted.test') is None
    backend=bs.BackendService(base_url=OLD)
    for action in [backend.get_products,backend.get_catalog,backend.open_catalog_events]:
        with patch.object(bs,'urlopen',side_effect=HTTPError(OLD,302,'fixture',{},io.BytesIO())) as send:
            with pytest.raises(bs.BackendHTTPError):action()
            assert send.call_count==1


def test_operator_api_malformed_payloads_fail_closed(manager):
    api=ConnectionHTTP(OperatorAccess(Path('/missing-fixture')))
    for body in [[],None,'text',{'password':[]}]:
        code,_=operator_request(api,manager,'/api/operator/login',body)
        assert code in (400,403,401)


def test_persisted_config_used_by_default_client_after_main_restart(manager,monkeypatch):
    import backend_service as bs
    approve(manager);active=restart(manager);assert active.active_url==NEW
    monkeypatch.setattr(bc,'CONFIG_PATH',manager.path)
    monkeypatch.setattr(bc,'DB_PATH',manager.db_path)
    monkeypatch.setenv('BACKEND_BASE_URL',OLD)
    monkeypatch.setenv('DEVICE_API_KEY','isolated-test-key')
    assert bs.BackendService().base_url==NEW


def test_malformed_pending_does_not_crash_or_activate(manager):
    approve(manager)
    value=json.loads(manager.path.read_text());value['pending']['expires_at']=float('nan')
    manager.path.write_text(json.dumps(value))
    recovered=restart(manager)
    assert recovered.active_url==OLD and not recovered.config_valid


def test_malformed_payment_document_blocks_without_crashing(manager):
    with sqlite3.connect(manager.db_path) as db:db.execute('UPDATE payment_sessions SET document=?',('[]',))
    before=manager.db_path.read_bytes()
    assert bc.safety_check(manager.db_path)=='STATE_UNAVAILABLE'
    with pytest.raises(ConnectionError):approve(manager)
    assert manager.db_path.read_bytes()==before
