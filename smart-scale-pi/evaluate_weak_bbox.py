"""Replay existing real JPEGs; compare guards with the same unchanged Memory result.

A reviewed region reference is an offline experiment, not an empty calibration
accepted by main.py. Human box adjudication is reported as a counterfactual.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil

import numpy as np
from PIL import Image

from bbox_verification import BackgroundVerifier
from embedding_service import create_extractor
from kiosk_flow import KioskFlow
from product_memory import ProductMemory
from ui_server import UIState

ROOT = Path(__file__).resolve().parent


def flow_result(case, memory, products, verification, mode):
    flow=KioskFlow(UIState(),None,products,save_samples=False,bbox_policy=mode)
    flow.empty();cycle=flow.begin(case['weight_g'])
    prediction={**case['prediction'],'bbox_verification':{**verification,
                'cycle_id':cycle,'image_path':case['image']}}
    flow.recognized(cycle,prediction,case['image'],memory)
    assert not flow.cart.snapshot()['items'] and not flow.cart.outbox_records()
    result=dict(phase=flow.phase,sku=(flow.candidate or {}).get('product_code'),
                source=flow._recognition_source,reason=flow._recognition_reason)
    flow.cart.close()
    return result


def run(manifest_path, output, reference_path=None, background_region=None, adjudications=None):
    manifest=json.loads(Path(manifest_path).read_text());output=Path(output)
    if output.exists():raise ValueError('Output must be new')
    enrollment_hashes={hashlib.sha256(p.read_bytes()).hexdigest() for p in (ROOT/manifest['samples']).glob('*/*.jpg')}
    for case in manifest['cases']:
        digest=hashlib.sha256((ROOT/case['image']).read_bytes()).hexdigest()
        if digest!=case['sha256'] or digest in enrollment_hashes:
            raise ValueError('Hash mismatch or enrollment leakage')
    output.mkdir(parents=True)
    shutil.copytree(ROOT/manifest['samples'],output/'samples_copy')
    verifier=BackgroundVerifier()
    if reference_path is not None:
        if background_region is None:raise ValueError('A reviewed background region is required')
        with Image.open(reference_path) as source:background=source.convert('RGB')
        mask=np.zeros((background.height,background.width),bool)
        x1,y1,x2,y2=background_region
        if not 0<=x1<x2<=background.width or not 0<=y1<y2<=background.height:
            raise ValueError('Invalid reviewed background region')
        mask[y1:y2,x1:x2]=True
        verifier=BackgroundVerifier(background,mask,'offline_reviewed_background_region',usable=True)
    reviewed=json.loads(Path(adjudications).read_text()) if adjudications else {}
    extractor=create_extractor();memory=ProductMemory(extractor,output/'samples_copy');rows=[]
    for case in manifest['cases']:
        path=ROOT/case['image']
        with Image.open(path) as source:rgb=source.convert('RGB')
        result=memory.match_scene(path,rgb,manifest['products'],case['prediction']['detections'])
        evidence=verifier.verify(rgb,case['prediction']['detections'])
        before=flow_result(case,result,manifest['products'],evidence,'legacy')
        shadow=flow_result(case,result,manifest['products'],evidence,'shadow')
        after=flow_result(case,result,manifest['products'],evidence,'enabled')
        assert before==shadow
        counterfactual=None
        if case['image'] in reviewed:
            # Explicit human review of a false hypothesis is not pixel validation.
            oracle={**evidence,'usable':True,'provenance':'human_adjudication_counterfactual',
                    'rows':[dict(row) for row in evidence['rows']]}
            for index in reviewed[case['image']]['background_detection_indices']:
                oracle['rows'][index].update(background_consistent=True,
                    reason='HUMAN_REVIEW_NOT_AUTOMATIC_VERIFICATION')
            counterfactual=flow_result(case,result,manifest['products'],oracle,'enabled')
        row=dict(image=case['image'],ground_truth=case['ground_truth'],prediction=case['prediction'],
                 memory=result,verification=evidence,before=before,shadow=shadow,after=after,
                 human_adjudication_counterfactual=counterfactual)
        rows.append(row)
        (output/'results.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2))
        print(path.name,before['phase'],'->',after['phase'],after['reason'],flush=True)
    (output/'summary.json').write_text(json.dumps(dict(query_count=len(rows),
        scene_model_id=extractor.model_id,embedding_changed=False,object_crop_research=False,
        reference_provenance=verifier.provenance,reference_path=str(reference_path),
        reviewed_region=background_region,shadow_preserves_all_decisions=True,
        production_policy_enabled=False),indent=2))
    return rows


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest',required=True,type=Path)
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--reviewed-background',type=Path)
    parser.add_argument('--background-region',type=int,nargs=4)
    parser.add_argument('--adjudications',type=Path)
    args=parser.parse_args()
    run(args.manifest,args.output,args.reviewed_background,args.background_region,args.adjudications)
