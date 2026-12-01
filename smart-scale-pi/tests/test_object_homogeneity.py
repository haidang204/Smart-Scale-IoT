"""Safety/flow regressions; real-scene quality is measured separately in replay."""
import copy
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image,ImageDraw,ImageFilter
from mixture_detection import ForegroundVerificationV2,ObjectHomogeneityVerifier
from recognition_policy import MemoryPreviewPolicy
from kiosk_flow import KioskFlow
from ui_server import UIState
from test_online_enrollment import PRODUCTS
from test_memory_preview import result


class Extractor:
    def __init__(self,vectors=None):self.vectors=iter(vectors or [[1,0,0]]*6);self.calls=0
    def extract_rgb(self,image):
        assert image.size==(224,224) and image.mode=='RGB'
        self.calls+=1;return next(self.vectors)


def reference():
    return SimpleNamespace(usable=True,background=Image.new('RGB',(640,480),(200,200,200)),
                           valid_until=datetime.now(timezone.utc)+timedelta(hours=1))


def det(box,confidence=.95,label='tomato'):
    return dict(bbox=box,confidence=confidence,label=label)


def scene(objects):
    rgb=reference().background.copy();draw=ImageDraw.Draw(rgb)
    for box,colour in objects:draw.rectangle(box,fill=colour)
    return rgb


def test_shape_alone_or_colour_alone_cannot_assert_different_skus():
    boxes=[[180,100,260,240],[350,130,450,220]]
    rgb=scene([(boxes[0],(190,20,20)),(boxes[1],(70,40,100))])
    hg=ObjectHomogeneityVerifier(Extractor()).analyze(rgb,[det(b) for b in boxes])
    assert hg['pairs'][0]['histogram_distance']>.45
    assert not hg['pairs'][0]['different'] and hg['status']=='consistent'
    # A contradictory embedding alone with identical appearance also cannot.
    rgb=scene([(b,(190,20,20)) for b in boxes])
    hg=ObjectHomogeneityVerifier(Extractor([[1,0,0],[0,1,0]])).analyze(rgb,[det(b) for b in boxes])
    assert not hg['pairs'][0]['different']


def test_two_independent_features_veto_without_inventing_unknown_sku():
    boxes=[[180,100,260,240],[350,130,450,220]]
    rgb=scene([(boxes[0],(190,20,20)),(boxes[1],(70,40,100))])
    hg=ObjectHomogeneityVerifier(Extractor([[1,0,0],[0,1,0]])).analyze(rgb,[det(b) for b in boxes])
    assert hg['status']=='uncertain' and hg['reason']=='REGION_APPEARANCE_DISAGREEMENT'
    assert hg['pairs'][0]['different'] and 'products' not in hg


def test_competing_labels_share_a_hypothesis_but_are_not_proof_of_purity():
    box=[200,100,350,290];rgb=scene([(box,(100,40,70))]);extractor=Extractor()
    hg=ObjectHomogeneityVerifier(extractor).analyze(rgb,[det(box,.92,'carrot'),det([202,102,349,289],.58)])
    assert len(hg['regions'])==1 and extractor.calls==1 and not hg['pairs']
    assert not hg['strong_pair_agreement'] and 'single_sku' not in hg


def test_chaining_and_occlusion_do_not_collapse_into_one_object():
    boxes=[[200,100,350,290],[240,120,390,310]]
    hg=ObjectHomogeneityVerifier(Extractor()).analyze(scene([(b,(190,20,20)) for b in boxes]),[det(b) for b in boxes])
    assert len(hg['regions'])==2 and hg['reason']=='OVERLAPPING_REGIONS_UNVERIFIED'


@pytest.mark.parametrize('colour',[(20,20,20),(245,245,245),(150,150,150)])
@pytest.mark.parametrize('box',[[380,180,440,260],[0,180,90,260],[300,180,360,260]])
def test_shadow_filter_retains_dark_bright_neutral_and_edge_objects(colour,box):
    rgb=scene([([200,100,300,220],(190,20,20)),(box,colour)])
    fg=ForegroundVerificationV2(reference()).analyze(rgb,[det([200,100,300,220])],return_mask=True)
    assert fg['status']=='uncertain'
    x1,y1,x2,y2=box
    assert fg['mask'][int(y1/4):int(y2/4),int(x1/4):int(x2/4)].any()
    assert not fg['memory_scene_eligible']


def test_soft_cast_shadow_is_not_an_extra_unexplained_object():
    ref=reference();box=[230,100,330,230]
    shadow=Image.new('L',(640,480),0);ImageDraw.Draw(shadow).ellipse([200,140,340,290],fill=55)
    shadow=shadow.filter(ImageFilter.GaussianBlur(10))
    pixels=np.asarray(ref.background,dtype=float)-np.asarray(shadow)[...,None]
    rgb=Image.fromarray(pixels.astype('uint8'));ImageDraw.Draw(rgb).rectangle(box,fill=(100,40,70))
    fg=ForegroundVerificationV2(ref).analyze(rgb,[det(box)],return_mask=True)
    assert fg['shadow_fraction']>.1 and fg['mask'].sum()<fg['raw_mask'].sum()
    assert fg['status']=='verified' and fg['memory_scene_eligible']


def test_expired_calibration_and_invalid_geometry_fail_closed():
    ref=reference();ref.valid_until=datetime.now(timezone.utc)-timedelta(seconds=1)
    assert not ForegroundVerificationV2(ref).analyze(ref.background,[])['usable']
    rgb=scene([([200,100,300,220],(100,40,70))])
    fg=ForegroundVerificationV2(reference()).analyze(rgb,[det([-2,100,300,220])])
    assert not fg['usable'] and fg['reason']=='INVALID_DETECTION_GEOMETRY'


@pytest.mark.parametrize('failure',['limit','bad_vector','missing_model'])
def test_homogeneity_budget_and_extractor_failures_do_not_grant_acceptance(failure):
    box=[200,100,300,220];rgb=scene([(box,(100,40,70))]);extractor=Extractor()
    boxes=[det(box)]
    if failure=='limit':boxes=[det([i*80,100,i*80+40,220]) for i in range(7)]
    if failure=='bad_vector':extractor=Extractor([[float('nan'),0,0]])
    if failure=='missing_model':extractor=None
    hg=ObjectHomogeneityVerifier(extractor).analyze(rgb,boxes)
    assert not hg['usable'] and hg['status']=='uncertain' and hg['embedding_calls']<=6


def flow(*,kind='conflict',change=None,coverage_enabled=True,homogeneity_enabled=True,conflict_enabled=True,products=None):
    mem=copy.deepcopy(result(.956));mem['candidates'][0].update(confirmed_capture_count=2,confirmed_corrected_labels=['carrot'])
    pred=dict(label='carrot',confidence=.92,detections=[det([200,100,350,290],.92,'carrot'),det([202,102,349,289],.58)])
    f=KioskFlow(UIState(),None,products or PRODUCTS,save_samples=False,retrieval_ui=True,
        preview_policy=MemoryPreviewPolicy(True),coverage_enabled=coverage_enabled,
        conflict_preview_enabled=conflict_enabled,homogeneity_enabled=homogeneity_enabled)
    f.empty();cycle=f.begin(120);path='images/current.jpg';f.attach_capture(cycle,path)
    coverage=dict(version='foreground_coverage_v2',usable=True,status='verified',memory_scene_eligible=True,
                  cycle_id=cycle,image_path=path,single_region_observed=True)
    hg=dict(version='object_homogeneity_v1',usable=True,status='consistent',reason='NO_WITHIN_SCENE_DISAGREEMENT',
            cycle_id=cycle,image_path=path,strong_pair_agreement=False)
    if kind=='weak':pred=dict(label='carrot',confidence=.35,detections=[det([10,5,50,30],.35,'carrot')])
    if kind=='unknown':pred=dict(label=None,confidence=0,detections=[]);mem=None;coverage['status']='uncertain';hg['status']='not_applicable'
    pred.update(foreground_coverage=coverage,object_homogeneity=hg)
    if change:change(mem,pred,coverage,hg)
    f.recognized(cycle,pred,path,mem)
    return f,pred,mem,cycle


def test_conflict_resolves_only_with_foreground_and_within_scene_evidence_add_still_explicit():
    f,_,_,_=flow()
    assert f.phase=='PREVIEW' and f._recognition_source=='MEMORY_CONFLICT_PREVIEW'
    assert f.candidate['product_code']=='new_item' and not f.cart.snapshot()['items']
    assert f.confirm() and not f.confirm() and not f.cart.outbox_records()


@pytest.mark.parametrize('failure',['coverage','homogeneity','binding','version','objects','identity','sources','history'])
def test_conflict_missing_or_conflicting_evidence_retains_guard(failure):
    def change(m,p,c,h):
        if failure=='coverage':c['memory_scene_eligible']=False;c['status']='uncertain'
        if failure=='homogeneity':h.update(status='uncertain',reason='REGION_APPEARANCE_DISAGREEMENT')
        if failure=='binding':h['cycle_id']-=1
        if failure=='version':h['version']='untrusted'
        if failure=='objects':m['objects']=[dict(status='suggest',candidate=m['candidates'][1])]
        if failure=='identity':m['candidates'][0]['product_id']=999
        if failure=='sources':m['candidates'][0]['confirmed_capture_count']=1
        if failure=='history':m['candidates'][0]['confirmed_corrected_labels']=[]
    f,_,_,_=flow(change=change)
    assert f.phase!='PREVIEW'


def test_v2_does_not_grant_conflict_preview_without_homogeneity_flag():
    f,_,_,_=flow(homogeneity_enabled=False)
    assert f.phase=='UNCERTAIN_MIXTURE'


def test_single_unknown_object_is_manual_not_an_identity_or_mixture_claim():
    f,_,_,_=flow(kind='unknown')
    assert f.phase=='LOW_CONFIDENCE' and f.candidate is None
    assert not f.cart.snapshot()['items']


def test_weak_yolo_memory_preview_survives_and_late_ai_cannot_override_manual_choice():
    f,p,m,cycle=flow(kind='weak')
    assert f.phase=='PREVIEW' and f._recognition_source=='MEMORY_PREVIEW'
    assert f.select(PRODUCTS[1]['product_code'])
    chosen=f.candidate['product_code']
    f.recognized(cycle,p,'images/current.jpg',m)
    assert f.candidate['product_code']==chosen


def test_inactive_current_catalog_sku_cannot_conflict_preview():
    products=copy.deepcopy(PRODUCTS);products[0]['is_active']=False
    f,_,_,_=flow(products=products)
    assert f.phase!='PREVIEW'


@pytest.mark.parametrize('change,accepted',[
    ('all',True),('no_pair_agreement',False),('no_shadow_evidence',False),('detached_unknown',False),
    ('stale_coverage',False),('stale_homogeneity',False),('disabled',False),
])
def test_contact_shadow_requires_bound_spatial_and_independent_pair_evidence(change,accepted):
    def alter(m,p,c,h):
        p.update(label='carrot',confidence=.95,detections=[det([150,100,250,220],.95,'carrot'),
            det([360,130,470,250],.95,'carrot')])
        m.clear()  # No accepted Memory identity in this native-detector scene.
        c.update(status='uncertain',memory_scene_eligible=False,attached_shadow_residual_only=True)
        h['strong_pair_agreement']=True
        if change=='no_pair_agreement':h['strong_pair_agreement']=False
        if change in {'no_shadow_evidence','detached_unknown'}:c['attached_shadow_residual_only']=False
        if change=='stale_coverage':c['cycle_id']-=1
        if change=='stale_homogeneity':h['cycle_id']-=1
    f,_,_,_=flow(change=alter,homogeneity_enabled=change!='disabled',conflict_enabled=False)
    assert (f.phase=='PREVIEW')==accepted
    if accepted:
        assert f.candidate['product_code']=='native' and not f.cart.snapshot()['items']


def test_multiple_unknown_regions_cannot_take_single_object_manual_shortcut():
    def alter(m,p,c,h):
        c['single_region_observed']=False
    f,_,_,_=flow(kind='unknown',change=alter)
    assert f.phase=='UNCERTAIN_MIXTURE'


def test_one_large_box_covering_two_foreground_regions_does_not_certify_homogeneity():
    boxes=[[200,100,280,180],[350,200,430,280]]
    rgb=scene([(boxes[0],(190,20,20)),(boxes[1],(70,40,100))]);detection=det([180,80,460,300])
    fg=ForegroundVerificationV2(reference()).analyze(rgb,[detection],return_mask=True)
    hg=ObjectHomogeneityVerifier(Extractor()).analyze(rgb,[detection],fg)
    assert fg['component_count']==2 and not fg['memory_scene_eligible']
    assert hg['status']=='uncertain' and hg['reason']=='UNRESOLVED_FOREGROUND_REGIONS_WITHIN_BOX'
    assert hg['embedding_calls']==0
