"""Enrollment, retrieval, independent failures and UI guards, using isolated data."""
import json
import shutil
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

import kiosk_flow
from enrollment_service import EnrollmentService, SampleQualityError, check_sample_quality
from product_memory import ProductMemory
from kiosk_flow import KioskFlow
from ui_server import UIState

PRODUCTS=[dict(id=901,product_code='new_item',name='New produce',ai_label=None,price_per_kg=20000),
          dict(id=902,product_code='native',name='Native',ai_label='carrot',price_per_kg=10000)]
PRED=dict(class_name='carrot',confidence=.94,status='ACCEPTED',
          detections=[dict(label='carrot',confidence=.94,bbox=[100,100,250,300])])


class Extractor:
    model_id='online-test-v1';dimension=2
    def extract_embedding(self,path,**kwargs):return [1.,0.]
    def extract_rgb(self,rgb,**kwargs):return [1.,0.]


def sample(root,code='new_item',pid=901):
    directory=root/code;directory.mkdir(parents=True,exist_ok=True)
    image=directory/'one.jpg';Image.new('RGB',(100,100),'green').save(image)
    image.with_suffix('.json').write_text(json.dumps(dict(product_code=code,product_id=pid,
        product_name='New produce',confirmation_type='manual_product_selection',source_image='images/one.jpg',
        ai_label_predicted='carrot')))
    return image


def flow(pred=PRED,memory=None):
    ui=UIState();f=KioskFlow(ui,None,PRODUCTS,save_samples=False)
    f.empty();cycle=f.begin(250)
    f.recognized(cycle,pred,'images/current.jpg',memory)
    return f,ui


def retrieval(code='new_item',pid=901):
    return {'retrieval_candidates':[dict(product_code=code,product_id=pid,
        nearest_similarity=.88,mean_similarity=.7,suggestion_eligible=True,evidence_source='MEMORY_NEAREST')]}


def test_saved_indexed_hot_query_and_reopen(tmp_path):
    path=sample(tmp_path);memory=ProductMemory(Extractor(),tmp_path)
    events=[];service=EnrollmentService(lambda:memory,tmp_path,lambda:PRODUCTS,events.append)
    service.submit(path);assert events[-1]['state']=='SAVED'
    assert service.process_once();assert events[-1]['state']=='INDEXED'
    result=memory.match(path,PRODUCTS)
    assert result['retrieval_candidates'][0]['product_id']==901
    assert result['retrieval_candidates'][0]['suggestion_eligible']
    assert not result['single_cycle_eligible']
    reopened=ProductMemory(Extractor(),tmp_path);reopened.refresh()
    assert reopened.samples==memory.samples
    assert json.loads(service.journal.read_text())['samples']['new_item/one.jpg']['state']=='INDEXED'


def test_extractor_failure_retries_and_recovers_without_deleting(tmp_path):
    path=sample(tmp_path)
    class Broken(Extractor):
        fail=True
        def extract_embedding(self,path,**kwargs):
            if self.fail:raise RuntimeError('extract failed')
            return [1.,0.]
    extractor=Broken();memory=ProductMemory(extractor,tmp_path)
    events=[];service=EnrollmentService(lambda:memory,tmp_path,lambda:PRODUCTS,events.append,retry_seconds=0)
    service.submit(path);service.process_once()
    assert events[-1]['state']=='PENDING_RETRY'
    extractor.fail=False;service.process_once()
    assert events[-1]['state']=='INDEXED' and path.is_file()


def test_cache_failure_never_reports_indexed_and_retry_keeps_image(tmp_path,monkeypatch):
    path=sample(tmp_path);memory=ProductMemory(Extractor(),tmp_path)
    original=Path.open
    def failing(self,*args,**kwargs):
        if self.name=='embeddings.json.tmp':raise OSError('cache unavailable')
        return original(self,*args,**kwargs)
    events=[];service=EnrollmentService(lambda:memory,tmp_path,lambda:PRODUCTS,events.append,retry_seconds=0)
    service.submit(path)
    with monkeypatch.context() as m:
        m.setattr(Path,'open',failing);service.process_once()
    assert events[-1]['state']=='PENDING_RETRY' and memory.samples
    service.process_once();assert events[-1]['state']=='INDEXED'
    assert path.is_file()


def test_retry_is_bounded_and_restart_recovers_without_journal(tmp_path):
    path=sample(tmp_path)
    events=[]
    def fail():raise RuntimeError('no extractor')
    service=EnrollmentService(fail,tmp_path,lambda:PRODUCTS,events.append,max_attempts=2,retry_seconds=0)
    service.submit(path);service.process_once();service.process_once()
    assert events[-1]['state']=='FAILED' and not service.process_once()
    # A valid JPEG/metadata recovers even if a crash lost the journal.
    recovered=EnrollmentService(lambda:ProductMemory(Extractor(),tmp_path),tmp_path,lambda:PRODUCTS)
    recovered.start()
    try:
        deadline=time.monotonic()+3
        while time.monotonic()<deadline and recovered.records.get('new_item/one.jpg',{}).get('state')!='INDEXED':
            time.sleep(.01)
        assert recovered.records['new_item/one.jpg']['state']=='INDEXED'
    finally:recovered.stop()


def test_identity_mismatch_is_not_remapped(tmp_path):
    path=sample(tmp_path,pid=999)
    events=[];service=EnrollmentService(lambda:ProductMemory(Extractor(),tmp_path),tmp_path,lambda:PRODUCTS,
                                       events.append,max_attempts=1)
    service.submit(path);service.process_once()
    assert events[-1]['state']=='FAILED' and service.memory is None
    assert json.loads(path.with_suffix('.json').read_text())['product_id']==999


def test_hash_present_under_wrong_identity_is_not_reported_indexed(tmp_path):
    path=sample(tmp_path);copy=path.parent/'0.jpg';shutil.copy2(path,copy)
    meta=json.loads(path.with_suffix('.json').read_text());meta['product_id']=999
    copy.with_suffix('.json').write_text(json.dumps(meta))
    events=[];memory=ProductMemory(Extractor(),tmp_path)
    service=EnrollmentService(lambda:memory,tmp_path,lambda:PRODUCTS,events.append,max_attempts=1)
    service.submit(path);service.process_once()
    assert events[-1]['state']=='FAILED'
    assert memory.sample_hashes['new_item']  # presence alone cannot certify identity


def test_background_extraction_does_not_lock_query_bank(tmp_path):
    path=sample(tmp_path);entered=threading.Event();release=threading.Event()
    class Slow(Extractor):
        def extract_embedding(self,path,**kwargs):
            entered.set();assert release.wait(3);return [1.,0.]
    memory=ProductMemory(Slow(),tmp_path);memory.online_index=True
    worker=threading.Thread(target=memory.refresh);worker.start()
    try:
        assert entered.wait(2)
        assert memory._lock.acquire(timeout=.2)
        memory._lock.release()
        assert memory.match(path,PRODUCTS)['status']=='none'
    finally:release.set();worker.join(3)


def test_nearest_retrieval_does_not_require_winning_mean_or_three_samples(tmp_path):
    memory=ProductMemory(Extractor(),tmp_path)
    candidates=[dict(product_code='a',product_id=1,nearest_similarity=.86,similarity=.85,confirmed_identity_count=3),
                dict(product_code='b',product_id=2,nearest_similarity=.98,similarity=.7,confirmed_identity_count=1)]
    rows=memory.retrieve_candidates(candidates)
    assert rows[0]['product_code']=='b' and rows[0]['suggestion_eligible']
    assert rows[0]['mean_similarity']==.7 and rows[0]['margin']==pytest.approx(.12)
    assert candidates[0]['product_code']=='a'  # unchanged acceptance ordering


def test_production_retrieval_does_not_assign_total_weight_from_corrected_label_alone(tmp_path):
    path=sample(tmp_path);result=ProductMemory(Extractor(),tmp_path).match(path,PRODUCTS)
    ui=UIState();f=KioskFlow(ui,None,PRODUCTS,save_samples=False,retrieval_ui=True)
    f.empty();c=f.begin(250);f.recognized(c,PRED,'images/current.jpg',result)
    assert f.phase=='UNCERTAIN_MIXTURE' and f.candidate is None
    assert ui.get_state()['suggestions'][0]['product_code']=='new_item'
    assert not f.confirm() and not f.select('new_item')
    assert f.confirm_single_type() and f.select('new_item') and f.confirm()
    assert not f.confirm()


def test_ambiguous_scene_keeps_memory_suggestion_but_requires_attestation():
    pred={**PRED,'detections':PRED['detections']+[
        dict(label='cucumber',confidence=.27,bbox=[0,0,60,400])]}
    f,ui=flow(pred,retrieval());rows=ui.get_state()['suggestions']
    assert f.phase=='UNCERTAIN_MIXTURE' and rows[0]['product_code']=='new_item'
    assert not f.select('new_item') and not f.confirm()
    assert f.confirm_single_type() and f.select('new_item') and f.confirm()
    assert not f.confirm() and f.cart.snapshot()['items'][0]['weight_g']=='250'


def test_hard_mixture_has_no_selectable_suggestions():
    pred={**PRED,'detections':PRED['detections']+[
        dict(label='tomato',confidence=.96,bbox=[400,50,550,250])]}
    f,ui=flow(pred,retrieval())
    assert f.phase=='MULTI_CLASS' and ui.get_state()['suggestions']==[]
    assert not f.select('new_item') and not f.confirm_single_type()


def test_yolo_failure_preserves_retrieval_but_does_not_certify_scene():
    f,ui=flow(dict(class_name=None,confidence=0.,detections=[],source_status='FAILED'),retrieval())
    assert f.phase=='UNCERTAIN_MIXTURE'
    assert ui.get_state()['suggestions'][0]['product_code']=='new_item'


def test_inactive_and_wrong_identity_are_never_suggested():
    for result in [retrieval(pid=999),retrieval(code='deleted')]:
        f,ui=flow(memory=result)
        assert all(p['product_code']!='new_item' for p in ui.get_state()['suggestions'])


def test_learning_failure_does_not_undo_cart_or_allow_double_add(tmp_path,monkeypatch):
    images=tmp_path/'images';images.mkdir()
    image=images/'current.jpg';Image.new('RGB',(100,100),'green').save(image)
    monkeypatch.setattr(kiosk_flow,'ROOT',tmp_path);monkeypatch.setattr(kiosk_flow,'IMAGE_DIR',images)
    monkeypatch.setattr(kiosk_flow,'LEARNED_SAMPLES_DIR',tmp_path/'samples')
    f,ui=flow();f.save_samples=True
    f.sample_validator=lambda *_:(_ for _ in ()).throw(SampleQualityError('EMPTY'))
    assert f.open_catalog() and f.select('new_item') and f.confirm()
    assert len(f.cart.snapshot()['items'])==1 and not f.confirm()
    assert ui.get_state()['learning_status']['state']=='FAILED'


def test_add_returns_while_worker_extracts_and_empty_is_not_blocked(tmp_path,monkeypatch):
    images=tmp_path/'images';images.mkdir()
    image=images/'current.jpg';Image.new('RGB',(100,100),'green').save(image)
    monkeypatch.setattr(kiosk_flow,'ROOT',tmp_path);monkeypatch.setattr(kiosk_flow,'IMAGE_DIR',images)
    bank=tmp_path/'samples';monkeypatch.setattr(kiosk_flow,'LEARNED_SAMPLES_DIR',bank)
    entered=threading.Event();release=threading.Event()
    class Slow(Extractor):
        def extract_embedding(self,path,**kwargs):
            entered.set();assert release.wait(3);return [1.,0.]
    memory=ProductMemory(Slow(),bank)
    f,ui=flow();f.save_samples=True
    service=EnrollmentService(lambda:memory,bank,lambda:PRODUCTS,ui.set_learning_status)
    f.on_sample_saved=service.submit;service.start()
    try:
        assert f.open_catalog() and f.select('new_item')
        started=time.monotonic();assert f.confirm()
        assert time.monotonic()-started<.5 and entered.wait(2)
        f.empty();assert f.phase=='IDLE' and len(f.cart.snapshot()['items'])==1
        assert not f.cart.outbox_records()
    finally:release.set();service.stop()


def test_quality_rejects_flat_corrupt_and_near_duplicate_but_accepts_textured_scene(tmp_path):
    image=tmp_path/'query.jpg';Image.new('RGB',(640,480),'white').save(image)
    with pytest.raises(SampleQualityError):check_sample_quality(image,tmp_path/'bank')
    image.write_bytes(b'not jpeg')
    with pytest.raises(SampleQualityError):check_sample_quality(image,tmp_path/'bank')
    rgb=Image.new('RGB',(640,480),'white');draw=ImageDraw.Draw(rgb)
    for x in range(100,400,5):draw.line((x,100,x,350),fill=(x%255,30,40),width=3)
    rgb.save(image);assert check_sample_quality(image,tmp_path/'bank')['version']=='scene_quality_v1'
    bank=tmp_path/'bank';bank.mkdir();shutil.copy2(image,bank/'old.jpg')
    with pytest.raises(SampleQualityError,match='NEAR_DUPLICATE_VIEW'):check_sample_quality(image,bank)
