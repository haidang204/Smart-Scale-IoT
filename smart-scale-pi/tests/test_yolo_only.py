"""Production-only policy and service tests; SQLite RAM, no devices or payments."""
import copy
from unittest.mock import patch

import pytest

from ai_worker import CLASS_NAMES, validate_model_files
from cart_service import CartService
from kiosk_flow import KioskFlow
from ui_server import UIState
from yolo_only import classify_scene, saleable_products


PRODUCTS = [dict(id=100+i, product_code='sku_'+label, name=label,
                 ai_label=label, price_per_kg=25000) for i,label in CLASS_NAMES.items()]
OUTSIDE = dict(id=900,product_code='cherry',name='Cherry',ai_label='cherry',price_per_kg=50000)


def box(label='carrot', confidence=.95, x=0, **extra):
    return dict(label=label,confidence=confidence,bbox=[x,0,x+80,80],**extra)


def prediction(*boxes, **extra):
    return dict(detections=list(boxes), class_name='top1-is-not-authority',confidence=.99,**extra)


def setup(products=None):
    cart = CartService(':memory:')
    ui = UIState(cart=cart)
    flow = KioskFlow(ui,None,products or PRODUCTS+[OUTSIDE],cart=cart,yolo_only=True)
    ui.set_catalog(flow.products)
    flow.empty()
    return cart,ui,flow


def recognize(flow, *boxes, weight='100.1', **extra):
    cycle=flow.begin(weight)
    flow.recognized(cycle,prediction(*boxes,**extra),'images/fixture.jpg',
                    dict(status='auto',candidate=dict(product_code='cherry',similarity=1)))


@pytest.mark.parametrize('identifier,label',CLASS_NAMES.items())
def test_each_class_requires_confirmation_and_no_memory_override(identifier,label):
    assert validate_model_files()['names'][identifier]==label
    cart,ui,flow=setup()
    recognize(flow,box(label,class_id=identifier))
    assert flow.phase=='PREVIEW' and flow.candidate['ai_label']==label
    assert not cart.snapshot()['items'] and ui.get_state().get('memory') is None
    assert flow.confirm() and not flow.confirm()
    assert cart.snapshot()['items'][0]['weight_g']=='100.1'


def test_many_same_class_weight_once_and_f09_increment_snapshot():
    cart,ui,flow=setup()
    for i,expected in enumerate((2502,2503)):
        flow.empty();recognize(flow,box(),box(x=180))
        assert ui.get_state()['preview_increment_amount_vnd']==expected
        assert flow.confirm()
    assert cart.snapshot()['total_amount']==5005
    assert cart.snapshot()['items'][0]['weight_g']=='200.2'


@pytest.mark.parametrize('labels',[['banana','carrot'],['banana','carrot','mango']])
def test_proven_mixture_no_bypass_and_weight_preserved(labels):
    cart,ui,flow=setup()
    recognize(flow,*(box(label,x=i*180) for i,label in enumerate(labels)),weight=396)
    assert flow.phase=='MULTI_CLASS' and ui.get_state()['weight_g']==396
    for action in (flow.confirm,flow.open_catalog,flow.retry,flow.confirm_single_type):assert not action()
    assert not flow.select(PRODUCTS[0]['product_code'])
    assert not cart.snapshot()['items']
    flow.empty();assert ui.get_state()['state']=='IDLE'


def test_overlapping_classes_uncertain_requires_attestation():
    cart,ui,flow=setup()
    recognize(flow,box('banana'),box('carrot'))
    assert flow.phase=='UNCERTAIN_MIXTURE'
    assert not flow.open_catalog() and not flow.select('sku_carrot')
    assert flow.confirm_single_type() and flow.select('sku_carrot') and flow.confirm()


@pytest.mark.parametrize('rows,extra',[
    ([],{}),([box(confidence=.4)],{}),([box(class_id=99)],{}),
    ([box('unknown')],{}),([box(confidence=float('nan'))],{}),
    ([box()],{'status':'AMBIGUOUS'}),([box()],{'source_status':'FAILED'}),
    ([dict(label='carrot',confidence=.99,bbox=[1,1,0,0])],{}),
])
def test_no_automatic_class_when_untrusted(rows,extra):
    cart,ui,flow=setup()
    recognize(flow,*rows,**extra)
    assert flow.phase=='LOW_CONFIDENCE' and flow.candidate is None
    assert not flow.confirm()
    assert flow.open_catalog() and flow.select('sku_carrot')
    assert not flow.select('cherry')


def test_catalog_filter_missing_id_mapping_inactive_and_invalid_price():
    rows=PRODUCTS+[OUTSIDE,dict(PRODUCTS[0],id=None),dict(PRODUCTS[0],is_active=False),
                   dict(PRODUCTS[0],ai_label=None),dict(PRODUCTS[0],price_per_kg=1.1)]
    assert saleable_products(rows)==PRODUCTS
    cart,ui,flow=setup([dict(PRODUCTS[0],ai_label=None)])
    recognize(flow,box('banana'))
    assert flow.phase=='LOW_CONFIDENCE' and not flow.products


def test_multiple_skus_never_pick_first_and_live_catalog_update_invalidates_preview():
    second=dict(PRODUCTS[1],id=501,product_code='other_carrot')
    cart,ui,flow=setup(PRODUCTS+[second])
    recognize(flow,box())
    assert flow.phase=='SELECT_PRODUCT' and flow.candidate is None
    assert not flow.select('sku_banana')
    assert flow.select('other_carrot')
    flow.apply_catalog([dict(second,price_per_kg=9999),OUTSIDE], 'revision2')
    assert flow.phase=='LOW_CONFIDENCE' and not flow.confirm()
    assert [p['product_code'] for p in flow.products]==['other_carrot']
    assert flow.select('other_carrot') and flow.confirm()
    assert cart.snapshot()['items'][0]['price_per_kg']==9999


def test_catalog_refresh_preserves_existing_price_snapshot_and_multi_sku_cart():
    cart,ui,flow=setup()
    recognize(flow,box());assert flow.confirm()
    flow.empty()
    flow.apply_catalog([dict(p,price_per_kg=9999) for p in PRODUCTS], 'new')
    recognize(flow,box())
    assert ui.get_state()['preview_increment_amount_vnd']==2503
    assert flow.confirm()
    flow.empty();recognize(flow,box('banana'));assert flow.confirm()
    assert len(cart.snapshot()['items'])==2
    assert cart.snapshot()['items'][0]['price_per_kg']==25000


def test_old_flags_and_manual_confirmation_cannot_enroll(monkeypatch):
    for flag in ['PREVIEW_ENABLED','PRIORITY_PREVIEW_ENABLED','FUSION_70_ENABLED',
                 'BACKGROUND_FREE_ENABLED','REGION_AWARE_ENABLED','MIXTURE_ENABLED',
                 'COVERAGE_ENABLED','HOMOGENEITY_ENABLED','CONFLICT_PREVIEW_ENABLED']:
        monkeypatch.setenv('PRODUCT_MEMORY_'+flag,'true')
    cart,ui,flow=setup()
    assert not flow.save_samples and not flow.retrieval_ui
    assert not flow.fusion70_policy.enabled and not flow.priority_policy.enabled
    assert not flow.coverage_enabled and not flow.homogeneity_enabled
    with patch('kiosk_flow.save_learned_sample',side_effect=AssertionError('enrollment')):
        recognize(flow)
        assert flow.select('sku_carrot') and flow.confirm()


def test_legacy_empty_cart_exit_only_on_explicit_action():
    cart,ui,flow=setup()
    old=cart.snapshot();old.pop('pricing_policy',None)
    import json
    cart._db.execute('UPDATE carts SET document=? WHERE session_id=?',(json.dumps(old),old['session_id']))
    before=cart.snapshot()
    assert ui.get_state()['pricing_ready'] is False
    assert cart.snapshot()==before
    assert flow.dispatch_action('cancel_session',dict(session_id=before['session_id'],revision=before['revision']))
    assert cart.snapshot()['session_id']!=before['session_id']
    assert ui.get_state()['pricing_ready'] is True


def test_old_outside_cart_preserved_but_checkout_blocked():
    cart,ui,flow=setup()
    old=cart.snapshot()
    cart.add(OUTSIDE,396,'old',old['session_id'],old['revision'])
    before=copy.deepcopy(cart.snapshot())
    flow.apply_catalog(PRODUCTS+[OUTSIDE],'new')
    assert cart.snapshot()==before
    assert flow._checkout_issues(before)


@pytest.mark.parametrize('quality',[
    dict(version='capture_quality_v1',usable=False,reason='IMAGE_UNINFORMATIVE',cycle_id=1,image_path='images/fixture.jpg'),
    dict(version='capture_quality_v1',usable=True,cycle_id=999,image_path='images/fixture.jpg'),
])
def test_independent_image_quality_guard_rejects_bad_or_stale_frame(quality):
    cart,ui,flow=setup()
    recognize(flow,box(),image_quality=quality)
    assert flow.phase=='ERROR' and not flow.confirm() and not flow.open_catalog()
