"""Offline A--E comparison, with provenance checks and isolated Pi resource measurements.

No imports from this file are used by main.py. Identity evaluation deliberately
does not imply saleability: missing live catalog rows are never manufactured.
"""
import argparse
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import time

import numpy as np
from PIL import Image, ImageOps
from ai_service import AIService
from embedding_service import create_extractor
from evaluate_product_memory import distribution
from memory_research import (METHODS,Origin,features,feature_version,foreground_crop,
                             bbox_crop,rank,split_audit,metric_summary)
from product_catalog import normalize_label,products_for_ai_label
from recognition_policy import detection_geometry

ROOT=Path(__file__).resolve().parent


def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_rgb(path):
    with Image.open(path) as image:return ImageOps.exif_transpose(image).convert('RGB')


def write_new(path,value):
    with Path(path).open('x',encoding='utf-8') as stream:
        json.dump(value,stream,ensure_ascii=False,indent=2,default=lambda v:v.item())


def load_dataset(manifest):
    enrollment=[]
    for image in sorted((ROOT/manifest['samples']).glob('*/*.jpg')):
        metadata=json.loads(image.with_suffix('.json').read_text())
        if metadata.get('confirmation_type')!='manual_product_selection':continue
        pid=metadata.get('product_id')
        if type(pid) is not int or pid<=0:raise ValueError('Confirmed numeric identity required for research')
        enrollment.append(dict(image=str(image.relative_to(ROOT)),sha256=sha(image),rgb=read_rgb(image),
            sku=metadata['product_code'],product_id=pid,corrected_label=metadata.get('ai_label_predicted'),
            capture_id=(metadata.get('confirmation') or {}).get('cycle_token') or metadata.get('source_image'),
            specimen_id=manifest.get('enrollment_specimen_ids',{}).get(str(image.relative_to(ROOT)),metadata.get('specimen_id'))))
    queries=[]
    for case in manifest['cases']:
        image=(ROOT/case['image']).resolve();image.relative_to(ROOT)
        if case.get('source')!='real_capture':raise ValueError('Real queries required')
        queries.append({**case,'sha256':sha(image),'rgb':read_rgb(image)})
    return enrollment,queries


def research_decision(result,prediction,products):
    """Fixed current fusion gates, identity only; no cart, prices, or live mapping writes."""
    geometry=detection_geometry(prediction.get('detections',[]))
    if geometry['hard_mixed']:return 'MULTI_CLASS',None,'NONE','SPATIALLY_DISTINCT_YOLO_CLASSES'
    if geometry['ambiguous_classes'] or geometry['invalid_count']:
        return 'UNCERTAIN_MIXTURE',None,'NONE','AMBIGUOUS_YOLO_CLASS_REGIONS'
    yolo_label=normalize_label(prediction.get('label') or prediction.get('class_name'))
    yolo_codes={p['product_code'] for d in geometry['boxes'] for p in products_for_ai_label(d['label'],products)}
    candidate=result.get('candidate') or {};candidates=result.get('candidates',[])
    code=candidate.get('product_code');conflict=bool(prediction['confidence']>=.65 and yolo_label and code not in yolo_codes)
    if result.get('single_cycle_eligible'):return 'PREVIEW',code,'MEMORY','EXPERIMENTAL_STRONG_ONE_CYCLE'
    if result.get('proposal_eligible'):
        if conflict and yolo_label not in {normalize_label(v) for v in candidate.get('corrected_labels',[])}:
            return 'LOW_CONFIDENCE',None,'MEMORY_SUGGESTION','UNSEEN_LABEL_CONFLICT'
        return 'PREVIEW',code,'MEMORY_SUGGESTION','PROPOSAL_CONFIRM_REQUIRED'
    if result.get('status') in {'suggest','auto'} and conflict:
        return 'LOW_CONFIDENCE',None,'NONE','INSUFFICIENT_MEMORY_EVIDENCE'
    if (result.get('status')=='none' and candidates and candidates[0]['product_code'] not in yolo_codes and
            candidates[0]['sample_count']>=3 and geometry['overlapping_pairs']):
        return 'LOW_CONFIDENCE',None,'NONE','WEAK_MEMORY_OVERLAPPING_BOXES'
    if prediction['confidence']<.65 or not yolo_label:return 'LOW_CONFIDENCE',None,'NONE','YOLO_LOW'
    matches=products_for_ai_label(yolo_label,products)
    if len(matches)==1:return 'PREVIEW',matches[0]['product_code'],'YOLO','YOLO_CATALOG'
    return ('SELECT_PRODUCT' if matches else 'LOW_CONFIDENCE'),None,'NONE','CATALOG_CHOICE_REQUIRED'


def rss_kb():
    try:
        return int(next(s for s in Path('/proc/self/status').read_text().splitlines() if s.startswith('VmRSS:')).split()[1])
    except (OSError,StopIteration,ValueError):return None


def worker(manifest_path,output,method,require_independent=False):
    """A fresh process per method makes ru_maxrss comparable between methods."""
    manifest=json.loads(manifest_path.read_text());enrollment,queries=load_dataset(manifest)
    accepted,excluded=split_audit(enrollment,queries,require_independent)
    strict,strict_excluded=split_audit(enrollment,queries,require_independent=True)
    detector=json.loads((output/'detections.json').read_text())
    products=manifest['reference_products'];extractor=create_extractor()
    model_id=feature_version(extractor,method);directory=output/method;directory.mkdir()
    features_dir=directory/'features';features_dir.mkdir()
    # Warmup is excluded from per-query timing; record initialization footprint separately.
    features(extractor,Image.new('RGB',(224,224),'white'),method,[])
    initialized_rss=rss_kb();origins=[];feature_cache={};enroll_ms=[]
    for sample in enrollment:
        path=ROOT/sample['image'];start=time.perf_counter()
        vectors,info=features(extractor,sample['rgb'],method,detector[sample['image']]['prediction']['detections'],role='enrollment')
        enroll_ms.append((time.perf_counter()-start)*1000)
        origins.append(Origin(sample['sku'],sample['product_id'],sample['sha256'],sample['capture_id'],vectors,sample['corrected_label']))
        write_new(features_dir/(sample['sha256']+'.json'),dict(model_id=model_id,role='enrollment',
            original_sha256=sample['sha256'],image=sample['image'],vectors=[v.tolist() for v in vectors],preprocessing=info))
    rows=[];latencies=[];same=[];different=[];margins=[]
    target=manifest['target_sku']
    for case in accepted:
        image=case['image'];prediction=detector[image]['prediction'];started=time.perf_counter()
        vectors,info=features(extractor,case['rgb'],method,prediction['detections'])
        query_ms=(time.perf_counter()-started)*1000;latencies.append(query_ms)
        write_new(features_dir/(case['sha256']+'.json'),dict(model_id=model_id,role='query',
            original_sha256=case['sha256'],image=image,vectors=[v.tolist() for v in vectors],preprocessing=info))
        mode_results={}
        truth=case.get('truth_sku')
        for mode in ('one','all'):
            used=[];seen=set()
            for origin in origins:
                if mode=='all' or origin.sku not in seen:used.append(origin)
                seen.add(origin.sku)
            start=time.perf_counter();result=rank(vectors,used,method)
            phase,sku,source,reason=research_decision(result,prediction,products)
            search_ms=(time.perf_counter()-start)*1000
            first=(result.get('candidates') or [{}])[0]
            row=dict(image=image,scene=case['scene'],truth_sku=truth,phase=phase,sku=sku,source=source,reason=reason,
                top1=first.get('product_code'),memory=result,query_ms=query_ms,search_and_decision_ms=search_ms,
                preprocessing=info,detector_ms=detector[image]['elapsed_ms'],
                live_catalog_contains_candidate=any(p['product_code']==first.get('product_code') for p in products),
                one_shot_hypothesis=bool(first.get('nearest_similarity',0)>=.98 and result.get('proposal_margin',0)>=.12))
            mode_results[mode]=row
            if mode=='all':
                for origin in used:
                    if case['scene']=='single' and truth:
                        similarity=float(np.max(np.stack(vectors)@np.stack(origin.vectors).T))
                        (same if origin.sku==truth else different).append(similarity)
                margins.append(result.get('margin',0))
        rows.append(dict(image=image,modes=mode_results))
        print(method,Path(image).name,mode_results['all']['phase'],mode_results['all']['sku'],flush=True)
    summaries={}
    for mode in ('one','all'):
        mode_rows=[r['modes'][mode] for r in rows]
        summaries[mode]=dict(all_exact_sku=metric_summary(mode_rows),
            target=metric_summary([r for r in mode_rows if r['truth_sku']==target]),
            old_exact_controls=metric_summary([r for r in mode_rows if r['truth_sku'] and r['truth_sku']!=target]),
            one_shot_hypothesis=dict(eligible=sum(r['one_shot_hypothesis'] for r in mode_rows),
                wrong_single=sum(r['one_shot_hypothesis'] and r['scene']=='single' and r['truth_sku'] and r['top1']!=r['truth_sku'] for r in mode_rows),
                mixed_eligible=sum(r['one_shot_hypothesis'] and r['scene']=='mixed' for r in mode_rows)))
    feature_bytes=sum(v.nbytes for o in origins for v in o.vectors)
    end_rss=rss_kb();raw_peak=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    report=dict(method=method,model_id=model_id,identity_only=True,production_enabled=False,
        source_count=len(origins),augmentation_independent_support=False,accepted_queries=len(accepted),
        strict_independent_queries=len(strict),excluded=excluded,strict_excluded=strict_excluded,
        metrics=summaries,cosine=dict(same_sku=distribution(same),different_sku=distribution(different)),
        margins=distribution(margins),query_latency_ms=distribution(latencies),enrollment_latency_ms=distribution(enroll_ms),
        ram=dict(initialized_rss_kb=initialized_rss,end_rss_kb=end_rss,
            peak_rss_kb=max(v for v in [raw_peak,initialized_rss,end_rss] if v is not None),
            raw_ru_maxrss_kb=raw_peak,enrollment_vectors_bytes=feature_bytes),rows=rows)
    write_new(directory/'results.json',report)


def run(manifest_path,output,require_independent=False):
    if output.exists():raise ValueError('Use a new output directory')
    manifest=json.loads(manifest_path.read_text());enrollment,queries=load_dataset(manifest)
    accepted,excluded=split_audit(enrollment,queries,require_independent)
    if not accepted:raise ValueError('No eligible queries; collect verified independent specimen data')
    output.mkdir(parents=True)
    protected={str(ROOT/s['image']):s['sha256'] for s in enrollment+queries}
    protected.update({str(p):sha(p) for p in (ROOT/manifest['samples']).glob('*/*') if p.is_file()})
    for name in ['main.py','ai_service.py','ai_worker.py','camera_service.py','roi_config.json','serial_reader.py',
                 'product_memory.py','recognition_policy.py','kiosk_flow.py','embedding_service.py','catalog_sync.py',
                 'backend_service.py','cart_service.py','order_sync.py','order_payload.py','.env',
                 'product_images/cache/catalog_snapshot.json']:
        p=ROOT/name;protected[str(p)]=sha(p)
    for p in (ROOT/'data').glob('*'):
        if p.is_file():protected[str(p)]=sha(p)
    write_new(output/'protected_hashes.json',protected)
    # Obtain one identical set of detector predictions for all methods and both data roles.
    ai=AIService();detections={}
    try:
        ai.start()
        for record in enrollment+accepted:
            start=time.perf_counter();prediction=ai.predict(ROOT/record['image'])
            detections[record['image']]=dict(sha256=record['sha256'],prediction=prediction,elapsed_ms=(time.perf_counter()-start)*1000)
    finally:ai.close()
    write_new(output/'detections.json',detections)
    # Useful inspection assets: each original paired with its crop/mask, not synthetic test data.
    preview=output/'previews';preview.mkdir()
    for record in enrollment+accepted:
        crop,info,mask=foreground_crop(record['rgb'])
        stem=Path(record['image']).stem
        crop.save(preview/(stem+'-foreground.jpg'));mask.save(preview/(stem+'-mask.png'))
        bbox,_=bbox_crop(record['rgb'],detections[record['image']]['prediction']['detections'])
        bbox.save(preview/(stem+'-bbox.jpg'))
    reports=[]
    for method in METHODS:
        subprocess.run([sys.executable,'-u',str(Path(__file__).resolve()),'--manifest',str(manifest_path),
                        '--output',str(output),'--worker',method]+(['--require-independent'] if require_independent else []),check=True,cwd=ROOT)
        reports.append(json.loads((output/method/'results.json').read_text()))
    changed=[p for p,stamp in protected.items() if not Path(p).exists() or sha(p)!=stamp]
    write_new(output/'summary.json',dict(checked_at=time.time(),methods=reports,excluded=excluded,
        original_queries=len(queries),accepted_queries=len(accepted),protected_files=len(protected),changed=changed,
        deployment_decision='KEEP_CURRENT_PRODUCTION_BASELINE_PENDING_INDEPENDENT_CONTROLS',
        note='Exploratory pilot only. Missing specimen IDs and real carrot/banana/chilli controls prevent certification.'))
    if changed:raise RuntimeError('Protected files changed during experiment')
    return reports


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--worker',choices=METHODS)
    parser.add_argument('--require-independent',action='store_true',help='Reject unknown/same specimen provenance; refuses an empty set')
    args=parser.parse_args()
    if args.worker:worker(args.manifest,args.output,args.worker,args.require_independent)
    else:run(args.manifest.resolve(),args.output.resolve(),args.require_independent)
