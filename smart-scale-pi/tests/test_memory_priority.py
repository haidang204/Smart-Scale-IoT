"""Tentative preview must preserve identity, scene vetoes and explicit Add."""
import copy
from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image

from kiosk_flow import KioskFlow
from recognition_policy import MemoryPriorityPolicy,MemoryPreviewPolicy,memory_priority_preview_evidence,detection_geometry
from mixture_detection import ObjectHomogeneityVerifier
from ui_server import UIState
from test_memory_preview import result
from test_online_enrollment import PRODUCTS
from test_object_homogeneity import Extractor,det,scene


def run(confidence=.409,nearest=.8635,enabled=True,change=None):
    memory=result(nearest);prediction=dict(label='carrot',confidence=confidence,source_status='OK',
        detections=[det([280,95,415,183],confidence,'carrot')])
    f=KioskFlow(UIState(),None,copy.deepcopy(PRODUCTS),save_samples=False,retrieval_ui=True,
        preview_policy=MemoryPreviewPolicy(True),coverage_enabled=True,homogeneity_enabled=True,
        priority_policy=MemoryPriorityPolicy(enabled))
    f.empty();cycle=f.begin(70);f.attach_capture(cycle,'images/current.jpg')
    binding=dict(cycle_id=cycle,image_path='images/current.jpg')
    prediction.update(foreground_coverage=dict(version='foreground_coverage_v2',usable=True,
        status='uncertain',reason='UNEXPLAINED_FOREGROUND',**binding),
        object_homogeneity=dict(version='object_homogeneity_v1',usable=True,status='consistent',**binding),
        foreground_scene=dict(version='foreground_scene_v1',eligible=True,
            reason='COHERENT_BODY_WITH_APPEARANCE_AGREEMENT',**binding))
    if change:change(f,prediction,memory)
    f.recognized(cycle,prediction,'images/current.jpg',memory)
    return f,prediction,memory,cycle


@pytest.mark.parametrize('confidence,nearest',[(0,.85),(.4499,.85),(.45,.88),(.6499,.88),(.65,.90),(.7999,.90)])
def test_tier_boundaries_and_explicit_add(confidence,nearest):
    f,_,_,_=run(confidence,nearest)
    assert f.phase=='PREVIEW' and f._recognition_source=='MEMORY_PREVIEW'
    assert f.candidate['product_code']=='new_item'
    assert not f.cart.snapshot()['items'] and not f.cart.outbox_records()
    assert f.confirm() and not f.confirm()
    assert len(f.cart.snapshot()['items'])==1 and not f.cart.outbox_records()


@pytest.mark.parametrize('confidence,nearest',[(.45,.879),(.65,.899),(.8,.99)])
def test_below_tier_or_high_yolo_cannot_bypass_conflict_policy(confidence,nearest):
    assert run(confidence,nearest)[0]._recognition_source!='MEMORY_PREVIEW'


@pytest.mark.parametrize('failure',['inactive','id','query','single_sku_bank','margin','unconfirmed',
    'memory_error','yolo_error','local_conflict','mixture','stale_scene','stale_fg','stale_hg','unverified_scene'])
def test_no_preview_for_invalid_identity_stale_or_conflicting_evidence(failure):
    def change(f,p,m):
        if failure=='inactive':f.reference_products[0]['is_active']=False
        if failure=='id':m['candidates'][0]['product_id']=999
        if failure=='query':m['preview_query_validated']=False
        if failure=='single_sku_bank':m['candidates']=m['candidates'][:1]
        if failure=='margin':m['candidates'][1]['nearest_similarity']=.84
        if failure=='unconfirmed':m['candidates'][0]['nearest_identity_confirmed']=False
        if failure=='memory_error':m['scene_checked']=False
        if failure=='yolo_error':p['source_status']='FAILED'
        if failure=='local_conflict':m['objects']=[dict(status='suggest',candidate=m['candidates'][1])]
        if failure=='mixture':m['mixture_checked']=True
        if failure.startswith('stale_'):
            field={'stale_scene':'foreground_scene','stale_fg':'foreground_coverage','stale_hg':'object_homogeneity'}[failure]
            p[field]['cycle_id']-=1
        if failure=='unverified_scene':p['foreground_scene']['eligible']=False
    f,_,_,_=run(change=change)
    assert f._recognition_source!='MEMORY_PREVIEW' and not f.cart.snapshot()['items']


def test_hard_mixed_and_late_ai_keep_guards():
    def mixed(f,p,m):
        p['detections']=[det([100,100,200,200],.9,'carrot'),det([350,100,450,200],.9,'tomato')]
    assert run(change=mixed)[0].phase=='MULTI_CLASS'
    f,p,m,cycle=run(enabled=False)
    assert f.confirm_single_type() and f.select('native')
    f.priority_policy=MemoryPriorityPolicy(True)
    f.recognized(cycle,p,'images/current.jpg',m)
    assert f.candidate['product_code']=='native' and f._manual_selection


def test_rollback_and_weak_yolo_hidden():
    f,p,m,_=run()
    assert f._suggestions(p,m)==[]  # Preview has no forced Top-K choice.
    from recognition_policy import yolo_ui_eligible
    assert not yolo_ui_eligible(p['detections'][0],m,PRODUCTS)
    assert run(enabled=False)[0].phase=='UNCERTAIN_MIXTURE'


def foreground(mask):
    return dict(version='foreground_coverage_v2',usable=True,single_region_observed=True,mask=mask)


def test_connected_foreground_does_not_clear_distinct_or_disagreeing_regions():
    mask=np.zeros((120,160),bool);mask[20:80,30:110]=True
    rgb=Image.new('RGB',(640,480),'white');v=ObjectHomogeneityVerifier(Extractor())
    hg=dict(usable=True,reason='NO_WITHIN_SCENE_DISAGREEMENT',embedding_calls=0)
    evidence=v.analyze_scene(rgb,[det([120,80,230,300]),det([330,80,440,300])],foreground(mask),hg)
    assert not evidence['eligible'] and evidence['reason']=='SPATIALLY_DISTINCT_DETECTOR_REGIONS'
    hg['reason']='REGION_APPEARANCE_DISAGREEMENT'
    assert not v.analyze_scene(rgb,[det([120,80,440,300])],foreground(mask),hg)['eligible']


def test_competing_classes_on_different_partial_regions_keep_guard_even_when_connected():
    mask=np.zeros((120,160),bool);mask[20:80,30:110]=True
    hg=dict(usable=True,reason='NO_WITHIN_SCENE_DISAGREEMENT',embedding_calls=1)
    boxes=[det([120,80,320,300],.7,'carrot'),det([220,80,440,300],.4,'tomato')]
    r=ObjectHomogeneityVerifier(Extractor()).analyze_scene(
        Image.new('RGB',(640,480),'white'),boxes,foreground(mask),hg)
    assert not r['eligible'] and r['reason']=='UNRESOLVED_CROSS_CLASS_REGIONS'
    def change(f,p,m):p['detections']=boxes
    assert run(.7,.99,change=change)[0]._recognition_source!='MEMORY_PREVIEW'


def test_partial_boxes_and_duplicate_views_require_additional_scene_features():
    mask=np.zeros((120,160),bool);mask[20:70,50:100]=True
    rgb=scene([([200,80,400,280],(90,40,70))])
    hg=dict(usable=True,reason='OVERLAPPING_REGIONS_UNVERIFIED',embedding_calls=3)
    boxes=[det([210,90,310,200]),det([250,90,380,200])]
    v=ObjectHomogeneityVerifier(Extractor())
    r=v.analyze_scene(rgb,boxes,foreground(mask),hg)
    assert r['eligible'] and r['embedding_calls']==2
    hg['embedding_calls']=5
    assert not v.analyze_scene(rgb,boxes,foreground(mask),hg)['eligible']
    fg=foreground(mask);fg['single_region_observed']=False
    assert not v.analyze_scene(rgb,boxes,fg,hg)['eligible']


def test_touching_different_appearance_is_not_certified_by_one_component():
    mask=np.zeros((120,160),bool);mask[20:70,35:115]=True
    rgb=scene([([140,80,299,280],(220,20,20)),([300,80,460,280],(30,180,30))])
    hg=dict(usable=True,reason='NO_WITHIN_SCENE_DISAGREEMENT',embedding_calls=1)
    r=ObjectHomogeneityVerifier(Extractor([[1,0],[0,1]])).analyze_scene(
        rgb,[det([140,80,460,280])],foreground(mask),hg)
    assert not r['eligible'] and r['histogram_distance']>.45


def test_trial_configuration_is_separate_and_invalid_values_fail_to_defaults():
    with patch('backend_service._setting',side_effect=lambda k:{
        'PRODUCT_MEMORY_PRIORITY_PREVIEW_ENABLED':'true','PRODUCT_MEMORY_PRIORITY_WEAK_NEAREST':'nan',
        'PRODUCT_MEMORY_PRIORITY_MEDIUM_NEAREST':'.2'}.get(k,'')):
        p=MemoryPriorityPolicy.from_environment()
    assert p==MemoryPriorityPolicy(True)
