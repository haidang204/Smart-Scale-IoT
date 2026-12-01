"""Offline real-image fusion evaluation. Never enroll queries or touch production services."""
import argparse
import hashlib
import importlib.util
import json
import numbers
import sys
from pathlib import Path
import shutil
import statistics
import tempfile
import time

from PIL import Image
from ai_service import AIService
from catalog_sync import validate_snapshot
from embedding_service import create_extractor
from kiosk_flow import KioskFlow, confidence_threshold
from product_memory import ProductMemory
from recognition_policy import detection_geometry
from ui_server import UIState

ROOT=Path(__file__).resolve().parent


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def distribution(values):
    if not values:return dict(count=0)
    ordered=sorted(values)
    return dict(count=len(values),minimum=min(values),maximum=max(values),mean=statistics.mean(values),
        median=statistics.median(values),stdev=statistics.pstdev(values),
        p05=ordered[int((len(values)-1)*.05)],p95=ordered[int((len(values)-1)*.95)])


def baseline_class(directory, module_name, class_name):
    spec=importlib.util.spec_from_file_location('evaluation_before_'+module_name,directory/(module_name+'.py'))
    module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module;spec.loader.exec_module(module)
    return getattr(module,class_name)


def validate_queries(cases, enrollment_hashes, root=ROOT):
    """Reject training leakage rather than report self-matching as accuracy."""
    seen=set()
    for case in cases:
        image=(root/case['image']).resolve()
        image.relative_to(root.resolve())
        sha=digest(image)
        if sha in enrollment_hashes:raise ValueError('TRAIN_QUERY_LEAKAGE: '+case['image'])
        if sha in seen:raise ValueError('DUPLICATE_QUERY: '+case['image'])
        seen.add(sha)
        if case.get('source')!='real_capture' or not case.get('products'):
            raise ValueError('Real capture and explicit human ground truth required')


def run(manifest_path, output, before_dir=None):
    manifest=json.loads(manifest_path.read_text())
    sample_dir=ROOT/manifest['samples'];cases=manifest['cases']
    originals={p:digest(p) for p in sample_dir.glob('*/*') if p.is_file()}
    enrollment={digest(p) for p in sample_dir.glob('*/*.jpg')}
    validate_queries(cases,enrollment)
    output.mkdir(parents=True,exist_ok=True)
    destination=output/'evaluation.json'
    if destination.exists():raise ValueError('Refusing to overwrite an existing evaluation')
    products=validate_snapshot(json.loads((ROOT/manifest['catalog']).read_text())['snapshot'])
    extractor=create_extractor()
    if extractor is None:raise RuntimeError('Validated MobileNet extractor unavailable')
    target=manifest['target_sku']
    ai=AIService();rows=[];positive_pairs=[];negative_pairs=[];threshold_rows=[]
    with tempfile.TemporaryDirectory(prefix='evaluation-copies-',dir=output) as temporary:
        copies=Path(temporary);shutil.copytree(sample_dir,copies/'after')
        memory=ProductMemory(extractor,copies/'after');memory.refresh()
        target_vectors=[v for v,pid in zip(memory.samples[target],memory.sample_ids[target])
                        if pid==manifest['target_id']]
        if not target_vectors:raise ValueError('No official target samples')
        flow=KioskFlow(UIState(),None,products,save_samples=False)
        old_memory=old_flow=None
        if before_dir:
            shutil.copytree(sample_dir,copies/'before')
            old_memory=baseline_class(before_dir,'product_memory','ProductMemory')(extractor,copies/'before')
            old_flow=baseline_class(before_dir,'kiosk_flow','KioskFlow')(UIState(),None,products,save_samples=False)
        try:
            ai.start()
            for case in cases:
                path=ROOT/case['image'];rgb=Image.open(path).convert('RGB');start=time.perf_counter()
                prediction=ai.predict(path)
                result=memory.match_scene(path,rgb,products,prediction.get('detections') or [])
                flow.empty();cycle=flow.begin(300);flow.recognized(cycle,prediction,case['image'],result)
                geometry=detection_geometry(prediction.get('detections') or [],confidence_threshold())
                row=dict(case=case,sha256=digest(path),prediction=prediction,
                    geometry=geometry,memory=result,phase=flow.phase,reason=flow._recognition_reason,
                    selected_sku=(flow.candidate or {}).get('product_code'),
                    fusion=flow._vote_diagnostic,elapsed_ms=(time.perf_counter()-start)*1000)
                # Full JPEG ranking must not depend on sale availability.
                inactive=[{**p,'is_active':False} if p['ai_label']=='cucumber' else p for p in products]
                toggled=memory.match(path,inactive)
                assert len(toggled.get('candidates',[]))==len(result.get('candidates',[])) and all(
                    {k:v for k,v in a.items() if k!='is_active'}=={k:v for k,v in b.items() if k!='is_active'}
                    for a,b in zip(toggled.get('candidates',[]),result.get('candidates',[])))
                row['sale_toggle_preserves_evidence']=True
                query=extractor.extract_embedding(path)
                similarities=[sum(a*b for a,b in zip(query,v)) for v in target_vectors]
                row['target_pair_similarities']=similarities
                if len(case['products'])==1:
                    positive=case['products']==[target]
                    (positive_pairs if positive else negative_pairs).extend(similarities)
                    candidate=next((c for c in result.get('candidates',[]) if c['product_code']==target),None)
                    rivals=[c['similarity'] for c in result.get('candidates',[]) if c['product_code']!=target]
                    threshold_rows.append(dict(positive=positive,mean=statistics.mean(sorted(similarities,reverse=True)[:3]),
                        pairs=similarities,margin=(candidate['similarity']-max(rivals)) if candidate and rivals else 0))
                if old_flow:
                    old_result=old_memory.match_scene(path,rgb,products,prediction.get('detections') or [])
                    old_flow.empty();old_cycle=old_flow.begin(300)
                    old_flow.recognized(old_cycle,prediction,case['image'],old_result)
                    row['before']=dict(phase=old_flow.phase,memory=old_result,
                        selected_sku=(old_flow.candidate or {}).get('product_code'))
                    assert result.get('candidates')==old_result.get('candidates')
                assert not flow.cart.snapshot()['items'] and not flow.cart.outbox_records()
                rows.append(row)
                print(path.name,'bbox',geometry['eligible_count'],'groups',len(geometry['groups']),
                    'classes',geometry['class_count'],'->',flow.phase,row['selected_sku'],flush=True)
        finally:ai.close()
    sweep=[]
    for threshold in (.80,.85,.90,.95):
        for support in (.73,.80,.90,.95):
            for margin in (.08,.15):
                accepted=[r for r in threshold_rows if r['mean']>=threshold and
                          sum(s>=support for s in r['pairs'])>=3 and r['margin']>=margin]
                sweep.append(dict(mean_threshold=threshold,support_threshold=support,margin=margin,
                    positive_accepted=sum(r['positive'] for r in accepted),
                    negative_accepted=sum(not r['positive'] for r in accepted)))
    assert all(p.is_file() and digest(p)==sha for p,sha in originals.items())
    report=dict(model_id=extractor.model_id,manifest=str(manifest_path.relative_to(ROOT)),
        enrollment_images=len(enrollment),enrollment_target_images=len(target_vectors),
        cases=rows,distributions=dict(same_sku=distribution(positive_pairs),different_sku=distribution(negative_pairs)),
        threshold_sweep=sweep,unchanged_sample_files=len(originals),
        limits=manifest.get('limitations',[]),threshold_decision='No threshold automatically applied; single-bag views cannot certify a global operating point.')
    def scalar(value):
        if isinstance(value,numbers.Real):return float(value)
        raise TypeError(type(value).__name__)
    destination.write_text(json.dumps(report,ensure_ascii=False,indent=2,default=scalar))
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--before-dir',type=Path)
    args=parser.parse_args()
    run(args.manifest.resolve(),args.output.resolve(),args.before_dir.resolve() if args.before_dir else None)
