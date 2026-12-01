"""Synthetic safety regressions; these do not establish real-scene accuracy."""
import copy
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace

import pytest
from PIL import Image,ImageDraw
from mixture_detection import ForegroundCoverageVerifier
from kiosk_flow import KioskFlow
from recognition_policy import MemoryPreviewPolicy
from ui_server import UIState
from test_memory_preview import result
from test_online_enrollment import PRODUCTS


def reference():
    return SimpleNamespace(usable=True,background=Image.new('RGB',(640,480),(200,200,200)),
                           valid_until=datetime.now(timezone.utc)+timedelta(hours=1))


def scene(rectangles):
    im=reference().background.copy();draw=ImageDraw.Draw(im)
    for box,color in rectangles:draw.rectangle(box,fill=color)
    return im


def detection(box,confidence=.96,label='carrot'):
    # Detector boxes include an 8px interpolation/context border.
    x1,y1,x2,y2=box
    return dict(label=label,confidence=confidence,bbox=[max(0,x1-8),max(0,y1-8),min(640,x2+8),min(480,y2+8)])


def test_coverage_is_not_identity_even_when_every_object_has_same_yolo_class():
    boxes=[[180,120,260,220],[360,140,440,240]]
    rgb=scene([(boxes[0],(180,30,20)),(boxes[1],(80,50,95))])
    v=ForegroundCoverageVerifier(reference())
    r=v.analyze(rgb,[detection(b) for b in boxes])
    assert r['raw_box_coverage']>.95
    assert r['status']=='uncertain' and not r['memory_scene_eligible']
    # One huge box is no proof either: both colours remain in the region.
    r=v.analyze(rgb,[detection([160,100,460,260])])
    assert r['status']=='uncertain' and not r['memory_scene_eligible']


def test_repeated_uniform_objects_can_pass_coverage_without_counting_them_as_skus():
    boxes=[[180,120,260,220],[360,140,440,240]]
    r=ForegroundCoverageVerifier(reference()).analyze(scene([(b,(180,30,20)) for b in boxes]),
        [detection(b) for b in boxes])
    assert r['component_count']==2 and r['status']=='verified'
    assert not r['memory_scene_eligible']  # conflict branch is stricter


def test_unseen_or_weak_foreground_is_not_dropped():
    box=[200,120,280,220];other=[390,160,450,240]
    rgb=scene([(box,(180,30,20)),(other,(70,50,100))])
    for detections in ([detection(box)],[detection(box),detection(other,.3)]):
        r=ForegroundCoverageVerifier(reference()).analyze(rgb,detections)
        assert r['status']=='uncertain' and not r['memory_scene_eligible']


@pytest.mark.parametrize('failure',['absent','expired','pale','lighting','boundary'])
def test_unreliable_scene_fails_closed(failure):
    ref=reference();box=[220,130,300,230];rgb=scene([(box,(100,40,30))])
    if failure=='absent':ref.usable=False
    if failure=='expired':ref.valid_until=datetime.now(timezone.utc)-timedelta(seconds=1)
    if failure=='pale':rgb=scene([(box,(235,235,235))])
    if failure=='lighting':rgb=Image.new('RGB',(640,480),(255,255,255))
    if failure=='boundary':box=[290,0,360,100];rgb=scene([(box,(100,40,30))])
    r=ForegroundCoverageVerifier(ref).analyze(rgb,[detection(box)])
    assert r['status']=='uncertain' and not r['memory_scene_eligible']


def run(memory=None,*,change=None,enabled=True,coverage_enabled=True):
    memory=copy.deepcopy(memory if memory is not None else result(.956))
    candidate=memory['candidates'][0]
    candidate.update(confirmed_capture_count=2,confirmed_corrected_labels=['carrot'])
    prediction=dict(label='carrot',confidence=.92,detections=[detection([200,100,350,290],.92),
        detection([202,102,349,289],.58,'tomato')])
    f=KioskFlow(UIState(),None,PRODUCTS,save_samples=False,retrieval_ui=True,
        preview_policy=MemoryPreviewPolicy(True),coverage_enabled=coverage_enabled,conflict_preview_enabled=enabled)
    f.empty();cycle=f.begin(120);f.attach_capture(cycle,'images/current.jpg')
    coverage=dict(version='foreground_coverage_v1',cycle_id=cycle,image_path='images/current.jpg',
        usable=True,status='uncertain',memory_scene_eligible=True,reason='UNEXPLAINED_FOREGROUND_OR_APPEARANCE')
    prediction['foreground_coverage']=coverage
    if change:change(memory,prediction,coverage)
    f.recognized(cycle,prediction,'images/current.jpg',memory)
    return f


def test_active_conflict_preview_resolves_competing_labels_and_requires_add():
    f=run()
    assert f.phase=='PREVIEW' and f._recognition_source=='MEMORY_CONFLICT_PREVIEW'
    assert f.candidate['product_code']=='new_item' and not f.cart.snapshot()['items']
    assert f.confirm() and not f.confirm()
    assert len(f.cart.snapshot()['items'])==1 and not f.cart.outbox_records()


@pytest.mark.parametrize('failure',['coverage','binding','version','identity','history','capture','mean','nearest','margin',
                                   'regions','mixed','object','query','failed'])
def test_conflict_preview_does_not_bypass_scene_identity_and_history(failure):
    def change(m,p,c):
        a=m['candidates'][0]
        if failure=='coverage':c['memory_scene_eligible']=False
        if failure=='binding':c['cycle_id']-=1
        if failure=='version':c['version']='unknown'
        if failure=='identity':a['product_id']=999
        if failure=='history':a['confirmed_corrected_labels']=[]
        if failure=='capture':a['confirmed_capture_count']=1
        if failure=='mean':a['similarity']=float('nan')
        if failure=='nearest':a['nearest_similarity']=.89
        if failure=='margin':m['candidates'][1]['nearest_similarity']=.90
        if failure=='regions':p['detections'][1]['bbox']=[400,300,500,400]
        if failure=='mixed':p['detections'][1].update(confidence=.96,bbox=[400,300,500,400])
        if failure=='object':m['objects']=[dict(status='suggest',candidate=m['candidates'][1])]
        if failure=='query':m['preview_query_validated']=False
        if failure=='failed':p['source_status']='FAILED'
    f=run(change=change)
    assert f.phase!='PREVIEW' and f._recognition_source!='MEMORY_CONFLICT_PREVIEW'


def test_flags_rollback_and_missing_coverage_fail_closed():
    assert run(enabled=False).phase=='UNCERTAIN_MIXTURE'
    assert run(change=lambda m,p,c:c.clear()).phase=='UNCERTAIN_MIXTURE'
