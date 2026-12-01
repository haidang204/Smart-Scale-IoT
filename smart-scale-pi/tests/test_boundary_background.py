"""Synthetic contracts, not real-product accuracy claims; native replay is separate."""
import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image,ImageDraw

from bbox_verification import BackgroundVerifier
from mixture_detection import boundary_background_evidence


def evidence(change=None):
    bg=Image.new('RGB',(640,480),(65,50,33));draw=ImageDraw.Draw(bg)
    draw.rectangle([40,80,600,479],fill=(200,200,200))
    draw.rectangle([500,0,532,28],fill=(30,18,7))
    a=np.asarray(bg.resize((160,120),Image.Resampling.BILINEAR),float).copy()
    b=a.copy();mask=np.zeros((120,160),bool);mask[30:60,60:90]=True
    a[30:60,60:90]=20
    candidate=np.zeros_like(mask);candidate[0:7,125:133]=True
    a[candidate]=(65,50,33);mask|=candidate
    ref=SimpleNamespace(empty_frames=[bg.copy() for _ in range(3)])
    state=dict(a=a,b=b,mask=mask,candidate=candidate,valid=np.ones_like(mask),
               geometry={'boxes':[]},reference=ref)
    if change:change(state)
    removed,rows,surface=boundary_background_evidence(state['a'],state['b'],state['valid'],
        state['mask'],state['geometry'],state['reference'],30)
    return removed,rows,surface,state


def test_detached_off_tray_shadow_brightening_can_be_certified():
    removed,rows,surface,s=evidence()
    assert np.array_equal(removed,s['candidate'])
    assert rows[0]['eligible'] and rows[0]['distance_rgb']>100
    assert not rows[0]['surface_overlap'] and not rows[0]['new_contour']
    assert not (removed&s['mask']&~s['candidate']).any()
    assert surface[40,70]


@pytest.mark.parametrize('kind',['detector','near_body','on_surface','unstable','dark',
    'white_object','new_contour','large','one_region','missing_burst','invalid_surface'])
def test_real_or_unverified_region_never_removed_by_area_or_location_alone(kind):
    def change(s):
        c=s['candidate']
        if kind=='detector':s['geometry']['boxes']=[dict(bbox=[500,0,532,28],confidence=.26)]
        if kind=='near_body':
            s['mask'][9:13,125:133]=True;s['a'][9:13,125:133]=20
        if kind=='on_surface':
            for image in s['reference'].empty_frames:ImageDraw.Draw(image).rectangle([490,0,550,90],fill=(200,200,200))
        if kind=='unstable':ImageDraw.Draw(s['reference'].empty_frames[0]).rectangle([500,0,532,28],fill='white')
        if kind=='dark':s['a'][c]=(10,8,3)
        if kind=='white_object':s['a'][c]=250
        if kind=='new_contour':
            # Brighter neutral object on a formerly uniform brown region,
            # rather than removal of an existing background shadow contour.
            s['a'][c]=(150,100,50)
        if kind=='large':
            s['mask'][0:15,110:140]=True;s['a'][0:15,110:140]=(65,50,33)
        if kind=='one_region':s['mask'][30:60,60:90]=False
        if kind=='missing_burst':s['reference'].empty_frames=s['reference'].empty_frames[:2]
        if kind=='invalid_surface':s['reference'].empty_frames=[Image.new('RGB',(640,480),(20,10,5))]*3
    removed,rows,_,_=evidence(change)
    assert not removed.any()
    assert not any(row['eligible'] for row in rows)


def test_background_profile_cached_only_in_ram_and_invalidates_for_new_frame():
    _,_,_,s=evidence();ref=s['reference'];profile=ref._boundary_background_profile
    boundary_background_evidence(s['a'],s['b'],s['valid'],s['mask'],s['geometry'],ref,30)
    assert ref._boundary_background_profile is profile
    ref.empty_frames[0]=ref.empty_frames[0].copy()
    boundary_background_evidence(s['a'],s['b'],s['valid'],s['mask'],s['geometry'],ref,30)
    assert ref._boundary_background_profile is not profile


def test_feature_flag_is_separate_from_fusion_and_off_by_default():
    from mixture_detection import ForegroundCoverageVerifier
    values={'PRODUCT_MEMORY_FUSION_70_ENABLED':'true'}
    with patch('mixture_detection._setting',side_effect=lambda key:values.get(key,'')):
        assert not ForegroundCoverageVerifier.from_environment().policy.boundary_background
        values['PRODUCT_MEMORY_BOUNDARY_BACKGROUND_ENABLED']='true'
        assert ForegroundCoverageVerifier.from_environment().policy.boundary_background


def test_empty_burst_loader_validates_every_image_hash_and_roi(tmp_path):
    roi=tmp_path/'roi.json';roi.write_text('verified roi bytes')
    now=datetime.now(timezone.utc)
    records=[]
    for i in range(3):
        identifier=f'{i:032x}';image=tmp_path/(identifier+'.jpg');Image.new('RGB',(640,480),'white').save(image)
        record=dict(capture_id=identifier,image=image.name,role='background',objects=[],object_count=0,
            empty_scene_confirmed=True,label_source='operator_declared',sensor_mode=[1640,1232,10],
            roi_sha256=hashlib.sha256(roi.read_bytes()).hexdigest(),captured_at=now.isoformat(),
            sha256=hashlib.sha256(image.read_bytes()).hexdigest(),output_size=[640,480])
        (tmp_path/(identifier+'.json')).write_text(json.dumps(record));records.append(record)
    (tmp_path/'manifest.json').write_text(json.dumps({'captures':records}))
    primary=tmp_path/(records[0]['capture_id']+'.json')
    with patch('bbox_verification.CONFIG_PATH',roi):
        assert len(BackgroundVerifier.from_record(primary,include_empty_burst=True).empty_frames)==3
        bad=tmp_path/records[1]['image'];bad.write_bytes(b'bad hash')
        assert len(BackgroundVerifier.from_record(primary,include_empty_burst=True).empty_frames)==2
        assert BackgroundVerifier.from_record(primary).empty_frames==[]


def test_recorded_roi_context_never_changes_live_config(tmp_path):
    from roi import CONFIG_PATH
    from evaluate_incremental_memory import recorded_roi_context
    original=CONFIG_PATH.read_bytes();config=json.loads(original)
    record=tmp_path/'background.json';record.write_text(json.dumps(dict(roi_config=config,
        roi_sha256=hashlib.sha256(original).hexdigest())))
    with recorded_roi_context(record,True):
        from roi import load_config
        assert load_config()==config and CONFIG_PATH.read_bytes()==original
    assert CONFIG_PATH.read_bytes()==original
