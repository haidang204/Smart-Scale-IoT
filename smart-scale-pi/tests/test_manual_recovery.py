"""Manual recovery uses temporary carts/JPEGs and localhost, never production."""
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch
import pytest
from PIL import Image
from kiosk_flow import KioskFlow
from ui_server import UIState, UIServer

PRODUCTS=[dict(id=23,product_code='dua_leo',name='Dưa leo',ai_label='cucumber',price_per_kg=15000),
          dict(id=40,product_code='cai_thia',name='Rau cải thìa',ai_label=None,price_per_kg=20000),
          dict(id=41,product_code='inactive',name='Ngừng bán',ai_label=None,price_per_kg=10000,is_active=False)]
PRED=dict(class_name='cucumber',confidence=.98,detections=[dict(label='cucumber',confidence=.98,bbox=[1,1,80,80])])
UNCERTAIN=dict(status='uncertain_mixture',mixture_checked=True,products=[],reason='insufficient_local_evidence')


def create(ui=None):
    ui=ui or UIState();f=KioskFlow(ui,None,PRODUCTS,save_samples=False);f.empty();return f,ui


def recognize(f, weight=500, pred=None, mem=None):
    cycle=f.begin(weight);f.recognized(cycle,pred or PRED,'images/test.jpg',mem);return cycle


def test_uncertain_requires_attestation_then_manual_add_once_and_ai_cannot_overwrite():
    f,ui=create();cycle=recognize(f,mem=UNCERTAIN)
    assert f.phase=='UNCERTAIN_MIXTURE' and ui.get_state()['manual_selection_available']
    assert not f.open_catalog() and not f.select('cai_thia') and not f.confirm()
    assert f.confirm_single_type() and f.single_type_confirmed
    assert not f.confirm_single_type()
    assert ui.get_state()['state']=='MANUAL_CATALOG'
    assert [p['product_code'] for p in ui.get_state()['products']]==['dua_leo','cai_thia']
    assert f.select('cai_thia')
    assert ui.get_state()['product']['price_per_kg']==20000
    f.recognized(cycle,PRED,'images/late.jpg')
    f.error(cycle,'Late AI failure')
    assert f.candidate['product_code']=='cai_thia' and f.phase=='PREVIEW'
    assert f.weight_g==500 and f.confirm()
    assert not f.confirm() and not f.confirm_single_type()
    item=f.cart.snapshot()['items'][0]
    assert item['product_id']==40 and item['weight_g']=='500' and item['total_price']==10000
    assert not f.cart.outbox_records()


@pytest.mark.parametrize('status',['UNKNOWN','LOW_CONFIDENCE','AMBIGUOUS','CONFLICT'])
def test_uncertain_ai_states_keep_manual_route(status):
    f,ui=create();recognize(f,pred={**PRED,'status':status,'confidence':.4 if status=='LOW_CONFIDENCE' else .98})
    assert ui.get_state()['manual_selection_available']
    assert f.open_catalog() and f.select('cai_thia') and f.confirm()


def test_yolo_memory_conflict_keeps_manual_route():
    f,ui=create();recognize(f,mem=dict(status='suggest',scene_checked=True,object_count=1,objects=[],
        candidate=dict(product_id=40,product_code='cai_thia',similarity=.9,sample_count=1)))
    assert f.phase=='LOW_CONFIDENCE' and ui.get_state()['manual_selection_available']
    assert f.open_catalog() and f.select('cai_thia') and f.confirm()


def test_proven_multi_class_cannot_be_overridden_even_via_api_method():
    f,ui=create();recognize(f,pred={**PRED,'detections':PRED['detections']+[
        dict(label='tomato',confidence=.95,bbox=[90,1,150,80])]})
    assert f.phase=='MULTI_CLASS'
    assert not ui.get_state()['manual_selection_available']
    assert not f.confirm_single_type() and not f.open_catalog() and not f.select('cai_thia')
    f.moving();assert not f.confirm_single_type() and f.begin(400) is None
    assert not f.cart.snapshot()['items']


@pytest.mark.parametrize('weight',[None,0,-1,float('nan'),float('inf'),True])
def test_no_manual_without_finite_positive_stable_weight(weight):
    f,ui=create();recognize(f,weight=weight,mem=UNCERTAIN)
    assert not ui.get_state()['manual_selection_available']
    assert not f.confirm_single_type() and not f.open_catalog()


def test_moving_and_empty_revoke_confirmation_and_keep_existing_cart():
    f,ui=create();recognize(f);assert f.confirm();old=f.cart.snapshot()
    f.empty();recognize(f,mem=UNCERTAIN);f.moving()
    assert not f.confirm_single_type() and f.cycle_token is None
    assert ui.get_state()['state']=='WEIGHING'
    assert f.cart.snapshot()==old
    recognize(f,mem=UNCERTAIN);assert f.confirm_single_type() and f.select('cai_thia')
    f.empty()
    assert ui.get_state()['state']=='IDLE' and not ui.get_state()['manual_selection_available']
    assert 'recognition_notice' not in ui.get_state()
    assert not f.confirm() and f.cart.snapshot()==old


def test_inactive_product_never_selected_and_catalog_can_revoke_manual_preview():
    f,ui=create();recognize(f,mem=UNCERTAIN);assert f.confirm_single_type()
    assert not f.select('inactive');assert f.select('cai_thia')
    f.apply_catalog([{**p,'is_active':False} for p in PRODUCTS],'2')
    assert f.candidate is None and not f.confirm() and not f.select('cai_thia')


def test_confirmed_manual_recovery_saves_correct_sample_once(tmp_path,monkeypatch):
    import kiosk_flow
    directory=tmp_path/'images';directory.mkdir();source=directory/'test.jpg'
    Image.new('RGB',(640,480),'green').save(source)
    monkeypatch.setattr(kiosk_flow,'ROOT',tmp_path);monkeypatch.setattr(kiosk_flow,'IMAGE_DIR',directory)
    monkeypatch.setattr(kiosk_flow,'LEARNED_SAMPLES_DIR',tmp_path/'samples')
    f,ui=create();f.save_samples=True
    recognize(f,mem=UNCERTAIN);assert f.confirm_single_type() and f.select('cai_thia')
    assert not list((tmp_path/'samples').glob('*/*.jpg'))
    assert f.confirm();assert not f.confirm()
    sample=next((tmp_path/'samples/cai_thia').glob('*.jpg'))
    metadata=json.loads(sample.with_suffix('.json').read_text())
    assert metadata['product_id']==40 and metadata['product_code']=='cai_thia'
    assert sample.read_bytes()==source.read_bytes()
    assert len(list((tmp_path/'samples').glob('*/*.jpg')))==1


def test_sqlite_failure_during_manual_confirmation_does_not_report_success():
    f,ui=create();recognize(f,mem=UNCERTAIN);assert f.confirm_single_type() and f.select('cai_thia')
    from cart_service import CartError
    with patch.object(f.cart,'add',side_effect=CartError('Cannot save')):
        assert not f.confirm()
    assert f.phase=='ERROR' and ui.get_state()['state']=='ERROR'
    assert not f.cart.snapshot()['items']


def test_http_attestation_is_bound_to_current_stable_cycle():
    server=UIServer(port=0);f,_=create(server);server.set_action_handler(f);server.start()
    def post(path,context):
        with urlopen(Request(server.url+path,data=json.dumps(context).encode(),method='POST')) as r:
            return json.load(r)
    try:
        recognize(f,mem=UNCERTAIN)
        state=server.get_state();context={k:state[k] for k in ('session_id','revision','cycle_token')}
        assert post('/api/confirm-single-type',context)['accepted']
        assert post('/api/select-product',{**context,'product_code':'cai_thia'})['accepted']
        f.empty()
        with pytest.raises(HTTPError) as error:post('/api/confirm-single-type',context)
        assert error.value.code==409
        assert server.get_state()['state']=='IDLE'
        recognize(f,pred={**PRED,'detections':PRED['detections']+[
            dict(label='tomato',confidence=.95,bbox=[90,1,150,80])]})
        current=server.get_state();hard_context={k:current[k] for k in ('session_id','revision','cycle_token')}
        with pytest.raises(HTTPError) as error:post('/api/confirm-single-type',hard_context)
        assert error.value.code==409 and f.phase=='MULTI_CLASS'
    finally:server.stop()
