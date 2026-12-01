"""Spatial evidence must gate total-weight assignment, independently of background."""
import copy
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image,ImageDraw

from object_memory_research import build_bank
from region_fusion import RegionFusionVerifier,propose_regions
from recognition_policy import Fusion70Policy
from test_background_free import setup


def fused(status='multi_class',change=None):
    def configure(f,p,m):
        f.fusion70_policy=Fusion70Policy(True,background_free=True,region_aware=True)
        p['region_fusion']=dict(version='region_fusion_v1',usable=True,status=status,
            reason='SPATIALLY_DISTINCT_YOLO_AND_OBJECT_MEMORY' if status=='multi_class' else 'TEST_REGION_EVIDENCE',
            cycle_id=f.cycle_id,image_path='images/current.jpg')
        if change:change(f,p,m)
    return setup(.95,.75,configure)


def test_spatially_distinct_identities_block_total_weight_and_catalog_override():
    f,ui,_,_,_=fused()
    assert f.phase=='MULTI_CLASS' and f.mixture_blocked and not f.select('new_item') and not f.confirm()
    assert not f.cart.snapshot()['items'] and not f.cart.outbox_records()
    assert not ui.get_state()['suggestions']


def test_distinct_unknown_regions_require_attestation_not_identity_choice():
    f,*_=fused('uncertain')
    assert f.phase=='UNCERTAIN_MIXTURE' and not f.select('new_item') and not f.confirm()


def test_no_independent_region_evidence_preserves_single_object_fusion_choice():
    f,*_=fused('no_additional_evidence')
    assert f.phase=='LOW_CONFIDENCE' and not f.mixture_blocked
    assert f.select('new_item') and f.confirm()


@pytest.mark.parametrize('invalid',['missing','version','cycle','path','failure'])
def test_unbound_spatial_evidence_fails_closed(invalid):
    def change(f,p,m):
        if invalid=='missing':p.pop('region_fusion')
        if invalid=='version':p['region_fusion']['version']='other'
        if invalid=='cycle':p['region_fusion']['cycle_id']-=1
        if invalid=='path':p['region_fusion']['image_path']='old.jpg'
        if invalid=='failure':p['region_fusion']['usable']=False
    f,*_=fused('no_additional_evidence',change)
    assert f.phase=='UNCERTAIN_MIXTURE' and not f.confirm()


def test_region_trial_only_activates_inside_background_free(monkeypatch):
    monkeypatch.setenv('PRODUCT_MEMORY_REGION_AWARE_ENABLED','true')
    monkeypatch.setenv('PRODUCT_MEMORY_BACKGROUND_FREE_ENABLED','false')
    assert not Fusion70Policy.from_environment().region_aware
    monkeypatch.setenv('PRODUCT_MEMORY_BACKGROUND_FREE_ENABLED','true')
    assert Fusion70Policy.from_environment().region_aware


class Extractor:
    model_id='unit_test_extractor'
    dimension=3
    calls=0
    def extract_rgb(self,image):
        self.calls+=1
        a=np.asarray(image.convert('RGB'),dtype=float)/255
        sat=a.max(axis=2)-a.min(axis=2)
        values=a[sat>.3]
        return values.mean(axis=0) if len(values) else np.ones(3)
    def extract_embedding(self,path):return self.extract_rgb(Image.open(path))


@pytest.fixture
def bank(tmp_path):
    annotations=[]
    products=[]
    for index,(sku,colour) in enumerate([('first','red'),('second','blue')],1):
        image=Image.new('RGB',(640,480),'white');ImageDraw.Draw(image).ellipse((200,150,340,310),fill=colour)
        path=tmp_path/(sku+'.jpg');image.save(path)
        path.with_suffix('.json').write_text(json.dumps(dict(product_code=sku,product_id=index,
            product_name=sku,confirmation_type='manual_product_selection',confirmation={'cycle_token':sku})))
        annotations.append(dict(image=path.name,sha256=hashlib.sha256(path.read_bytes()).hexdigest(),reviewed=True,
            label_source='offline_visual_review_of_confirmed_scene',boxes=[[200,150,340,310]]))
        products.append(dict(product_code=sku,id=index,is_active=True,ai_label='carrot' if index==1 else None))
    extractor=Extractor();out=tmp_path/'object-bank.json'
    build_bank(extractor,annotations,out,tmp_path)
    verifier=RegionFusionVerifier(extractor,out,tmp_path)
    assert verifier.bank is not None
    return verifier,products,tmp_path,annotations


def test_object_bank_version_confirmation_and_source_integrity(bank):
    verifier,_,root,_=bank
    data=json.loads(verifier.bank_path.read_text());data['object_model_id']='wrong'
    wrong=root/'wrong.json';wrong.write_text(json.dumps(data))
    assert RegionFusionVerifier(verifier.extractor,wrong,root).bank is None
    (root/'first.json').write_text('{}')
    assert RegionFusionVerifier(verifier.extractor,verifier.bank_path,root).bank is None


def test_capture_count_not_crop_count_and_single_sku_margin_is_unknown(bank):
    verifier,products,root,ann=bank
    verifier.bank['records'][0]['objects']*=3
    im=Image.open(root/'first.jpg')
    ranked=verifier.rank(im,[200,150,340,310],products,'not-query')
    assert ranked[0]['capture_count']==1 and ranked[0]['eligible']
    ranked=verifier.rank(im,[200,150,340,310],products[:1],'not-query')
    assert ranked[0]['margin'] is None and not ranked[0]['eligible']


def test_query_future_inactive_and_mismatched_id_never_localize(bank):
    verifier,products,root,ann=bank
    image=Image.open(root/'first.jpg');box=[200,150,340,310]
    assert not verifier.rank(image,box,products,'not-query',allowed_hashes=set())
    ranked=verifier.rank(image,box,products,ann[0]['sha256'])
    assert all(r['sku']!='first' for r in ranked)
    invalid=copy.deepcopy(products);invalid[0]['is_active']=False;invalid[1]['id']=99
    assert not verifier.rank(image,box,invalid,'not-query')


def test_independent_regions_have_spatially_localized_sku_evidence(bank):
    verifier,products,root,_=bank
    image=Image.new('RGB',(640,480),'white');d=ImageDraw.Draw(image)
    d.ellipse((110,120,250,300),fill='red');d.ellipse((390,120,530,300),fill='blue')
    path=root/'mixed.jpg';image.save(path)
    result=verifier.analyze(image,[dict(label='carrot',confidence=.95,bbox=[110,120,250,300])],None,products,path)
    assert result['status']=='multi_class' and result['localized_sku']=='second'
    assert result['embedding_calls']==2  # rank + homogeneity reuse identical current crops


def test_source_disagreement_on_one_region_is_not_mixture(bank):
    verifier,products,root,_=bank
    im=Image.open(root/'second.jpg')
    result=verifier.analyze(im,[dict(label='carrot',confidence=.95,bbox=[200,150,340,310])],None,products,root/'second.jpg')
    assert result['status']=='no_additional_evidence' and result['embedding_calls']==0


def test_no_reference_needed_even_when_bank_unavailable():
    im=Image.new('RGB',(640,480),'white');ImageDraw.Draw(im).ellipse((180,120,350,300),fill='blue')
    verifier=RegionFusionVerifier(None,'missing-object-bank.json')
    with patch('bbox_verification.BackgroundVerifier.from_record',side_effect=AssertionError('reference read')):
        result=verifier.analyze(im,[],None,[],Path('missing-query.jpg'))
    assert result['usable'] and result['embedding_calls']==0


def test_multiple_same_appearance_regions_do_not_become_multiple_skus(bank):
    verifier,products,root,_=bank
    im=Image.new('RGB',(640,480),'white');d=ImageDraw.Draw(im)
    d.ellipse((110,120,250,300),fill='blue');d.ellipse((390,120,530,300),fill='blue')
    path=root/'two.jpg';im.save(path)
    result=verifier.analyze(im,[],None,products,path)
    assert result['status']=='no_additional_evidence'


def test_distinct_unknown_colours_cannot_be_assigned_to_single_sku(bank):
    verifier,products,root,_=bank
    im=Image.new('RGB',(640,480),'white');d=ImageDraw.Draw(im)
    d.ellipse((110,120,250,300),fill='red');d.ellipse((390,120,530,300),fill='blue')
    path=root/'two.jpg';im.save(path)
    result=verifier.analyze(im,[],None,products,path)
    assert result['status']=='uncertain'  # no detector identity to claim two SKUs


def test_touching_different_colours_remain_spatial_hypotheses_not_one_object(bank):
    verifier,products,root,_=bank
    im=Image.new('RGB',(640,480),'white');d=ImageDraw.Draw(im)
    d.ellipse((110,120,285,300),fill='red');d.ellipse((270,120,440,300),fill='blue')
    path=root/'touching.jpg';im.save(path)
    proposals,_=propose_regions(im)
    assert len(proposals)>=2 and all('parent_bbox' in r for r in proposals)
    result=verifier.analyze(im,[],None,products,path)
    assert result['status']=='uncertain'


def test_runtime_helper_binds_spatial_guard_without_foreground_reference(bank):
    from main import background_free_evidence
    from mixture_detection import ObjectHomogeneityVerifier
    verifier,products,root,_=bank
    image=Image.open(root/'first.jpg')
    result=background_free_evidence(root/'first.jpg',image,[],ObjectHomogeneityVerifier(None),
        12,'images/current.jpg',verifier,None,products)
    assert result['region_fusion']['cycle_id']==12
    assert result['region_fusion']['image_path']=='images/current.jpg'
    assert 'foreground_coverage' not in result


def test_thin_view_spanning_boundary_band_is_not_a_second_product():
    im=Image.new('RGB',(640,480),'white');d=ImageDraw.Draw(im)
    d.rectangle((0,0,640,16),fill='#65452a');d.ellipse((220,160,390,320),fill='blue')
    regions,rejected=propose_regions(im)
    assert len(regions)==1
    assert any(r['reason']=='DIFFUSE_ELONGATED_BOUNDARY_STRIP' for r in rejected)


def test_small_edge_product_is_not_discarded_as_a_view_spanning_band():
    im=Image.new('RGB',(640,480),'white');ImageDraw.Draw(im).ellipse((250,-10,350,100),fill='blue')
    regions,_=propose_regions(im)
    assert regions and regions[0]['bbox'][1]==0


def test_small_compact_second_product_at_edge_still_vetoes_single_sku(bank):
    verifier,products,root,_=bank
    im=Image.new('RGB',(640,480),'white');d=ImageDraw.Draw(im)
    d.ellipse((110,120,280,300),fill='red');d.ellipse((-2,170,24,210),fill='blue')
    path=root/'small-second.jpg';im.save(path)
    result=verifier.analyze(im,[],None,products,path)
    assert result['status']=='uncertain' and len(result['regions'])>=2


def test_replay_bank_uses_indexed_events_from_current_process_epoch():
    from evaluate_incremental_memory import logged_bank_at
    text=('Customer display: localhost\n'
          'INFO: ENROLLMENT STATE=INDEXED SKU=old SAMPLE=old/a.jpg REASON=\n'
          'INFO: EMBEDDING_SAVED=True SKU=old BANK_REVISION=7\n'
          'CAPTURE first\nCustomer display: localhost\n'
          'INFO: ENROLLMENT STATE=INDEXED SKU=new SAMPLE=new/b.jpg REASON=\n'
          'INFO: EMBEDDING_SAVED=True SKU=new BANK_REVISION=1\nCAPTURE second\n'
          'INFO: ENROLLMENT STATE=INDEXED SKU=future SAMPLE=future/c.jpg REASON=\n'
          'INFO: EMBEDDING_SAVED=True SKU=future BANK_REVISION=2\n')
    assert logged_bank_at(text,text.index('CAPTURE first'))=={'old/a.jpg':7}
    assert logged_bank_at(text,text.index('CAPTURE second'))=={'new/b.jpg':1}


def test_compact_boundary_fragment_needs_object_corroboration():
    from region_fusion import object_evidence
    fragment=dict(bbox=[544,96,560,136],area=29,density=.725,
                  boundary_pixels=10,white_rim_fraction=.784)
    evidence=object_evidence(fragment,[])
    assert not evidence['credible'] and not evidence['independent']
    # A small actual product must survive when independently corroborated.
    detected=object_evidence(fragment,[dict(label='item',confidence=.8,bbox=fragment['bbox'])])
    assert detected['credible'] and detected['independent']
    learned=object_evidence(dict(fragment,candidates=[dict(eligible=True)]),[])
    assert learned['credible'] and learned['localized_identity']


def test_unverified_extra_crop_difference_cannot_veto_scene(bank):
    verifier,products,root,_=bank
    image=Image.open(root/'first.jpg')
    regions=[dict(bbox=[200,150,340,310],area=1000,density=.8,boundary_pixels=0,white_rim_fraction=.8),
             dict(bbox=[544,96,560,136],area=29,density=.725,boundary_pixels=10,white_rim_fraction=.784)]
    with patch('region_fusion.propose_regions',return_value=(regions,[])), \
         patch.object(verifier,'rank',return_value=[dict(eligible=False,nearest=.4,margin=.02)]):
        result=verifier.analyze(image,[],None,products,root/'first.jpg')
    assert result['status']=='no_additional_evidence'
    assert len(result['regions'])==1 and len(result['unverified_regions'])==1
    assert result['reason']=='NO_CORROBORATED_ADDITIONAL_OBJECT'


def test_unknown_interior_body_is_not_discarded_without_identity():
    from region_fusion import object_evidence
    region=dict(bbox=[20,30,120,160],area=600,density=.7,boundary_pixels=0,white_rim_fraction=.8)
    evidence=object_evidence(region,[])
    assert evidence['credible'] and evidence['independent'] and not evidence['localized_identity']


def test_overlapping_chromatic_part_is_not_itself_independent_object():
    from region_fusion import object_evidence
    region=dict(bbox=[30,40,120,160],area=500,density=.7,boundary_pixels=0,
                white_rim_fraction=.8,proposal_source='CONNECTED_CHROMATIC_PART')
    evidence=object_evidence(region,[dict(label='item',confidence=.9,bbox=[20,30,130,170])])
    assert evidence['credible'] and not evidence['independent']


def test_debug_rgb_roundtrip_is_pixel_exact_and_bound_to_capture(tmp_path):
    from main import save_region_capture_debug
    from evaluate_incremental_memory import saved_capture_rgb
    path=tmp_path/'capture.jpg'
    rgb=Image.fromarray(np.arange(24*24*3,dtype=np.uint8).reshape(24,24,3))
    rgb.save(path)
    save_region_capture_debug(path,rgb,dict(region_fusion=dict(status='no_additional_evidence')))
    assert np.array_equal(np.asarray(Image.open(saved_capture_rgb(path))),np.asarray(rgb))
    path.write_bytes(b'changed capture')
    with pytest.raises(ValueError,match='binding mismatch'):saved_capture_rgb(path)


def test_optional_debug_write_failure_does_not_fail_decision(tmp_path):
    from main import save_region_capture_debug
    path=tmp_path/'missing'/'capture.jpg'
    assert save_region_capture_debug(path,Image.new('RGB',(10,10)),{})>=0
