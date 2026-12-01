"""Offline replay with real-image manifests, copied samples, and RAM carts only."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import time

from PIL import Image

from embedding_service import create_extractor
from kiosk_flow import KioskFlow
from object_memory_research import build_bank, rank_object, scene_object_verdict
from product_memory import ProductMemory
from recognition_policy import detection_geometry
from ui_server import UIState


ROOT = Path(__file__).resolve().parent


def run(manifest_path, output, rotations=(0,)):
    manifest = json.loads(Path(manifest_path).read_text())
    output = Path(output)
    if output.exists():
        raise ValueError('Output must be new; never overwrite an existing cache')
    # Validate leakage before creating an output or invoking the model.
    enrollment_hashes = {a['sha256'] for a in manifest['enrollment_annotations']}
    seen = set()
    for case in manifest['cases']:
        path = ROOT / case['image']
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != case['sha256'] or digest in enrollment_hashes or digest in seen:
            raise ValueError('Query hash mismatch, enrollment leakage or duplicate query')
        if case.get('prediction_origin') != 'saved_real_yolo_inference':
            raise ValueError('Real inference provenance required')
        seen.add(digest)
    output.mkdir(parents=True)
    shutil.copytree(ROOT / manifest['samples'], output/'samples_copy')
    extractor = create_extractor()
    started = time.perf_counter()
    bank = build_bank(extractor, manifest['enrollment_annotations'], output/'object_embeddings.v1.json', ROOT,
                      rotations=rotations)
    build_ms = (time.perf_counter()-started)*1000
    memory = ProductMemory(extractor, output/'samples_copy')
    rows = []
    for case in manifest['cases']:
        path = ROOT / case['image']
        with Image.open(path) as source:
            rgb = source.convert('RGB')
        prediction = case['prediction']
        geometry = detection_geometry(prediction.get('detections') or [])
        scene = memory.match_scene(path, rgb, manifest['products'], prediction.get('detections') or [])
        flow = KioskFlow(UIState(), None, manifest['products'], save_samples=False)
        flow.empty()
        cycle = flow.begin(case['weight_g'])
        flow.recognized(cycle, prediction, case['image'], scene)
        assert not flow.cart.snapshot()['items'] and not flow.cart.outbox_records()
        production = dict(phase=flow.phase, sku=(flow.candidate or {}).get('product_code'),
                          source=flow._recognition_source, reason=flow._recognition_reason)
        flow.cart.close()
        started = time.perf_counter()
        objects = [rank_object(extractor, bank, rgb, group['bbox'], manifest['products'])
                   for group in geometry['groups'][:8]]
        detector_ms = (time.perf_counter()-started)*1000
        automatic = scene_object_verdict(scene, objects, geometry)
        if len(geometry['groups']) > 8:
            automatic = dict(status='UNCERTAIN_MIXTURE', reason='OBJECT_BUDGET_INCOMPLETE')
        reviewed = None
        if case.get('reviewed_query_boxes'):
            started = time.perf_counter()
            reviewed_objects = [rank_object(extractor, bank, rgb, box, manifest['products'])
                                for box in case['reviewed_query_boxes']]
            reviewed = dict(objects=reviewed_objects,
                verdict=scene_object_verdict(scene, reviewed_objects, geometry, 'reviewed_query_regions'),
                latency_ms=(time.perf_counter()-started)*1000,
                limitation='Oracle localization; not an automatic production result')
        row = dict(case=case, production=production, scene=scene, object_detector=objects,
                   detector_verdict=automatic, detector_ms=detector_ms, reviewed_localization=reviewed)
        rows.append(row)
        (output/'results.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2))
        print(path.name, production, automatic, (reviewed or {}).get('verdict'), flush=True)
    report = dict(purpose='offline_research_only', runtime_policy_changed=False,
        scene_model_id=extractor.model_id, object_model_id=bank['object_model_id'],
        bank_build_ms=build_ms, captures=len(bank['records']),
        object_vectors=sum(len(r['objects']) for r in bank['records']), queries=len(rows),
        limitations=manifest['limitations'])
    (output/'summary.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--rotations', action='store_true', help='Four views of each source; never four supports')
    args = parser.parse_args()
    run(args.manifest, args.output, (0,90,180,270) if args.rotations else (0,))
