"""Read-only real-image evaluation using copied enrollment and RAM carts.

Never captures images, contacts Backend, enrolls queries, or starts the main app.
The manifest must explicitly distinguish a diagnostic catalog from a live one.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import re
import time
import resource
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo
import numpy as np

from PIL import Image
from ai_service import AIService
from embedding_service import create_extractor
from evaluate_product_memory import baseline_class, distribution, validate_queries
from kiosk_flow import KioskFlow
from product_memory import ProductMemory
from ui_server import UIState

ROOT=Path(__file__).resolve().parent


@contextmanager
def recorded_roi_context(background, enabled=False):
    """Offline historical pixels use their recorded geometry, never rewrite live ROI."""
    if not enabled:
        yield
        return
    from unittest.mock import patch
    from roi import validate_config
    record=json.loads(background.read_text())
    config=validate_config(record['roi_config'])
    raw=(json.dumps(config,indent=2)+'\n').encode()
    if hashlib.sha256(raw).hexdigest()!=record['roi_sha256']:
        raise ValueError('Recorded ROI hash mismatch')
    with tempfile.TemporaryDirectory(prefix='smart-scale-replay-roi-') as folder:
        path=Path(folder)/'roi.json';path.write_bytes(raw)
        with patch('bbox_verification.CONFIG_PATH',path),patch('roi.load_config',return_value=config):
            yield


def research_acceptance(scores, threshold, method):
    """Offline hypothesis, deliberately disconnected from kiosk acceptance.

    Scores are distinct original captures, never augmented views. A margin
    against the existing bank does not certify rejection of unseen products.
    """
    if not scores:return None
    ranked=sorted(scores.items(),key=lambda kv:max(kv[1]),reverse=True)
    code,values=ranked[0];nearest=max(values);mean=float(np.mean(sorted(values,reverse=True)[:3]))
    nearest_margin=nearest-max((max(v) for k,v in ranked[1:]),default=0)
    mean_margin=mean-max((float(np.mean(sorted(v,reverse=True)[:3])) for k,v in ranked[1:]),default=0)
    support=sum(v>=threshold for v in values)
    accepted=(nearest>=threshold and nearest_margin>=.08)
    if method=='mean':accepted=mean>=threshold and mean_margin>=.08
    elif method=='hybrid':accepted=accepted and mean>=threshold and mean_margin>=.08 and support>=3
    elif method=='one_sample':accepted=accepted and len(values)==1
    elif method!='nearest':
        if method not in {'mean','hybrid','one_sample'}:raise ValueError(method)
    return code if accepted else None


def logged_bank_at(text, offset):
    """Indexed samples in this process epoch, excluding the previous restart."""
    epoch=text.rfind('Customer display:',0,offset)
    chunk=text[max(0,epoch):offset]
    return {sample:int(revision) for sample,revision in re.findall(
        r'ENROLLMENT STATE=INDEXED[^\n]* SAMPLE=(\S+)[^\n]*\nINFO: EMBEDDING_SAVED=[^\n]* BANK_REVISION=(\d+)',chunk)}


def saved_capture_rgb(path):
    region=path.with_name(path.stem+'_region_rgb.png')
    if region.exists():
        record=json.loads(path.with_name(path.stem+'_region_debug.json').read_text())
        if record['image_sha256']!=digest(path) or record['rgb_sha256']!=digest(region):
            raise ValueError('Region capture binding mismatch')
        return region
    fusion=path.with_name(path.stem+'_fusion_rgb.png')
    return fusion if fusion.exists() else None


def acceptance_audit(log_path, output, truth_manifest=None, before_dir=None, coverage_background=None, captures_only=False,
                     logged_bank_epochs=False):
    """Replay logged JPEGs with causal banks plus independently labelled controls.

    No camera/Backend/cart transactions or production cache writes. Log detector
    values are reused (four-decimal confidence); detector inference is not timed.
    """
    from product_catalog import normalize_products
    from recognition_policy import detection_geometry,competing_region_evidence,MemoryPreviewPolicy
    truths=json.loads(truth_manifest.read_text()) if truth_manifest else {}
    from mixture_detection import ForegroundCoverageVerifier
    from bbox_verification import BackgroundVerifier
    coverage_verifier=(ForegroundCoverageVerifier(BackgroundVerifier.from_record(str(coverage_background)))
                       if coverage_background else None)
    old_flow=baseline_class(before_dir,'kiosk_flow','KioskFlow') if before_dir else None
    if old_flow:
        # A source snapshot is executable code, not a different camera root.
        # Bind its query validation to the real JPEG root (samples stay disabled).
        import sys
        sys.modules[old_flow.__module__].ROOT=ROOT
    if output.exists():raise ValueError('Refusing to overwrite evaluation')
    output.parent.mkdir(parents=True,exist_ok=True)
    protected={p:digest(p) for p in (ROOT/'learned_samples').rglob('*') if p.is_file()}
    text=log_path.read_text();captures=[]
    pattern=r'CAPTURE CYCLE=(\d+) IMAGE=(\S+) WEIGHT_G=([\d.]+)'
    matches=list(re.finditer(pattern,text))
    for i,match in enumerate(matches):
        cycle,image,weight=match.groups();chunk=text[match.end():matches[i+1].start() if i+1<len(matches) else len(text)]
        detections=[]
        for class_id,label,confidence,bbox in re.findall(r'MEMORY,DETECTION,CYCLE='+cycle+r',INDEX=\d+,CLASS_ID=(\d+),LABEL=(\w+),CONFIDENCE=([\d.]+),BBOX=(\[[^\]]+\])',chunk):
            detections.append(dict(class_id=int(class_id),label=label,confidence=float(confidence),bbox=json.loads(bbox)))
        logged=re.search(r'RECOGNITION YOLO_LABEL=(\w+) YOLO_CONFIDENCE=([\d.]+).*?DECISION_REASON=(\w+)',chunk)
        if not logged:raise ValueError('Incomplete capture log: '+cycle)
        if not detections and float(logged[2])>0:raise ValueError('Missing logged detections: '+cycle)
        captures.append(dict(cycle=int(cycle),image=image,weight=float(weight),chunk=chunk,log_offset=match.start(),
            prediction=dict(label=None if logged[1]=='None' else logged[1],class_name=None if logged[1]=='None' else logged[1],
                confidence=float(logged[2]),detections=detections),logged_reason=logged[3]))
    products=normalize_products(json.loads((ROOT/'product_images/cache/catalog_snapshot.json').read_text())['snapshot']['items'],True)
    journal=json.loads((ROOT/'learned_samples/enrollment_status.json').read_text())['samples']
    samples=[];audit=[]
    for image in sorted((ROOT/'learned_samples').glob('*/*.jpg')):
        meta=json.loads(image.with_suffix('.json').read_text());cache=json.loads((image.parent/'embeddings.json').read_text())
        entry=cache['samples'][image.name];relative=str(image.relative_to(ROOT/'learned_samples'))
        state=journal[relative];sha=digest(image)
        assert sha==entry['image_hash']==state['image_sha256']
        assert len(entry['vector'])==1280 and state['product_id']==meta['product_id']
        stamp=[image.stat().st_size,image.stat().st_mtime_ns,image.with_suffix('.json').stat().st_size,image.with_suffix('.json').stat().st_mtime_ns]
        assert stamp==entry['stamp'] and state['cache_persisted'] and state['indexed_in_ram']
        confirmed=datetime.fromisoformat(meta['confirmed_at']).timestamp()
        samples.append(dict(path=str(image.relative_to(ROOT)),meta=meta,vector=entry['vector'],sha=sha,
                            confirmed=confirmed,revision=state['bank_revision']))
        audit.append(dict(sample=relative,state=state['state'],revision=state['bank_revision'],sha256=sha,
            product_id=meta['product_id'],sku=meta['product_code'],
            metadata_to_index_ms=(state['updated_at']-confirmed)*1000,
            source_image=meta.get('source_image')))
    if logged_bank_epochs:
        indexed={sample for case in captures for sample in logged_bank_at(text,case['log_offset'])}
        present={s['path'].removeprefix('learned_samples/') for s in samples}
        for relative in sorted(indexed-present):
            archives=[p/relative for p in (ROOT/'calibration').glob('*/bank_snapshot')]
            image=next((p for p in archives if p.is_file()),None)
            if image is None:raise ValueError('Missing logged historical sample: '+relative)
            meta=json.loads(image.with_suffix('.json').read_text())
            cached=json.loads((image.parent/'embeddings.json').read_text())
            entry=cached['samples'][image.name];sha=digest(image)
            if (sha!=entry['image_hash'] or len(entry['vector'])!=1280 or
                cached['model_id']!=cache['model_id'] or
                meta['confirmation_type']!='manual_product_selection'):
                raise ValueError('Historical sample cache mismatch')
            samples.append(dict(path='learned_samples/'+relative,meta=meta,vector=entry['vector'],sha=sha,
                confirmed=datetime.fromisoformat(meta['confirmed_at']).timestamp(),revision=0))
            audit.append(dict(sample=relative,state='ARCHIVED_LOG_INDEXED',sha256=sha,product_id=meta['product_id'],
                sku=meta['product_code'],archive_path=str(image.relative_to(ROOT))))
    if not samples:
        raise ValueError('NO_ENROLLMENT_SAMPLES: cannot replay historical acceptance with an empty bank')
    extractor=create_extractor();memory=ProductMemory(extractor);memory.online_index=True
    rows=[]
    def replay(case,bank):
        memory.revision=max((s['revision'] for s in bank),default=0)
        memory.samples={};memory.sample_ids={};memory.sample_hashes={};memory.sample_labels={};memory.sample_sources={}
        for sample in bank:
            meta=sample['meta'];code=meta['product_code']
            for mapping,value in [(memory.samples,sample['vector']),(memory.sample_ids,meta['product_id']),
                (memory.sample_hashes,sample['sha']),(memory.sample_labels,meta.get('ai_label_predicted')),
                (memory.sample_sources,(meta.get('confirmation') or {}).get('cycle_token') or meta.get('source_image'))]:
                mapping.setdefault(code,[]).append(value)
        path=ROOT/case['image'];assert digest(path) not in {s['sha'] for s in bank},'Query leakage'
        start=time.perf_counter();query=extractor.extract_embedding(path)
        scores={k:(np.asarray(v)@np.asarray(query)).tolist() for k,v in memory.samples.items()}
        result=memory._rank(query,products)
        embedding_search_ms=(time.perf_counter()-start)*1000
        rgb=Image.open(path).convert('RGB')
        capture_rgb=saved_capture_rgb(path)
        if capture_rgb is not None:rgb=Image.open(capture_rgb).convert('RGB')
        # Reproduce existing crop guards too; no crop enrollment or new model.
        scene_started=time.perf_counter()
        result=memory.match_scene(path,rgb,products,case['prediction']['detections'])
        memory_scene_ms=(time.perf_counter()-scene_started)*1000
        f=KioskFlow(UIState(),None,products,save_samples=False,retrieval_ui=True,
                    preview_policy=MemoryPreviewPolicy(enabled=bool(before_dir)),
                    coverage_enabled=bool(coverage_verifier), conflict_preview_enabled=bool(coverage_verifier))
        f.empty();c=f.begin(case.get('weight',500));decision_started=time.perf_counter()
        prediction=dict(case['prediction'])
        coverage=coverage_verifier.analyze(rgb,prediction['detections']) if coverage_verifier else {}
        if coverage_verifier:
            coverage.update(cycle_id=c,image_path=case['image'])
            prediction['foreground_coverage']=coverage
        f.recognized(c,prediction,case['image'],result)
        preview_decision_ms=(time.perf_counter()-decision_started)*1000
        before={}
        if old_flow:
            b=old_flow(UIState(),None,products,save_samples=False,retrieval_ui=True,
                **({'preview_policy':MemoryPreviewPolicy(True)} if coverage_verifier else {}))
            b.empty();cycle=b.begin(case.get('weight',500));b.recognized(cycle,case['prediction'],case['image'],result)
            before=dict(phase=b.phase,sku=(b.candidate or {}).get('product_code'),reason=b._recognition_reason,
                source=b._recognition_source,top_k=[s['product']['product_code'] for s in b._suggestions(case['prediction'],result)])
        provenance=sorted([dict(sample=s['path'],source_image=s['meta'].get('source_image'),
            sku=s['meta']['product_code'],similarity=float(np.dot(query,s['vector']))) for s in bank],key=lambda s:s['similarity'],reverse=True)
        # Timings describe offline warm inference, not UART/camera latency.
        return dict(image=case['image'],sha256=digest(path),truth=case['truth'],cycle=case.get('cycle'),scores=scores,
            prediction=case['prediction'],
            coverage=coverage,memory=result,phase=f.phase,sku=(f.candidate or {}).get('product_code'),reason=f._recognition_reason,
            source=f._recognition_source,preview_diagnostic=f._preview_diagnostic,before=before,
            top_k=[s['product']['product_code'] for s in f._suggestions(case['prediction'],result)],
            geometry=detection_geometry(case['prediction']['detections']),
            region=competing_region_evidence(detection_geometry(case['prediction']['detections']),result),
            provenance=provenance,embedding_search_ms=embedding_search_ms,memory_scene_ms=memory_scene_ms,
            preview_decision_ms=preview_decision_ms,bank_images=[s['path'] for s in bank])
    for case in captures:
        # Filenames are local camera wall time; metadata uses explicit UTC.
        captured=datetime.strptime(Path(case['image']).name[:22],'%Y%m%d_%H%M%S_%f').replace(
            tzinfo=ZoneInfo('Asia/Ho_Chi_Minh')).timestamp()
        if logged_bank_epochs:
            indexed=logged_bank_at(text,case['log_offset'])
            if not indexed:raise ValueError('No logged bank snapshot for capture')
            bank=[{**s,'revision':indexed[s['path'].removeprefix('learned_samples/')]} for s in samples
                if s['path'].removeprefix('learned_samples/') in indexed and s['confirmed']<captured]
        else:bank=[s for s in samples if s['confirmed']<captured]
        confirmed=[s['meta']['product_code'] for s in samples if s['meta'].get('source_image')==case['image']]
        annotation=truths.get(case['image'],{})
        case['truth']=annotation.get('products',confirmed[:1])
        row=replay(case,bank);row['logged_reason']=case['logged_reason'];rows.append(row)
        row['annotation']=annotation
        debug_rgb=saved_capture_rgb(ROOT/case['image'])
        if debug_rgb is not None:
            row['capture_rgb']=dict(path=str(debug_rgb.relative_to(ROOT)),sha256=digest(debug_rgb))
    controls=json.loads((ROOT/'calibration/online_enrollment_20261129/real_replay.json').read_text())
    for case in ([] if coverage_verifier or captures_only else controls):
        if any(digest(ROOT/case['image'])==s['sha'] for s in samples):continue
        rows.append(replay(dict(image=case['image'],truth=case['truth'],prediction=case['prediction']),samples))
    sweeps=[]
    catalog_codes={p['product_code'] for p in products}
    def known(row):return bool(row['truth']) and (len(row['truth'])>1 or row['truth'][0] in catalog_codes)
    for method in ['nearest','mean','hybrid','one_sample']:
        for threshold in [.80,.85,.90,.92,.95]:
            decisions=[research_acceptance({k:v[:1] for k,v in r['scores'].items()}
                if method=='one_sample' else r['scores'],threshold,method) for r in rows]
            correct=sum(d is not None and r['truth']==[d] for d,r in zip(decisions,rows))
            wrong=sum(d is not None and known(r) and r['truth']!=[d] for d,r in zip(decisions,rows))
            sweeps.append(dict(method=method,threshold=threshold,correct=correct,wrong=wrong,
                identity_unverified=sum(d is not None and not known(r) for d,r in zip(decisions,rows)),
                rejected=sum(d is None for d in decisions),total=len(rows)))
    assert all(p.exists() and digest(p)==sha for p,sha in protected.items())
    same=[];different=[]
    for row in rows:
        if len(row['truth'])!=1 or not known(row):continue
        for code,values in row['scores'].items():
            (same if row['truth']==[code] else different).extend(values)
    # LOO within-bank distances are exploratory, not independent validation.
    adaptive={}
    for code in memory.samples:
        own=[s['vector'] for s in samples if s['meta']['product_code']==code]
        others=[s['vector'] for s in samples if s['meta']['product_code']!=code]
        if len(own)<2:continue
        matrix=np.asarray(own)@np.asarray(own).T;np.fill_diagonal(matrix,-1)
        within=matrix.max(axis=1).tolist()
        cross=float((np.asarray(own)@np.asarray(others).T).max()) if others else None
        adaptive[code]=dict(leave_one_capture_out=distribution(within),cross_bank_max=cross,
            exploratory_threshold=max(float(np.percentile(within,5)),cross+.08) if cross is not None else None,
            deployable=False,reason='NO_INDEPENDENT_NEAR_NEGATIVE_CALIBRATION')
    report=dict(mode='OFFLINE_ONLY',logged_bank_epochs=logged_bank_epochs,samples=audit,rows=rows,sweeps=sweeps,model_id=extractor.model_id,
        distributions=dict(same_sku=distribution(same),different_sku=distribution(different)),adaptive=adaptive,
        evaluator_peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
        protected_files=len(protected),limits=['No real carrot controls; no calibrated open-set acceptance',
        'Sequential same-specimen positives are not independent specimens',
        'No proof of purity from overlapping detections; experimental branches require explicit opt-in',
        'Historical banks reconstructed by confirmation time; no original RAM snapshot',
        'Mango variety unverified: accepted single-mango SKU is unscorable, not automatically wrong',
        'Sweeps are Memory-only acceptance hypotheses; they do not bypass production scene guards',
        'Detector log confidences rounded to four decimals; JPEG embeddings recomputed'])
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2,default=lambda x:x.item()))
    return report


def homogeneity_audit(snapshot, output, background, region_truth=None, background_sensitivity=False, capture_rgb=False,
                      boundary_background=False):
    """Reuse immutable causal scene-Memory results; recompute within-scene crops.

    This is development replay of the same 17 images, not a new holdout. It never
    enrolls queries, edits model/cache, opens camera or sends transactions.
    """
    from mixture_detection import ForegroundVerificationV2,ObjectHomogeneityVerifier,ForegroundCoverageVerifier,ForegroundV2Policy
    from recognition_policy import MemoryPreviewPolicy,MemoryPriorityPolicy,Fusion70Policy
    from product_catalog import normalize_products
    from bbox_verification import BackgroundVerifier
    from roi import load_config
    if output.exists():raise ValueError('Refusing to overwrite evaluation')
    source=json.loads(snapshot.read_text())
    if not source['rows']:raise ValueError('No reviewed captures')
    protected={p:digest(p) for p in (ROOT/'learned_samples').rglob('*') if p.is_file()}
    for sample in source['samples']:
        if digest(ROOT/'learned_samples'/sample['sample'])!=sample['sha256']:
            raise ValueError('Historical bank changed: '+sample['sample'])
    extractor=create_extractor()
    if extractor.model_id!=source['model_id']:raise ValueError('Model/preprocessing changed')
    verifier=ForegroundVerificationV2(BackgroundVerifier.from_record(str(background),include_empty_burst=boundary_background))
    homogeneous=ObjectHomogeneityVerifier(extractor)
    fusion_verifier=ForegroundVerificationV2(verifier.reference,
        ForegroundV2Policy(shadow_quantization_tolerance=1/255,image_calibration=True,
            boundary_background=boundary_background))
    fusion_before_verifier=ForegroundVerificationV2(verifier.reference,
        ForegroundV2Policy(shadow_quantization_tolerance=1/255,image_calibration=True))
    products=normalize_products(json.loads((ROOT/'product_images/cache/catalog_snapshot.json').read_text())['snapshot']['items'],True)
    previous_verifier=ForegroundCoverageVerifier(verifier.reference)
    output.parent.mkdir(parents=True,exist_ok=True)
    def resident_mib():
        try:
            line=next(line for line in Path('/proc/self/status').read_text().splitlines() if line.startswith('VmRSS:'))
            return int(line.split()[1])/1024
        except (OSError,StopIteration,ValueError):return None
    resident_before=resident_mib()
    rows=[]
    for row in source['rows']:
        image=ROOT/row['image']
        if digest(image)!=row['sha256']:raise ValueError('Query changed')
        with Image.open(image) as original:rgb=original.convert('RGB')
        if capture_rgb:
            record=row.get('capture_rgb') or {}
            path=ROOT/record.get('path','')
            if not path.is_file() or digest(path)!=record.get('sha256'):
                raise ValueError('Missing or changed capture RGB')
            if path!=image.with_name(image.stem+'_fusion_rgb.png'):
                raise ValueError('RGB capture path mismatch')
            with Image.open(path) as original:rgb=original.convert('RGB')
            if rgb.size!=(640,480):raise ValueError('Invalid capture RGB size')
        fg=verifier.analyze(rgb,row['prediction']['detections'],return_mask=True)
        hg=homogeneous.analyze(rgb,row['prediction']['detections'],fg)
        scene=homogeneous.analyze_scene(rgb,row['prediction']['detections'],fg,hg)
        fusion_fg=fusion_verifier.analyze(rgb,row['prediction']['detections'],return_mask=True)
        fusion_hg=homogeneous.analyze(rgb,row['prediction']['detections'],fusion_fg)
        fusion_scene=homogeneous.analyze_scene(rgb,row['prediction']['detections'],fusion_fg,fusion_hg)
        before_fg=fusion_before_verifier.analyze(rgb,row['prediction']['detections'],return_mask=True)
        before_hg=homogeneous.analyze(rgb,row['prediction']['detections'],before_fg)
        before_scene=homogeneous.analyze_scene(rgb,row['prediction']['detections'],before_fg,before_hg)
        if 'mask' in fusion_fg:
            Image.fromarray(fusion_fg['mask'].astype(np.uint8)*255).save(output.parent/f"cycle-{row['cycle']}-fusion-mask.png")
        for name in ['unfiltered_mask','background_mask','surface_mask']:
            if name in fusion_fg:
                Image.fromarray(fusion_fg[name].astype(np.uint8)*255).save(output.parent/f"cycle-{row['cycle']}-fusion-{name}.png")
        before_fg={k:v for k,v in before_fg.items() if not isinstance(v,np.ndarray)}
        fusion_fg={k:v for k,v in fusion_fg.items() if not isinstance(v,np.ndarray)}
        for name in ['mask','raw_mask','shadow_mask']:
            if name in fg:
                Image.fromarray(fg[name].astype(np.uint8)*255).save(output.parent/f"cycle-{row['cycle']}-{name}.png")
        fg={k:v for k,v in fg.items() if not isinstance(v,np.ndarray)}
        methods={}
        fg_old=previous_verifier.analyze(rgb,row['prediction']['detections'])
        for name,coverage,homogeneous_enabled,conflict_enabled in [
                ('baseline',None,False,False),('current_coverage',fg_old,False,True),
                ('improved_foreground',fg,False,True),('object_homogeneity',None,True,False),
                ('combined',fg,True,True),('memory_priority',fg,True,True),
                ('fusion70_before_boundary_background',before_fg,True,True),('fusion70',fusion_fg,True,True)]:
            is_fusion=name.startswith('fusion70')
            f=KioskFlow(UIState(),None,products,save_samples=False,retrieval_ui=True,
                preview_policy=MemoryPreviewPolicy(True),coverage_enabled=coverage is not None,
                conflict_preview_enabled=conflict_enabled,homogeneity_enabled=homogeneous_enabled,
                priority_policy=MemoryPriorityPolicy(name=='memory_priority'),fusion70_policy=Fusion70Policy(is_fusion))
            f.empty();cycle=f.begin(500);f.attach_capture(cycle,row['image'])
            prediction={**row['prediction'],'source_status':'OK'}
            if coverage is not None:prediction['foreground_coverage']={**coverage,'cycle_id':cycle,'image_path':row['image']}
            if homogeneous_enabled:prediction['object_homogeneity']={**(fusion_hg if name=='fusion70' else before_hg if is_fusion else hg),'cycle_id':cycle,'image_path':row['image']}
            if name=='memory_priority':prediction['foreground_scene']={**scene,'cycle_id':cycle,'image_path':row['image']}
            if name=='fusion70':prediction['foreground_scene']={**fusion_scene,'cycle_id':cycle,'image_path':row['image']}
            elif is_fusion:prediction['foreground_scene']={**before_scene,'cycle_id':cycle,'image_path':row['image']}
            f.recognized(cycle,prediction,row['image'],row['memory'])
            methods[name]=dict(phase=f.phase,sku=(f.candidate or {}).get('product_code'),
                source=f._recognition_source,reason=f._recognition_reason)
            if is_fusion:
                methods[name].update(diagnostic=f._fusion70_diagnostic,
                    top_k=[r['product']['product_code'] for r in f._suggestions(prediction,row['memory'])],
                    uncertainty_kind=f.ui.get_state().get('uncertainty_kind'))
            assert not f.cart.snapshot()['items'] and not f.cart.outbox_records()
        # Frozen outputs make accidental baseline drift visible.
        frozen=[('baseline',row['before'])]
        if not background_sensitivity and not capture_rgb:frozen.append(('current_coverage',row))
        for name,expected in frozen:
            for key in ['phase','sku','source','reason']:
                if methods[name][key]!=expected[key]:raise ValueError(f'Baseline drift cycle {row["cycle"]} {name} {key}')
        rows.append(dict(cycle=row['cycle'],image=row['image'],truth=row['truth'],foreground=fg,homogeneity=hg,scene=scene,
                         capture_rgb=row.get('capture_rgb') if capture_rgb else None,
                         fusion_before_foreground=before_fg,
                         fusion_foreground=fusion_fg,fusion_homogeneity=fusion_hg,fusion_scene=fusion_scene,
                         methods=methods,resident_mib=resident_mib()))
        print('CYCLE',row['cycle'],fg.get('status'),round(fg.get('explained_fraction',0),3),
            fg.get('component_count'),fg.get('memory_scene_eligible'),hg['status'],
            [(round(p['cosine'],3),round(p['histogram_distance'],3),round(p['shape_log_ratio'],3)) for p in hg['pairs']],flush=True)
    assert all(p.exists() and digest(p)==sha for p,sha in protected.items())
    annotations=json.loads(region_truth.read_text()) if region_truth else {}
    labelled_pairs=[];duplicates=[]
    for row in rows:
        truth=annotations.get(str(row['cycle']),{}).get('regions')
        if truth is None:continue
        if len(truth)!=len(row['homogeneity']['regions']):raise ValueError('Region annotation mismatch')
        for pair in row['homogeneity']['pairs']:
            a,b=truth[pair['a']],truth[pair['b']]
            entry=dict(cycle=row['cycle'],same_sku=a['sku']==b['sku'],**pair)
            (duplicates if a['physical_object']==b['physical_object'] else labelled_pairs).append(entry)
    sweep=[]
    for cosine in [.70,.75,.80,.85,.90]:
        for colour in [.35,.45,.55]:
            predicted=[p['cosine']<cosine and p['histogram_distance']>colour for p in labelled_pairs]
            sweep.append(dict(cosine=cosine,histogram_distance=colour,
                true_disagreement=sum(d and not p['same_sku'] for d,p in zip(predicted,labelled_pairs)),
                false_disagreement=sum(d and p['same_sku'] for d,p in zip(predicted,labelled_pairs)),
                missed_disagreement=sum(not d and not p['same_sku'] for d,p in zip(predicted,labelled_pairs)),
                independent_specimens=False))
    pair_study=dict(pairs=labelled_pairs,duplicate_views_excluded=duplicates,sweep=sweep,
        same_sku={key:distribution([p[key] for p in labelled_pairs if p['same_sku']]) for key in
                  ['cosine','histogram_distance','shape_log_ratio']},
        different_sku={key:distribution([p[key] for p in labelled_pairs if not p['same_sku']]) for key in
                  ['cosine','histogram_distance','shape_log_ratio']},
        deployable=False,reason='DEVELOPMENT_FRAMES_REPEATED_SPECIMENS_NO_INDEPENDENT_CONTROLS')
    result=dict(mode='DEVELOPMENT_REPLAY',source=str(snapshot),source_sha256=digest(snapshot),
        frozen_coverage_checked=not background_sensitivity and not capture_rgb,
        foreground_input='saved_capture_rgb' if capture_rgb else 'jpeg',
        boundary_background_enabled=boundary_background,
        foreground_roi_config=load_config(),
        background=str(background),background_sha256=digest(background),model_id=extractor.model_id,rows=rows,
        pair_study=pair_study,source_code_sha256={name:digest(ROOT/name) for name in
            ['mixture_detection.py','bbox_verification.py','recognition_policy.py','kiosk_flow.py','main.py','ui_server.py','evaluate_incremental_memory.py']},
        evaluator_resident_before_mib=resident_before,evaluator_resident_after_mib=resident_mib(),
        evaluator_peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
        enrollment_files_unchanged=len(protected))
    output.write_text(json.dumps(result,ensure_ascii=False,indent=2))
    return result


def export_region_evidence(rgb,detections,result,phase,reason,image_path,folder):
    """Lossless model crops and all proposal states, not just the accepted bodies."""
    from PIL import ImageDraw
    from object_memory_research import object_view
    from recognition_policy import box_overlap
    folder.mkdir(parents=True,exist_ok=True)
    overlay=rgb.copy();draw=ImageDraw.Draw(overlay);entries=[]
    for det in detections:
        draw.rectangle(det['bbox'],outline='blue',width=3)
        draw.text((det['bbox'][0],max(0,det['bbox'][1]-12)),f"YOLO {det['label']} {det['confidence']:.3f}",fill='blue')
    for key,prefix,colour in [('regions','R','red'),('unverified_regions','W','orange'),
                               ('rejected','D','gray'),('unsearched_proposals','U','purple')]:
        for index,region in enumerate(result.get(key,[])):
            label=f'{prefix}{index}';box=region['bbox'];best=(region.get('candidates') or [{}])[0]
            color='green' if key=='regions' and best.get('eligible') else colour
            draw.rectangle(box,outline=color,width=2)
            text=f"{label}: {key} {best.get('sku','unscored')} {best.get('nearest',0):.3f}"
            draw.text((min(box[0],340),min(box[3],432)),text,fill=color)
            view,crop=object_view(rgb,box);crop_path=folder/(image_path.stem+f'-{label}-crop.png')
            view.save(crop_path)
            entries.append(dict(label=label,stage=key,**region,crop=crop,crop_file=crop_path.name,
                detector_overlap=[dict(label=d['label'],iou=box_overlap(box,d['bbox'])[0],
                    containment=box_overlap(box,d['bbox'])[1]) for d in detections]))
    pairs=[dict(a=a['label'],b=b['label'],iou=box_overlap(a['bbox'],b['bbox'])[0],
                containment=box_overlap(a['bbox'],b['bbox'])[1]) for i,a in enumerate(entries) for b in entries[:i]]
    draw.rectangle((0,450,640,480),fill='white');draw.text((4,454),f'{phase}: {reason}',fill='black')
    overlay.save(folder/(image_path.stem+'-regions.jpg'))
    (folder/(image_path.stem+'-evidence.json')).write_text(json.dumps(dict(
        image=str(image_path),phase=phase,reason=reason,regions=entries,geometry_pairs=pairs,
        appearance=result.get('appearance'),object_model_id=result.get('object_model_id')),indent=2))


def background_free_audit(snapshot, output, roi_json=None, baseline_replay=None, object_bank=None):
    """Causal Memory snapshot, current-image evidence only; no legacy verifier calls."""
    from capture_quality import inspect_capture
    from mixture_detection import ObjectHomogeneityVerifier
    from recognition_policy import Fusion70Policy
    from product_catalog import normalize_products
    from roi import load_config,validate_config
    if output.exists():raise ValueError('Refusing to overwrite evaluation')
    source=json.loads(snapshot.read_text())
    baseline=json.loads(baseline_replay.read_text()) if baseline_replay else None
    before_rows={r['image']:(r['methods']['fusion70'] if 'methods' in r else
        {k:r[k] for k in ('phase','sku','source','reason')}) for r in baseline['rows']} if baseline else {}
    protected={p:digest(p) for p in (ROOT/'learned_samples').rglob('*') if p.is_file()}
    for sample in source['samples']:
        sample_path=ROOT/'learned_samples'/sample['sample']
        candidates=[sample_path]+[p/sample['sample'] for p in (ROOT/'calibration').glob('*/bank_snapshot')]
        if not any(p.is_file() and digest(p)==sample['sha256'] for p in candidates):
            raise ValueError('Historical sample changed')
    extractor=create_extractor()
    if extractor.model_id!=source['model_id']:raise ValueError('Embedding model changed')
    verifier=ObjectHomogeneityVerifier(extractor)
    from region_fusion import RegionFusionVerifier
    regions=RegionFusionVerifier(extractor,object_bank) if object_bank else None
    if regions is not None and regions.bank is None:raise ValueError(regions.error)
    def resident_mib():
        try:
            return int(next(line for line in Path('/proc/self/status').read_text().splitlines()
                if line.startswith('VmRSS:')).split()[1])/1024
        except (OSError,StopIteration,ValueError):return None
    resident_start=resident_mib()
    config=validate_config(json.loads(roi_json.read_text())) if roi_json else load_config()
    products=normalize_products(json.loads((ROOT/'product_images/cache/catalog_snapshot.json').read_text())['snapshot']['items'],True)
    rows=[]
    for row in source['rows']:
        path=ROOT/row['image']
        if digest(path)!=row['sha256']:raise ValueError('Query changed')
        bank_hashes={r['sha256'] for r in source['samples'] if 'learned_samples/'+r['sample'] in row.get('bank_images',[])}
        if row['sha256'] in bank_hashes:
            raise ValueError('Query leakage')
        rgb_path=path;record=row.get('capture_rgb')
        if record:
            rgb_path=ROOT/record['path']
            if digest(rgb_path)!=record['sha256']:raise ValueError('Capture RGB changed')
        with Image.open(rgb_path) as original:rgb=original.convert('RGB')
        started=time.perf_counter()
        quality=inspect_capture(path,rgb,config)
        hg=verifier.analyze(rgb,row['prediction']['detections'],background_free=True)
        ui=UIState();f=KioskFlow(ui,None,products,save_samples=False,retrieval_ui=True,
            fusion70_policy=Fusion70Policy(True,background_free=True))
        f.empty();cycle=f.begin(500);f.attach_capture(cycle,row['image'])
        pred={**row['prediction'],'source_status':'OK',
            'image_quality':{**quality,'cycle_id':cycle,'image_path':row['image']},
            'object_homogeneity':{**hg,'cycle_id':cycle,'image_path':row['image']}}
        region_result=None
        if regions is not None:
            region_result=regions.analyze(rgb,pred['detections'],row['memory'],products,path,config,bank_hashes,hg)
            pred['region_fusion']={**region_result,'cycle_id':cycle,'image_path':row['image']}
            f.fusion70_policy=Fusion70Policy(True,background_free=True,region_aware=True)
        f.recognized(cycle,pred,row['image'],row['memory'])
        rows.append(dict(cycle=row['cycle'],image=row['image'],truth=row['truth'],quality=quality,homogeneity=hg,
            region_fusion=region_result,phase=f.phase,sku=(f.candidate or {}).get('product_code'),reason=f._recognition_reason,
            source=f._recognition_source,diagnostic=f._fusion70_diagnostic,
            top_k=[r['product']['product_code'] for r in f._suggestions(pred,row['memory'])],
            before=before_rows.get(row['image'],dict(phase=row.get('phase'),sku=row.get('sku'),
                reason=row.get('logged_reason',row.get('reason')))),
            evidence_decision_ms=(time.perf_counter()-started)*1000))
        assert not f.cart.snapshot()['items'] and not f.cart.outbox_records()
        f.cart.close()
        if regions is not None:
            export_region_evidence(rgb,pred['detections'],region_result,f.phase,f._recognition_reason,path,output.parent)
        print('BACKGROUND_FREE',row['cycle'],rows[-1]['phase'],rows[-1]['sku'],rows[-1]['reason'],flush=True)
    assert all(p.exists() and digest(p)==sha for p,sha in protected.items())
    report=dict(mode='BACKGROUND_FREE_DEVELOPMENT_REPLAY',snapshot=str(snapshot),snapshot_sha256=digest(snapshot),
        baseline_replay=str(baseline_replay) if baseline_replay else None,
        baseline_sha256=digest(baseline_replay) if baseline_replay else None,
        source_code_sha256={name:digest(ROOT/name) for name in
            ['main.py','kiosk_flow.py','recognition_policy.py','region_fusion.py','object_memory_research.py']},
        object_bank=str(object_bank) if object_bank else None,
        rows=rows,roi_config=config,model_id=extractor.model_id,
        reference_processing=False,enrollment_files_unchanged=len(protected),
        resident_start_mib=resident_start,resident_end_mib=resident_mib(),
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2))
    return report


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(manifest_path, output, before):
    manifest=json.loads(manifest_path.read_text())
    samples=ROOT/manifest['samples'];products=manifest['diagnostic_products']
    originals={p:digest(p) for p in samples.glob('*/*') if p.is_file()}
    validate_queries(manifest['cases'],{digest(p) for p in samples.glob('*/*.jpg')})
    if output.exists():raise ValueError('Refusing to overwrite evaluation')
    output.parent.mkdir(parents=True,exist_ok=True)
    extractor=create_extractor(); ai=AIService(); rows=[]
    old_memory_class=baseline_class(before,'product_memory','ProductMemory')
    old_flow_class=baseline_class(before,'kiosk_flow','KioskFlow')
    positive=[];negative=[]
    with tempfile.TemporaryDirectory(dir=output.parent,prefix='evaluation-') as tmp:
        tmp=Path(tmp);shutil.copytree(samples,tmp/'full');shutil.copytree(samples,tmp/'baseline')
        one=tmp/'one';one.mkdir()
        for folder in samples.iterdir():
            if not folder.is_dir():continue
            images=sorted(folder.glob('*.jpg'))[:1]
            if images:
                (one/folder.name).mkdir()
                for p in images:
                    shutil.copyfile(p,one/folder.name/p.name)
                    shutil.copyfile(p.with_suffix('.json'),one/folder.name/p.with_suffix('.json').name)
        memories={'zero':ProductMemory(extractor,tmp/'zero'),
                  'one':ProductMemory(extractor,one),
                  'full':ProductMemory(extractor,tmp/'full')}
        old=old_memory_class(extractor,tmp/'baseline');old.refresh()
        try:
            ai.start()
            for case in manifest['cases']:
                path=ROOT/case['image'];rgb=Image.open(path).convert('RGB')
                prediction=ai.predict(path); detections=prediction.get('detections',[])
                row=dict(case=case,sha256=digest(path),prediction=prediction,scenarios={})
                for name,memory in memories.items():
                    result=memory.match_scene(path,rgb,products,detections)
                    f=KioskFlow(UIState(),None,products,save_samples=False)
                    f.empty();c=f.begin(500);f.recognized(c,prediction,case['image'],result)
                    row['scenarios'][name]=dict(memory=result,phase=f.phase,
                        sku=(f.candidate or {}).get('product_code'),source=f._recognition_source,
                        reason=f._recognition_reason)
                    assert not f.cart.snapshot()['items'] and not f.cart.outbox_records()
                    if name=='full':
                        inactive=[{**p,'is_active':False} for p in products]
                        toggled=memory.match(path,inactive)
                        assert [{k:v for k,v in c.items() if k!='is_active'} for c in result.get('candidates',[])]==[
                            {k:v for k,v in c.items() if k!='is_active'} for c in toggled.get('candidates',[])]
                        row['sale_toggle_preserves_evidence']=True
                old_result=old.match_scene(path,rgb,products,detections)
                old_flow=old_flow_class(UIState(),None,products,save_samples=False)
                old_flow.empty();c=old_flow.begin(500);old_flow.recognized(c,prediction,case['image'],old_result)
                row['before']=dict(memory=old_result,phase=old_flow.phase,
                    sku=(old_flow.candidate or {}).get('product_code'),reason=old_flow._recognition_reason)
                query=extractor.extract_embedding(path)
                pairs=[sum(a*b for a,b in zip(query,v)) for v in memories['full'].samples[manifest['target_sku']]]
                row['target_pair_similarities']=pairs
                if case.get('scene')=='single':
                    (positive if case['products']==[manifest['target_sku']] else negative).extend(pairs)
                rows.append(row)
                print(path.name,{k:(v['phase'],v['sku'],v['source']) for k,v in row['scenarios'].items()},flush=True)
            # Cache reuse across a new memory instance, with no enrollment changes.
            last=ROOT/manifest['cases'][-1]['image']
            assert ProductMemory(extractor,tmp/'full').match(last,products)==memories['full'].match(last,products)
        finally:ai.close()
    assert all(p.exists() and digest(p)==sha for p,sha in originals.items())
    report=dict(model_id=extractor.model_id,catalog_status=manifest['catalog_status'],
        limitations=manifest['limitations'],enrollment_files_unchanged=len(originals),rows=rows,
        distributions=dict(same_sku=distribution(positive),different_sku=distribution(negative)),
        policy='Existing 0.80/0.08 suggestion floors retained for nearest confirmed view; '
               '0.95/3 supports/0.08 strong gates retained. No calibrated accuracy claim.')
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2,
                                 default=lambda value:value.item()))
    print('DISTRIBUTIONS',report['distributions'],flush=True)
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--coverage-background',type=Path,help='Opt-in current-ROI foreground/conflict replay; excludes incompatible old-ROI controls')
    parser.add_argument('--region-truth',type=Path,help='Optional reviewed region labels used only for offline pair calibration')
    parser.add_argument('--background-sensitivity',action='store_true',help='Alternate empty reference: still verify frozen baseline, allow Coverage-v1 decisions to differ')
    parser.add_argument('--capture-rgb',action='store_true',help='Foreground replay uses hash-bound RGB debug exports; Memory always uses the original JPEG')
    parser.add_argument('--recorded-roi',action='store_true',help='Offline only: use hash-verified background ROI geometry in RAM for historical pixels')
    parser.add_argument('--boundary-background',action='store_true',help='Evaluate Fusion boundary photometric provenance with verified empty burst')
    parser.add_argument('--homogeneity-replay',type=Path,help='Reviewed native causal replay snapshot; compare within-scene crop features')
    parser.add_argument('--acceptance-log',type=Path)
    parser.add_argument('--captures-only',action='store_true',help='Build causal snapshot only for this log, no historical controls appended')
    parser.add_argument('--logged-bank-epochs',action='store_true',help='Use indexed sample events per restart; resolve deleted historical sources from verified archive copies')
    parser.add_argument('--background-free-replay',type=Path,help='Replay frozen causal Memory without reference-background processing')
    parser.add_argument('--query-roi-json',type=Path,help='Historical camera geometry only, never an empty reference image')
    parser.add_argument('--baseline-replay',type=Path,help='Frozen previous Fusion outputs; read JSON only, no reference computation')
    parser.add_argument('--object-bank',type=Path,help='Opt-in reviewed object cache; region-aware runtime replay, never enrollment from queries')
    parser.add_argument('--truth-manifest',type=Path)
    parser.add_argument('--manifest',type=Path)
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--before-dir',type=Path)
    args=parser.parse_args()
    if args.background_free_replay:
        background_free_audit(args.background_free_replay,args.output,args.query_roi_json,args.baseline_replay,args.object_bank)
    elif args.homogeneity_replay:
        if not args.coverage_background:parser.error('--coverage-background required')
        with recorded_roi_context(args.coverage_background,args.recorded_roi):
            homogeneity_audit(args.homogeneity_replay,args.output,args.coverage_background,args.region_truth,
                args.background_sensitivity,args.capture_rgb,args.boundary_background)
    elif args.acceptance_log:acceptance_audit(args.acceptance_log,args.output,args.truth_manifest,args.before_dir,args.coverage_background,args.captures_only,args.logged_bank_epochs)
    elif args.manifest and args.before_dir:run(args.manifest,args.output,args.before_dir)
    else:parser.error('Specify --acceptance-log or both --manifest and --before-dir')
