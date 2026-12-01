"""Offline object evidence contracts, not a real produce accuracy benchmark."""
import copy
import hashlib
import json
import logging

import numpy as np
from PIL import Image
import pytest

import evaluate_object_memory
from object_memory_research import build_bank, object_view, rank_object, scene_object_verdict


class Extractor:
    model_id = 'unit-test-model'
    dimension = 3

    def extract_rgb(self, image):
        values = np.asarray(image, dtype=float).mean(axis=(0,1))
        return [1.0 if i==int(values.argmax()) else 0.0 for i in range(3)]

    def extract_embedding(self, path):
        with Image.open(path) as image:
            return self.extract_rgb(image.convert('RGB'))


def source(tmp_path):
    path = tmp_path/'source.jpg'
    Image.new('RGB', (120,80), 'red').save(path)
    path.with_suffix('.json').write_text(json.dumps(dict(product_code='admin_new_item',
        product_id=809, confirmation_type='manual_product_selection', source_image='capture-1')))
    annotation = dict(image=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        reviewed=True, label_source='offline_visual_review_of_confirmed_scene',
        boxes=[[5,5,40,60],[60,5,110,60]])
    return path, annotation


PRODUCT = dict(product_code='admin_new_item', id=809, is_active=True)


def test_same_preprocessing_versions_and_no_old_data_writes(tmp_path):
    path, annotation = source(tmp_path)
    before = {p.name:p.read_bytes() for p in tmp_path.iterdir()}
    bank = build_bank(Extractor(), [annotation], tmp_path/'new-v1.json', tmp_path)
    assert bank['object_model_id'] != bank['scene_model_id']
    assert bank['purpose'] == 'offline_research_only'
    view, crop = object_view(Image.open(path), annotation['boxes'][0])
    assert view.size == (224,224) and crop == bank['records'][0]['objects'][0]['crop']
    result = rank_object(Extractor(), bank, Image.open(path), annotation['boxes'][0], [PRODUCT])
    assert result['proposal_eligible'] and result['candidate']['sample_count'] == 1
    assert result['candidate']['support_count'] == 1 and not result['single_cycle_eligible']
    assert all((tmp_path/name).read_bytes()==data for name,data in before.items())
    with pytest.raises(FileExistsError):
        build_bank(Extractor(), [annotation], tmp_path/'new-v1.json', tmp_path)


@pytest.mark.parametrize('change', ['review', 'provenance', 'confirmation', 'hash', 'empty'])
def test_cannot_auto_label_a_detector_box_or_unconfirmed_image(tmp_path, change):
    path, annotation = source(tmp_path)
    if change=='review':annotation['reviewed']=False
    if change=='provenance':annotation['label_source']='yolo_prediction'
    if change=='hash':annotation['sha256']='wrong'
    if change=='empty':annotation['boxes']=[]
    if change=='confirmation':
        metadata=json.loads(path.with_suffix('.json').read_text())
        metadata['confirmation_type']='ai_preview'
        path.with_suffix('.json').write_text(json.dumps(metadata))
    with pytest.raises(ValueError):
        build_bank(Extractor(), [annotation], tmp_path/'cache.json', tmp_path)
    assert not (tmp_path/'cache.json').exists()


@pytest.mark.parametrize('bbox', [[-1,0,5,5],[2,2,1,5],[0,0,121,80],[0,0,float('nan'),30]])
def test_invalid_boxes_are_rejected(bbox):
    with pytest.raises(ValueError):object_view(Image.new('RGB',(120,80)),bbox)


def test_crops_duplicates_and_reencoded_capture_do_not_inflate_support(tmp_path):
    path, annotation=source(tmp_path)
    bank=build_bank(Extractor(),[annotation],tmp_path/'cache.json',tmp_path)
    original=bank['records'][0]
    original['objects']*=4
    bank['records'].append(copy.deepcopy(original))
    reencoded=copy.deepcopy(original);reencoded['sha256']='different jpeg same capture'
    bank['records'].append(reencoded)
    result=rank_object(Extractor(),bank,Image.open(path),annotation['boxes'][0],[PRODUCT])
    assert result['candidate']['sample_count']==result['candidate']['support_count']==1


def test_rotated_views_keep_one_support_and_have_their_own_model_version(tmp_path):
    path,annotation=source(tmp_path)
    bank=build_bank(Extractor(),[annotation],tmp_path/'rot4.json',tmp_path,rotations=(0,90,180,270))
    assert bank['object_model_id'].endswith(':rot4_v1')
    assert len(bank['records'][0]['objects'][0]['vectors'])==4
    result=rank_object(Extractor(),bank,Image.open(path),annotation['boxes'][0],[PRODUCT])
    assert result['candidate']['support_count']==1
    assert not result['single_cycle_eligible']


def test_current_id_and_version_are_required_but_sales_state_does_not_change_scores(tmp_path):
    path,annotation=source(tmp_path)
    bank=build_bank(Extractor(),[annotation],tmp_path/'cache.json',tmp_path)
    image=Image.open(path);bbox=annotation['boxes'][0]
    first=rank_object(Extractor(),bank,image,bbox,[PRODUCT])
    assert rank_object(Extractor(),bank,image,bbox,[{**PRODUCT,'is_active':False}])==first
    assert not rank_object(Extractor(),bank,image,bbox,[{**PRODUCT,'id':810}])['candidates']
    bank['object_model_id']='wrong-version'
    with pytest.raises(ValueError):rank_object(Extractor(),bank,image,bbox,[PRODUCT])


def proposal(code='any_sku', strong=False, x=0):
    return dict(status='auto' if strong else 'suggest',proposal_eligible=True,
        bbox=[x,0,x+80,80],margin=.2,
        candidate=dict(product_code=code,similarity=.99 if strong else .85,
                       sample_count=3,support_count=3 if strong else 0))


@pytest.mark.parametrize('count',[1,2,4,8])
def test_object_number_is_not_sku_number(count):
    result=scene_object_verdict({},[proposal(x=i*100) for i in range(count)],{})
    assert result['status']=='suggest' and result['sku']=='any_sku' and not result['auto']


def test_mixture_guard_unknown_background_and_weak_disagreement_remain_safe():
    assert scene_object_verdict({},[proposal()],{'hard_mixed':True})['status']=='MULTI_CLASS'
    assert scene_object_verdict({},[proposal('a',True),proposal('b',True,150)],{})['status']=='MULTI_CLASS'
    assert scene_object_verdict({},[proposal('a'),proposal('b',False,150)],{})['status']=='UNCERTAIN_MIXTURE'
    assert scene_object_verdict({},[proposal(),{'status':'none'}],{})['status']=='UNCERTAIN_MIXTURE'
    assert scene_object_verdict({'proposal_eligible':True,'candidate':{'product_code':'other'}},
                               [proposal()],{})['reason']=='SCENE_OBJECT_CONFLICT'


def test_oracle_localization_cannot_be_reported_as_automatic_coverage():
    geometry={'ambiguous_classes':True}
    objects=[proposal(),proposal(x=100)]
    assert scene_object_verdict({},objects,geometry)['status']=='UNCERTAIN_MIXTURE'
    result=scene_object_verdict({},objects,geometry,'reviewed_query_regions')
    assert result['status']=='suggest' and result['localization']=='reviewed_query_regions'
    with pytest.raises(ValueError):scene_object_verdict({},objects,geometry,'imagined')


def test_evaluator_rejects_enrollment_query_leakage_before_output(tmp_path,monkeypatch):
    path,annotation=source(tmp_path);manifest=tmp_path/'manifest.json'
    manifest.write_text(json.dumps(dict(enrollment_annotations=[annotation],cases=[
        dict(image=path.name,sha256=annotation['sha256'])])))
    monkeypatch.setattr(evaluate_object_memory,'ROOT',tmp_path)
    with pytest.raises(ValueError,match='leakage'):
        evaluate_object_memory.run(manifest,tmp_path/'output')
    assert not (tmp_path/'output').exists()


def test_cli_logging_replaces_import_time_warning_configuration():
    from main import configure_logging
    root=logging.getLogger();previous_handlers=root.handlers[:];previous_level=root.level
    # A private logger handler stands in for import-time camera logging.
    root.handlers=[];handler=logging.StreamHandler();root.addHandler(handler);root.setLevel(logging.WARNING)
    try:
        configure_logging()
        assert root.isEnabledFor(logging.INFO)
        assert handler not in root.handlers
    finally:
        for current in root.handlers[:]:
            root.removeHandler(current);current.close()
        root.handlers=previous_handlers;root.setLevel(previous_level)


@pytest.mark.parametrize('label',['banana','carrot','chilli','cucumber','mango','tomato'])
@pytest.mark.parametrize('count',[2,5])
def test_multiple_native_class_instances_keep_one_sku_and_whole_weight(label,count):
    from kiosk_flow import KioskFlow
    from ui_server import UIState
    product=dict(id=809,product_code='admin_item',name='Admin item',ai_label=label,price_per_kg=20000)
    flow=KioskFlow(UIState(),None,[product],save_samples=False)
    prediction=dict(label=label,class_name=label,confidence=.94,status='ACCEPTED',
        detections=[dict(label=label,confidence=.94,bbox=[i*90,0,i*90+70,80]) for i in range(count)])
    flow.empty();cycle=flow.begin(251.3)
    flow.recognized(cycle,prediction,'images/fixture.jpg',None)
    assert flow.phase=='PREVIEW' and flow.candidate['product_code']=='admin_item'
    assert flow.confirm() and not flow.confirm()
    assert flow.cart.snapshot()['items'][0]['weight_g']=='251.3'
    assert len(flow.cart.snapshot()['items'])==1
    flow.cart.close()


@pytest.mark.parametrize('count',[2,3,6])
def test_learned_arbitrary_sku_is_not_blocked_by_same_class_object_count(count,caplog,monkeypatch):
    from kiosk_flow import KioskFlow
    from ui_server import UIState
    monkeypatch.setenv('PRODUCT_MEMORY_DEBUG','true')
    product=dict(id=809,product_code='unseen_admin_sku',name='New item',ai_label=None,price_per_kg=20000)
    flow=KioskFlow(UIState(),None,[product],save_samples=False)
    candidate=dict(product_code=product['product_code'],product_id=809,similarity=.85,
        nearest_similarity=.90,sample_count=3,support_count=0,confirmed_identity_count=3,corrected_labels=['carrot'])
    memory=dict(status='suggest',candidate=candidate,candidates=[candidate],margin=.2,
        proposal_margin=.2,proposal_eligible=True,scene_checked=True,objects=[],object_groups=count)
    prediction=dict(label='carrot',class_name='carrot',confidence=.94,status='ACCEPTED',
        detections=[dict(label='carrot',confidence=.94,bbox=[i*90,0,i*90+70,80]) for i in range(count)])
    flow.empty();cycle=flow.begin(251.3)
    with caplog.at_level(logging.INFO):
        flow.recognized(cycle,prediction,'images/fixture.jpg',memory)
    assert flow.phase=='PREVIEW' and flow.candidate['product_code']==product['product_code']
    assert 'IMAGE=images/fixture.jpg' in caplog.text
    assert 'MEMORY,DETECTION' in caplog.text and 'CLASS_ID=1' in caplog.text
    assert 'MEMORY,BOX_PAIR' in caplog.text and 'CONTAINMENT=' in caplog.text
    assert flow.confirm() and flow.cart.snapshot()['items'][0]['weight_g']=='251.3'
    flow.cart.close()
