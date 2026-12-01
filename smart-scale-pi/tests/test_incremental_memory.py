"""Deterministic learning/fusion contracts, not recognition accuracy claims."""
import hashlib
import json
from pathlib import Path

import pytest
from PIL import Image
import kiosk_flow
from product_memory import ProductMemory
from recognition_policy import single_cycle_memory
from test_recognition_fusion import PRODUCTS, PRED, Extractor, cycle, flow


def enroll(root, count=1, product=PRODUCTS[1]):
    folder=root/product['product_code'];folder.mkdir(parents=True,exist_ok=True)
    for i in range(count):
        p=folder/f'{i}.jpg';Image.new('RGB',(100,100),(50+i*30,100,20)).save(p)
        p.with_suffix('.json').write_text(json.dumps(dict(product_id=product['id'],
            product_code=product['product_code'],product_name=product['name'],
            source_image=f'images/capture-{i}.jpg',
            confirmation_type='manual_product_selection',ai_label_predicted='cucumber')))
    return folder


def test_one_confirmed_view_proposes_against_high_yolo_without_auto_claim(tmp_path):
    folder=enroll(tmp_path)
    memory=ProductMemory(Extractor(),tmp_path)
    result=memory.match(folder/'0.jpg',PRODUCTS)
    assert result['proposal_eligible'] and not result['single_cycle_eligible']
    f,ui=flow();cycle(f,{**result,'scene_checked':True})
    assert f.candidate['product_code']=='cai_thia'
    assert f._recognition_source=='MEMORY_SUGGESTION'
    assert ui.get_state()['memory']['status']=='suggest'
    assert not f.cart.snapshot()['items']
    assert f.confirm() and not f.confirm()


def test_three_identity_bound_supports_can_decide_in_one_cycle(tmp_path):
    folder=enroll(tmp_path,3)
    result=ProductMemory(Extractor(),tmp_path).match(folder/'0.jpg',PRODUCTS)
    assert single_cycle_memory(result)
    f,ui=flow();cycle(f,result)
    assert f.candidate['product_code']=='cai_thia'
    assert f._recognition_reason=='MEMORY_ACCEPTED_SINGLE_CYCLE'
    assert not f.cart.snapshot()['items']


def test_single_view_weak_similarity_or_margin_never_decides(tmp_path):
    folder=enroll(tmp_path)
    memory=ProductMemory(Extractor(),tmp_path);memory.refresh()
    for vector in ([.7,.71414284],[0,1]):
        result=memory._rank(vector,PRODUCTS)
        assert not result['proposal_eligible'] and not single_cycle_memory(result)
    # A second SKU with identical evidence must force choice, independent of sales.
    enroll(tmp_path,product=PRODUCTS[0]);memory.refresh()
    result=memory._rank([1,0],PRODUCTS)
    assert result['proposal_margin']==0 and not result['proposal_eligible']
    f,ui=flow();cycle(f,result)
    assert f.phase=='LOW_CONFIDENCE'


def test_no_samples_original_yolo_and_arbitrary_admin_sku(tmp_path):
    memory=ProductMemory(Extractor(),tmp_path)
    f,ui=flow();cycle(f,memory.match(tmp_path/'query.jpg',PRODUCTS))
    assert f.candidate['product_code']=='dua_leo'
    product={**PRODUCTS[1],'id':809,'product_code':'arbitrary_admin_item','name':'New item','ai_label':'new_item'}
    folder=enroll(tmp_path,product=product)
    f.apply_catalog(PRODUCTS+[product],'99')
    cycle(f,memory.match(folder/'0.jpg',PRODUCTS+[product]))
    assert f.candidate['product_code']=='arbitrary_admin_item'


def test_orphan_correction_blocks_silent_yolo_without_inventing_catalog(tmp_path):
    folder=enroll(tmp_path)
    products=[p for p in PRODUCTS if p['product_code']!='cai_thia']
    result=ProductMemory(Extractor(),tmp_path).match(folder/'0.jpg',products)
    f,ui=flow();f.apply_catalog(products,'8');cycle(f,result)
    assert f.phase=='LOW_CONFIDENCE' and f.candidate is None
    assert f._recognition_reason=='MEMORY_SKU_MISSING_FROM_CATALOG'
    assert not f.select('cai_thia')


def test_new_sku_cannot_reuse_another_product_id(tmp_path):
    folder=enroll(tmp_path)
    memory=ProductMemory(Extractor(),tmp_path)
    products=[{**p,'id':999} if p['product_code']=='cai_thia' else p for p in PRODUCTS]
    result=memory.match(folder/'0.jpg',products)
    assert not result.get('candidate')
    assert folder.exists()


def test_sale_toggle_and_restart_preserve_numeric_evidence(tmp_path):
    folder=enroll(tmp_path,3)
    first=ProductMemory(Extractor(),tmp_path).match(folder/'0.jpg',PRODUCTS)
    inactive=[{**p,'is_active':False} for p in PRODUCTS]
    second=ProductMemory(Extractor(),tmp_path).match(folder/'0.jpg',inactive)
    assert {k:v for k,v in first['candidate'].items() if k!='is_active'}=={
        k:v for k,v in second['candidate'].items() if k!='is_active'}
    assert first['proposal_eligible']==second['proposal_eligible']
    f,ui=flow();f.apply_catalog(inactive,'3');cycle(f,second)
    assert not f.candidate and not f.confirm()


def test_proven_mixture_overrules_even_single_cycle_memory(tmp_path):
    folder=enroll(tmp_path,3);result=ProductMemory(Extractor(),tmp_path).match(folder/'0.jpg',PRODUCTS)
    pred={**PRED,'detections':PRED['detections']+[
        dict(label='tomato',confidence=.98,bbox=[150,0,250,100])]}
    f,ui=flow();cycle(f,result,pred)
    assert f.phase=='MULTI_CLASS' and not f.confirm() and not f.select('cai_thia')


def test_dedup_does_not_inflate_mean_or_support(tmp_path):
    folder=enroll(tmp_path,3)
    (folder/'copy.jpg').write_bytes((folder/'0.jpg').read_bytes())
    (folder/'copy.json').write_bytes((folder/'0.json').read_bytes())
    result=ProductMemory(Extractor(),tmp_path).match(folder/'0.jpg',PRODUCTS)
    assert result['candidate']['sample_count']==result['candidate']['confirmed_support']==3


def test_manual_add_hot_refresh_and_bounded_storage(tmp_path,monkeypatch):
    images=tmp_path/'images';images.mkdir();image=images/'query.jpg'
    Image.new('RGB',(100,100),'green').save(image)
    samples=tmp_path/'learned_samples'
    monkeypatch.setattr(kiosk_flow,'ROOT',tmp_path);monkeypatch.setattr(kiosk_flow,'IMAGE_DIR',images)
    monkeypatch.setattr(kiosk_flow,'LEARNED_SAMPLES_DIR',samples)
    memory=ProductMemory(Extractor(),samples)
    f,ui=flow();f.save_samples=True;f.on_sample_saved=lambda _:memory.refresh()
    cycle(f,None);assert f.attach_capture(f.cycle_id,'images/query.jpg')
    assert f.open_catalog() and f.select('cai_thia')
    assert not samples.exists() and f.confirm()
    saved=next(samples.glob('*/*.jpg'));metadata=json.loads(saved.with_suffix('.json').read_text())
    assert metadata['ai_label']==PRODUCTS[1]['ai_label']
    assert metadata['confirmation']['cycle_token']==f.cycle_token
    assert metadata['image_sha256']==hashlib.sha256(image.read_bytes()).hexdigest()
    assert memory.samples['cai_thia'] and saved.with_name('embeddings.json').is_file()
    assert kiosk_flow.save_learned_sample(PRODUCTS[1],'images/query.jpg','cucumber',.9) is None
    monkeypatch.setattr(kiosk_flow,'MAX_SAMPLES_PER_SKU',1)
    Image.new('RGB',(100,100),'red').save(image)
    assert kiosk_flow.save_learned_sample(PRODUCTS[1],'images/query.jpg','cucumber',.9) is None
    assert len(list(samples.glob('*/*.jpg')))==1


def test_late_ai_cannot_change_manual_selection_or_capture(tmp_path):
    f,ui=flow();f.empty();c=f.begin(500)
    assert f.attach_capture(c,'images/current.jpg')
    f.recognized(c,{**PRED,'confidence':.4},'images/current.jpg')
    assert f.open_catalog() and f.select('cai_thia')
    f.recognized(c,PRED,'images/wrong.jpg')
    assert f.image_path=='images/current.jpg' and f.candidate['product_code']=='cai_thia'
    f.moving();assert not f.attach_capture(c,'images/stale.jpg')


def test_corrupt_embedding_dimension_and_unconfirmed_metadata_are_rejected(tmp_path):
    folder=enroll(tmp_path)
    class BadExtractor(Extractor):dimension=1280
    memory=ProductMemory(BadExtractor(),tmp_path);memory.refresh()
    assert memory.errors==1 and not memory.samples
    meta=folder/'0.json';data=json.loads(meta.read_text());data['confirmation_type']='ai_prediction'
    meta.write_text(json.dumps(data));memory=ProductMemory(Extractor(),tmp_path);memory.refresh()
    assert not memory.samples


def test_unseen_high_yolo_conflict_gets_named_suggestion_without_assigning_grams(tmp_path):
    folder=enroll(tmp_path)
    result=ProductMemory(Extractor(),tmp_path).match(folder/'0.jpg',PRODUCTS)
    pred=dict(class_name='tomato',confidence=.98,
              detections=[dict(label='tomato',confidence=.98,bbox=[0,0,100,100])])
    f,ui=flow();cycle(f,result,pred)
    assert f.phase=='LOW_CONFIDENCE' and f.candidate is None and not f.confirm()
    assert 'Cải thìa' in ui.get_state()['recognition_notice']
    assert f.open_catalog() and f.select('cai_thia') and f.confirm()


def test_reencoded_same_capture_cannot_supply_three_independent_supports(tmp_path):
    folder=enroll(tmp_path,3)
    for p in folder.glob('*.json'):
        data=json.loads(p.read_text());data['source_image']='images/same.jpg';p.write_text(json.dumps(data))
    result=ProductMemory(Extractor(),tmp_path).match(folder/'0.jpg',PRODUCTS)
    assert result['candidate']['confirmed_support']==3
    assert result['candidate']['confirmed_capture_support']==1
    assert not single_cycle_memory(result)
