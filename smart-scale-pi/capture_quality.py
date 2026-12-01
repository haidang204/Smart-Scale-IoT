"""Current-capture checks only. No empty image, calibration or exposure gate.

The narrow truncation check needs a compact, dark neutral body, substantial
interior support and a bright local rim as well as ROI boundary contact. It
does not certify that every coloured/occluded object is fully visible.
"""
import math
import time

import numpy as np
from PIL import Image, ImageFilter

from mixture_detection import foreground_components


def _information_metrics(gray, source_mask, interior, config):
    """Exclude the entire resampling footprint, not just a mask-coloured centre.

    RGB resize uses BICUBIC (radius 2, widened when downsampling). Legacy ROI
    also uses LANCZOS (radius 3) before this resize. Erode at source resolution
    so upsampling a small crop cannot mix artificial pixels into valid samples.
    This margin is analysis-only: ROI, inference and clipping stay unchanged.
    """
    scale = max(1, source_mask.width / gray.shape[1],
                source_mask.height / gray.shape[0])
    legacy = config is None or config.get('mode') == 'polygon_letterbox'
    radius = math.ceil(2 * scale) + (3 if legacy else 0)
    # Binary erosion via a summed-area table avoids a large, quadratic
    # MinFilter on every capture. Out-of-image pixels are invalid as well.
    invalid = np.pad(np.asarray(source_mask) <= 128, radius, constant_values=True)
    integral = np.pad(invalid, ((1, 0), (1, 0))).cumsum(0, dtype=np.int32).cumsum(1, dtype=np.int32)
    width = 2 * radius + 1
    invalid_count = (integral[width:, width:] - integral[:-width, width:]
                     - integral[width:, :-width] + integral[:-width, :-width])
    safe = Image.fromarray((invalid_count == 0).astype('uint8') * 255)
    support = interior & (np.asarray(safe.resize(
        (gray.shape[1], gray.shape[0]), Image.Resampling.NEAREST)) > 128)
    pairs_x = support[:, :-1] & support[:, 1:]
    pairs_y = support[:-1, :] & support[1:, :]
    metrics = dict(valid_pixels=int((np.asarray(source_mask) > 128).sum()),
                   analysis_pixels=int(support.sum()),
                   gradient_pairs_x=int(pairs_x.sum()),
                   gradient_pairs_y=int(pairs_y.sum()))
    if not support.any() or not pairs_x.any() or not pairs_y.any():
        return dict(metrics, std=None, gradient_p99_x=None, gradient_p99_y=None)
    return dict(metrics, std=float(gray[support].std()),
                gradient_p99_x=float(np.percentile(abs(np.diff(gray, axis=1))[pairs_x], 99)),
                gradient_p99_y=float(np.percentile(abs(np.diff(gray, axis=0))[pairs_y], 99)))


def inspect_capture(path, rgb, config=None):
    started=time.perf_counter()
    result=dict(version='capture_quality_v1',usable=False,status='INVALID_IMAGE',
                reason='CAPTURE_INVALID',clipping_evidence=[])
    def finish(**fields):
        result.update(fields,analysis_ms=(time.perf_counter()-started)*1000)
        return result
    try:
        with Image.open(path) as jpeg:
            jpeg.load()
            if jpeg.format!='JPEG' or jpeg.size!=rgb.size or min(jpeg.size)<48:
                return finish()
        a=np.asarray(rgb.convert('RGB').resize((160,120)),dtype=float)
        gray=a.mean(axis=2)
        # Geometry is the existing camera ROI, never a reference photograph.
        from roi import content_mask
        source_mask=content_mask(config, rgb.size)
        valid=np.asarray(source_mask
                         .resize((160,120),Image.Resampling.NEAREST))>128
        # Two analysis pixels account for polygon/JPEG resampling at 1/4 size.
        # Contact still needs the compact body, local contrast and interior tests.
        interior=np.asarray(Image.fromarray(valid.astype('uint8')*255).filter(ImageFilter.MinFilter(5)))>0
        interior[:2,:]=False;interior[-2:,:]=False;interior[:,:2]=False;interior[:,-2:]=False
        metrics=_information_metrics(gray,source_mask,interior,config)
        result['information_metrics']=metrics
        if metrics['std'] is None:
            return finish(reason='INSUFFICIENT_VALID_ROI')
        if metrics['std']<1 or max(metrics['gradient_p99_x'],metrics['gradient_p99_y'])<.5:
            return finish(reason='IMAGE_UNINFORMATIVE')
        edge=valid & ~interior
        hsv=np.asarray(Image.fromarray(a.astype('uint8')).convert('HSV'),dtype=float)/255
        dark=valid & (hsv[:,:,2]<.45) & (hsv[:,:,1]<.35)
        for region in foreground_components(dark,24,include_pixels=True):
            mask=np.zeros(valid.shape,bool)
            yy,xx=zip(*region.pop('pixels'));mask[yy,xx]=True
            x1,y1,x2,y2=region['bbox'];area=region['area']
            contact=int((mask & edge).sum())
            expanded=np.asarray(Image.fromarray(mask.astype('uint8')*255).filter(ImageFilter.MaxFilter(7)))>0
            rim=expanded & ~mask & valid
            contrast=float(np.median(gray[rim])-np.median(gray[mask])) if rim.any() else 0
            density=area/((x2-x1)*(y2-y1))
            substantial=(.01<=area/max(1,valid.sum())<=.2 and min(x2-x1,y2-y1)>=8 and density>=.4)
            if contact>=4 and substantial and (mask & interior).sum()>=area*.75 and contrast>=50:
                result['clipping_evidence'].append(dict(bbox=[
                    region['bbox'][0]*rgb.width/160,region['bbox'][1]*rgb.height/120,
                    region['bbox'][2]*rgb.width/160,region['bbox'][3]*rgb.height/120],
                    area=area,boundary_pixels=contact,local_contrast=contrast,density=density))
        if result['clipping_evidence']:
            return finish(status='POSSIBLE_CLIPPING',reason='COMPACT_BODY_TRUNCATED_AT_ROI')
        return finish(usable=True,status='VALID',reason='CURRENT_CAPTURE_VALID')
    except (OSError,ValueError,TypeError):
        return finish()
