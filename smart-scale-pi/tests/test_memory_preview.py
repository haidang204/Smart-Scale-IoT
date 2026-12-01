"""Preview is one confirmed view plus scene gates, never an automatic cart addition."""
import copy
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image
from kiosk_flow import KioskFlow,ROOT
from recognition_policy import MemoryPreviewPolicy,yolo_ui_eligible
from product_memory import ProductMemory
from ui_server import UIState
from test_online_enrollment import PRODUCTS,Extractor,sample


def result(nearest=.956,count=2):
    candidate=dict(product_code='new_item',product_id=901,similarity=.938,
        nearest_similarity=nearest,sample_count=count,confirmed_identity_count=count,
        nearest_identity_confirmed=True,support_count=1,corrected_labels=['carrot'])
    other=dict(product_code='native',product_id=902,similarity=.65,nearest_similarity=.68,
               confirmed_identity_count=0,sample_count=1)
    return dict(status='suggest',candidate=candidate,candidates=[candidate,other],margin=.28,
        proposal_eligible=True,proposal_margin=.27,suggest_threshold=.8,
        scene_checked=True,objects=[],preview_query_validated=True,
        query_image_path=str((ROOT/'images/current.jpg').resolve()),
        retrieval_candidates=[{**candidate,'suggestion_eligible':True}])


def run(memory=None,prediction=None,products=None,enabled=True):
    pred=prediction or dict(label='carrot',class_name='carrot',confidence=.3597,
        detections=[dict(label='carrot',confidence=.3597,bbox=[362,9,451,49])])
    f=KioskFlow(UIState(),None,products or PRODUCTS,save_samples=False,retrieval_ui=True,
                preview_policy=MemoryPreviewPolicy(enabled))
    f.empty();cycle=f.begin(71.6);f.attach_capture(cycle,'images/current.jpg')
    f.recognized(cycle,pred,'images/current.jpg',memory)
    return f,pred,cycle


@pytest.mark.parametrize('nearest,count',[(.9088,1),(.9557,2),(.99,1)])
def test_one_or_two_confirmed_views_preview_and_add_requires_click(nearest,count):
    f,pred,cycle=run(result(nearest,count))
    assert f.phase=='PREVIEW' and f.candidate['product_code']=='new_item'
    assert f._recognition_source=='MEMORY_PREVIEW'
    assert not f.cart.snapshot()['items'] and not f.cart.outbox_records()
    assert f.confirm() and not f.confirm()
    assert len(f.cart.snapshot()['items'])==1 and not f.cart.outbox_records()


def test_rollback_and_medium_evidence_stay_manual_without_weak_yolo_card():
    for enabled,memory in [(False,result()),(True,result(.85))]:
        f,pred,_=run(memory,enabled=enabled)
        assert f.phase=='LOW_CONFIDENCE'
        assert [r['product']['product_code'] for r in f._suggestions(pred,memory)]==['new_item']


@pytest.mark.parametrize('change,reason',[
    ('margin','MARGIN_UNAVAILABLE'),('identity','UNCONFIRMED_NEAREST_VIEW'),
    ('image','QUERY_IMAGE_UNVERIFIED'),('query_path','QUERY_IMAGE_UNVERIFIED'),
    ('low_margin','LOW_NEAREST_MARGIN'),('error','YOLO_FAILED_SCENE_UNVERIFIED'),
    ('objects','UNRESOLVED_MEMORY_REGIONS'),('mixture','MIXTURE_VERIFIER_GUARD_REQUIRED'),
    ('conflicting_object','UNRESOLVED_MEMORY_REGIONS'),
])
def test_preview_refuses_incomplete_evidence(change,reason):
    mem=result()
    if change=='margin':mem['candidates']=mem['candidates'][:1]
    if change=='identity':mem['candidates'][0]['nearest_identity_confirmed']=False
    if change=='image':mem['preview_query_validated']=False
    if change=='query_path':mem['query_image_path']=str(ROOT/'images/other.jpg')
    if change=='low_margin':mem['candidates'][1]['nearest_similarity']=.94
    if change=='error':mem['source_status']='YOLO_UNAVAILABLE'
    if change=='mixture':mem['mixture_checked']=True
    if change=='objects':mem['scene_checked']=False
    if change=='conflicting_object':mem['objects']=[dict(status='suggest',candidate=mem['candidates'][1])]
    f,_,_=run(mem)
    assert f._recognition_source!='MEMORY_PREVIEW' and f._preview_diagnostic['reason']==reason


@pytest.mark.parametrize('confidence',[.65,.95])
def test_strong_conflict_keeps_manual_choice(confidence):
    pred=dict(label='carrot',confidence=confidence,
              detections=[dict(label='carrot',confidence=confidence,bbox=[100,100,300,300])])
    f,_,_=run(result(.99),pred)
    assert f.phase=='UNCERTAIN_MIXTURE' and f._recognition_source!='MEMORY_PREVIEW'
    assert f._preview_diagnostic['reason']=='STRONG_YOLO_CONFLICT_REQUIRES_VALIDATION'


@pytest.mark.parametrize('inactive,wrong_id',[(True,False),(False,True)])
def test_current_catalog_binding(inactive,wrong_id):
    products=copy.deepcopy(PRODUCTS)
    if inactive:products[0]['is_active']=False
    if wrong_id:products[0]['id']=999
    f,_,_=run(result(),products=products)
    assert f._recognition_source!='MEMORY_PREVIEW'


@pytest.mark.parametrize('same_class',[True,False])
def test_multiple_regions_including_weak_real_objects_never_bypassed(same_class):
    pred=dict(label='carrot',confidence=.4,detections=[
        dict(label='carrot',confidence=.4,bbox=[10,100,120,250]),
        dict(label='carrot' if same_class else 'tomato',confidence=.35,bbox=[300,100,420,250])])
    f,_,_=run(result(.99),pred)
    assert f._recognition_source!='MEMORY_PREVIEW' and not f.cart.snapshot()['items']


def test_same_region_competing_labels_and_invalid_geometry_keep_guard():
    pred=dict(label='carrot',confidence=.4,detections=[
        dict(label='carrot',confidence=.4,bbox=[10,100,120,250]),
        dict(label='tomato',confidence=.35,bbox=[10,100,120,250])])
    f,_,_=run(result(.99),pred)
    assert f.phase=='UNCERTAIN_MIXTURE'
    pred['detections'][0]['bbox']=[0,0,0,0]
    assert run(result(.99),pred)[0]._recognition_source!='MEMORY_PREVIEW'


def test_late_ai_cannot_replace_manual_choice_and_failed_source_stays_guarded():
    f,pred,cycle=run(result(.85))
    assert f.open_catalog() and f.select('native')
    f.recognized(cycle,pred,'images/current.jpg',result(.99))
    assert f.candidate['product_code']=='native'
    pred['source_status']='FAILED'
    assert run(result(.99),pred)[0].phase=='UNCERTAIN_MIXTURE'
    assert run(None)[0]._recognition_source!='MEMORY_PREVIEW'


def test_yolo_ui_candidate_threshold_is_separate_from_detection():
    for confidence,expected in [(.2789,False),(.3597,False),(.449,False),(.45,False),(.64,False),(.65,True)]:
        assert yolo_ui_eligible(dict(label='carrot',confidence=confidence),{},PRODUCTS)==expected
    mem=result();mem['candidates'][1].update(nearest_similarity=.85,confirmed_identity_count=1)
    assert yolo_ui_eligible(dict(label='carrot',confidence=.5),mem,PRODUCTS)


def test_query_validation_and_nearest_identity_come_from_real_metadata(tmp_path):
    path=sample(tmp_path)
    Image.effect_noise((640,480),30).convert('RGB').save(path)
    memory=ProductMemory(Extractor(),tmp_path)
    r=memory.match(path,PRODUCTS)
    assert r['preview_query_validated'] and r['candidates'][0]['nearest_identity_confirmed']
    assert r['query_image_path']==str(path.resolve())


def test_preview_configuration_has_separate_safe_floors():
    with patch('backend_service._setting',side_effect=lambda key:{
        'PRODUCT_MEMORY_PREVIEW_ENABLED':'true','PRODUCT_MEMORY_PREVIEW_NEAREST':'.70',
        'PRODUCT_MEMORY_PREVIEW_MARGIN':'nan'}.get(key,'')):
        p=MemoryPreviewPolicy.from_environment()
    assert p.enabled and p.nearest==.90 and p.margin==.08
