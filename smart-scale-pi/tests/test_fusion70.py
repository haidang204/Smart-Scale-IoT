"""Decision table regressions; actual image acceptance is evaluated separately."""
import copy
from unittest.mock import patch

import pytest

from kiosk_flow import KioskFlow
from recognition_policy import Fusion70Policy,MemoryPreviewPolicy,MemoryPriorityPolicy
from ui_server import UIState
from test_memory_preview import result
from test_online_enrollment import PRODUCTS


def detection(confidence=.9,label='carrot',box=None):
    return dict(label=label,confidence=confidence,bbox=box or [180,100,350,270])


def run(confidence=.4,nearest=.72,memory=True,change=None,enabled=True):
    mem=result(nearest) if memory else None
    if mem:
        mem['candidates'][1]['nearest_similarity']=.50
        mem['candidates'][0]['similarity']=nearest-.01
    products=copy.deepcopy(PRODUCTS)+[dict(id=903,product_code='other_native',name='Other native',
        ai_label='tomato',price_per_kg=30000,is_active=True)]
    ui=UIState();f=KioskFlow(ui,None,products,save_samples=False,retrieval_ui=True,
        preview_policy=MemoryPreviewPolicy(True,.99),priority_policy=MemoryPriorityPolicy(True,.99,.99,.99),
        coverage_enabled=True,homogeneity_enabled=True,conflict_preview_enabled=True,
        fusion70_policy=Fusion70Policy(enabled))
    f.empty();cycle=f.begin(133.4);f.attach_capture(cycle,'images/current.jpg')
    bind=dict(cycle_id=cycle,image_path='images/current.jpg')
    pred=dict(label='carrot' if confidence else None,confidence=confidence,source_status='OK',
        detections=[detection(confidence)] if confidence else [],
        foreground_coverage=dict(version='foreground_coverage_v2',usable=True,status='uncertain',
            reason='UNEXPLAINED_FOREGROUND',boundary=False,explained_fraction=.9432,**bind),
        object_homogeneity=dict(version='object_homogeneity_v1',usable=True,status='consistent',
            reason='NO_WITHIN_SCENE_DISAGREEMENT',**bind),
        foreground_scene=dict(version='foreground_scene_v1',eligible=True,**bind))
    if change:change(f,pred,mem)
    f.recognized(cycle,pred,'images/current.jpg',mem)
    return f,ui,pred,mem,cycle


@pytest.mark.parametrize('confidence,nearest',[(0,.70),(.40,.7247),(.6999,.70),(.58,.9275)])
def test_memory_below_previous_floors_and_no_detector_can_preview(confidence,nearest):
    f,ui,_,_,_=run(confidence,nearest)
    assert f.phase=='PREVIEW' and f.candidate['product_code']=='new_item'
    assert f._recognition_source=='MEMORY_PREVIEW'
    assert ui.get_state()['uncertainty_kind']=='PREVIEW'
    assert not f.single_type_confirmed and not f.cart.snapshot()['items']
    assert f.confirm() and not f.confirm()
    assert len(f.cart.snapshot()['items'])==1 and not f.cart.outbox_records()


def test_one_confirmed_sample_needs_no_support_or_mean_gate():
    def change(f,p,m):
        m['candidates'][0].update(sample_count=1,confirmed_identity_count=1,similarity=.69,support_count=0)
    assert run(0,.71,change=change)[0].phase=='PREVIEW'


def test_both_high_different_identity_is_direct_choice_not_mixture():
    def competing(f,p,m):p['detections'].append(detection(.5057,'tomato',[182,101,350,269]))
    f,ui,p,m,c=run(.8992,.8820,change=competing)
    assert f.phase=='LOW_CONFIDENCE' and not f.mixture_blocked
    assert ui.get_state()['uncertainty_kind']=='IDENTITY_UNCERTAIN'
    assert {r['product_code'] for r in ui.get_state()['suggestions']}=={'new_item','native'}
    assert f.select('new_item') and not f.single_type_confirmed
    assert not f.cart.snapshot()['items'] and f.confirm()
    f.recognized(c,p,'images/current.jpg',m)
    assert f.final_product_code=='new_item' and len(f.cart.snapshot()['items'])==1


def test_agreement_and_yolo_only_are_separate_sources():
    def agree(f,p,m):
        f.reference_products[0]['ai_label']='carrot';f.reference_products[1]['ai_label']='banana'
    assert run(.70,.72,change=agree)[0]._recognition_source=='FUSION_AGREEMENT'
    f,_,_,_,_=run(.70,memory=False)
    assert f.phase=='PREVIEW' and f.candidate['product_code']=='native' and f._recognition_source=='YOLO'
    f,_,_,_,_=run(.70,.60)
    assert f.phase=='PREVIEW' and f.candidate['product_code']=='native'


@pytest.mark.parametrize('confidence,nearest',[(.69,.6999),(0,.6999)])
def test_both_below_threshold_have_no_unearned_preview(confidence,nearest):
    f,ui,_,_,_=run(confidence,nearest)
    assert f.phase=='LOW_CONFIDENCE' and not f.mixture_blocked
    assert ui.get_state()['suggestions']==[] and not f.confirm()


@pytest.mark.parametrize('failure',['margin','one_sku','unconfirmed','inactive','wrong_id','query',
    'stale_scene','stale_coverage','stale_homogeneity','memory_source','yolo_source','local_memory','scene',
    'homogeneity','mixture','capture','cycle'])
def test_invalid_or_unresolved_evidence_cannot_preview(failure):
    def change(f,p,m):
        if failure=='margin':m['candidates'][1]['nearest_similarity']=.71
        if failure=='one_sku':m['candidates']=m['candidates'][:1]
        if failure=='unconfirmed':m['candidates'][0]['nearest_identity_confirmed']=False
        if failure=='inactive':f.reference_products[0]['is_active']=False
        if failure=='wrong_id':m['candidates'][0]['product_id']=999
        if failure=='query':m['preview_query_validated']=False
        if failure.startswith('stale_'):
            field={'stale_scene':'foreground_scene','stale_coverage':'foreground_coverage','stale_homogeneity':'object_homogeneity'}[failure]
            p[field]['cycle_id']-=1
        if failure=='memory_source':m['scene_checked']=False
        if failure=='yolo_source':p['source_status']='FAILED'
        if failure=='local_memory':m['objects']=[dict(status='suggest',candidate=m['candidates'][1])]
        if failure=='scene':p['foreground_scene']['eligible']=False
        if failure=='homogeneity':p['object_homogeneity'].update(status='uncertain',reason='REGION_APPEARANCE_DISAGREEMENT')
        if failure=='mixture':m.update(mixture_checked=True,status='uncertain_mixture')
        if failure=='capture':f.image_path='images/other.jpg'
        if failure=='cycle':f.cycle_token=None
    f,_,_,_,_=run(change=change)
    assert f.phase!='PREVIEW' and not f.confirm() and not f.cart.snapshot()['items']


@pytest.mark.parametrize('quality',['boundary','lighting','reference'])
def test_quality_uncertainty_is_not_a_mixture_accusation(quality):
    def change(f,p,m):
        if quality=='boundary':p['foreground_coverage']['boundary']=True
        else:p['foreground_coverage'].update(usable=False,reason='COVERAGE_LIGHTING_DRIFT' if quality=='lighting' else 'CALIBRATION_UNAVAILABLE')
    f,ui,_,_,_=run(change=change)
    assert f.phase=='ERROR' and ui.get_state()['uncertainty_kind']=='IMAGE_QUALITY_UNCERTAIN'
    assert not ui.get_state()['manual_selection_available'] and not f.confirm()


@pytest.mark.parametrize('kind',['hard','same_class_disagreement','distinct_weak_classes'])
def test_mixed_scene_evidence_is_never_identity_choice(kind):
    def change(f,p,m):
        if kind=='hard':p['detections']=[detection(.9),detection(.9,'tomato',[400,100,510,230])]
        if kind=='same_class_disagreement':p['object_homogeneity'].update(status='uncertain',reason='REGION_APPEARANCE_DISAGREEMENT')
        if kind=='distinct_weak_classes':p['detections']=[detection(.68),detection(.5,'tomato',[400,100,510,230])]
    f,ui,_,_,_=run(0,.99,change=change)
    assert f.phase in {'MULTI_CLASS','UNCERTAIN_MIXTURE'} and not f.confirm()
    assert not f._suggestions({},None) and not f.cart.snapshot()['items']


def test_same_sku_multiple_objects_retain_preview_with_verified_appearance():
    def change(f,p,m):
        p['detections']=[detection(.9),detection(.9,'carrot',[400,100,510,230])]
        p['foreground_coverage']['status']='verified';p['foreground_scene']['eligible']=False
    assert run(.9,memory=False,change=change)[0].phase=='PREVIEW'


def test_rollback_and_manual_selection_are_preserved():
    assert run(.4,.72,enabled=False)[0].phase!='PREVIEW'
    f,_,p,m,c=run(.9,.8)
    assert f.select('new_item')
    f.recognized(c,p,'images/current.jpg',None)
    assert f.candidate['product_code']=='new_item' and f._manual_selection


def test_defaults_are_off_and_do_not_change_strong_or_detector_gates():
    with patch('backend_service._setting',return_value=''):
        assert Fusion70Policy.from_environment()==Fusion70Policy(False,.70,.70,.10)
    with patch('backend_service._setting',return_value='true'):
        assert Fusion70Policy.from_environment().enabled


def test_factory_forces_calibrated_v2_only_for_explicit_fusion_flag():
    from mixture_detection import ForegroundCoverageVerifier,ForegroundVerificationV2
    with patch('mixture_detection._setting',side_effect=lambda key:
        'true' if key=='PRODUCT_MEMORY_FUSION_70_ENABLED' else ''):
        verifier=ForegroundCoverageVerifier.from_environment()
    assert isinstance(verifier,ForegroundVerificationV2)
    assert verifier.policy.shadow_quantization_tolerance==1/255
    assert verifier.policy.image_calibration
    assert not verifier.reference.usable


@pytest.mark.parametrize('bad',[float('nan'),float('inf'),-1,1.1,'broken'])
def test_invalid_yolo_output_cannot_grant_preview(bad):
    def change(f,p,m):p['confidence']=bad
    assert run(change=change)[0].phase!='PREVIEW'


def test_failed_memory_does_not_reuse_candidate_and_yolo_can_work_independently():
    def change(f,p,m):m['source_status']='FAILED'
    assert run(0,.99,change=change)[0].phase=='LOW_CONFIDENCE'
    f,_,_,_,_=run(.95,.99,change=change)
    assert f.phase=='PREVIEW' and f.candidate['product_code']=='native'


@pytest.mark.parametrize('colour',[(20,20,20),(245,245,245),(150,150,150)])
@pytest.mark.parametrize('box',[[380,180,440,260],[0,180,90,260]])
def test_quantization_tolerance_keeps_real_neutral_or_edge_regions(colour,box):
    from mixture_detection import ForegroundVerificationV2,ForegroundV2Policy
    from test_object_homogeneity import reference,scene
    fg=ForegroundVerificationV2(reference(),ForegroundV2Policy(shadow_quantization_tolerance=1/255,image_calibration=True)).analyze(
        scene([([200,100,300,220],(190,20,20)),(box,colour)]),[detection(.9,box=[200,100,300,220])],return_mask=True)
    x1,y1,x2,y2=box
    assert fg['mask'][int(y1/4):int(y2/4),int(x1/4):int(x2/4)].any()
    assert fg['status']=='uncertain'


def test_debug_export_keeps_exact_rgb_without_modifying_query_or_mask(tmp_path):
    import numpy as np
    from PIL import Image
    from main import save_foreground_debug
    path=tmp_path/'query.jpg';rgb=Image.new('RGB',(640,480),(30,100,170));rgb.save(path)
    original=path.read_bytes();mask=np.zeros((120,160),bool);mask[20:30,40:50]=True
    assert save_foreground_debug(path,rgb,dict(mask=mask))>=0
    assert Image.open(tmp_path/'query_fusion_rgb.png').tobytes()==rgb.tobytes()
    assert path.read_bytes()==original and mask.sum()==100
    assert save_foreground_debug(tmp_path/'missing'/'query.jpg',rgb,{})>=0


def test_image_calibration_excludes_unknown_body_only_when_detector_has_no_regions():
    from mixture_detection import ForegroundVerificationV2,ForegroundV2Policy
    from test_object_homogeneity import reference,scene
    box=[370,100,550,320];rgb=scene([(box,(20,20,20))])
    v=ForegroundVerificationV2(reference(),ForegroundV2Policy(image_calibration=True))
    fg=v.analyze(rgb,[],return_mask=True)
    assert 'image_calibration_pixels' in fg and fg['mask'][40:60,100:120].any()
    # Existing bbox calibration remains unchanged instead of applying a
    # different illumination fit to an already protected object region.
    observed=v.analyze(rgb,[detection(.4,box=box)],return_mask=True)
    assert 'image_calibration_pixels' not in observed


def test_unclassified_edge_residual_is_not_reported_as_clipped_product():
    def change(f,p,m):
        p['foreground_coverage'].update(boundary=True,
            boundary_evidence_version='boundary_provenance_v1',clipping_suspected=False)
    f,ui,_,_,_=run(0,.8132,change=change)
    assert f.phase=='ERROR' and not f.confirm()
    assert f._fusion70_diagnostic['image_quality_status']=='UNVERIFIED_BOUNDARY_SOURCE'
    assert f._recognition_reason=='BOUNDARY_FOREGROUND_SOURCE_UNVERIFIED'
    assert not f.cart.snapshot()['items']


def test_supported_body_at_boundary_still_blocks_even_perfect_memory():
    def change(f,p,m):
        p['foreground_coverage'].update(boundary=True,
            boundary_evidence_version='boundary_provenance_v1',clipping_suspected=True)
    f,_,_,_,_=run(0,.999,change=change)
    assert f.phase=='ERROR' and not f.confirm()
    assert f._fusion70_diagnostic['image_quality_status']=='POSSIBLE_CLIPPING'


@pytest.mark.parametrize('boxes,expected',[
    ([([0,170,100,290],(20,20,20))],True),
    ([([0,170,100,290],(245,245,245))],False),
    ([([0,0,640,24],(80,70,50)),([260,150,340,280],(20,20,20))],False),
])
def test_detector_free_boundary_provenance_keeps_every_foreground_pixel(boxes,expected):
    from mixture_detection import ForegroundVerificationV2,ForegroundV2Policy
    from test_object_homogeneity import reference,scene
    v=ForegroundVerificationV2(reference(),ForegroundV2Policy(image_calibration=True))
    fg=v.analyze(scene(boxes),[],return_mask=True)
    assert fg['usable'] and fg['boundary']
    assert fg['clipping_suspected']==expected
    assert fg['boundary_regions'] and not fg['single_region_observed']
    assert fg['mask'].any() and not fg['memory_scene_eligible']


def test_detector_support_can_flag_edge_body_beside_an_interior_body():
    from mixture_detection import ForegroundVerificationV2,ForegroundV2Policy
    from test_object_homogeneity import reference,scene
    edge=[0,170,100,290]
    fg=ForegroundVerificationV2(reference(),ForegroundV2Policy(image_calibration=True)).analyze(
        scene([(edge,(20,20,20)),([260,150,340,280],(190,20,20))]),
        [detection(.9,box=edge)],return_mask=True)
    assert fg['boundary'] and fg['clipping_suspected']
    assert any(c['detector_support'] for c in fg['boundary_regions'])


def test_unknown_edge_keeps_mixed_guard_priority():
    def change(f,p,m):
        p['detections']=[detection(.95,'carrot',[10,100,100,200]),
                         detection(.95,'tomato',[400,100,500,200])]
        p['foreground_coverage'].update(boundary=True,
            boundary_evidence_version='boundary_provenance_v1',clipping_suspected=False)
    f,_,_,_,_=run(.95,.99,change=change)
    assert f.phase=='MULTI_CLASS' and not f.confirm()
