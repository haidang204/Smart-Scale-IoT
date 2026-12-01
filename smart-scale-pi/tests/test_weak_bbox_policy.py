"""Calibrated weak evidence contracts; synthetic pixels do not certify produce accuracy."""
import copy
from datetime import datetime, timezone, timedelta
import hashlib
import json

import numpy as np
from PIL import Image, ImageDraw
import pytest

import bbox_verification
from bbox_verification import BackgroundVerifier
from kiosk_flow import KioskFlow
from recognition_policy import confidence_band, detection_geometry, resolve_weak_class_conflict
from ui_server import UIState

PRODUCTS=[dict(id=809,product_code='new_admin_item',name='New item',ai_label=None,price_per_kg=20000),
          dict(id=810,product_code='native_item',name='Native',ai_label='carrot',price_per_kg=10000)]


def prediction(conf=.30,box=None):
    return dict(label='carrot',class_name='carrot',confidence=.94,status='ACCEPTED',detections=[
        dict(label='carrot',confidence=.94,bbox=[150,100,350,300]),
        dict(label='cucumber',confidence=conf,bbox=box or [0,5,90,430])])


def memory(ready=True):
    candidate=dict(product_code='new_admin_item',product_id=809,similarity=.84,
                   nearest_similarity=.9,sample_count=3,support_count=0,
                   confirmed_identity_count=3,corrected_labels=['carrot'])
    return dict(status='suggest' if ready else 'none',candidate=candidate if ready else None,
                candidates=[candidate],proposal_eligible=ready,proposal_margin=.2 if ready else .03,
                suggest_threshold=.8,margin=.1,scene_checked=True,objects=[])


def evidence(pred,rgb=None):
    background=Image.new('RGB',(640,480),'white')
    return BackgroundVerifier(background,provenance='test_empty_frame',usable=True).verify(
        rgb or background,pred['detections'])


def cycle(mode='enabled',ready=True,pred=None,verified=None):
    pred=copy.deepcopy(pred or prediction())
    verified=copy.deepcopy(verified or evidence(pred))
    flow=KioskFlow(UIState(),None,PRODUCTS,save_samples=False,bbox_policy=mode)
    flow.empty();c=flow.begin(251.3)
    verified.update(cycle_id=c,image_path='images/fixture.jpg')
    pred['bbox_verification']=verified
    flow.recognized(c,pred,'images/fixture.jpg',memory(ready))
    return flow


@pytest.mark.parametrize('value,expected',[(.24,'below_detector'),(.2615,'weak'),(.44,'weak'),
                                        (.45,'medium'),(.64,'medium'),(.65,'strong'),(float('nan'),'invalid')])
def test_confidence_bands_do_not_remove_detections(value,expected):
    assert confidence_band(value)==expected


def test_verified_weak_background_can_reach_existing_memory_proposal_without_dropping_boxes():
    flow=cycle()
    assert flow.phase=='PREVIEW' and flow.candidate['product_code']=='new_admin_item'
    assert flow._recognition_source=='MEMORY_SUGGESTION'
    assert flow.confirm() and not flow.confirm()
    assert flow.cart.snapshot()['items'][0]['weight_g']=='251.3'


def test_weak_background_without_enough_memory_requires_manual_choice_not_yolo_fallback():
    flow=cycle(ready=False)
    assert flow.phase=='LOW_CONFIDENCE' and flow.candidate is None
    assert flow._recognition_reason=='VERIFIED_WEAK_BACKGROUND_MEMORY_INSUFFICIENT'
    assert flow.open_catalog() and flow.select('new_admin_item') and flow.confirm()


@pytest.mark.parametrize('mode',['legacy','shadow'])
def test_observation_does_not_change_production_decision(mode):
    flow=cycle(mode)
    assert flow.phase=='UNCERTAIN_MIXTURE'
    assert flow._recognition_reason=='AMBIGUOUS_YOLO_CLASS_REGIONS'


@pytest.mark.parametrize('confidence',[.45,.51,.64,.9])
def test_medium_or_strong_alternative_cannot_be_dismissed_as_background(confidence):
    pred=prediction(confidence)
    flow=cycle(pred=pred)
    assert flow.phase in {'UNCERTAIN_MIXTURE','MULTI_CLASS'} and flow.candidate is None


@pytest.mark.parametrize('box',[[0,60,90,180],[545,80,640,240],[200,0,290,80],[200,400,300,480]])
def test_true_foreground_at_every_edge_is_retained(box):
    rgb=Image.new('RGB',(640,480),'white');ImageDraw.Draw(rgb).rectangle(box,fill=(245,245,245))
    pred=prediction(box=box);verified=evidence(pred,rgb)
    assert not verified['rows'][1]['background_consistent']
    assert cycle(pred=pred,verified=verified).phase=='UNCERTAIN_MIXTURE'


def test_large_illumination_or_unverified_reference_keeps_guard():
    pred=prediction()
    verified=evidence(pred,Image.new('RGB',(640,480),(160,160,160)))
    assert not verified['usable']
    assert cycle(pred=pred,verified=verified).phase=='UNCERTAIN_MIXTURE'
    absent=BackgroundVerifier().verify(Image.new('RGB',(640,480)),pred['detections'])
    assert not absent['usable']
    assert cycle(pred=pred,verified=absent).phase=='UNCERTAIN_MIXTURE'
    assert BackgroundVerifier().verify(None,pred['detections'])['reason']=='RGB_UNAVAILABLE'


def test_real_foreground_in_primary_boxes_does_not_corrupt_background_calibration():
    pred=prediction();pred['detections'][0]['bbox']=[120,10,620,470]
    rgb=Image.new('RGB',(640,480),'white')
    ImageDraw.Draw(rgb).rectangle([120,10,619,469],fill='red')
    verified=evidence(pred,rgb)
    assert verified['usable'] and verified['rows'][1]['background_consistent']
    assert verified['calibration_pixels']>0


def test_stale_cycle_evidence_cannot_resolve_a_new_capture():
    pred=prediction();verified=evidence(pred)
    verified.update(cycle_id=999,image_path='images/previous.jpg');pred['bbox_verification']=verified
    flow=KioskFlow(UIState(),None,PRODUCTS,save_samples=False,bbox_policy='enabled');flow.empty()
    c=flow.begin(251.3);flow.recognized(c,pred,'images/current.jpg',memory())
    assert flow.phase=='UNCERTAIN_MIXTURE'


def test_memory_conflict_history_and_current_identity_are_required():
    pred=prediction();verified=evidence(pred)
    for field,value in [('product_id',999),('corrected_labels',['banana'])]:
        mem=memory();mem['candidate'][field]=value
        flow=KioskFlow(UIState(),None,PRODUCTS,save_samples=False,bbox_policy='enabled');flow.empty()
        c=flow.begin(200);pred['bbox_verification']={**verified,'cycle_id':c,'image_path':'images/current.jpg'}
        flow.recognized(c,pred,'images/current.jpg',mem)
        assert flow.phase=='UNCERTAIN_MIXTURE'


def test_strong_spatial_mixture_still_has_no_manual_override():
    flow=cycle(pred=prediction(.99,[400,50,550,250]))
    assert flow.phase=='MULTI_CLASS' and not flow.confirm_single_type() and not flow.confirm()


def test_supported_memory_mixture_cannot_be_bypassed_by_weak_box_resolution():
    pred=prediction();mem=memory();mem.update(mixture_checked=True,status='multi_class',
        products=[dict(product_code=p['product_code']) for p in PRODUCTS])
    flow=KioskFlow(UIState(),None,PRODUCTS,save_samples=False,bbox_policy='enabled');flow.empty()
    c=flow.begin(200);pred['bbox_verification']={**evidence(pred),'cycle_id':c,'image_path':'images/current.jpg'}
    flow.recognized(c,pred,'images/current.jpg',mem)
    assert flow.phase=='MULTI_CLASS' and not flow.confirm_single_type()


def test_empty_reference_provenance_age_hash_and_live_expiry(tmp_path,monkeypatch):
    roi=tmp_path/'roi.json';roi.write_text('fixture-roi');monkeypatch.setattr(bbox_verification,'CONFIG_PATH',roi)
    path=tmp_path/'empty.jpg';Image.new('RGB',(640,480),'white').save(path)
    now=datetime.now(timezone.utc)
    record=dict(image=path.name,role='background',objects=[],object_count=0,
        empty_scene_confirmed=True,label_source='operator_declared',sensor_mode=[1640,1232,10],
        roi_sha256=hashlib.sha256(roi.read_bytes()).hexdigest(),captured_at=now.isoformat(),
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),output_size=[640,480])
    sidecar=path.with_suffix('.json');sidecar.write_text(json.dumps(record))
    verifier=BackgroundVerifier.from_record(sidecar,now)
    assert verifier.usable
    verifier.valid_until=now-timedelta(seconds=1)
    assert not verifier.verify(Image.open(path),prediction()['detections'])['usable']
    for change in [dict(role='query'),dict(captured_at=(now-timedelta(days=2)).isoformat()),
                   dict(roi_sha256='changed'),dict(sha256='changed'),dict(empty_scene_confirmed=False)]:
        sidecar.write_text(json.dumps({**record,**change}))
        assert not BackgroundVerifier.from_record(sidecar,now).usable


def test_homogeneous_multi_scene_manual_add_hot_refresh_and_no_preview_self_learning(tmp_path,monkeypatch):
    import kiosk_flow
    from product_memory import ProductMemory
    folder=tmp_path/'images';folder.mkdir();path=folder/'pair.jpg'
    image=Image.new('RGB',(640,480),'white');draw=ImageDraw.Draw(image)
    draw.ellipse([150,100,250,220],fill='red');draw.ellipse([300,100,400,220],fill='red');image.save(path)
    monkeypatch.setattr(kiosk_flow,'ROOT',tmp_path);monkeypatch.setattr(kiosk_flow,'IMAGE_DIR',folder)
    monkeypatch.setattr(kiosk_flow,'LEARNED_SAMPLES_DIR',tmp_path/'learned_samples')
    class Extractor:
        model_id='test_scene_model';dimension=2
        def extract_embedding(self,path):return [1,0]
    mem=ProductMemory(Extractor(),tmp_path/'learned_samples');mem.refresh()
    flow=KioskFlow(UIState(),None,PRODUCTS,save_samples=True,bbox_policy='legacy')
    flow.on_sample_saved=lambda _:mem.refresh()
    flow.empty();c=flow.begin(251.3);flow.recognized(c,prediction(),'images/pair.jpg',None)
    assert flow.phase=='UNCERTAIN_MIXTURE' and not flow.confirm()
    assert not mem.samples
    assert flow.confirm_single_type() and flow.select('new_admin_item') and flow.confirm()
    assert not flow.confirm() and len(mem.samples['new_admin_item'])==1
    saved=next((tmp_path/'learned_samples/new_admin_item').glob('*.jpg'))
    metadata=json.loads(saved.with_suffix('.json').read_text())
    assert saved.read_bytes()==path.read_bytes()
    assert metadata['confirmation']['single_type_confirmed'] is True
    assert metadata['confirmation']['learning_scope']=='whole_roi_scene'
    assert metadata['product_id']==809
    # Accepting an AI preview is not a new enrollment.
    flow.empty();c=flow.begin(251.3)
    pred=prediction();pred['detections']=pred['detections'][:1]
    flow.recognized(c,pred,'images/pair.jpg',None)
    assert flow.phase=='PREVIEW' and flow.confirm()
    assert len(list((tmp_path/'learned_samples').glob('*/*.jpg')))==1
    # Proven mixed classes cannot be declared homogeneous or learned.
    flow.empty();c=flow.begin(251.3)
    flow.recognized(c,prediction(.99,[400,20,550,200]),'images/pair.jpg',None)
    assert flow.phase=='MULTI_CLASS' and not flow.confirm_single_type() and not flow.confirm()
    assert len(list((tmp_path/'learned_samples').glob('*/*.jpg')))==1
