"""Research safeguards and mathematical contracts; synthetic fixtures are not accuracy evidence."""
import hashlib
import json

import numpy as np
from PIL import Image,ImageDraw
import pytest

from memory_research import (METHODS,Origin,augment,bbox_crop,feature_version,features,
    foreground_crop,metric_summary,near_duplicate,rank,split_audit,square)
from compare_memory_methods import research_decision,write_new
from diagnose_catalog import failure


def colored_scene(color='purple'):
    image=Image.new('RGB',(160,120),'white');ImageDraw.Draw(image).ellipse((50,25,100,90),fill=color)
    return image


def test_letterbox_preserves_product_proportions_and_white_padding():
    image=Image.new('RGB',(200,50),'red');out=square(image)
    assert out.size==(224,224) and out.getpixel((0,0))==(255,255,255)
    a=np.asarray(out);red=(a[:,:,0]>200)&(a[:,:,1]<50)
    ys,xs=np.nonzero(red)
    assert (xs.max()-xs.min()+1)/(ys.max()-ys.min()+1)==pytest.approx(4,rel=.05)


def test_bbox_union_covers_all_hypotheses_and_fails_safely_without_boxes():
    image=Image.new('RGB',(200,100),'white')
    crop,info=bbox_crop(image,[dict(bbox=[10,20,50,60],confidence=.99),dict(bbox=[100,10,150,70],confidence=.3)])
    assert info['box_count']==2 and info['bbox'][0]<10 and info['bbox'][2]>150
    assert crop.width>140
    fallback,info=bbox_crop(image,[dict(bbox=[1,1,float('nan'),50],confidence=.9)])
    assert not info['valid'] and fallback.size==image.size


def test_foreground_detects_colored_products_and_does_not_promise_white_on_white():
    crop,info,mask=foreground_crop(colored_scene())
    assert info['valid'] and crop.width<160 and np.asarray(mask).sum()>0
    # Pale-on-white is a known limitation, not a fabricated success.
    _,white,_=foreground_crop(colored_scene((250,250,250)))
    assert not white['valid']


def test_neutral_shadow_is_not_a_second_product():
    image=Image.new('RGB',(160,120),'white');draw=ImageDraw.Draw(image)
    draw.ellipse((10,40,50,75),fill=(190,190,190));draw.ellipse((80,25,120,80),fill='red')
    _,info,_=foreground_crop(image)
    assert info['components']==1


def test_foreground_multiple_components_and_edge_cut_are_reported():
    image=Image.new('RGB',(160,120),'white');draw=ImageDraw.Draw(image)
    draw.ellipse((25,20,60,70),fill='red');draw.ellipse((95,30,130,80),fill='green')
    _,info,_=foreground_crop(image)
    assert info['components']==2 and info['bbox'][0]<25 and info['bbox'][2]>130
    draw.rectangle((0,0,10,119),fill='blue')
    _,info,_=foreground_crop(image);assert info['edge_components']>=1


class Extractor:
    model_id='test-feature-model'
    def extract_rgb(self,image):
        a=np.asarray(image.resize((1,1)),dtype=float)[0,0]
        return [a[0]+1,a[1]+1,a[2]+1]


@pytest.mark.parametrize('method',METHODS)
def test_same_preprocessing_for_both_roles_and_distinct_version(method):
    image=colored_scene();extractor=Extractor()
    a,ia=features(extractor,image,method,[]);b,ib=features(extractor,image,method,[])
    assert len(a)==len(b) and all(np.allclose(x,y) for x,y in zip(a,b))
    assert all(np.linalg.norm(v)==pytest.approx(1) for v in a)
    assert feature_version(extractor,method)!=extractor.model_id
    assert len({feature_version(extractor,m) for m in METHODS})==len(METHODS)


def test_augmented_views_and_prototypes_never_inflate_support():
    vector=np.array([1.,0.],dtype=np.float32)
    origin=Origin('new_sku',71,'same-original','cycle-1',[vector]*8,'carrot')
    result=rank([vector]*8,[origin,origin],'D_augmentation')
    assert result['candidate']['sample_count']==result['candidate']['support_count']==1
    assert result['candidate']['confirmed_capture_support']==1
    assert not result['single_cycle_eligible']
    proto=rank([vector],[origin],'E_prototype_nn')
    assert proto['candidate']['prototype_similarity']==pytest.approx(1)
    assert not proto['single_cycle_eligible']


def test_enrollment_bank_keeps_canonical_query_preprocessing_but_one_inference():
    image=colored_scene();extractor=Extractor()
    enrollment,ei=features(extractor,image,'D_enrollment_bank',role='enrollment')
    query,qi=features(extractor,image,'D_enrollment_bank',role='query')
    assert len(enrollment)==8 and len(query)==1
    assert np.allclose(enrollment[0],query[0])
    assert ei['extractor_calls']==8 and qi['extractor_calls']==1


def test_three_independent_originals_keep_one_cycle_strong_evidence():
    v=np.array([1.,0.]);origins=[Origin('any_sku',90,f'hash{i}',f'capture{i}',[v],'carrot') for i in range(3)]
    result=rank([v],origins,'A_full');assert result['single_cycle_eligible']
    pred=dict(class_name='carrot',confidence=.99,detections=[])
    assert research_decision(result,pred,[])[2]=='MEMORY'
    for origin in origins:origin.capture_id='same-capture'
    assert not rank([v],origins,'A_full')['single_cycle_eligible']


def record(image,sha='query',**kw):return dict(image='fixture.jpg',sha256=sha,rgb=image,**kw)


def test_split_rejects_self_augmentation_near_view_and_same_specimen():
    image=colored_scene();enrollment=[record(image,'source',specimen_id='object-a')]
    for query in [record(image,'source'),record(image.copy(),'different-jpeg'),
                  record(colored_scene('green'),origin_sha256='source'),
                  record(colored_scene('green'),augmentation_of='source'),
                  record(colored_scene('green'),specimen_id='object-a')]:
        accepted,excluded=split_audit(enrollment,[query])
        assert not accepted and excluded
    assert near_duplicate(image,image.copy())['near']


def test_strict_split_requires_verified_different_specimens():
    e=[record(colored_scene(),'enrollment',specimen_id='a')]
    query=record(colored_scene('green'),'different',specimen_id=None)
    assert split_audit(e,[query])[0]
    assert not split_audit(e,[query],True)[0]
    query['specimen_id']='b';assert split_audit(e,[query],True)[0]


def test_metric_denominators_and_auto_error_are_explicit():
    rows=[dict(scene='single',truth_sku='a',top1='a',phase='PREVIEW',source='MEMORY',sku='a'),
          dict(scene='single',truth_sku='b',top1='a',phase='PREVIEW',source='MEMORY',sku='a'),
          dict(scene='single',truth_sku='a',top1='a',phase='LOW_CONFIDENCE',source='NONE',sku=None),
          dict(scene='single',truth_sku=None,top1='a',phase='PREVIEW',source='MEMORY',sku='a'),
          dict(scene='mixed',truth_sku=None,top1='a',phase='MULTI_CLASS',source='NONE',sku=None)]
    result=metric_summary(rows)
    assert result['denominator']==3 and result['top1_accuracy']==pytest.approx(2/3)
    assert result['auto_correct_rate']==result['auto_wrong_rate']==result['manual_rate']==pytest.approx(1/3)
    assert result['mixed_count']==1 and result['mixed_preview_count']==0


def test_geometry_guard_precedes_any_new_memory_method():
    result=dict(single_cycle_eligible=True,candidate=dict(product_code='new_sku'))
    prediction=dict(class_name='carrot',confidence=.99,detections=[
        dict(label='carrot',confidence=.99,bbox=[0,0,80,80]),
        dict(label='tomato',confidence=.99,bbox=[100,0,180,80])])
    assert research_decision(result,prediction,[])[0]=='MULTI_CLASS'


def test_experimental_cache_refuses_overwrite_and_diagnostics_do_not_leak(tmp_path):
    path=tmp_path/'features.json';write_new(path,dict(model_id='new-version',vector=[1,0]))
    before=path.read_bytes()
    with pytest.raises(FileExistsError):write_new(path,dict(model_id='another-version'))
    assert path.read_bytes()==before
    try:raise RuntimeError('secret-device-key') from TimeoutError('timed out')
    except RuntimeError as exc:result=failure(exc)
    assert result['timed_out'] and 'secret-device-key' not in json.dumps(result)
