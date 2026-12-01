"""Camera-free collection contracts using injected frames and temporary datasets."""
from contextlib import contextmanager
import io
import json
from pathlib import Path

from PIL import Image, ImageDraw
import pytest

import camera_session
from camera_session import CameraBusyError
import collect_memory_dataset as collector
from roi import apply_roi, load_config, polygon_mask


PRODUCTS=[dict(id=809,product_code='new_item',ai_label=None),dict(id=810,product_code='other',ai_label='tomato')]


@pytest.mark.parametrize('objects,role,layout,count',[
    (['new_item:S1'],'query','single',2),
    (['missing:S1'],'query','single',1),
    (['new_item:S1','other:S1'],'query','separated',2),
    (['new_item:S1','other:S2'],'enrollment','separated',2),
    (['new_item:S1'],'background','empty',1),
    (['new_item:../secret'],'query','single',1),
])
def test_invalid_labels_or_mixed_enrollment_are_rejected(objects,role,layout,count):
    with pytest.raises(ValueError):collector.validate_case(objects,role,layout,count,PRODUCTS)


def test_split_identity_and_sku_are_consistent():
    manifest=dict(captures=[dict(role='enrollment',objects=[dict(sku='new_item',specimen_id='S1')])])
    with pytest.raises(ValueError,match='leakage'):
        collector.check_split(manifest,[dict(sku='new_item',specimen_id='S1')],'query')
    with pytest.raises(ValueError,match='change SKU'):
        collector.check_split(manifest,[dict(sku='other',specimen_id='S1')],'enrollment')
    collector.check_split(manifest,[dict(sku='new_item',specimen_id='Q1')],'query')


@pytest.fixture
def setup(tmp_path,monkeypatch):
    original_config=collector.CONFIG_PATH
    roi=tmp_path/'roi.json';roi.write_bytes(original_config.read_bytes())
    cache=tmp_path/'catalog.json'
    cache.write_text(json.dumps(dict(snapshot=dict(revision='9',items=[dict(product_id=809,
        product_code='new_item',name='New item',ai_label=None,price_per_kg_vnd=20000,
        image_url=None,is_active=True)]))))
    monkeypatch.setattr(collector,'CACHE_PATH',cache);monkeypatch.setattr(collector,'CONFIG_PATH',roi)
    monkeypatch.setattr(collector.time,'sleep',lambda _:None)
    calls=[]
    class Camera:
        def __init__(self):calls.append('factory')
        def start(self):calls.append('start')
        def capture_full_frame(self):
            calls.append('capture')
            image=Image.new('RGB',(640,480),'white');draw=ImageDraw.Draw(image)
            draw.ellipse([200,180,260,260],fill='red');draw.ellipse([300,180,360,260],fill='red')
            return image
        def close(self):calls.append('close')
    @contextmanager
    def guard(**kwargs):
        calls.append('guard');assert kwargs==dict(collector=True);yield
    return calls,Camera,guard


@pytest.mark.parametrize('geometry',['current','other_native_crop','legacy_letterbox'])
def test_collection_keeps_current_roi_and_appends_manifest_without_enrolling(tmp_path,setup,geometry):
    calls,Camera,guard=setup;output=tmp_path/'dataset'
    config=load_config(collector.CONFIG_PATH)
    if geometry=='other_native_crop':
        config=dict(config,mode='polygon_crop',frame_size=[640,480],padding_px=0,
                    points=[[.2,.2],[.7,.2],[.8,.8],[.1,.8]])
    elif geometry=='legacy_letterbox':
        config=dict(config,mode='polygon_letterbox')
    if geometry!='current':collector.CONFIG_PATH.write_text(json.dumps(config))
    # Camera full-frame and native ROI are distinct coordinate systems.
    source=Camera().capture_full_frame();calls.clear()
    expected_rgb=apply_roi(source,config)
    if config['mode']=='polygon_crop':
        left,top,right,bottom=polygon_mask(config,source.size).getbbox()
        expected_size=[right-left,bottom-top]
    else:
        expected_size=[640,480]  # Explicit legacy letterbox contract only.
    encoded=io.BytesIO();expected_rgb.save(encoded,format='JPEG')
    arguments=dict(objects=['new_item:Q1','new_item:Q2'],role='query',layout='touching',object_count=2,
                   captures=1,input_fn=lambda _: '',camera_factory=Camera,guard=guard)
    first=collector.collect(output,**arguments)
    old_files={p.name:p.read_bytes() for p in output.iterdir() if p.name!='manifest.json'}
    old_record=json.loads((output/'manifest.json').read_text())['captures'][0]
    second=collector.collect(output,**arguments)
    assert calls[:2]==['guard','factory'] and calls.count('close')==2
    manifest=json.loads((output/'manifest.json').read_text())
    assert len(manifest['captures'])==2 and first[0]['capture_id']!=second[0]['capture_id']
    assert all(not row['automatically_enrolled'] for row in manifest['captures'])
    assert len(list(output.glob('*.jpg')))==2
    assert first[0]['objects'][0]['product_id']==809
    assert first[0]['object_count']==2 and first[0]['output_size']==expected_size
    assert manifest['captures']==first+second and manifest['captures'][0]==old_record
    assert all((output/name).read_bytes()==content for name,content in old_files.items())
    for record in manifest['captures']:
        image=output/record['image']
        with Image.open(image) as saved:
            saved.load()
            assert saved.format=='JPEG' and list(saved.size)==expected_size
        assert image.read_bytes()==encoded.getvalue()
        assert collector.digest(image)==record['sha256']
        assert record['roi_config']==config and record['roi_sha256']==collector.digest(collector.CONFIG_PATH)
        assert record['output_size']==expected_size
        assert record['objects']==[
            dict(sku='new_item',product_id=809,specimen_id=name,ai_label=None) for name in ('Q1','Q2')]
        assert json.loads(image.with_suffix('.json').read_text())==record
    assert not (tmp_path/'learned_samples').exists()


def test_roi_change_refuses_append_and_preserves_existing_dataset(tmp_path,setup):
    calls,Camera,guard=setup;output=tmp_path/'dataset'
    arguments=dict(objects=['new_item:Q1'],role='query',layout='single',object_count=1,
                   input_fn=lambda _: '',camera_factory=Camera,guard=guard)
    collector.collect(output,**arguments)
    before={p.name:p.read_bytes() for p in output.iterdir()}
    config=load_config(collector.CONFIG_PATH)
    config['mode']='polygon_letterbox' if config['mode']=='polygon_crop' else 'polygon_crop'
    collector.CONFIG_PATH.write_text(json.dumps(config))
    count=calls.count('factory')
    with pytest.raises(ValueError,match='ROI changed; start a separate dataset'):
        collector.collect(output,**arguments)
    assert calls.count('factory')==count
    assert {p.name:p.read_bytes() for p in output.iterdir()}==before


def test_existing_dataset_split_violation_refuses_before_camera_factory(tmp_path,setup):
    calls,Camera,guard=setup;output=tmp_path/'dataset'
    arguments=dict(objects=['new_item:S1'],layout='single',object_count=1,input_fn=lambda _: '',
                   camera_factory=Camera,guard=guard)
    collector.collect(output,role='enrollment',**arguments)
    count=calls.count('factory')
    with pytest.raises(ValueError,match='leakage'):collector.collect(output,role='query',**arguments)
    assert calls.count('factory')==count


def test_main_busy_guard_never_opens_camera(tmp_path,setup):
    calls,Camera,_=setup
    @contextmanager
    def busy(**kwargs):
        raise CameraBusyError('main.py is running')
        yield
    with pytest.raises(CameraBusyError):
        collector.collect(tmp_path/'dataset',['new_item:Q1'],'query','single',1,
                          input_fn=lambda _: '',camera_factory=Camera,guard=busy)
    assert not calls and not (tmp_path/'dataset').exists()


def test_running_main_detection_uses_actual_project_path(tmp_path):
    project=tmp_path/'project';project.mkdir();(project/'main.py').write_text('')
    proc=tmp_path/'proc';folder=proc/'42';folder.mkdir(parents=True)
    (folder/'cmdline').write_bytes(b'/usr/bin/python\0main.py\0')
    (folder/'cwd').symlink_to(project,target_is_directory=True)
    assert camera_session.running_main_pids(proc,project)==[42]
    assert camera_session.running_main_pids(proc,tmp_path/'another_project')==[]
    (folder/'cmdline').write_bytes(b'/usr/bin/nano\0main.py\0')
    assert not camera_session.running_main_pids(proc,project)


def test_shared_camera_lock_blocks_second_camera_user(tmp_path):
    path=tmp_path/'camera.lock'
    with camera_session.camera_session(lock_path=path):
        with pytest.raises(CameraBusyError):
            with camera_session.camera_session(lock_path=path):pass
    with camera_session.camera_session(lock_path=path):pass


def test_exact_image_relabelled_as_query_is_not_saved_to_the_other_split(tmp_path,setup):
    calls,Camera,guard=setup;output=tmp_path/'dataset'
    arguments=dict(layout='single',object_count=1,input_fn=lambda _: '',camera_factory=Camera,guard=guard)
    collector.collect(output,['new_item:S1'],role='enrollment',**arguments)
    # Different claimed specimen ID cannot hide an identical source JPEG.
    with pytest.raises(ValueError,match='Exact image leakage'):
        collector.collect(output,['new_item:Q1'],role='query',**arguments)
    assert len(json.loads((output/'manifest.json').read_text())['captures'])==1
    assert len(list(output.glob('*.jpg')))==1
