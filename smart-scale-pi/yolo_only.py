"""Production recognition policy; no Memory, persistence, price or weight arithmetic."""
import math

from ai_worker import CLASS_NAMES
from product_catalog import normalize_label
from recognition_policy import detection_geometry


def saleable_products(products):
    """Filter a kiosk view only; never alter the synchronized catalog or old carts."""
    return [p for p in products if p.get('is_active', True)
            and normalize_label(p.get('ai_label')) in CLASS_NAMES.values()
            and type(p.get('id')) is int and p['id'] > 0
            and isinstance(p.get('product_code'), str) and p['product_code'].strip()
            and p.get('name')
            and type(p.get('price_per_kg')) is int and 0 <= p['price_per_kg'] <= 1_000_000_000]


def classify_scene(prediction, threshold):
    """Retain existing .25 detector floor and spatial/overlap uncertainty gates.

    Several same-class boxes do not multiply grams. Different overlapping labels
    are uncertainty, not proof of two objects. No top-1 fallback without boxes.
    """
    raw = prediction.get('detections') or []
    if not isinstance(raw, list):
        raw = [None]
    valid = []
    invalid = 0
    for row in raw:
        if not isinstance(row, dict):
            invalid += 1
            continue
        label = normalize_label(row.get('label'))
        identifier = next((i for i, name in CLASS_NAMES.items() if name == label), None)
        confidence = row.get('confidence')
        if (identifier is None or ('class_id' in row and
                (type(row['class_id']) is not int or row['class_id'] != identifier))
                or isinstance(confidence, bool) or not isinstance(confidence, (float, int))
                or not math.isfinite(confidence) or not 0 <= confidence <= 1):
            invalid += 1
            continue
        valid.append(row)
    geometry = detection_geometry(valid, threshold)
    classes = sorted({b['label'] for b in geometry['boxes']})
    result = dict(state='LOW_CONFIDENCE', label=None, confidence=0,
                  classes=classes, box_count=len(geometry['boxes']), reason='NO_VALID_DETECTION')
    if geometry['hard_mixed']:
        return {**result, 'state': 'MULTI_CLASS', 'reason': 'DISTINCT_STRONG_CLASSES'}
    if geometry['ambiguous_classes']:
        return {**result, 'state': 'UNCERTAIN_MIXTURE', 'reason': 'COMPETING_CLASSES'}
    if invalid or geometry['invalid_count']:
        return {**result, 'reason': 'INVALID_DETECTION'}
    if prediction.get('source_status') == 'FAILED':
        return {**result, 'reason': 'YOLO_UNAVAILABLE'}
    if str(prediction.get('status', '')).upper() in {'UNKNOWN', 'AMBIGUOUS', 'CONFLICT'}:
        return {**result, 'reason': 'AMBIGUOUS_RESULT'}
    strong = [b for b in geometry['boxes'] if b['confidence'] >= threshold]
    if len(classes) == 1 and strong:
        return {**result, 'state': 'SINGLE_CLASS', 'label': classes[0],
                'confidence': max(b['confidence'] for b in strong), 'reason': 'SAME_CLASS_CONFIRMATION_REQUIRED'}
    return {**result, 'reason': 'LOW_CONFIDENCE' if classes else 'NO_VALID_DETECTION'}
