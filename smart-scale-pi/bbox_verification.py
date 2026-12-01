"""Pixel evidence for weak detections; no class-specific rules or embedding changes.

Background consistency is calibrated evidence, never a guarantee of scene purity.
The caller keeps every original detection and decides whether Memory can resolve
the remaining conflict. Production defaults to shadow evaluation.
"""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

from recognition_policy import confidence_band
from roi import CONFIG_PATH

VERSION = 'weak_bbox_reference_v1'


def image_digest(image):
    return hashlib.sha256(image.convert('RGB').tobytes()).hexdigest()


class BackgroundVerifier:
    def __init__(self, background=None, valid_mask=None, provenance='unavailable', usable=False, valid_until=None,
                 empty_frames=None):
        self.background = background.convert('RGB') if background is not None else None
        self.valid_mask = valid_mask
        self.provenance, self.usable = provenance, usable
        self.valid_until = valid_until
        self.empty_frames = list(empty_frames or [])

    @classmethod
    def from_record(cls, path, now=None, *, include_empty_burst=False):
        """Only fresh operator-declared empty frames with matching ROI are live inputs."""
        try:
            path = Path(path)
            record = json.loads(path.read_text())
            name = record['image']
            if (Path(name).name != name or record.get('role') != 'background' or
                    record.get('objects') != [] or record.get('object_count') != 0 or
                    record.get('empty_scene_confirmed') is not True or
                    record.get('label_source') != 'operator_declared' or
                    record.get('sensor_mode') != [1640,1232,10] or
                    record.get('roi_sha256') != hashlib.sha256(CONFIG_PATH.read_bytes()).hexdigest()):
                raise ValueError('Invalid empty-frame provenance/ROI')
            age = ((now or datetime.now(timezone.utc)) - datetime.fromisoformat(record['captured_at'])).total_seconds()
            if not 0 <= age <= 86400:
                raise ValueError('Stale background; collect a new empty frame')
            image_path = path.parent/name
            if hashlib.sha256(image_path.read_bytes()).hexdigest() != record['sha256']:
                raise ValueError('Background hash mismatch')
            with Image.open(image_path) as source:
                image = source.convert('RGB')
            if list(image.size) != record['output_size'] or image.size != (640,480):
                raise ValueError('Background size mismatch')
            from datetime import timedelta
            reference=cls(image, provenance='operator_empty_frame', usable=True,
                          valid_until=datetime.fromisoformat(record['captured_at'])+timedelta(days=1))
            if include_empty_burst:
                # Only independently verified operator-declared empty captures;
                # queries never update this background envelope.
                reference.empty_frames=[image]
                try:
                    manifest=json.loads((path.parent/'manifest.json').read_text())
                    seen={record['capture_id']}
                    for entry in manifest['captures']:
                        identifier=entry.get('capture_id','')
                        if (identifier in seen or len(identifier)!=32 or
                                any(c not in '0123456789abcdef' for c in identifier)):continue
                        seen.add(identifier)
                        other_path=path.parent/(identifier+'.json')
                        other_record=json.loads(other_path.read_text())
                        if abs((datetime.fromisoformat(other_record['captured_at'])-
                                datetime.fromisoformat(record['captured_at'])).total_seconds())>60:continue
                        other=cls.from_record(other_path,now)
                        if other.usable:
                            reference.empty_frames.append(other.background)
                            reference.valid_until=min(reference.valid_until,other.valid_until)
                        if len(reference.empty_frames)==3:break
                except (OSError,ValueError,TypeError,KeyError):pass
            return reference
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            return cls()

    def verify(self, rgb, detections, strong_threshold=.65):
        if not isinstance(rgb,Image.Image):
            return dict(version=VERSION,provenance=self.provenance,usable=False,rows=[],
                        reason='RGB_UNAVAILABLE')
        width, height = rgb.size
        rows = []
        common = dict(version=VERSION, image_digest=image_digest(rgb), size=list(rgb.size),
                      provenance=self.provenance, rows=rows, usable=False)
        delta = valid = None
        fresh = self.valid_until is None or datetime.now(timezone.utc) <= self.valid_until
        if self.usable and fresh and self.background is not None and self.background.size == rgb.size:
            current = np.asarray(rgb.convert('RGB'), dtype=np.float32)
            reference = np.asarray(self.background, dtype=np.float32)
            valid = np.ones((height,width),bool) if self.valid_mask is None else np.asarray(self.valid_mask,dtype=bool)
            if valid.shape == (height,width) and int(valid.sum()) >= 100:
                calibration=valid.copy()
                for detection in detections:
                    try:
                        box=np.asarray(detection['bbox'],dtype=float)
                        if len(box)!=4 or not np.isfinite(box).all():continue
                        a,b=np.maximum(0,np.floor(box[:2])).astype(int)
                        c,d=np.minimum([width,height],np.ceil(box[2:])).astype(int)
                        if c>a and d>b:calibration[b:d,a:c]=False
                    except (ValueError, TypeError, KeyError, OverflowError):
                        continue
                # Robust global illumination correction, bounded and measured only
                # outside detection hypotheses. Several real products must not
                # count as a changed camera/background by occupying the scene.
                common['calibration_pixels']=int(calibration.sum())
                if calibration.sum()>=max(100,valid.sum()*.10):
                    offset = np.median((current-reference)[calibration],axis=0)
                    delta = np.max(np.abs(current-reference-offset),axis=2)
                    stable = float((delta[calibration] <= 24).mean())
                    common.update(illumination_offset=offset.tolist(), stable_fraction=stable,
                                  usable=bool(np.max(np.abs(offset)) <= 20 and stable >= .90))
        for index, detection in enumerate(detections):
            row = dict(index=index, band=confidence_band(detection.get('confidence',0),strong_threshold),
                       background_consistent=False, reason='UNVERIFIED_BACKGROUND')
            try:
                box = np.asarray(detection['bbox'],dtype=float)
                if (len(box)!=4 or not np.isfinite(box).all() or
                        not 0 <= box[0] < box[2] <= width or not 0 <= box[1] < box[3] <= height):
                    raise ValueError('Invalid geometry')
                x1,y1=np.floor(box[:2]).astype(int);x2,y2=np.ceil(box[2:]).astype(int)
                row.update(bbox=box.tolist(), area_fraction=float((box[2]-box[0])*(box[3]-box[1])/(width*height)),
                    near_edge=bool(box[0]<width*.02 or box[1]<height*.02 or
                                   box[2]>width*.98 or box[3]>height*.98))
                if common['usable'] and valid[y1:y2,x1:x2].all():
                    patch=delta[y1:y2,x1:x2]
                    changed=patch>24
                    # A coherent changed patch is evidence of a possible object,
                    # even if small or at an edge; never dismiss by location alone.
                    # A lower residual floor vetoes even pale low-contrast objects.
                    # This only makes background certification stricter; it never
                    # lowers a detection or embedding acceptance threshold.
                    coherent=np.asarray(Image.fromarray((patch>6).astype(np.uint8)*255)
                                        .filter(ImageFilter.MinFilter(3)))>0
                    fraction=float(changed.mean())
                    row.update(foreground_fraction=fraction, coherent_foreground=bool(coherent.any()),
                               pixel_p95=float(np.percentile(patch,95)))
                    consistent=(fraction<=.01 and not coherent.any() and np.percentile(patch,95)<=12)
                    row.update(background_consistent=bool(consistent),
                        reason='REFERENCE_BACKGROUND_CONSISTENT' if consistent else 'FOREGROUND_OR_UNKNOWN_REGION')
            except (ValueError, TypeError, KeyError, OverflowError):
                row['reason']='INVALID_DETECTION_GEOMETRY'
            rows.append(row)
        return common
