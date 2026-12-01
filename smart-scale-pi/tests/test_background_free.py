"""Reference-free runtime routing and the terminal Fusion identity table."""
import copy
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image,ImageDraw

from capture_quality import inspect_capture
from recognition_policy import Fusion70Policy
from test_fusion70 import run,detection


def setup(confidence=.4,nearest=.72,change=None,memory=True):
    def configure(f,p,m):
        f.fusion70_policy=Fusion70Policy(True,background_free=True)
        bind=dict(cycle_id=f.cycle_id,image_path='images/current.jpg')
        p['image_quality']=dict(version='capture_quality_v1',usable=True,status='VALID',**bind)
        p['foreground_coverage'].update(usable=False,boundary=True,reason='COVERAGE_LIGHTING_DRIFT')
        p['foreground_scene']['eligible']=False
        if change:change(f,p,m)
    return run(confidence,nearest,memory=memory,change=configure)


@pytest.mark.parametrize('confidence,nearest,phase,sku',[
    (0,.70,'PREVIEW','new_item'),(.2719,.7916,'PREVIEW','new_item'),
    (0,.7855,'PREVIEW','new_item'),(.9391,.6415,'PREVIEW','native'),
    (.7969,.9148,'LOW_CONFIDENCE',None),(.9,.9,'LOW_CONFIDENCE',None),
    (.6999,.6999,'LOW_CONFIDENCE',None)])
def test_identity_table_ignores_obsolete_background_metadata(confidence,nearest,phase,sku):
    f,ui,_,_,_=setup(confidence,nearest)
    assert f.phase==phase and (f.candidate or {}).get('product_code')==sku
    assert not f.mixture_blocked and not f.cart.snapshot()['items']
    assert f._fusion70_diagnostic['mode']=='FUSION_70_BACKGROUND_FREE'
    if phase=='PREVIEW':
        assert f.confirm() and not f.confirm()
        assert not f.cart.outbox_records()
    else:assert not f.confirm()


def test_agreement_and_source_failure():
    def agree(f,p,m):
        f.reference_products[0]['ai_label']='carrot';f.reference_products[1]['ai_label']='banana'
    assert setup(.9,.9,agree)[0]._recognition_source=='FUSION_AGREEMENT'
    assert setup(0,.8,lambda f,p,m:p.update(source_status='FAILED'))[0].phase=='PREVIEW'
    assert setup(.9,memory=False)[0].phase=='PREVIEW'
    assert setup(0,memory=False)[0].phase=='LOW_CONFIDENCE'


@pytest.mark.parametrize('failure',['unbound','path','invalid','cut','inactive','id','unconfirmed','margin','one_sku','query'])
def test_identity_capture_guards(failure):
    def change(f,p,m):
        if failure=='unbound':p['image_quality']['cycle_id']-=1
        if failure=='path':p['image_quality']['image_path']='images/old.jpg'
        if failure=='invalid':p['image_quality']['usable']=False
        if failure=='cut':p['image_quality'].update(usable=False,status='POSSIBLE_CLIPPING')
        if failure=='inactive':f.reference_products[0]['is_active']=False
        if failure=='id':m['candidates'][0]['product_id']=-1
        if failure=='unconfirmed':m['candidates'][0]['nearest_identity_confirmed']=False
        if failure=='margin':m['candidates'][1]['nearest_similarity']=.71
        if failure=='one_sku':m['candidates']=m['candidates'][:1]
        if failure=='query':m['preview_query_validated']=False
    f,*_=setup(change=change)
    assert f.phase!='PREVIEW' and not f.confirm()


@pytest.mark.parametrize('kind',['mixed','appearance','overlap','unavailable','distinct_classes'])
def test_mixture_guards_remain_active(kind):
    def change(f,p,m):
        p['detections']=[detection(.9),detection(.9,box=[400,100,520,250])]
        if kind=='mixed':p['detections'][1]['label']='tomato'
        if kind=='appearance':p['object_homogeneity'].update(reason='REGION_APPEARANCE_DISAGREEMENT',status='uncertain')
        if kind=='overlap':p['object_homogeneity'].update(reason='OVERLAPPING_REGIONS_UNVERIFIED',status='uncertain')
        if kind=='unavailable':p['object_homogeneity']['usable']=False
        if kind=='distinct_classes':p['detections'][1].update(label='tomato',confidence=.4)
    f,*_=setup(change=change)
    assert f.phase in {'MULTI_CLASS','UNCERTAIN_MIXTURE'} and not f.confirm()


def test_same_sku_multiple_observed_regions_and_late_ai():
    def same(f,p,m):p['detections']=[detection(.9),detection(.9,box=[400,100,520,250])]
    f,_,p,m,c=setup(.9,.6,same)
    assert f.phase=='PREVIEW'
    assert f.select('new_item')
    f.recognized(c,p,'images/current.jpg',m)
    assert f.candidate['product_code']=='new_item'


def test_runtime_selection_never_constructs_legacy_verifiers(monkeypatch):
    import main
    for flag in ['COVERAGE','MIXTURE','HOMOGENEITY','FUSION_70','BOUNDARY_BACKGROUND','CONFLICT_PREVIEW']:
        monkeypatch.setenv('PRODUCT_MEMORY_'+flag+'_ENABLED','true')
    monkeypatch.setenv('PRODUCT_MEMORY_BACKGROUND_FREE_ENABLED','true')
    flow=SimpleNamespace(fusion70_policy=Fusion70Policy.from_environment())
    with patch.object(main.BackgroundVerifier,'from_record',side_effect=AssertionError('reference read')),\
         patch.object(main.ForegroundCoverageVerifier,'from_environment',side_effect=AssertionError('coverage')),\
         patch.object(main.MixtureVerifier,'from_environment',side_effect=AssertionError('mixture')),\
         patch.object(main,'_setting',side_effect=AssertionError('legacy setting read')):
        mixture,bbox,coverage,hg=main.recognition_verifiers(flow,None,None)
    assert mixture is bbox is coverage is None and hg is not None


def test_capture_quality_needs_no_reference_or_exposure_calibration(tmp_path):
    image=Image.new('RGB',(640,480),'white');ImageDraw.Draw(image).ellipse((200,180,380,300),fill='#252525')
    path=tmp_path/'query.jpg';image.save(path)
    assert inspect_capture(path,image)['usable']
    Image.new('RGB',(640,480),'white').save(path)
    assert not inspect_capture(path,Image.open(path))['usable']
    path.write_bytes(b'broken')
    assert not inspect_capture(path,image)['usable']


def test_compact_body_truncation_is_not_merely_an_edge_bbox(tmp_path):
    image=Image.new('RGB',(640,480),'white');ImageDraw.Draw(image).ellipse((200,-50,380,120),fill='#252525')
    path=tmp_path/'query.jpg';image.save(path)
    quality=inspect_capture(path,image)
    assert quality['status']=='POSSIBLE_CLIPPING' and quality['clipping_evidence']
    image=Image.new('RGB',(640,480),'white');d=ImageDraw.Draw(image)
    d.rectangle((0,0,640,15),fill='#65522c');d.ellipse((200,180,380,300),fill='#252525');image.save(path)
    assert inspect_capture(path,image)['usable']


def test_per_capture_runtime_never_calls_reference_scene_or_debug(tmp_path):
    import main
    from roi import apply_roi, load_config
    image=Image.new('RGB',(640,480),'white');ImageDraw.Draw(image).ellipse((200,180,380,300),fill='#252525')
    # Match the camera contract, including operator-selected polygon_crop.
    image=apply_roi(image,load_config())
    path=tmp_path/'query.jpg';image.save(path)
    hg=main.ObjectHomogeneityVerifier(None)
    with patch.object(hg,'analyze_scene',side_effect=AssertionError('foreground scene')),\
         patch.object(main,'save_foreground_debug',side_effect=AssertionError('shadow debug')):
        evidence=main.background_free_evidence(path,image,[],hg,4,'images/query.jpg')
    assert set(evidence)=={'image_quality','object_homogeneity'}
    assert evidence['image_quality']['usable'] and evidence['object_homogeneity']['embedding_calls']==0
