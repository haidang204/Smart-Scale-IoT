"""Catalog contract tests with isolated cache and localhost server only."""
import copy
import io
import json
import threading
import time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from backend_service import BackendService,BackendServiceError
from catalog_sync import CatalogSync,parse_sse,validate_snapshot
import pytest

SNAP={'revision':'12','items':[dict(product_id=40,product_code='cai_thia',name='Cải thìa',ai_label=None,price_per_kg_vnd=20000,is_active=True,image_url=None),dict(product_id=23,product_code='dua_leo',name='Dưa leo',ai_label='cucumber',price_per_kg_vnd=15000,is_active=False,image_url=None)]}


@pytest.fixture
def api(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        snapshot=copy.deepcopy(SNAP);calls=[];failure=None
        def log_message(self,*_):pass
        def do_GET(self):
            self.calls.append((self.path,self.headers.get('If-None-Match'),self.headers.get('Last-Event-ID')))
            assert self.headers['X-Device-Key']=='fixture-key'
            status=self.failure or (304 if self.headers.get('If-None-Match')=='"catalog-'+self.snapshot['revision']+'"' else 200)
            if self.path.endswith('/events'):
                self.send_response(200);self.send_header('Content-Type','text/event-stream');self.end_headers()
                self.wfile.write(('event: catalog.updated\ndata: '+json.dumps({'revision':self.snapshot['revision']})+'\n\n').encode());return
            self.send_response(status);self.send_header('ETag','"catalog-'+self.snapshot['revision']+'"');self.end_headers()
            if status==200:self.wfile.write(json.dumps(self.snapshot).encode())
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    monkeypatch.setenv('BACKEND_BASE_URL',f'http://127.0.0.1:{server.server_port}');monkeypatch.setenv('DEVICE_API_KEY','fixture-key')
    try:yield Handler
    finally:server.shutdown();server.server_close();thread.join()


def test_snapshot_etag_304_cache_and_restart(api,tmp_path):
    applied=[];states=[];path=tmp_path/'catalog.json'
    sync=CatalogSync(lambda rows,rev:applied.append((rows,rev)),states.append,cache_path=path)
    assert sync.sync_once(force=True);assert len(applied[0][0])==2
    assert not applied[0][0][1]['is_active']
    assert sync.sync_once();assert len(applied)==1 and api.calls[-1][1]=='"catalog-12"'
    restored=[];second=CatalogSync(lambda rows,rev:restored.append((rows,rev)),cache_path=path)
    assert second.load_cache();assert restored==applied
    assert second.sync_once(force=True);assert api.calls[-1][1] is None
    assert states[-1]['state']=='ONLINE'


def test_offline_invalid_response_empty_snapshot_and_recovery(api,tmp_path):
    applied=[];states=[];path=tmp_path/'catalog.json'
    sync=CatalogSync(lambda rows,rev:applied.append((rows,rev)),states.append,cache_path=path)
    assert sync.sync_once();before=path.read_bytes()
    api.failure=503;assert not sync.sync_once();assert path.read_bytes()==before
    assert states[-1]['state']=='OFFLINE'
    api.failure=401;assert not sync.sync_once();assert sync._auth_blocked
    api.failure=None;api.snapshot={'revision':'13','items':[{'bad':'row'}]}
    assert not sync.sync_once();assert path.read_bytes()==before
    api.snapshot={'revision':'14','items':[]}
    assert sync.sync_once();assert applied[-1]==([], '14') and states[-1]['state']=='ONLINE'


def test_add_price_inactive_delete_replaces_whole_map(api,tmp_path):
    applied=[];sync=CatalogSync(lambda rows,rev:applied.append(rows),cache_path=tmp_path/'catalog.json')
    assert sync.sync_once()
    api.snapshot['revision']='13';api.snapshot['items'][0]['price_per_kg_vnd']=23000
    assert sync.sync_once();assert applied[-1][0]['price_per_kg']==23000
    api.snapshot['revision']='14';api.snapshot['items']=[{**api.snapshot['items'][0],'is_active':False}]
    assert sync.sync_once();assert len(applied[-1])==1 and not applied[-1][0]['is_active']


def test_sse_framing_and_real_header_transport(api):
    stream=io.BytesIO(b': heartbeat\r\nevent: catalog.updated\r\nid: 12\r\nretry: 2000\r\ndata: {"revision":\r\ndata: "12"}\r\n\r\n')
    assert list(parse_sse(stream))==[('catalog.updated',{'revision':'12'})]
    with BackendService().open_catalog_events('11') as response:
        assert list(parse_sse(response))==[('catalog.updated',{'revision':'12'})]
    assert api.calls[-1][2]=='11'


def test_worker_reconnect_unconditional_get_and_poll_recovery(api,tmp_path):
    applied=[];sync=CatalogSync(lambda rows,rev:applied.append(rev),cache_path=tmp_path/'catalog.json',poll_seconds=1)
    sync.start()
    try:
        deadline=time.monotonic()+4
        while sync.revision!='12' and time.monotonic()<deadline:time.sleep(.03)
        assert sync.revision=='12'
        api.snapshot['revision']='13'
        deadline=time.monotonic()+4
        while sync.revision!='13' and time.monotonic()<deadline:time.sleep(.03)
        assert sync.revision=='13'
    finally:sync.stop()
    assert any(path=='/device/catalog/events' for path,_,_ in api.calls)
    assert any(path=='/device/catalog' and etag is None for path,etag,_ in api.calls)


@pytest.mark.parametrize('mutation',[lambda s:s.update(revision=12),lambda s:s['items'].append(s['items'][0]),lambda s:s['items'][0].update(is_active='true'),lambda s:s['items'][0].update(product_id=True),lambda s:s['items'][0].update(price_per_kg_vnd=-1)])
def test_malformed_snapshot_never_accepted(mutation):
    snapshot=copy.deepcopy(SNAP);mutation(snapshot)
    with pytest.raises(ValueError):validate_snapshot(snapshot)
