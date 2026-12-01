"""Reviewed scene/object study and shared versioned crop preprocessing.

Object labels require reviewed annotations on manually confirmed source images.
No detector prediction is an enrollment label. Caches are exclusive new files;
scene caches and original sidecars are never modified. The opt-in runtime
region verifier reuses object_view/_version; build_bank remains offline only.
"""
import hashlib
import json
import math
from pathlib import Path

from PIL import Image, ImageOps

from embedding_service import normalize_embedding
from recognition_policy import memory_evidence_reason, separate_boxes


VERSION = 'object_square_context08_v1'


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def object_view(image, bbox):
    """Same geometry for enrollment/query, preserving aspect and 8% context."""
    box = [float(v) for v in bbox]
    if (len(box) != 4 or not all(math.isfinite(v) for v in box) or
            not 0 <= box[0] < box[2] <= image.width or
            not 0 <= box[1] < box[3] <= image.height):
        raise ValueError('Invalid reviewed crop')
    dx, dy = max(4, (box[2]-box[0])*.08), max(4, (box[3]-box[1])*.08)
    crop = (max(0, math.floor(box[0]-dx)), max(0, math.floor(box[1]-dy)),
            min(image.width, math.ceil(box[2]+dx)), min(image.height, math.ceil(box[3]+dy)))
    return ImageOps.pad(image.convert('RGB').crop(crop), (224, 224),
                        method=Image.Resampling.BILINEAR, color='white'), list(crop)


def _rotations(values):
    values = tuple(values)
    if values not in {(0,), (0,90,180,270)}:
        raise ValueError('Unsupported object view version')
    return values


def _version(extractor, rotations):
    suffix = '' if rotations == (0,) else ':rot4_v1'
    return f'{extractor.model_id}:{VERSION}{suffix}'


def build_bank(extractor, annotations, output, root=Path('.'), rotations=(0,)):
    """Store distinct scene/object versions with provenance, never auto-label boxes."""
    root = Path(root).resolve()
    rotations = _rotations(rotations)
    records = []
    for annotation in annotations:
        if (annotation.get('reviewed') is not True or
                annotation.get('label_source') != 'offline_visual_review_of_confirmed_scene'):
            raise ValueError('Explicit offline region review required')
        path = (root / annotation['image']).resolve()
        if not path.is_relative_to(root):
            raise ValueError('Source outside dataset')
        metadata_path = path.with_suffix('.json')
        metadata = json.loads(metadata_path.read_text())
        code, pid = metadata.get('product_code'), metadata.get('product_id')
        if (metadata.get('confirmation_type') != 'manual_product_selection' or
                not isinstance(code, str) or type(pid) is not int or pid <= 0 or
                annotation.get('sha256') != sha256(path)):
            raise ValueError('Unconfirmed source or image hash mismatch')
        if not annotation.get('boxes'):
            raise ValueError('Reviewed object boxes required')
        with Image.open(path) as source:
            image = source.convert('RGB')
        objects = []
        for box in annotation['boxes']:
            view, crop = object_view(image, box)
            vectors = [normalize_embedding(extractor.extract_rgb(view.rotate(angle)))
                       for angle in rotations]
            objects.append(dict(bbox=box, crop=crop, vector=vectors[0], vectors=vectors))
        records.append(dict(image=annotation['image'], sha256=sha256(path),
            metadata_sha256=sha256(metadata_path), sku=code, product_id=pid,
            capture_id=(metadata.get('confirmation') or {}).get('cycle_token') or
                       metadata.get('source_image') or sha256(path),
            label_source=annotation['label_source'],
            scene_vector=normalize_embedding(extractor.extract_embedding(path)), objects=objects))
    result = dict(purpose='offline_research_only', scene_model_id=extractor.model_id,
                  object_model_id=_version(extractor, rotations), rotations=list(rotations), records=records)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('x') as stream:
        json.dump(result, stream)
    return result


def rank_object(extractor, bank, image, bbox, products):
    """Each capture contributes one maximum, regardless of its number of crops."""
    rotations = _rotations(bank.get('rotations', (0,)))
    if bank['object_model_id'] != _version(extractor, rotations):
        raise ValueError('Object preprocessing/model mismatch')
    view, crop = object_view(image, bbox)
    queries = [normalize_embedding(extractor.extract_rgb(view.rotate(angle))) for angle in rotations]
    catalog = {p['product_code']: p for p in products}
    grouped, seen = {}, set()
    for record in bank['records']:
        product = catalog.get(record['sku'])
        identity = (record['sku'], record['sha256'])
        if (not product or product.get('id') != record['product_id'] or identity in seen):
            continue
        seen.add(identity)
        scores = [sum(a*b for a,b in zip(query, vector)) for obj in record['objects']
                  for vector in obj.get('vectors', [obj['vector']]) for query in queries
                  if len(vector) == len(query)]
        if scores:
            origins = grouped.setdefault(record['sku'], {})
            origins[record['capture_id']] = max(max(scores), origins.get(record['capture_id'], -1))
    candidates = []
    for code, captures in grouped.items():
        scores = sorted(captures.values(), reverse=True)
        support = sum(value >= .95 for value in scores)
        candidates.append(dict(product_code=code, product_id=catalog[code]['id'],
            similarity=sum(scores[:3])/min(3,len(scores)), nearest_similarity=scores[0],
            sample_count=len(scores), support_count=support, confirmed_support=support,
            confirmed_capture_support=support, confirmed_identity_count=len(scores)))
    candidates.sort(key=lambda c: c['similarity'], reverse=True)
    base = dict(bbox=list(bbox), crop=crop, candidates=candidates, status='none',
                proposal_eligible=False, single_cycle_eligible=False)
    if not candidates:
        return {**base, 'reason':'NO_MATCHED_IDENTITY'}
    first = candidates[0]
    margin = first['similarity'] - (candidates[1]['similarity'] if len(candidates)>1 else 0)
    nearest_margin = first['nearest_similarity'] - max(
        (c['nearest_similarity'] for c in candidates[1:]), default=0)
    proposal = first['nearest_similarity'] >= .80 and nearest_margin >= .08
    auto = first['similarity'] >= .95 and first['support_count'] >= 3 and margin >= .08
    return {**base, 'candidate':first, 'margin':margin, 'proposal_margin':nearest_margin,
            'proposal_eligible':proposal, 'single_cycle_eligible':auto,
            'status':'auto' if auto else 'suggest' if proposal else 'none',
            'reason':'ACCEPTED' if auto else 'OBJECT_PROPOSAL' if proposal else 'WEAK_OBJECT_EVIDENCE'}


def scene_object_verdict(scene, objects, geometry, localization='detector'):
    """Research decision, no weight allocation or model-confidence comparison.

    An oracle localization comparison is explicitly separate from automatic box
    proposals. Unknown crops (including possible background) cannot be discarded
    to claim that an automatic detector covered every product.
    """
    if localization not in {'detector', 'reviewed_query_regions'}:
        raise ValueError('Unknown localization provenance')
    if geometry.get('hard_mixed'):
        return dict(status='MULTI_CLASS', reason='SPATIALLY_DISTINCT_YOLO_CLASSES')
    strong = [o for o in objects if memory_evidence_reason(o)=='ACCEPTED']
    if any(a['candidate']['product_code'] != b['candidate']['product_code'] and
           separate_boxes(a['bbox'], b['bbox'])
           for i,a in enumerate(strong) for b in strong[:i]):
        return dict(status='MULTI_CLASS', reason='DISTINCT_SUPPORTED_OBJECT_SKUS')
    if not objects or any(not o.get('proposal_eligible') for o in objects):
        return dict(status='UNCERTAIN_MIXTURE', reason='UNVERIFIED_OBJECT_OR_BACKGROUND')
    codes = {o['candidate']['product_code'] for o in objects}
    if len(codes) != 1:
        return dict(status='UNCERTAIN_MIXTURE', reason='CONFLICTING_OBJECT_PROPOSALS')
    code = next(iter(codes))
    if geometry.get('invalid_count'):
        return dict(status='UNCERTAIN_MIXTURE', reason='INVALID_DETECTION_GEOMETRY')
    if geometry.get('ambiguous_classes') and localization != 'reviewed_query_regions':
        return dict(status='UNCERTAIN_MIXTURE', reason='UNRESOLVED_CLASS_REGION_COVERAGE')
    scene_code = (scene.get('candidate') or {}).get('product_code')
    if scene.get('proposal_eligible') and scene_code != code:
        return dict(status='UNCERTAIN_MIXTURE', reason='SCENE_OBJECT_CONFLICT')
    return dict(status='suggest', sku=code, reason='CONSISTENT_OBJECT_PROPOSALS',
                localization=localization, auto=False)
