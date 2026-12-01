"""Polygon crop/editor contracts, synthetic images and temporary configs only."""
import json
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageChops, ImageDraw
import numpy as np
import pytest

from roi import apply_roi, content_mask, polygon_mask, validate_config
from roi_editor import candidate_config, config_digest, save_confirmed, shaded_overlay
from capture_quality import inspect_capture


def config(color=(255,255,255),padding=0):
    return candidate_config([(20,10),(79,10),(89,69),(10,69)],(100,80),color,padding)


def test_native_crop_no_resize_no_warp_and_mask_independent_of_color():
    source=Image.new('RGB',(100,80),'green');draw=ImageDraw.Draw(source)
    draw.rectangle((40,30,49,39),fill='red')
    for color in [(255,255,255),(114,114,114),(0,0,0)]:
        cfg=config(color);result=apply_roi(source,cfg)
        assert result.size==(80,60)  # exact inclusive bounding rectangle, never 640x480
        assert result.getpixel((0,0))==color
        assert result.getpixel((30,20))==(255,0,0)
        assert result.crop((30,20,40,30)).getextrema()==((255,255),(0,0),(0,0))
        assert content_mask(cfg,result.size).getpixel((0,0))==0
        assert content_mask(cfg,result.size).getpixel((30,20))==255
    assert source.size==(100,80) and source.getpixel((0,0))==(0,128,0)


@pytest.mark.parametrize('points',[
    [(20,10),(89,69),(79,10),(10,69)],
    [(20,10),(20,10),(89,69),(10,69)],
    [(20,10),(79,10),(30,30),(10,69)],
    [(-1,10),(79,10),(89,69),(10,69)],
    [(20,10),(100,10),(89,69),(10,69)],
    [(20,10),(float('nan'),10),(89,69),(10,69)],
])
def test_invalid_operator_points_refused(points):
    with pytest.raises(ValueError):candidate_config(points,(100,80))


@pytest.mark.parametrize('field,value',[
    ('padding_px',-1),('padding_px',33),('padding_px',.5),('padding_px',True),
    ('mask_color',[0,0]),('mask_color',[0,0,256]),('mask_color',[True,0,0]),
    ('frame_size',[0,80]),('frame_size',[100.0,80]),
])
def test_new_schema_fields_validated(field,value):
    cfg=config();cfg[field]=value
    with pytest.raises(ValueError):validate_config(cfg)


def test_resolution_change_refused_not_silently_reprojected():
    cfg=config()
    with pytest.raises(ValueError,match='reference frame size'):
        apply_roi(Image.new('RGB',(200,160)),cfg)
    with pytest.raises(ValueError,match='different geometry'):content_mask(cfg,(640,480))
    cfg.pop('frame_size')
    with pytest.raises(ValueError):validate_config(cfg)


def test_padding_zero_by_default_only_expands_if_operator_configures():
    cfg=config();base=polygon_mask(cfg,(100,80));expanded=polygon_mask(config(padding=2),(100,80))
    assert cfg['padding_px']==0
    assert expanded.getbbox()==(8,8,92,72)
    assert sum(expanded.getdata())>sum(base.getdata())


def test_backup_exact_bytes_stale_refused_and_invalid_save_preserves_config(tmp_path):
    path=tmp_path/'roi.json';original=b'{"old_config": "byte exact"}\n'
    path.write_bytes(original);digest=config_digest(path)
    backup=save_confirmed(config(),path,digest)
    assert backup.read_bytes()==original and json.loads(path.read_text())==config()
    with pytest.raises(ValueError,match='thay đổi'):save_confirmed(config(),path,digest)
    current=path.read_bytes()
    with pytest.raises(ValueError):save_confirmed({},path,config_digest(path))
    assert path.read_bytes()==current
    # Restore is an explicit byte copy; the tool never restores automatically.
    path.write_bytes(backup.read_bytes());assert path.read_bytes()==original


def test_quality_uses_valid_geometry_for_white_gray_black(tmp_path):
    image=Image.effect_noise((100,80),25).convert('RGB')
    masks=[]
    for i,color in enumerate([(255,255,255),(114,114,114),(0,0,0)]):
        cfg=config(color);rgb=apply_roi(image,cfg);path=tmp_path/f'{i}.jpg';rgb.save(path)
        masks.append(np.asarray(content_mask(cfg,rgb.size)))
        result=inspect_capture(path,rgb,cfg)
        assert result['status']=='VALID'
    assert all(np.array_equal(masks[0],m) for m in masks[1:])


def test_quality_rejects_reference_mismatch(tmp_path):
    image=Image.effect_noise((100,80),25).convert('RGB');path=tmp_path/'a.jpg';image.save(path)
    assert not inspect_capture(path,image,config())['usable']


def test_overlay_has_dimensions_and_leaves_original_unchanged():
    source=Image.new('RGB',(100,80),'green');before=source.copy()
    result=shaded_overlay(source,config())
    assert result.size==source.size and ImageChops.difference(result,source).getbbox()
    assert ImageChops.difference(source,before).getbbox() is None


def test_cli_offline_preview_never_saves_without_confirmation(tmp_path):
    import configure_roi
    path=tmp_path/'roi.json';path.write_text(json.dumps(config()))
    image=tmp_path/'frame.png';Image.new('RGB',(100,80),'green').save(image)
    before=path.read_bytes()
    args=['configure_roi.py','--image',str(image),'--config',str(path),'--output-dir',str(tmp_path/'out'),
          '--points','20,10 79,10 89,69 10,69']
    from contextlib import nullcontext
    with patch('sys.argv',args),patch.object(configure_roi,'camera_session',return_value=nullcontext()),\
         patch.object(configure_roi,'exact_preview',side_effect=AssertionError('no AI without confirmation')):
        configure_roi.main()
    assert path.read_bytes()==before and not list(tmp_path.glob('*.before-*'))


def test_editor_cancel_never_writes(tmp_path):
    import configure_roi
    from contextlib import nullcontext
    path=tmp_path/'roi.json';path.write_text(json.dumps(config()))
    image=tmp_path/'frame.png';Image.new('RGB',(100,80),'green').save(image)
    before=path.read_bytes()
    with patch('sys.argv',['configure_roi.py','--image',str(image),'--config',str(path),'--output-dir',str(tmp_path/'out')]),\
         patch.object(configure_roi,'camera_session',return_value=nullcontext()),\
         patch.object(configure_roi,'edit_roi',return_value=None):
        configure_roi.main()
    assert path.read_bytes()==before


def test_outside_object_removed_and_protrusion_only_masked_not_warped():
    source=Image.new('RGB',(100,80),'white');draw=ImageDraw.Draw(source)
    draw.rectangle((0,0,8,7),fill='blue')  # completely outside
    draw.rectangle((35,30,44,39),fill='red')  # centered
    draw.rectangle((0,45,35,52),fill='green')  # elongated object crossing left polygon edge
    result=apply_roi(source,config())
    pixels=list(result.getdata())
    assert (0,0,255) not in pixels
    assert pixels.count((255,0,0))==100
    assert 0 < pixels.count((0,128,0)) < 36*8


@pytest.mark.parametrize('labels,expected',[
    (['banana'],'SINGLE_CLASS'),(['cucumber'],'SINGLE_CLASS'),
    (['banana','banana'],'SINGLE_CLASS'),(['banana','carrot'],'MULTI_CLASS'),
])
def test_edge_touching_boxes_not_automatically_discarded(labels,expected):
    from yolo_only import classify_scene
    boxes=[dict(label=label,confidence=.95,bbox=[i*180,0,i*180+100,100]) for i,label in enumerate(labels)]
    assert classify_scene(dict(detections=boxes),.65)['state']==expected


def test_tk_bridge_needs_no_pillow_imagetk():
    from roi_editor import tk_photo
    from types import SimpleNamespace
    import base64
    from io import BytesIO
    photo=tk_photo(SimpleNamespace(PhotoImage=lambda **kwargs:kwargs),Image.new('RGB',(32,24),'red'))
    decoded=Image.open(BytesIO(base64.b64decode(photo['data'])))
    assert photo['format']=='png' and decoded.size==(32,24) and decoded.getpixel((0,0))==(255,0,0)
