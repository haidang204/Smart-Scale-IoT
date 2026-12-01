"""Policy tests with deterministic vectors; not model accuracy measurements."""
import json
from pathlib import Path
from PIL import Image
from kiosk_flow import KioskFlow
from product_memory import ProductMemory
from ui_server import UIState

PRODUCTS=[dict(id=23,product_code='dua_leo',name='Dưa leo',ai_label='cucumber',price_per_kg=15000,is_active=True),
          dict(id=40,product_code='cai_thia',name='Cải thìa',ai_label=None,price_per_kg=20000,is_active=True),
          dict(id=33,product_code='ca_chua',name='Cà chua',ai_label='tomato',price_per_kg=5000,is_active=True)]
PRED=dict(class_name='cucumber',confidence=.98,detections=[dict(label='cucumber',confidence=.98,bbox=[10,10,90,90])])


def evidence(support=3, margin=.2):
    return dict(status='auto',scene_checked=True,margin=margin,object_count=1,objects=[],
        candidate=dict(product_code='cai_thia',product_id=40,similarity=.99,sample_count=5,support_count=support))


def flow():
    ui=UIState(); f=KioskFlow(ui,None,PRODUCTS,save_samples=False);return f,ui


def cycle(f, mem, prediction=PRED):
    f.empty();c=f.begin(500);f.recognized(c,prediction,'images/test.jpg',mem)


def test_conflict_requires_two_independent_cycles_and_three_images():
    f,ui=flow();cycle(f,evidence());assert f.phase=='LOW_CONFIDENCE'
    # Duplicate recognition for the same cycle cannot create votes or cart additions.
    f.recognized(f.cycle_id,PRED,'images/test.jpg',evidence())
    assert not ui.get_state()['items']
    cycle(f,evidence());assert f.candidate['product_code']=='cai_thia'
    assert f.confirm();assert ui.get_state()['items'][0]['product_code']=='cai_thia'
    assert not f.confirm()


def test_sale_toggle_never_changes_conflict_resolution_or_samples():
    f,ui=flow();cycle(f,evidence())
    inactive=[{**p,'is_active':False} if p['product_code']=='dua_leo' else dict(p) for p in PRODUCTS]
    f.apply_catalog(inactive,'2');cycle(f,evidence())
    assert f.candidate['product_code']=='cai_thia'
    f.apply_catalog(PRODUCTS,'3');cycle(f,evidence())
    assert f.candidate['product_code']=='cai_thia'
    assert not ui.get_state()['items']


def test_weak_margin_or_duplicate_support_never_overrides_high_yolo():
    for result in (evidence(1),evidence(3,.01)):
        f,ui=flow();cycle(f,result);cycle(f,result)
        assert f.phase=='LOW_CONFIDENCE' and f.candidate is None
        assert f.open_catalog() and f.select('cai_thia') and f.confirm()


def test_no_memory_allows_manual_correction_and_tomato_uses_yolo():
    f,ui=flow();cycle(f,None)
    assert f.choose_again() and f.select('cai_thia') and f.confirm()
    tomato=dict(class_name='tomato',confidence=.97,detections=[dict(label='tomato',confidence=.97,bbox=[1,1,80,80])])
    cycle(f,None,tomato);assert f.candidate['product_code']=='ca_chua'


def test_inactive_memory_target_is_explained_but_not_for_sale():
    f,ui=flow();f.apply_catalog([{**p,'is_active':p['product_code']!='cai_thia'} for p in PRODUCTS],'4')
    cycle(f,evidence());cycle(f,evidence());assert f.candidate is None
    assert 'không bán' in ui.get_state()['recognition_notice']
    assert not f.select('cai_thia')


def test_multi_object_and_multi_class_never_assign_total_to_one_sku():
    f,ui=flow();mem=evidence();mem['object_count']=2
    mem['objects']=[dict(status='auto',margin=.2,bbox=[i*100,0,i*100+80,80],
        candidate=dict(product_code=code,similarity=.99,sample_count=3,support_count=3))
        for i,code in enumerate(('cai_thia','ca_chua'))]
    cycle(f,mem);assert f.phase=='MULTI_CLASS' and not f.confirm()
    pred={**PRED,'detections':PRED['detections']+[dict(label='tomato',confidence=.95,bbox=[100,10,180,90])]}
    cycle(f,evidence(),pred);assert f.phase=='MULTI_CLASS' and not f.select('cai_thia')


class Extractor:
    model_id='fixture-v1'
    def extract_embedding(self,path,**kwargs):return [1,0]
    def extract_rgb(self,rgb):return [1,0]


def test_memory_preprocessing_identity_cache_support_and_restart(tmp_path):
    folder=tmp_path/'cai_thia';folder.mkdir()
    for i in range(3):
        p=folder/f'{i}.jpg';Image.new('RGB',(100,100),(100+i*20,30,0)).save(p)
        p.with_suffix('.json').write_text(json.dumps(dict(product_id=40,product_code='cai_thia',product_name='Cải thìa',confirmation_type='manual_product_selection')))
    # A copied image must not be counted as a new independent supporting sample.
    (folder/'copy.jpg').write_bytes((folder/'0.jpg').read_bytes())
    (folder/'copy.json').write_bytes((folder/'0.json').read_bytes())
    memory=ProductMemory(Extractor(),tmp_path)
    result=memory.match(folder/'0.jpg',PRODUCTS)
    assert result['candidate']['support_count']==3 and result['candidate']['product_id']==40
    assert result['margin']>=.08
    cached=(folder/'embeddings.json').read_bytes()
    inactive=[{**p,'is_active':False} for p in PRODUCTS]
    second=ProductMemory(Extractor(),tmp_path).match(folder/'0.jpg',inactive)
    assert second['candidate']['similarity']==result['candidate']['similarity']
    assert second['candidate']['product_code']=='cai_thia'
    assert (folder/'embeddings.json').read_bytes()==cached
    wrong_identity=[{**p,'id':99} if p['product_code']=='cai_thia' else p for p in PRODUCTS]
    assert memory.match(folder/'0.jpg',wrong_identity)['status']=='none'


def test_catalog_changes_do_not_edit_cart_or_outbox_and_block_checkout():
    f,ui=flow();cycle(f,None);assert f.confirm()
    before=f.cart.snapshot();outbox=f.cart.outbox_records()
    updated=[{**p,'price_per_kg':17000} if p['product_code']=='dua_leo' else p for p in PRODUCTS]
    f.apply_catalog(updated,'2')
    assert f.cart.snapshot()==before and f.cart.outbox_records()==outbox
    assert ui.get_state()['cart_warnings']
    assert not f.dispatch_action('complete_session',{'session_id':before['session_id'],'revision':before['revision']})
    assert f.cart.snapshot()==before and not f.cart.outbox_records()
    f.apply_catalog([{**p,'is_active':False} for p in PRODUCTS],'3')
    assert f.cart.snapshot()==before
    assert 'không bán' in ui.get_state()['cart_warnings'][0]


def test_live_catalog_refreshes_manual_choices_and_invalidates_old_preview():
    f,ui=flow();cycle(f,None)
    f.apply_catalog([{**p,'price_per_kg':16000} if p['product_code']=='dua_leo' else p for p in PRODUCTS],'2')
    assert f.candidate is None and not f.confirm()
    assert f.open_catalog()
    new={**PRODUCTS[1],'id':50,'product_code':'rau_moi','name':'Rau mới'}
    f.apply_catalog(PRODUCTS+[new],'3')
    assert 'rau_moi' in [p['product_code'] for p in ui.get_state()['products']]
    assert f.select('rau_moi')
    f.apply_catalog(PRODUCTS,'4')
    assert f.candidate is None and not f.confirm()


def test_manual_correction_persists_official_id_and_source_jpeg(tmp_path,monkeypatch):
    import kiosk_flow
    image_dir=tmp_path/'images';image_dir.mkdir()
    source=image_dir/'camera.jpg';Image.new('RGB',(640,480),'green').save(source)
    samples=tmp_path/'learned_samples'
    monkeypatch.setattr(kiosk_flow,'ROOT',tmp_path);monkeypatch.setattr(kiosk_flow,'IMAGE_DIR',image_dir)
    monkeypatch.setattr(kiosk_flow,'LEARNED_SAMPLES_DIR',samples)
    ui=UIState();f=KioskFlow(ui,None,PRODUCTS,save_samples=True)
    cycle(f,None);assert f.open_catalog() and f.select('cai_thia')
    # Only customer-confirmed corrections train Memory.
    assert not list(samples.glob('*/*.jpg'))
    f.image_path='images/camera.jpg';assert f.confirm()
    saved=next((samples/'cai_thia').glob('*.jpg'))
    metadata=json.loads(saved.with_suffix('.json').read_text())
    assert metadata['product_id']==40 and metadata['product_code']=='cai_thia'
    assert saved.read_bytes()==source.read_bytes()
    assert ui.get_state()['items'][0]['product_id']==40
    assert not f.confirm() and len(list(samples.glob('*/*.jpg')))==1
    memory=ProductMemory(Extractor(),samples)
    result=memory.match(saved,PRODUCTS)
    assert result['candidate']['product_id']==40
    assert ProductMemory(Extractor(),samples).match(saved,PRODUCTS)['candidate']['sample_count']==1


def test_full_scene_jpeg_is_queried_even_inside_valid_yolo_box(tmp_path):
    folder=tmp_path/'cai_thia';folder.mkdir()
    saved=folder/'saved.jpg';Image.new('RGB',(640,480),'green').save(saved)
    saved.with_suffix('.json').write_text(json.dumps(dict(product_id=40,product_code='cai_thia',product_name='Cải thìa',confirmation_type='manual_product_selection')))
    query=tmp_path/'query.jpg';Image.new('RGB',(640,480),'green').save(query)
    class Recording(Extractor):
        paths=[];regions=[]
        def extract_embedding(self,path,**kw):self.paths.append(path);return [1,0]
        def extract_rgb(self,rgb):self.regions.append(rgb.size);return [1,0]
    extractor=Recording();memory=ProductMemory(extractor,tmp_path)
    result=memory.match_scene(query,Image.open(query).convert('RGB'),PRODUCTS,PRED['detections'])
    assert query in extractor.paths and extractor.regions==[]
    assert result['candidate']['product_code']=='cai_thia' and result['scene_checked']


def test_old_deleted_sku_samples_are_preserved_but_not_a_live_mapping(tmp_path):
    folder=tmp_path/'retired';folder.mkdir()
    image=folder/'one.jpg';Image.new('RGB',(100,100),'green').save(image)
    meta=image.with_suffix('.json');meta.write_text(json.dumps(dict(product_id=80,product_code='retired',product_name='Old',confirmation_type='manual_product_selection')))
    before=image.read_bytes(),meta.read_bytes()
    memory=ProductMemory(Extractor(),tmp_path)
    assert memory.match(image,PRODUCTS)['status']=='none'
    assert image.read_bytes()==before[0] and meta.read_bytes()==before[1]
    assert len(memory.samples['retired'])==1


def test_catalog_updates_never_mutate_already_frozen_outbox():
    f,ui=flow();cycle(f,None);assert f.confirm()
    cart=f.cart.snapshot()
    f.cart.finish(cart['session_id'],products=f.products,device_id='fixture')
    before=f.cart.outbox_records();archived=f.cart.snapshot()
    f.apply_catalog([{**p,'is_active':False,'price_per_kg':90000} for p in PRODUCTS],'90')
    assert f.cart.outbox_records()==before
    assert f.cart.snapshot()==archived


def test_new_catalog_prices_keep_existing_snapshot_but_apply_to_new_session():
    f,ui=flow();cycle(f,None);assert f.confirm()
    updated=[{**p,'price_per_kg':17000} if p['product_code']=='dua_leo' else p for p in PRODUCTS]
    f.apply_catalog(updated,'2');cycle(f,None);assert f.confirm()
    item=f.cart.snapshot()['items'][0]
    assert item['weight_g']=='1000' and item['price_per_kg']==15000
    current=f.cart.snapshot()
    assert f.dispatch_action('cancel_session',dict(session_id=current['session_id'],revision=current['revision']))
    cycle(f,None);assert f.confirm()
    assert f.cart.snapshot()['items'][0]['price_per_kg']==17000
