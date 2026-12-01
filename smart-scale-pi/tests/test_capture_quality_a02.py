"""A02: information must come from tray pixels, never artificial ROI edges."""
import copy
from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image, ImageDraw

from capture_quality import inspect_capture
from roi import apply_roi, content_mask, load_config


def quality_cases():
    """Deterministic synthetic fixtures; no camera, model or database access."""
    current = load_config()
    cases = []
    for mode in ('polygon_crop', 'polygon_letterbox'):
        for name, value, color in (
            ('black_white_mask', 0, 255), ('white', 255, 255),
            ('gray', 114, 255), ('black_gray_mask', 0, 114),
            ('black_black_mask', 0, 0),
        ):
            cfg = dict(copy.deepcopy(current), mode=mode, mask_color=[color]*3)
            # Legacy mode always masks white, as implemented by apply_roi.
            if mode == 'polygon_letterbox' and color != 255:
                continue
            cases.append((mode+'_'+name, Image.new('RGB', (640,480), (value,)*3), cfg, False))
        for name, shape in (
            ('real_detail_inside', (250,200,390,330)),
            ('dark_product_white_tray', (240,180,380,310)),
            ('product_near_edge', (170,105,310,230)),
            ('long_protruding_product', (250,50,285,479)),
            ('tall_projection_protruding', (230,50,390,280)),
        ):
            source = Image.new('RGB', (640,480), 'white')
            ImageDraw.Draw(source).ellipse(shape, fill=(25,25,25) if name.startswith('dark') else (45,110,55))
            cases.append((mode+'_'+name, source, dict(copy.deepcopy(current),mode=mode), True))
        # Detail entirely outside the polygon: retained ROI is uniform black.
        source = Image.new('RGB', (640,480), 'black')
        ImageDraw.Draw(source).rectangle((0,0,60,479), fill='white')
        cases.append((mode+'_detail_only_outside',source,dict(copy.deepcopy(current),mode=mode),False))
    return cases


@pytest.mark.parametrize('name,source,cfg,usable',quality_cases(),ids=lambda v:v if isinstance(v,str) else None)
def test_quality_information_only_inside_roi(tmp_path,name,source,cfg,usable):
    rgb = apply_roi(source,cfg)
    path = tmp_path/'capture.jpg';rgb.save(path)
    result = inspect_capture(path,rgb,cfg)
    assert result['usable'] is usable, (name,result)
    assert result['status'] == ('VALID' if usable else 'INVALID_IMAGE')
    metrics = result['information_metrics']
    assert metrics['analysis_pixels'] > 0
    assert metrics['gradient_pairs_x'] > 0 and metrics['gradient_pairs_y'] > 0
    if not usable:
        assert metrics['std'] == 0
        assert metrics['gradient_p99_x'] == metrics['gradient_p99_y'] == 0


@pytest.mark.parametrize('color',[0,114,255])
def test_upsampled_small_crop_never_uses_mask_color(tmp_path,color):
    cfg=dict(version=1,mode='polygon_crop',frame_size=[100,80],padding_px=0,
             points=[[.2,.125],[.8,.125],[.9,.875],[.1,.875]],mask_color=[color]*3)
    rgb=apply_roi(Image.new('RGB',(100,80),(0,0,0)),cfg)
    path=tmp_path/'small.jpg';rgb.save(path)
    result=inspect_capture(path,rgb,cfg)
    assert not result['usable'] and result['information_metrics']['std']==0


@pytest.mark.parametrize('kind',['empty','tiny','horizontal_line'])
def test_insufficient_geometry_fails_closed(tmp_path,kind):
    rgb=Image.fromarray(np.random.default_rng(12).integers(0,256,(480,640,3),dtype=np.uint8))
    path=tmp_path/'capture.jpg';rgb.save(path)
    mask=Image.new('L',rgb.size,0)
    if kind=='tiny':ImageDraw.Draw(mask).rectangle((310,230,312,232),fill=255)
    if kind=='horizontal_line':ImageDraw.Draw(mask).line((100,240,500,240),fill=255)
    with patch('roi.content_mask',return_value=mask):
        result=inspect_capture(path,rgb)
    assert not result['usable'] and result['reason']=='INSUFFICIENT_VALID_ROI'
    assert result['information_metrics']['std'] is None


def test_artificial_texture_outside_mask_cannot_supply_information(tmp_path):
    cfg=load_config();rgb=apply_roi(Image.new('RGB',(640,480),'black'),cfg)
    valid=np.asarray(content_mask(cfg,rgb.size))>128
    pixels=np.asarray(rgb).copy()
    noise=np.random.default_rng(82).integers(0,256,pixels.shape,dtype=np.uint8)
    pixels[~valid]=noise[~valid]
    rgb=Image.fromarray(pixels);path=tmp_path/'capture.jpg';rgb.save(path)
    result=inspect_capture(path,rgb,cfg)
    assert not result['usable'] and result['information_metrics']['std']==0


@pytest.mark.parametrize('fault',['invalid','stale_cycle','stale_path'])
def test_a02_quality_error_cannot_bypass_add(fault):
    from cart_service import CartService
    from kiosk_flow import KioskFlow
    from ui_server import UIState
    product=dict(id=104,product_code='mango',name='Mango',ai_label='mango',price_per_kg=25000)
    cart=CartService(':memory:')
    try:
        ui=UIState(cart=cart);flow=KioskFlow(ui,None,[product],cart=cart,yolo_only=True)
        flow.empty();cycle=flow.begin('396')
        quality=dict(version='capture_quality_v1',usable=fault!='invalid',
                     cycle_id=cycle+1 if fault=='stale_cycle' else cycle,
                     image_path='wrong.jpg' if fault=='stale_path' else 'fixture.jpg')
        flow.recognized(cycle,dict(detections=[dict(label='mango',confidence=.99,bbox=[20,20,100,100])],
                                    image_quality=quality),'fixture.jpg')
        assert flow.phase=='ERROR'
        assert not flow.confirm() and not flow.open_catalog() and not flow.select('mango')
        assert not cart.snapshot()['items']
    finally:
        cart.close()
