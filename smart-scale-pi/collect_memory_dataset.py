"""Guided ROI image collection; no AI enrollment, UART, orders or Backend calls."""
import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import time
from uuid import uuid4

from camera_session import camera_session, CameraBusyError
from catalog_sync import CACHE_PATH, validate_snapshot
from roi import CONFIG_PATH, apply_roi, load_config

ROOT = Path(__file__).resolve().parent
SAFE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z')
LAYOUTS = ('single','separated','touching','overlapping','edge_left','edge_right','edge_top','edge_bottom','empty')


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def validate_case(objects, role, layout, object_count, products):
    if role not in {'enrollment','query','background'} or layout not in LAYOUTS:
        raise ValueError('Invalid role/layout')
    if object_count != len(objects) or not 0 <= object_count <= 30:
        raise ValueError('object_count must equal the number of SKU:specimen_id entries (max 30)')
    if role == 'background':
        if objects or layout != 'empty':
            raise ValueError('Background requires zero objects and layout empty')
        return []
    if not objects or layout == 'empty':
        raise ValueError('Products and non-empty layout required')
    catalog = {p['product_code']:p for p in products}
    result = []
    for raw in objects:
        parts = raw.split(':')
        if len(parts) != 2 or not SAFE_ID.fullmatch(parts[1]):
            raise ValueError('Use SKU:specimen_id, one entry for each physical object')
        sku, specimen = parts
        if sku not in catalog:
            raise ValueError(f'SKU {sku} absent from current catalog cache; sync catalog before labelling')
        product = catalog[sku]
        result.append(dict(sku=sku, product_id=product['id'], specimen_id=specimen,
                           ai_label=product.get('ai_label')))
    if len({o['specimen_id'] for o in result}) != len(result):
        raise ValueError('Each physical object needs a distinct specimen_id')
    if role == 'enrollment' and len({o['sku'] for o in result}) != 1:
        raise ValueError('Mixed-SKU images are query only, never enrollment')
    return result


def check_split(manifest, objects, role):
    for old in manifest['captures']:
        if old['role'] not in {'query','enrollment'} or role not in {'query','enrollment'}:
            continue
        previous = {o['specimen_id']:o['sku'] for o in old['objects']}
        for obj in objects:
            if obj['specimen_id'] in previous:
                if previous[obj['specimen_id']] != obj['sku']:
                    raise ValueError('A specimen_id cannot change SKU')
                if old['role'] != role:
                    raise ValueError('Enrollment/query specimen leakage; use different physical specimens')


def atomic_manifest(path, value):
    temporary = path.with_suffix('.json.tmp')
    with temporary.open('x') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush(); os.fsync(stream.fileno())
    os.replace(temporary, path)


def collect(output, objects, role, layout, object_count, captures=1, notes='',
            input_fn=input, camera_factory=None, guard=camera_session):
    if not 1 <= captures <= 50:
        raise ValueError('captures must be 1..50')
    output = Path(output).resolve()
    if output == ROOT or output.is_relative_to(ROOT/'learned_samples') or output.is_relative_to(ROOT/'images'):
        raise ValueError('Use a separate dataset directory, outside learned_samples and images')
    catalog = json.loads(CACHE_PATH.read_text())
    products = validate_snapshot(catalog['snapshot'])
    labels = validate_case(objects, role, layout, object_count, products)
    config = load_config(CONFIG_PATH)
    if config is None:
        raise ValueError('Valid current ROI required; collection will not silently fall back')
    roi_hash = digest(CONFIG_PATH)
    with guard(collector=True):
        manifest_path = output/'manifest.json'
        manifest = (json.loads(manifest_path.read_text()) if manifest_path.exists() else
                    dict(version=1, purpose='labelled_collection_only', captures=[]))
        if manifest.get('version') != 1 or manifest.get('purpose') != 'labelled_collection_only':
            raise ValueError('Not a supported collection manifest')
        if any(row['roi_sha256'] != roi_hash for row in manifest['captures']):
            raise ValueError('ROI changed; start a separate dataset')
        check_split(manifest, labels, role)
        # No camera import/open until main/process/lock checks have succeeded.
        if camera_factory is None:
            from camera_service import CameraService
            camera_factory = CameraService
        output.mkdir(parents=True, exist_ok=True)
        camera = camera_factory()
        saved = []
        try:
            input_fn(f'Xac nhan bo tri {layout}, {object_count} vat, role={role}. '
                     'Anh chi luu dataset, KHONG tu hoc/tao don. Nhan Enter khi san sang: ')
            camera.start()
            time.sleep(2)
            for index in range(captures):
                instruction=('giu mat can trong, KHONG doi camera/ROI' if role=='background' else
                             'doi huong/vi tri vat, rut tay khoi can')
                input_fn(f'Anh {index+1}/{captures}: {instruction}; Enter de chup: ')
                if digest(CONFIG_PATH) != roi_hash:
                    raise ValueError('ROI changed during collection; stopped')
                frame = camera.capture_full_frame()
                rgb = apply_roi(frame, config)
                encoded=io.BytesIO();rgb.save(encoded,format='JPEG');content=encoded.getvalue()
                image_hash=hashlib.sha256(content).hexdigest()
                if role in {'enrollment','query'} and any(row['sha256']==image_hash and
                        row['role'] in {'enrollment','query'} and row['role']!=role for row in manifest['captures']):
                    raise ValueError('Exact image leakage across enrollment/query; capture a different specimen/view')
                identifier = uuid4().hex
                image = output/f'{identifier}.jpg'
                with image.open('xb') as stream:
                    stream.write(content)
                    stream.flush(); os.fsync(stream.fileno())
                record = dict(capture_id=identifier, image=image.name, sha256=digest(image),
                    captured_at=datetime.now(timezone.utc).isoformat(), role=role,
                    objects=labels, object_count=object_count, layout=layout, notes=notes,
                    label_source='operator_declared', empty_scene_confirmed=(role=='background'),
                    roi_sha256=roi_hash, roi_config=config, output_size=list(rgb.size),
                    sensor_mode=[1640,1232,10], catalog_revision=catalog['snapshot']['revision'],
                    automatically_enrolled=False)
                duplicates=[row['capture_id'] for row in manifest['captures'] if row['sha256']==image_hash]
                if duplicates:record['duplicate_of']=duplicates[0]
                with image.with_suffix('.json').open('x') as stream:
                    json.dump(record, stream, ensure_ascii=False, indent=2)
                    stream.flush(); os.fsync(stream.fileno())
                manifest['captures'].append(record)
                atomic_manifest(manifest_path, manifest)
                saved.append(record)
                print(f'SAVED {image} role={role} (not Product Memory enrollment)', flush=True)
        finally:
            camera.close()
    return saved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--object', action='append', default=[], help='Repeat SKU:specimen_id for each physical object')
    parser.add_argument('--object-count', type=int)
    parser.add_argument('--role', choices=('enrollment','query','background'))
    parser.add_argument('--layout', choices=LAYOUTS)
    parser.add_argument('--captures', type=int, default=1)
    parser.add_argument('--notes', default='')
    args = parser.parse_args()
    try:
        role = args.role or input('Vai tro enrollment/query/background: ').strip()
        count = args.object_count if args.object_count is not None else int(input('So vat the (0 neu nen trong): '))
        objects = args.object
        if not objects and count:
            objects = [input(f'Vat {i+1}: SKU:specimen_id: ').strip() for i in range(count)]
        layout = args.layout or input('Bo tri '+ '/'.join(LAYOUTS)+': ').strip()
        collect(args.output, objects, role, layout, count, args.captures, args.notes)
    except (ValueError, OSError, CameraBusyError, EOFError) as exc:
        parser.exit(2, f'Collection stopped: {exc}\n')


if __name__ == '__main__':
    main()
