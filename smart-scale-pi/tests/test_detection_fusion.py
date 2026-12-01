"""Geometry and conservative fusion; deterministic cases are not real-image accuracy."""
import hashlib
from unittest.mock import patch

import pytest
from PIL import Image
from product_memory import ProductMemory
from recognition_policy import detection_geometry, box_overlap, memory_object_scene
from test_recognition_fusion import PRODUCTS,PRED,Extractor,cycle,evidence,flow
from evaluate_product_memory import distribution,validate_queries


def box(label='cucumber',confidence=.9,bbox=None,**extra):
    return dict(label=label,confidence=confidence,bbox=bbox or [0,0,100,100],**extra)


@pytest.mark.parametrize('count',[1,4,11,16])
def test_duplicate_same_class_boxes_do_not_mean_multiple_types_and_keep_votes(count):
    pred={**PRED,'detections':[box() for _ in range(count)]}
    geometry=detection_geometry(pred['detections'])
    assert geometry['class_count']==1 and geometry['class_ids']==[3]
    assert len(geometry['groups'])==1 and not geometry['hard_mixed']
    f,ui=flow();mem={**evidence(),'object_count':count}
    cycle(f,mem,pred);assert f.phase=='LOW_CONFIDENCE'
    assert len(f.memory_votes.votes)==1
    cycle(f,mem,pred);assert f.phase=='PREVIEW' and f.candidate['product_code']=='cai_thia'
    assert f.confirm() and not f.confirm()
    assert f.cart.snapshot()['items'][0]['weight_g']=='500'


def test_overlapping_leaf_fragments_are_grouped_transitively_without_declaring_purity():
    boxes=[box(bbox=[i*10,0,i*10+80,80]) for i in range(16)]
    geometry=detection_geometry(boxes)
    assert geometry['overlapping_pairs']>0 and len(geometry['groups'])==1
    assert geometry['groups'][0]['member_count']==16
    f,ui=flow();mem={**evidence(),'status':'suggest',
                    'candidate':{**evidence()['candidate'],'similarity':.82,'support_count':0}}
    cycle(f,mem,{**PRED,'detections':boxes})
    assert f.phase=='LOW_CONFIDENCE' and f.open_catalog()
    assert f.select('cai_thia') and f.confirm()


def test_multiple_same_type_nonoverlapping_objects_still_not_a_mixture():
    geometry=detection_geometry([box(bbox=[0,0,80,80]),box(bbox=[100,0,180,80])])
    assert len(geometry['groups'])==2 and not geometry['hard_mixed']
    f,ui=flow();cycle(f,None,{**PRED,'detections':geometry['boxes']})
    assert f.phase=='PREVIEW' and f.candidate['product_code']=='dua_leo'


@pytest.mark.parametrize('same_region,second_confidence,expected',[
    (False,.95,'MULTI_CLASS'),(False,.4,'UNCERTAIN_MIXTURE'),(True,.95,'UNCERTAIN_MIXTURE')])
def test_class_location_and_confidence_separate_mixture_from_conflicting_hypotheses(same_region,second_confidence,expected):
    pred={**PRED,'detections':[box(),box('tomato',second_confidence,
        [0,0,100,100] if same_region else [150,0,250,100])]}
    f,ui=flow();cycle(f,evidence(),pred)
    assert f.phase==expected and not f.confirm()
    if expected=='MULTI_CLASS':assert not f.open_catalog() and not f.confirm_single_type()
    else:assert f.confirm_single_type() and f.select('cai_thia')


def test_uncertain_cycle_preserves_history_but_cannot_count_as_support():
    f,ui=flow();cycle(f,evidence())
    first=f.memory_votes.votes[0]
    cycle(f,dict(status='uncertain_mixture',mixture_checked=True,products=[]))
    assert f.memory_votes.votes[0]==first and len(f.memory_votes.votes)==2
    assert f.memory_votes.last_reason=='SCENE_UNRESOLVED'
    cycle(f,evidence());assert f.phase=='LOW_CONFIDENCE'
    cycle(f,evidence());assert f.phase=='PREVIEW'


def test_fusion_is_generic_and_sale_toggle_does_not_prefer_the_yolo_sku():
    from kiosk_flow import KioskFlow
    from ui_server import UIState
    product=dict(id=99,product_code='new_herb',name='Rau mới',ai_label=None,price_per_kg=20000)
    f=KioskFlow(UIState(),None,PRODUCTS+[product],save_samples=False)
    mem={**evidence(),'candidate':{**evidence()['candidate'],'product_id':99,'product_code':'new_herb'}}
    pred={**PRED,'detections':[box() for _ in range(16)]}
    cycle(f,mem,pred)
    f.apply_catalog([{**p,'is_active':False} if p['product_code']=='dua_leo' else p for p in PRODUCTS]+[product],'2')
    cycle(f,mem,pred);assert f.candidate['product_code']=='new_herb'
    f.apply_catalog(PRODUCTS+[product],'3')
    cycle(f,mem,pred);assert f.candidate['product_code']=='new_herb'


def test_weak_memory_below_suggest_cannot_silently_fallback_in_fragmented_scene():
    mem=dict(status='none',scene_checked=True,object_count=11,objects=[],margin=.2,
        candidates=[dict(product_code='cai_thia',product_id=40,similarity=.76,sample_count=3,support_count=0)])
    f,ui=flow();cycle(f,mem,{**PRED,'detections':[box() for _ in range(11)]})
    assert f.phase=='LOW_CONFIDENCE' and f.candidate is None
    assert f._recognition_reason=='WEAK_MEMORY_WITH_OVERLAPPING_DETECTIONS'
    assert f.open_catalog() and f.select('cai_thia') and f.confirm()


def test_weak_crop_labels_are_not_promoted_to_proven_multiple_skus():
    objects=[dict(status='suggest',candidate=dict(product_code=code),bbox=[i*150,0,i*150+80,80])
             for i,code in enumerate(('cai_thia','ca_chua'))]
    assert memory_object_scene(objects)=='uncertain'
    objects=[{**o,'status':'auto','margin':.2,
              'candidate':{**o['candidate'],'similarity':.99,'sample_count':3,'support_count':3}} for o in objects]
    assert memory_object_scene(objects)=='multi_class'
    objects[1]['bbox']=objects[0]['bbox']
    assert memory_object_scene(objects)=='uncertain'


def test_iou_containment_and_inconsistent_class_id():
    iou,containment=box_overlap([0,0,100,100],[10,10,20,20])
    assert iou==.01 and containment==1
    bad=detection_geometry([box(class_id=5)])
    assert bad['invalid_count']==1 and not bad['boxes']
    f,ui=flow();cycle(f,None,{**PRED,'detections':[box(class_id=5)]})
    assert f.phase=='UNCERTAIN_MIXTURE' and not f.confirm()


def test_scene_crops_only_distinct_groups_and_retains_full_jpeg_query(tmp_path):
    image=tmp_path/'query.jpg';Image.new('RGB',(640,480),'white').save(image)
    memory=ProductMemory(Extractor(),tmp_path/'samples')
    with (patch.object(memory,'match',return_value=evidence()) as full,
            patch.object(memory.extractor,'extract_rgb') as crops):
        result=memory.match_scene(image,Image.open(image).convert('RGB'),PRODUCTS,[box() for _ in range(16)])
    full.assert_called_once();assert not crops.called
    assert result['object_count']==16 and result['object_groups']==1


def test_evaluator_rejects_enrollment_leakage_duplicate_queries_and_synthetic_cases(tmp_path):
    p=tmp_path/'query.jpg';p.write_bytes(b'query')
    case=dict(image='query.jpg',source='real_capture',products=['fixture'])
    with pytest.raises(ValueError,match='LEAKAGE'):
        validate_queries([case],{hashlib.sha256(p.read_bytes()).hexdigest()},tmp_path)
    with pytest.raises(ValueError,match='DUPLICATE'):
        validate_queries([case,case],set(),tmp_path)
    with pytest.raises(ValueError,match='Real capture'):
        validate_queries([{**case,'source':'composite'}],set(),tmp_path)
    assert distribution([.8,.9])['mean']==pytest.approx(.85)
