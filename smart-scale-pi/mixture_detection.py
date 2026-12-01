"""Experimental foreground/local-evidence check. No YOLO detections are required.

Regions are observations, never instances. A pooled embedding cannot establish
that a crop is pure; agreement at two scales is only a conservative heuristic.
Keep disabled until the store's labelled mixture set has been evaluated.
"""

import json
import logging
import math
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from backend_service import _setting
from embedding_service import normalize_embedding


ROOT = Path(__file__).resolve().parent


def foreground_components(mask, minimum, *, include_pixels=False):
    """Small 4-connected regions on a 160x120 mask; no extra CV dependency."""
    seen=np.zeros(mask.shape,bool);regions=[]
    height,width=mask.shape
    for y,x in zip(*np.nonzero(mask)):
        if seen[y,x]:continue
        stack=[(int(y),int(x))];seen[y,x]=True;pixels=[]
        while stack:
            a,b=stack.pop();pixels.append((a,b))
            for c,d in ((a-1,b),(a+1,b),(a,b-1),(a,b+1)):
                if 0<=c<height and 0<=d<width and mask[c,d] and not seen[c,d]:
                    seen[c,d]=True;stack.append((c,d))
        if len(pixels)>=minimum:
            ys,xs=zip(*pixels)
            region=dict(area=len(pixels),bbox=[min(xs),min(ys),max(xs)+1,max(ys)+1])
            if include_pixels:region['pixels']=pixels
            regions.append(region)
    return sorted(regions,key=lambda r:r['area'],reverse=True)


class ForegroundCoverageVerifier:
    """Opt-in veto, not SKU recognition: coverage plus local appearance consistency.

    A detector may call an OOV object the dominant class. Covered pixels are
    therefore reported separately from pixels with consistent local evidence.
    Similar colours are not proof of identical SKU; calibration remains local.
    """
    VERSION='foreground_coverage_v1'

    def __init__(self, reference):
        self.reference=reference

    @classmethod
    def from_environment(cls):
        if not any(_setting(key).lower() in {'true','1','yes','on'} for key in
            ('PRODUCT_MEMORY_COVERAGE_ENABLED','PRODUCT_MEMORY_CONFLICT_PREVIEW_ENABLED',
             'PRODUCT_MEMORY_HOMOGENEITY_ENABLED','PRODUCT_MEMORY_PRIORITY_PREVIEW_ENABLED',
             'PRODUCT_MEMORY_FUSION_70_ENABLED')):return None
        from bbox_verification import BackgroundVerifier
        if _setting('PRODUCT_MEMORY_FUSION_70_ENABLED').lower() in {'1','true','yes','on'}:
            boundary_background=_setting('PRODUCT_MEMORY_BOUNDARY_BACKGROUND_ENABLED').lower() in {'1','true','yes','on'}
            return ForegroundVerificationV2(BackgroundVerifier.from_record(_setting('PRODUCT_MEMORY_COVERAGE_BACKGROUND'),
                include_empty_burst=boundary_background),ForegroundV2Policy(shadow_quantization_tolerance=1/255,
                image_calibration=True,boundary_background=boundary_background))
        implementation=ForegroundVerificationV2 if _setting('PRODUCT_MEMORY_FOREGROUND_METHOD')=='v2' else cls
        return implementation(BackgroundVerifier.from_record(_setting('PRODUCT_MEMORY_COVERAGE_BACKGROUND')))

    def analyze(self, rgb, detections, *, return_mask=False):
        from datetime import datetime,timezone
        from roi import load_config,apply_roi
        from recognition_policy import detection_geometry,competing_region_evidence
        start=time.perf_counter()
        result=dict(version=self.VERSION,usable=False,status='uncertain',reason='COVERAGE_CALIBRATION_REQUIRED',
                    memory_scene_eligible=False,components=[],enabled=True)
        mask=None
        def stop(**fields):
            result.update(fields)
            return result
        try:
            ref=self.reference
            if (not ref.usable or ref.background is None or not isinstance(rgb,Image.Image) or
                    ref.background.size!=rgb.size or rgb.size!=(640,480) or ref.valid_until is not None and
                    datetime.now(timezone.utc)>ref.valid_until):return result
            config=load_config()
            if config is None:return result
            size=(160,120)
            a=np.asarray(rgb.convert('RGB').resize(size,Image.Resampling.BILINEAR),dtype=np.float32)
            b=np.asarray(ref.background.resize(size,Image.Resampling.BILINEAR),dtype=np.float32)
            valid=np.asarray(apply_roi(Image.new('RGB',(640,480),'black'),config)
                             .resize(size,Image.Resampling.NEAREST))[:,:,0]<128
            offset=np.median((a-b)[valid],axis=0)
            if float(np.max(np.abs(offset)))>25:
                return stop(reason='COVERAGE_LIGHTING_DRIFT',offset=offset.tolist())
            delta=np.max(np.abs(a-b-offset),axis=2)
            high=np.asarray(Image.fromarray(((delta>24)&valid).astype(np.uint8)*255)
                            .filter(ImageFilter.MedianFilter(3)))>0
            low=np.asarray(Image.fromarray(((delta>12)&valid).astype(np.uint8)*255)
                           .filter(ImageFilter.MinFilter(3)))>0
            mask=(high|low)&valid
            fraction=float(mask.sum()/max(1,valid.sum()))
            result.update(usable=True,foreground_fraction=fraction,offset=offset.tolist())
            if fraction<.005 or fraction>.65:
                return stop(reason='FOREGROUND_EMPTY_OR_SCENE_CHANGED')
            chroma=a/np.maximum(a.sum(axis=2,keepdims=True),1)
            background_chroma=b/np.maximum(b.sum(axis=2,keepdims=True),1)
            # Keep low-contrast residuals in mask. Core is only used to test
            # appearance/topology, never to silently drop unexplained pixels.
            core=mask & ((np.linalg.norm(chroma-background_chroma,axis=2)>.06) |
                         (a.sum(axis=2)<b.sum(axis=2)*.60))
            components=foreground_components(core,max(8,round(valid.sum()*.002)))
            result['components']=[{**c,'bbox':[v*4 for v in c['bbox']]} for c in components]
            eroded=np.asarray(Image.fromarray(valid.astype(np.uint8)*255).filter(ImageFilter.MinFilter(3)))>0
            boundary=bool((mask & (valid & ~eroded)).any() or mask[0].any() or mask[-1].any())
            geometry=detection_geometry(detections)
            hypotheses=competing_region_evidence(geometry,None)['region_hypotheses']
            values=chroma[core]
            if len(values)<8:return stop(reason='LOW_CONTRAST_FOREGROUND_UNVERIFIED')
            spread=float(np.percentile(np.linalg.norm(values-np.median(values,axis=0),axis=1),90))
            raw_covered=np.zeros(mask.shape,bool);explained=np.zeros_like(raw_covered)
            boxes=[]
            for box in geometry['boxes']:
                x1,y1,x2,y2=np.array(box['bbox'])/4
                x1,y1=max(0,int(x1)),max(0,int(y1));x2,y2=min(160,math.ceil(x2)),min(120,math.ceil(y2))
                patch=np.zeros(mask.shape,bool);patch[y1:y2,x1:x2]=True
                raw_covered|=patch
                if box['confidence']>=.65 and (patch&core).sum()>=8:boxes.append((box,patch&core))
            appearance_rows=[];ambiguous_reference=False
            if boxes:
                primary=max(boxes,key=lambda item:item[0]['confidence'])[1]
                proto=chroma[primary]
                neutral=np.linalg.norm(chroma-background_chroma,axis=2)<=.06
                coloured=bool(np.linalg.norm(np.median(proto,axis=0)-np.median(background_chroma[primary],axis=0))>.10)
                if coloured and (primary&~neutral).sum()>=8:proto=chroma[primary&~neutral]
                proto_spread=float(np.percentile(np.linalg.norm(proto-np.median(proto,axis=0),axis=1),90))
                result['primary_chromatic_spread_p90']=proto_spread
                # Broad within-object colour variation is allowed for detector
                # appearance reference; Memory conflict uses the stricter .16
                # whole-foreground gate below. Neither certifies SKU identity.
                ambiguous_reference=proto_spread>.30
                # Quantized chromaticity with one-bin tolerance, ignoring tiny
                # specular/noise modes. No class-to-colour/SKU mapping is used.
                bins=np.minimum((chroma[:,:,:2]*12).astype(int),11)
                hist=np.zeros((12,12),np.float32)
                np.add.at(hist,(bins[:,:,0][primary],bins[:,:,1][primary]),1)
                active=hist>=max(2,hist.sum()*.02)
                active=np.asarray(Image.fromarray(active.astype(np.uint8)*255).filter(ImageFilter.MaxFilter(3)))>0
                consistent=active[bins[:,:,0],bins[:,:,1]]
                for box,patch in boxes:
                    ratio=float((patch&consistent).sum()/max(1,patch.sum()))
                    local=chroma[patch&~neutral] if coloured and (patch&~neutral).sum()>=8 else chroma[patch]
                    distance=float(np.linalg.norm(np.median(local,axis=0)-np.median(proto,axis=0)))
                    appearance_rows.append(dict(label=box['label'],bbox=box['bbox'],consistency=ratio,median_chroma_distance=distance))
                    if distance<=.10 and not ambiguous_reference:explained|=patch&consistent
            # A bounded neutral halo next to explained core may be a shadow.
            # It supplies no SKU evidence; detached/bright unknown regions stay
            # unexplained, even when their chroma resembles the white decal.
            halo=np.asarray(Image.fromarray(explained.astype(np.uint8)*255)
                            .filter(ImageFilter.MaxFilter(11)))>0
            shadow=mask & (np.linalg.norm(chroma-background_chroma,axis=2)<=.06) & halo
            explained|=shadow
            count=max(1,int(mask.sum()))
            raw_fraction=float((mask&raw_covered).sum()/count)
            explained_fraction=float((mask&explained).sum()/count)
            # Do not let a compact coloured core erase an unexplained pale
            # object or shadow outside it. Conflict preview needs the same
            # conservative residual check, independent of YOLO box coverage.
            core_halo=np.asarray(Image.fromarray(core.astype(np.uint8)*255)
                                .filter(ImageFilter.MaxFilter(11)))>0
            associated=core | ((np.linalg.norm(chroma-background_chroma,axis=2)<=.06) & core_halo)
            associated_fraction=float((mask&associated).sum()/count)
            single=bool(associated_fraction>=.95 and len(components)==1 and hypotheses<=1 and not boundary and spread<=.16 and
                        not geometry['invalid_count'] and not geometry['hard_mixed'])
            verified=bool(explained_fraction>=.95 and not boundary and not ambiguous_reference and
                          (hypotheses>1 or spread<=.16))
            result.update(status='verified' if verified else 'uncertain',
                reason='FOREGROUND_COVERED_CONSISTENT_APPEARANCE' if verified else
                       'FOREGROUND_AT_BOUNDARY' if boundary else 'UNEXPLAINED_FOREGROUND_OR_APPEARANCE',
                component_count=len(components),region_hypotheses=hypotheses,boundary=boundary,
                chromatic_spread_p90=spread,raw_box_coverage=raw_fraction,
                associated_foreground_fraction=associated_fraction,
                explained_fraction=explained_fraction,unexplained_fraction=1-explained_fraction,
                core_fraction=float(core.sum()/max(1,mask.sum())),shadow_candidate_fraction=float(shadow.sum()/count),
                appearance_regions=appearance_rows,reference_appearance_ambiguous=ambiguous_reference,
                memory_scene_eligible=single)
            return result
        except Exception as exc:
            return stop(usable=False,reason='COVERAGE_ERROR',error=type(exc).__name__)
        finally:
            result['analysis_ms']=(time.perf_counter()-start)*1000
            if return_mask and mask is not None:result['mask']=mask


def _mask_filter(mask, filter_type, size):
    return np.asarray(Image.fromarray(mask.astype(np.uint8)*255).filter(filter_type(size)))>0


def _lab(rgb):
    """sRGB D65 -> CIELAB for appearance diagnostics, no additional dependency."""
    srgb=np.asarray(rgb,dtype=np.float32)/255
    linear=np.where(srgb<=.04045,srgb/12.92,((srgb+.055)/1.055)**2.4)
    xyz=linear@np.array([[.4124564,.2126729,.0193339],
                         [.3575761,.7151522,.1191920],
                         [.1804375,.0721750,.9503041]],dtype=np.float32)
    xyz/=np.array([.95047,1,1.08883],dtype=np.float32)
    f=np.where(xyz>(6/29)**3,np.cbrt(xyz),xyz/(3*(6/29)**2)+4/29)
    return np.stack((116*f[...,1]-16,500*(f[...,0]-f[...,1]),200*(f[...,1]-f[...,2])),axis=-1)


@dataclass(frozen=True)
class ForegroundV2Policy:
    shadow_chroma: float = 12
    shadow_saturation: float = .10
    shadow_gradient: float = .05
    shadow_quantization_tolerance: float = 0
    image_calibration: bool = False
    boundary_background: bool = False


def boundary_background_evidence(a,b,valid,foreground,geometry,reference,minimum):
    """Certify a narrow photometric nuisance hypothesis, never an outside-ROI exemption.

    The bright tray surface is estimated from empty captures, not from query
    objects. Every independent test must pass. Unknown, attached, on-tray,
    detector-supported or newly contoured regions remain foreground.
    """
    removed=np.zeros_like(foreground);rows=[]
    frames=getattr(reference,'empty_frames',[])
    if len(frames)<3:return removed,rows,None
    key=(valid.tobytes(),tuple(id(frame) for frame in frames[:3]))
    profile=getattr(reference,'_boundary_background_profile',None)
    if profile is None or profile['key']!=key:
        burst=np.stack([np.asarray(i.resize((160,120),Image.Resampling.BILINEAR),dtype=float) for i in frames[:3]])
        background=np.median(burst,axis=0)
        hsv=np.asarray(Image.fromarray(background.astype('uint8')).convert('HSV'),dtype=float)/255
        bright=(hsv[...,1]<.35)&(hsv[...,2]>=.8*float(np.median(hsv[...,2][valid])))&valid
        surfaces=foreground_components(bright,minimum,include_pixels=True)
        if not surfaces or surfaces[0]['area']<.30*int(valid.sum()):return removed,rows,None
        surface=np.zeros_like(valid);y,x=np.array(surfaces[0]['pixels']).T;surface[y,x]=True
        profile=dict(key=key,background=background,temporal=np.max(np.ptp(burst,axis=0),axis=2),
                     surface=surface,halo=_mask_filter(surface,ImageFilter.MaxFilter,3))
        reference._boundary_background_profile=profile
    background=profile['background'];surface=profile['surface'];surface_halo=profile['halo']
    edge=valid&~_mask_filter(valid,ImageFilter.MinFilter,3)
    edge[0]|=valid[0];edge[-1]|=valid[-1]
    inside=valid&~edge
    gradient_a=np.hypot(*np.gradient(a.mean(axis=2)))
    gradient_b=np.hypot(*np.gradient(b.mean(axis=2)))
    alpha=np.sum(a*b,axis=2)/np.maximum(np.sum(b*b,axis=2),1)
    chroma=np.sqrt(np.mean((a-alpha[...,None]*b)**2,axis=2))
    regions=foreground_components(foreground,1,include_pixels=True)
    for c in regions:
        yy,xx=np.array(c['pixels']).T
        if not edge[yy,xx].any():continue
        mask=np.zeros_like(valid);mask[yy,xx]=True
        other=foreground&~mask
        other_regions=[r for r in regions if r is not c and r['area']>=minimum]
        if not other_regions:continue
        if c['area']>.005*int(valid.sum()) or c['area']>.10*max(r['area'] for r in other_regions):
            rows.append(dict(bbox=[v*4 for v in c['bbox']],area=c['area'],eligible=False,
                reason='SIGNIFICANT_REGION_KEEP_FOREGROUND'))
            continue
        oy,ox=np.nonzero(other)
        distance=float(np.sqrt(np.min((yy[:,None]-oy)**2+(xx[:,None]-ox)**2)))
        support=any(((xx>=box['bbox'][0]/4)&(xx<box['bbox'][2]/4)&
                     (yy>=box['bbox'][1]/4)&(yy<box['bbox'][3]/4)).any() for box in geometry['boxes'])
        context=_mask_filter(mask,ImageFilter.MaxFilter,3)&inside
        introduced_edges=(gradient_a>gradient_b+12)&context
        new_contour=bool(foreground_components(introduced_edges,8))
        roi_fraction=c['area']/max(1,int(valid.sum()))
        body_fraction=c['area']/max(r['area'] for r in other_regions)
        alpha_p10=float(np.percentile(alpha[yy,xx],10))
        chroma_p90=float(np.percentile(chroma[yy,xx],90))
        temporal_p95=float(np.percentile(profile['temporal'][yy,xx],95))
        background_p90=float(np.percentile(np.max(background[yy,xx],axis=1),90))
        eligible=bool(roi_fraction<=.005 and body_fraction<=.10 and distance>4 and
            not support and not surface_halo[yy,xx].any() and temporal_p95<=12 and
            background_p90<80 and alpha_p10>=1.25 and chroma_p90<=12 and not new_contour)
        rows.append(dict(bbox=[v*4 for v in c['bbox']],area=c['area'],roi_fraction=roi_fraction,
            body_fraction=body_fraction,distance_rgb=distance*4,detector_support=bool(support),
            surface_overlap=bool(surface_halo[yy,xx].any()),temporal_p95=temporal_p95,
            background_p90=background_p90,alpha_p10=alpha_p10,chroma_p90=chroma_p90,
            new_contour=new_contour,eligible=eligible,
            reason='STABLE_OFF_SURFACE_PHOTOMETRIC_BRIGHTENING' if eligible else 'UNVERIFIED_KEEP_FOREGROUND'))
        if eligible:removed[yy,xx]=True
    return removed,rows,surface


class ForegroundVerificationV2(ForegroundCoverageVerifier):
    """Experimental photometric shadow hypotheses; unknown neutral objects remain guarded.

    A darker, colour-preserving, smooth region connected to an object may be a
    cast shadow. Dark pixels, bright residuals, sharp neutral edges and detached
    regions are retained. Neither a mask nor this shadow test proves SKU purity.
    """
    VERSION='foreground_coverage_v2'

    def __init__(self, reference, policy=None):
        super().__init__(reference)
        self.policy=policy or ForegroundV2Policy()

    def analyze(self, rgb, detections, *, return_mask=False):
        from datetime import datetime, timezone
        from roi import load_config,apply_roi
        from recognition_policy import detection_geometry,competing_region_evidence
        start=time.perf_counter()
        cpu_started=time.thread_time()
        stage_started=start
        stages={}
        result=dict(version=self.VERSION,enabled=True,usable=False,status='uncertain',
            reason='COVERAGE_CALIBRATION_REQUIRED',memory_scene_eligible=False,components=[])
        try:
            ref=self.reference
            if (not ref.usable or ref.background is None or not isinstance(rgb,Image.Image) or
                    rgb.size!=(640,480) or ref.background.size!=rgb.size or
                    ref.valid_until is not None and datetime.now(timezone.utc)>ref.valid_until):return result
            config=load_config()
            if config is None:return result
            size=(160,120)
            current=rgb.convert('RGB').resize(size,Image.Resampling.BILINEAR)
            a=np.asarray(current,dtype=np.float32)
            b=np.asarray(ref.background.resize(size,Image.Resampling.BILINEAR),dtype=np.float32)
            valid=np.asarray(apply_roi(Image.new('RGB',(640,480),'black'),config)
                             .resize(size,Image.Resampling.NEAREST))[...,0]<128
            # Robust multiplicative illumination compensation on the bright
            # majority. Large scene changes cannot silently become background.
            gain=np.median(((a+1)/(b+1))[valid],axis=0)
            result['illumination_gain']=gain.tolist()
            result['shadow_quantization_tolerance']=self.policy.shadow_quantization_tolerance
            if np.max(np.abs(gain-1))>.20:
                result['reason']='COVERAGE_LIGHTING_DRIFT';return result
            b=np.clip(b*gain,0,255)
            # Fit only a smooth low-frequency illumination field outside all
            # detector hypotheses, with robust residual trimming. This cannot
            # fit a small object's boundary or arbitrary per-pixel changes.
            geometry=detection_geometry(detections)
            if geometry['invalid_count'] or any(not 0<=b['bbox'][0]<b['bbox'][2]<=640 or
                not 0<=b['bbox'][1]<b['bbox'][3]<=480 for b in geometry['boxes']):
                result['reason']='INVALID_DETECTION_GEOMETRY';return result
            calibration=valid.copy()
            if self.policy.image_calibration and not geometry['boxes']:
                # An OOV object may have no YOLO box. Strong image residuals
                # cannot be training pixels for the illumination field. This
                # excludes them only from fitting, never from the final mask.
                initial=a-b
                offset=np.median(initial[valid],axis=0)
                changed=(np.max(np.abs(initial-offset),axis=2)>24)&valid
                calibration&=~_mask_filter(changed,ImageFilter.MaxFilter,3)
                result['image_calibration_pixels']=int(calibration.sum())
            for box in geometry['boxes']:
                x1,y1,x2,y2=np.array(box['bbox'])/4
                mx,my=max(1,(x2-x1)*.15),max(1,(y2-y1)*.15)
                calibration[max(0,math.floor(y1-my)):min(120,math.ceil(y2+my)),
                            max(0,math.floor(x1-mx)):min(160,math.ceil(x2+mx))]=False
            yy,xx=np.mgrid[-1:1:120j,-1:1:160j]
            design=np.stack((np.ones_like(xx),xx,yy,xx*yy,xx*xx,yy*yy),axis=-1)
            good=calibration & (np.min(b,axis=2)>80)
            field=np.zeros_like(a)
            if good.sum()<valid.sum()*.20:
                result['reason']='INSUFFICIENT_BACKGROUND_CALIBRATION';return result
            target=a-b
            for _ in range(3):
                coefficients=np.linalg.lstsq(design[good],target[good],rcond=None)[0]
                field=design@coefficients
                residual=np.max(np.abs(target-field),axis=2)
                scale=float(np.median(residual[good]))
                good=calibration & (residual<=max(6,3*scale))
                if good.sum()<valid.sum()*.20:
                    result['reason']='UNSTABLE_BACKGROUND_CALIBRATION';return result
            result['illumination_field_max']=float(np.abs(field[valid]).max())
            if result['illumination_field_max']>25:
                result['reason']='COVERAGE_LIGHTING_DRIFT';return result
            b=np.clip(b+field,0,255)
            stages['illumination_ms']=(time.perf_counter()-stage_started)*1000
            stage_started=time.perf_counter()
            difference=np.max(np.abs(a-b),axis=2)
            raw=(_mask_filter((difference>24)&valid,ImageFilter.MedianFilter,3) |
                 _mask_filter((difference>12)&valid,ImageFilter.MinFilter,3)) & valid
            alpha=np.sum(a*b,axis=2)/np.maximum(np.sum(b*b,axis=2),1)
            chroma_residual=np.sqrt(np.mean((a-alpha[...,None]*b)**2,axis=2))
            hsv_a=np.asarray(current.convert('HSV'),dtype=np.float32)/255
            hsv_b=np.asarray(Image.fromarray(b.astype(np.uint8)).convert('HSV'),dtype=np.float32)/255
            saturation_delta=np.abs(hsv_a[...,1]-hsv_b[...,1])
            dy,dx=np.gradient(alpha)
            # The gradient guard preserves sharp neutral object boundaries.
            # Texture residual complements chroma: a coloured dark body or a
            # grey object edge is not erased solely by an intensity ratio.
            ratio_gradient=np.hypot(dx,dy)
            possible_shadow=(raw & (alpha>=.50) & (alpha<=.98) &
                (chroma_residual<=self.policy.shadow_chroma) &
                (saturation_delta<=self.policy.shadow_saturation+self.policy.shadow_quantization_tolerance) &
                (ratio_gradient<=self.policy.shadow_gradient))
            body=raw & ~possible_shadow
            # Only candidate pixels contiguous to retained foreground can be
            # explained as shadow. A detached neutral region stays unknown.
            attached=_mask_filter(body,ImageFilter.MaxFilter,3)
            shadow=np.zeros_like(raw)
            for region in foreground_components(possible_shadow,1,include_pixels=True):
                yy,xx=np.array(region['pixels']).T
                region_mask=np.zeros_like(raw);region_mask[yy,xx]=True
                rim=_mask_filter(region_mask,ImageFilter.MaxFilter,3)&~region_mask
                enclosed=not (rim & ~raw & valid).any()
                at_edge=bool((yy==0).any() or (yy==119).any() or (xx==0).any() or (xx==159).any() or
                             (rim & ~valid).any())
                # A neutral interior enclosed by a sharp retained boundary is
                # an object hypothesis, not an empty shadow. Keep edge objects.
                if attached[yy,xx].any() and not enclosed and not at_edge:shadow[yy,xx]=True
            foreground=raw & ~shadow
            # raw was already filtered. Another median here would erase thin
            # neutral object contours and falsely certify a grey item as shadow.
            foreground &= valid
            stages['segmentation_shadow_ms']=(time.perf_counter()-stage_started)*1000
            stage_started=time.perf_counter()
            minimum=max(8,round(valid.sum()*.002))
            unfiltered=foreground.copy()
            background_mask=np.zeros_like(foreground);surface=None
            if self.policy.boundary_background:
                background_mask,background_regions,surface=boundary_background_evidence(
                    a,b,valid,foreground,geometry,ref,minimum)
                foreground=foreground&~background_mask
                result.update(background_boundary_enabled=True,background_regions=background_regions,
                    background_residual_pixels=int(background_mask.sum()),
                    observed_component_count=len(foreground_components(unfiltered,minimum)),
                    empty_reference_count=len(getattr(ref,'empty_frames',[])))
                observed_edge=valid&~_mask_filter(valid,ImageFilter.MinFilter,3)
                observed_edge[0]|=valid[0];observed_edge[-1]|=valid[-1]
                result['observed_boundary']=bool((unfiltered&observed_edge).any())
                stages['boundary_background_ms']=(time.perf_counter()-stage_started)*1000
                stage_started=time.perf_counter()
            observed_components=foreground_components(foreground,1 if self.policy.image_calibration else minimum,
                include_pixels=True)
            components=[c for c in observed_components if c['area']>=minimum]
            component_labels=np.zeros(foreground.shape,dtype=np.int32)
            for identifier,component in enumerate(components,1):
                yy,xx=np.array(component['pixels']).T
                component_labels[yy,xx]=identifier
            geometry=detection_geometry(detections)
            hypotheses=competing_region_evidence(geometry,None)['region_hypotheses']
            covered=np.zeros_like(raw)
            for box in geometry['boxes']:
                x1,y1,x2,y2=box['bbox']
                # A single analysis pixel of tolerance is for interpolation,
                # not an area threshold that removes unexplained objects.
                covered[max(0,math.floor(y1/4)-1):min(120,math.ceil(y2/4)+1),
                        max(0,math.floor(x1/4)-1):min(160,math.ceil(x2/4)+1)]=True
            count=max(1,int(foreground.sum()))
            unexplained=foreground & ~covered
            residual_regions=foreground_components(unexplained,8)
            for region in residual_regions:
                x1,y1,x2,y2=region['bbox']
                selected=unexplained[y1:y2,x1:x2]
                for name,feature in [('alpha',alpha),('chroma',chroma_residual),
                                     ('saturation',saturation_delta),('ratio_gradient',ratio_gradient)]:
                    region[name+'_percentiles']=np.percentile(feature[y1:y2,x1:x2][selected],[10,50,90]).tolist()
            # Contact shadows may have sharp edges. Record this alternative
            # explanation; do not accept it from area/colour alone. The flow
            # requires independent within-scene crop agreement to resolve it.
            attached_residual=True
            for region in residual_regions:
                x1,y1,x2,y2=region['bbox']
                selected=unexplained[y1:y2,x1:x2]
                identifiers=np.unique(component_labels[y1:y2,x1:x2][selected])
                attached_residual &= bool(len(identifiers)==1 and identifiers[0]>0 and
                    (covered & (component_labels==identifiers[0])).any() and
                    .5<=region['alpha_percentiles'][1]<=.98 and region['chroma_percentiles'][1]<=12 and
                    region['saturation_percentiles'][1]<=.10)
            fraction=float(foreground.sum()/max(1,valid.sum()))
            erosion=_mask_filter(valid,ImageFilter.MinFilter,3)
            boundary=bool((foreground & (valid&~erosion)).any() or foreground[0].any() or foreground[-1].any())
            if self.policy.image_calibration:
                # A residual touching the ROI is not necessarily an object.
                # Keep every pixel/guard; classify the provenance of the contact
                # separately instead of calling a background band or glare a
                # clipped product. No Memory score participates in this test.
                edge=valid&~erosion
                edge[0]|=valid[0];edge[-1]|=valid[-1]
                boundary_regions=[]
                interior_count=sum(not edge[tuple(np.array(c['pixels']).T)].any() for c in components)
                for c in (observed_components if boundary else []):
                    yy,xx=np.array(c['pixels']).T
                    contact=edge[yy,xx]
                    if not contact.any():continue
                    supported=[]
                    for i,box in enumerate(geometry['boxes']):
                        x1,y1,x2,y2=np.array(box['bbox'])/4
                        inside=(xx>=x1)&(xx<x2)&(yy>=y1)&(yy<y2)
                        if box['confidence']>=.70 and (inside&contact).any() and int(inside.sum())>=minimum:
                            supported.append(i)
                    # Detector-free clipping remains guarded: a single retained
                    # dark/coloured body extending to the edge is plausible
                    # truncation. Detached regions cannot be assigned to this
                    # body or erased just because the scene embedding matches.
                    plausible_body=bool(len(components)==1 and c['area']>=minimum and
                        int((~contact).sum())>=minimum and
                        (float(np.median(alpha[yy,xx]))<.50 or
                         float(np.median(chroma_residual[yy,xx]))>self.policy.shadow_chroma))
                    boundary_regions.append(dict(area=c['area'],bbox=[v*4 for v in c['bbox']],
                        boundary_pixels=int(contact.sum()),detector_support=supported,
                        body_supported=bool(supported or plausible_body),
                        alpha_median=float(np.median(alpha[yy,xx])),
                        chroma_median=float(np.median(chroma_residual[yy,xx]))))
                result.update(boundary_evidence_version='boundary_provenance_v1',
                    boundary_regions=boundary_regions,interior_component_count=int(interior_count),
                    clipping_suspected=any(c['body_supported'] for c in boundary_regions),
                    boundary_source='OBJECT_SUPPORTED' if any(c['body_supported'] for c in boundary_regions)
                        else 'UNVERIFIED_RESIDUAL' if boundary else 'NO_CONTACT')
            coverage=float((foreground&covered).sum()/count)
            weak_background_only=all(b['confidence']<.65 and int(foreground[
                max(0,int(b['bbox'][1]/4)):min(120,math.ceil(b['bbox'][3]/4)),
                max(0,int(b['bbox'][0]/4)):min(160,math.ceil(b['bbox'][2]/4))].sum())<8
                for b in geometry['boxes'])
            # Sharp/bright detached regions are vetoes, even when each is a
            # small fraction of the total product area.
            verified=bool(foreground.any() and coverage>=.95 and not residual_regions and
                          not boundary and not geometry['invalid_count'] and .005<=fraction<=.65)
            result.update(usable=True,status='verified' if verified else 'uncertain',
                reason='FOREGROUND_EXPLAINED' if verified else 'FOREGROUND_AT_BOUNDARY' if boundary else
                       'UNEXPLAINED_FOREGROUND' if foreground.any() else 'FOREGROUND_EMPTY_OR_SCENE_CHANGED',
                raw_foreground_fraction=float(raw.sum()/max(1,valid.sum())),foreground_fraction=fraction,
                shadow_fraction=float(shadow.sum()/max(1,raw.sum())),raw_box_coverage=coverage,
                explained_fraction=coverage,unexplained_fraction=1-coverage,
                unexplained_components=residual_regions,component_count=len(components),
                components=[{'area':c['area'],'bbox':[v*4 for v in c['bbox']]} for c in components],
                region_hypotheses=hypotheses,boundary=boundary,
                attached_shadow_residual_only=bool(residual_regions and attached_residual and
                    coverage>=.95 and not boundary),
                single_region_observed=bool(len(components)==1 and not boundary and .005<=fraction<=.65),
                weak_background_only=weak_background_only,
                memory_scene_eligible=bool((verified or weak_background_only) and len(components)==1 and
                                           not boundary and .005<=fraction<=.65 and hypotheses<=1 and
                                           not geometry['hard_mixed']))
            if return_mask:
                result.update(mask=foreground,raw_mask=raw,shadow_mask=shadow)
                if self.policy.boundary_background:
                    result.update(unfiltered_mask=unfiltered,background_mask=background_mask)
                    if surface is not None:result['surface_mask']=surface
            return result
        except Exception as exc:
            result.update(usable=False,reason='COVERAGE_ERROR',error=type(exc).__name__)
            return result
        finally:
            result['analysis_ms']=(time.perf_counter()-start)*1000
            result['thread_cpu_ms']=(time.thread_time()-cpu_started)*1000
            result['stage_ms']={**stages,'remaining_ms':(time.perf_counter()-stage_started)*1000}


class ObjectHomogeneityVerifier:
    """Within-scene comparison, never matching crop vectors to a scene bank.

    Regions are complete-link detector hypotheses, not a certified object count.
    Two different appearance representations are required to veto; disagreement alone
    cannot name SKUs. Same-looking crops are not proof of identical SKU either.
    """
    VERSION='object_homogeneity_v1'
    MAX_REGIONS=6

    def __init__(self, extractor):
        self.extractor=extractor

    def analyze_scene(self, rgb, detections, foreground, homogeneity):
        """Opt-in scene observation independent of detector coverage.

        A connected silhouette alone is insufficient: compare its two principal
        halves using both colour and embeddings, and retain every observed
        detector-region disagreement. This is tentative preview evidence, not
        a certificate of purity for touching or hidden objects.
        """
        from PIL import ImageOps
        from recognition_policy import detection_geometry,separate_boxes,competing_region_evidence
        started=time.perf_counter()
        result=dict(version='foreground_scene_v1',eligible=False,reason='SCENE_UNVERIFIED',
                    embedding_calls=0,preprocess='foreground_half_context_square224_v1')
        try:
            geometry=detection_geometry(detections)
            if geometry['invalid_count'] or geometry['hard_mixed']:return result
            if geometry['ambiguous_classes'] and competing_region_evidence(geometry,None)['region_hypotheses']>1:
                result['reason']='UNRESOLVED_CROSS_CLASS_REGIONS';return result
            # Complete pairwise constraint, never transitive overlap grouping.
            # Distinct observed regions remain guarded even if a shadow or
            # physical contact connects their foreground silhouettes.
            if any(separate_boxes(a['bbox'],b['bbox']) for i,a in enumerate(geometry['boxes'])
                   for b in geometry['boxes'][:i]):
                result['reason']='SPATIALLY_DISTINCT_DETECTOR_REGIONS';return result
            if not foreground.get('usable') or foreground.get('version')!='foreground_coverage_v2':return result
            mask=foreground.get('mask')
            if not isinstance(mask,np.ndarray) or mask.shape!=(120,160):return result
            if not foreground.get('single_region_observed'):
                result['reason']='INDEPENDENT_FOREGROUND_REGIONS_OR_BOUNDARY';return result
            if not homogeneity.get('usable') or homogeneity.get('reason') not in {
                    'NO_WITHIN_SCENE_DISAGREEMENT','OVERLAPPING_REGIONS_UNVERIFIED','NO_DETECTOR_REGIONS'}:
                result['reason']='DETECTOR_REGION_DISAGREEMENT_OR_UNVERIFIED';return result
            if homogeneity.get('embedding_calls',0)+2>self.MAX_REGIONS:
                result['reason']='SCENE_EMBEDDING_BUDGET';return result
            components=foreground_components(mask,8,include_pixels=True)
            if not components:return result
            # Preserve the existing coherent-component area floor; do not raise
            # it to hide unknown products. Small retained residuals remain logged.
            body=np.zeros_like(mask)
            yy,xx=np.array(components[0]['pixels']).T;body[yy,xx]=True
            # An independent detector box must actually intersect this body.
            for box in geometry['boxes']:
                x1,y1,x2,y2=box['bbox']
                if not 0<=x1<x2<=640 or not 0<=y1<y2<=480:return result
                if body[int(y1/4):math.ceil(y2/4),int(x1/4):math.ceil(x2/4)].sum()<8:
                    result['reason']='DETECTION_OUTSIDE_COHERENT_BODY';return result
            coordinates=np.stack((xx,yy),axis=1).astype(float)
            _,axes=np.linalg.eigh(np.cov(coordinates.T))
            projection=(coordinates-coordinates.mean(axis=0))@axes[:,-1]
            midpoint=np.median(projection)
            small=rgb.convert('RGB').resize((160,120),Image.Resampling.BILINEAR)
            hsv=np.asarray(small.convert('HSV'),dtype=float)/255
            vectors=[];histograms=[]
            for selected in [projection<=midpoint,projection>midpoint]:
                sy,sx=yy[selected],xx[selected]
                if len(sy)<32:return result
                values=hsv[sy,sx]
                histogram=np.histogram2d(values[:,0],values[:,1],bins=(12,4),range=((0,1),(0,1)))[0]
                histogram+=np.roll(histogram,1,axis=0)+np.roll(histogram,-1,axis=0)
                # Hue is unstable on neutral surfaces/reflections. Pool only
                # the lowest saturation bin, retaining chromatic evidence.
                histogram[:,0]=histogram[:,0].sum()/12
                padded=np.pad(histogram,((0,0),(1,1)),mode='edge')
                histogram=(2*histogram+padded[:,:-2]+padded[:,2:])/4
                histogram/=max(1,histogram.sum());histograms.append(histogram)
                x1,y1,x2,y2=int(sx.min()),int(sy.min()),int(sx.max()+1),int(sy.max()+1)
                dx,dy=max(1,round((x2-x1)*.08)),max(1,round((y2-y1)*.08))
                crop=small.crop((max(0,x1-dx),max(0,y1-dy),min(160,x2+dx),min(120,y2+dy)))
                crop=ImageOps.pad(crop,(224,224),method=Image.Resampling.BILINEAR,color='white')
                vectors.append(np.asarray(normalize_embedding(self.extractor.extract_rgb(crop))))
                result['embedding_calls']+=1
            cosine=float(vectors[0]@vectors[1])
            colour=float(np.sqrt(max(0,1-np.sqrt(histograms[0]*histograms[1]).sum())))
            result.update(cosine=cosine,histogram_distance=colour,
                          detector_overlap_hypothesis=homogeneity.get('reason')=='OVERLAPPING_REGIONS_UNVERIFIED')
            # Different semantic parts of one object need not have high cosine.
            # This is the same joint-disagreement rule used for detector crops;
            # it grants only tentative scene evidence in conjunction with the
            # separately confirmed full-scene Memory match and identity gates.
            eligible=not (cosine<.80 and colour>.45)
            result.update(eligible=eligible,reason='COHERENT_BODY_WITH_APPEARANCE_AGREEMENT' if eligible
                          else 'FOREGROUND_HALVES_UNVERIFIED')
            return result
        except Exception as exc:
            result.update(reason='SCENE_VERIFICATION_ERROR',error=type(exc).__name__);return result
        finally:result['analysis_ms']=(time.perf_counter()-started)*1000

    def analyze(self, rgb, detections, foreground=None, *, background_free=False):
        from recognition_policy import detection_geometry,competing_region_evidence,box_overlap
        from PIL import ImageOps
        started=time.perf_counter()
        result=dict(version=self.VERSION,usable=False,status='uncertain',reason='HOMOGENEITY_UNVERIFIED',
                    regions=[],pairs=[],embedding_calls=0,preprocess='scene_crop_context08_square224_v1')
        try:
            geometry=detection_geometry(detections)
            if geometry['invalid_count'] or not isinstance(rgb,Image.Image) or rgb.size!=(640,480):return result
            clusters=competing_region_evidence(geometry,None)['clusters']
            if not clusters:
                result.update(usable=True,status='not_applicable',reason='NO_DETECTOR_REGIONS')
                return result
            if background_free and len(clusters)==1:
                result.update(usable=True,status='consistent',reason='SINGLE_DETECTOR_REGION_HYPOTHESIS')
                return result
            if len(clusters)>self.MAX_REGIONS:return result
            if ((foreground or {}).get('usable') and
                    foreground.get('component_count',0)>len(clusters)):
                result.update(usable=True,reason='UNRESOLVED_FOREGROUND_REGIONS_WITHIN_BOX')
                return result
            vectors=[];histograms=[];shapes=[]
            small=rgb.resize((160,120),Image.Resampling.BILINEAR)
            pixels=np.asarray(small,dtype=np.float32)
            hsv=np.asarray(small.convert('HSV'),dtype=np.float32)/255
            lab=_lab(pixels)
            mask=(foreground or {}).get('mask')
            if mask is None:mask=np.ones((120,160),bool)
            if background_free:
                # Object comparison features from the current crop only.
                # This is not subtraction or scene coverage: unobserved objects
                # remain an explicit limitation of detector-only evidence.
                mask=(hsv[...,1]>=.15)|(hsv[...,2]<.50)
            for cluster in clusters:
                members=[geometry['boxes'][i] for i in cluster]
                box=[min(b['bbox'][0] for b in members),min(b['bbox'][1] for b in members),
                     max(b['bbox'][2] for b in members),max(b['bbox'][3] for b in members)]
                x1,y1,x2,y2=box
                if not 0<=x1<x2<=640 or not 0<=y1<y2<=480:return result
                left,top,right,bottom=int(x1/4),int(y1/4),math.ceil(x2/4),math.ceil(y2/4)
                local=mask[top:bottom,left:right]
                if background_free and local.sum()<8:local=np.ones(local.shape,bool)
                if local.sum()<8:return result
                values=hsv[top:bottom,left:right][local]
                histogram=np.histogram2d(values[:,0],values[:,1],bins=(12,4),range=((0,1),(0,1)))[0]
                # Hue's circular neighbour tolerance; saturation is not circular.
                histogram=histogram+np.roll(histogram,1,axis=0)+np.roll(histogram,-1,axis=0)
                histogram/=max(1,histogram.sum());histograms.append(histogram)
                yy,xx=np.nonzero(local);cov=np.cov(np.stack((xx,yy)))
                eigen=np.maximum(np.linalg.eigvalsh(cov),1e-6)
                elongation=float(np.sqrt(eigen[-1]/eigen[0]));shapes.append(elongation)
                # Identical preprocessing for every crop within this scene.
                dx=max(4,(x2-x1)*.08);dy=max(4,(y2-y1)*.08)
                crop=[max(0,math.floor(x1-dx)),max(0,math.floor(y1-dy)),
                      min(640,math.ceil(x2+dx)),min(480,math.ceil(y2+dy))]
                view=ImageOps.pad(rgb.convert('RGB').crop(crop),(224,224),method=Image.Resampling.BILINEAR,color='white')
                vector=normalize_embedding(self.extractor.extract_rgb(view))
                vectors.append(np.asarray(vector));result['embedding_calls']+=1
                result['regions'].append(dict(bbox=box,members=cluster,labels=sorted({b['label'] for b in members}),
                    confidence=max(b['confidence'] for b in members),elongation=elongation,
                    median_lab=np.median(lab[top:bottom,left:right][local],axis=0).tolist(),
                    foreground_pixels=int(local.sum())))
            unusual=False;overlap_uncertain=False
            for i,a in enumerate(result['regions']):
                for j,b in enumerate(result['regions'][:i]):
                    cosine=float(vectors[i]@vectors[j])
                    colour=float(np.sqrt(max(0,1-np.sqrt(histograms[i]*histograms[j]).sum())))
                    shape=float(abs(math.log(shapes[i]/shapes[j])))
                    iou,containment=box_overlap(a['bbox'],b['bbox'])
                    # Initial research cutoffs, not calibrated SKU probabilities.
                    different=bool(cosine<.80 and colour>.45)
                    overlap_uncertain|=bool(iou>=.25 or containment>=.60)
                    unusual|=different
                    result['pairs'].append(dict(a=j,b=i,cosine=cosine,histogram_distance=colour,
                        shape_log_ratio=shape,iou=iou,containment=containment,different=different))
            result.update(usable=True,status='uncertain' if unusual or overlap_uncertain else 'consistent',
                strong_pair_agreement=bool(result['pairs'] and not overlap_uncertain and all(
                    region['confidence']>=.65 for region in result['regions']) and all(
                    p['cosine']>=.90 and p['histogram_distance']<=.25 for p in result['pairs'])),
                reason='REGION_APPEARANCE_DISAGREEMENT' if unusual else 'OVERLAPPING_REGIONS_UNVERIFIED'
                       if overlap_uncertain else 'NO_WITHIN_SCENE_DISAGREEMENT')
            return result
        except Exception as exc:
            result.update(usable=False,reason='HOMOGENEITY_ERROR',error=type(exc).__name__)
            return result
        finally:
            result['analysis_ms']=(time.perf_counter()-started)*1000


def mixture_enabled():
    return _setting("PRODUCT_MEMORY_MIXTURE_ENABLED").lower() in {"1", "true", "yes"}


def uncertain_result(reason):
    return {"status": "uncertain_mixture", "mixture_checked": True,
            "reason": reason, "products": [], "regions": [], "candidates": []}


@dataclass(frozen=True)
class MixturePolicy:
    # Hard cap counts *all* extractor calls, including the cached background.
    max_embeddings: int = 28
    difference_threshold: int = 24
    min_foreground_fraction: float = .55
    min_similarity: float = .95
    margin: float = .08
    background_margin: float = .04
    min_product_coverage: float = .04
    single_coverage: float = .95
    min_focus: float = 12.0


def region_pairs(mask):
    """Deterministic 3x3 and 2x2 tiles, each with overlapping expanded context.

    Tile the *whole foreground extent*, even if it is one connected component.
    Fine tiles come first so an inference budget cannot starve one image side.
    """
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return []
    left, top, right, bottom = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
    pairs = []
    for grid in (3, 2):
        for row in range(grid):
            for col in range(grid):
                x1 = left + (right - left) * col // grid
                x2 = left + (right - left) * (col + 1) // grid
                y1 = top + (bottom - top) * row // grid
                y2 = top + (bottom - top) * (row + 1) // grid
                if min(x2 - x1, y2 - y1) < 12:
                    continue
                dx, dy = max(2, round((x2 - x1) * .10)), max(2, round((y2 - y1) * .10))
                context = (max(0, x1 - dx), max(0, y1 - dy),
                           min(mask.shape[1], x2 + dx), min(mask.shape[0], y2 + dy))
                pairs.append(((x1, y1, x2, y2), context))
    return pairs


def _slice(box):
    x1, y1, x2, y2 = box
    return np.s_[y1:y2, x1:x2]


def _support_mask(shape, boxes, foreground):
    mask = np.zeros(shape, dtype=bool)
    for box in boxes:
        mask[_slice(box)] = True
    return mask & foreground


def aggregate_evidence(observations, foreground, policy):
    """Merge by SKU, require two spatially independent, scale-stable supports.

    Repeating the same crop or a coarse crop containing a fine crop does not add
    independent evidence. A lone/weak conflicting observation blocks a single
    product verdict, but is never promoted to a second product.
    """
    total = int(foreground.sum())
    if not total:
        return uncertain_result("no_foreground")
    grouped = {}
    for observation in observations:
        if observation.get("accepted"):
            grouped.setdefault(observation["candidate"]["product_code"], []).append(observation)
    products = []
    for supports in grouped.values():
        selected, masks = [], []
        for support in sorted(supports, key=lambda s: s["candidate"]["similarity"], reverse=True):
            area = _support_mask(foreground.shape, [support["box"]], foreground)
            # Reject nested/overlapping observations as independent votes.
            if any((area & previous).sum() / max(1, min(area.sum(), previous.sum())) > .15
                   for previous in masks):
                continue
            selected.append(support)
            masks.append(area)
        covered = _support_mask(foreground.shape, [s["box"] for s in selected], foreground)
        coverage = float(covered.sum() / total)
        if len(selected) >= 2 and coverage >= policy.min_product_coverage:
            best = max(selected, key=lambda s: s["candidate"]["similarity"])["candidate"]
            products.append({**best, "support_count": len(selected), "coverage": coverage,
                             "boxes": [list(s["box"]) for s in selected]})
    base = {"mixture_checked": True, "products": products, "regions": observations,
            "candidates": products}
    # Opposing labels on overlapping pixels are disagreement, not two products.
    masks = [_support_mask(foreground.shape, p["boxes"], foreground) for p in products]
    conflict = any((a & b).sum() / max(1, min(a.sum(), b.sum())) > .15
                   for i, a in enumerate(masks) for b in masks[i + 1:])
    if len(products) >= 2 and not conflict:
        return {**base, "status": "multi_class", "reason": "multiple_supported_products"}
    if conflict:
        return {**base, "status": "uncertain_mixture", "products": [],
                "reason": "conflicting_regions"}
    if len(products) == 1:
        code = products[0]["product_code"]
        # Even below-threshold alternatives are unresolved evidence, not proof
        # that every foreground pixel belongs to the dominant SKU.
        unresolved = any(
            o.get("candidate", {}).get("product_code") not in {None, code} or
            (not o.get("accepted") and
             foreground[_slice(o["box"])].sum() / total >= .02)
            for o in observations)
        if products[0]["coverage"] >= policy.single_coverage and not unresolved:
            return {**base, "status": "auto", "candidate": products[0],
                    "reason": "consistent_local_evidence"}
    return {**base, "status": "uncertain_mixture", "reason": "insufficient_local_evidence"}


class MixtureVerifier:
    def __init__(self, memory, background=None, roi=None, policy=None, debug_dir=None):
        self.memory = memory
        self.background = background.convert("RGB") if background is not None else None
        self.roi = roi
        self.policy = policy or MixturePolicy()
        if not 1 <= self.policy.max_embeddings <= 32:
            raise ValueError("Mixture embedding budget must be between 1 and 32")
        self.debug_dir = Path(debug_dir) if debug_dir else None
        self._background_vector = None

    @classmethod
    def from_environment(cls, memory):
        """Only call when enabled. Missing/invalid calibration fails closed."""
        background, roi = None, None
        try:
            path = _setting("PRODUCT_MEMORY_MIXTURE_BACKGROUND")
            if path:
                with Image.open(ROOT / path) as source:
                    background = source.convert("RGB")
            values = [float(v) for v in _setting("PRODUCT_MEMORY_MIXTURE_ROI").split(",")]
            if len(values) == 4 and all(math.isfinite(v) for v in values):
                x1, y1, x2, y2 = values
                if 0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1:
                    roi = tuple(values)
        except (OSError, ValueError):
            logging.warning("Mixture verification needs a valid empty-tray image and normalized ROI")
        debug_dir = _setting("PRODUCT_MEMORY_MIXTURE_DEBUG_DIR")
        return cls(memory, background, roi, debug_dir=ROOT / debug_dir if debug_dir else None)

    def analyze(self, rgb, products, detections=(), timings=None):
        started = time.perf_counter()
        timings = timings if timings is not None else {}
        for key in list(timings):
            if key.startswith("mixture_"):
                del timings[key]
        timings["mixture_embedding_count"] = 0
        result = uncertain_result("verification_failed")
        mask = None
        try:
            result, mask = self._analyze(rgb, products, timings)
        except Exception:
            logging.exception("Mixture verification failed; transaction remains blocked")
        finally:
            timings["mixture_total_ms"] = (time.perf_counter() - started) * 1000
        result["timings"] = {k: v for k, v in timings.items() if k.startswith("mixture_")}
        logging.info("MIXTURE status=%s reason=%s products=%s timings=%s",
                     result["status"], result["reason"],
                     [p["product_code"] for p in result["products"]], result["timings"])
        if self.debug_dir and rgb is not None:
            try:
                debug_started = time.perf_counter()
                self._debug(rgb, result, mask, detections)
                timings["mixture_debug_ms"] = (time.perf_counter() - debug_started) * 1000
            except Exception:
                logging.exception("Cannot write mixture debug artifacts")
        return result

    def _analyze(self, rgb, products, timings):
        if self.memory is None:
            return uncertain_result("memory_unavailable"), None
        if rgb is None or self.background is None or self.roi is None:
            return uncertain_result("calibration_required"), None
        if rgb.size != self.background.size:
            return uncertain_result("calibration_size_mismatch"), None
        width, height = rgb.size
        roi = tuple(round(v * (width if i % 2 == 0 else height)) for i, v in enumerate(self.roi))
        if min(roi[2] - roi[0], roi[3] - roi[1]) < 48:
            return uncertain_result("invalid_roi"), None
        started = time.perf_counter()
        # Downsample once; crops below never touch JPEGs or full-resolution RAM.
        working = rgb.crop(roi)
        working.thumbnail((640, 640), Image.Resampling.BILINEAR)
        background = self.background.crop(roi).resize(working.size, Image.Resampling.BILINEAR)
        analysis = working.copy()
        analysis.thumbnail((320, 320), Image.Resampling.BILINEAR)
        reference = background.resize(analysis.size, Image.Resampling.BILINEAR)
        pixels = np.asarray(analysis, dtype=np.int16)
        delta = np.max(np.abs(pixels - np.asarray(reference, dtype=np.int16)), axis=2)
        mask = np.asarray(Image.fromarray((delta > self.policy.difference_threshold).astype(np.uint8) * 255)
                          .filter(ImageFilter.MedianFilter(3))) > 0
        timings["mixture_foreground_ms"] = (time.perf_counter() - started) * 1000
        result = uncertain_result("insufficient_foreground")
        result["foreground_fraction"] = float(mask.mean())
        # A changed rim suggests stale calibration, a hand, or a truncated object.
        rim = np.ones(mask.shape, dtype=bool)
        edge = max(1, min(mask.shape) // 20)
        rim[edge:-edge, edge:-edge] = False
        if mask.mean() < .005:
            return result, (mask, roi)
        if mask[rim].mean() > .10 or mask.mean() > .85:
            return {**result, "reason": "foreground_at_roi_boundary_or_scene_changed"}, (mask, roi)
        gray = np.asarray(analysis.convert("L"), dtype=np.float32)
        laplacian = (-4 * gray[1:-1, 1:-1] + gray[:-2, 1:-1] + gray[2:, 1:-1]
                     + gray[1:-1, :-2] + gray[1:-1, 2:])
        focus = float(np.var(laplacian[mask[1:-1, 1:-1]]))
        result["focus"] = focus
        if not math.isfinite(focus) or focus < self.policy.min_focus:
            return {**result, "reason": "blur_or_no_texture"}, (mask, roi)

        started = time.perf_counter()
        self.memory.refresh()
        timings["mixture_refresh_ms"] = (time.perf_counter() - started) * 1000
        if not any(code in {p["product_code"] for p in products} for code in self.memory.samples):
            return {**result, "reason": "no_learned_products"}, (mask, roi)
        started = time.perf_counter()
        pairs = region_pairs(mask)
        timings["mixture_proposals_ms"] = (time.perf_counter() - started) * 1000
        timings["mixture_embedding_ms"] = 0.0
        timings["mixture_ranking_ms"] = 0.0

        def embed(image):
            started = time.perf_counter()
            vector = normalize_embedding(self.memory.extractor.extract_rgb(image))
            timings["mixture_embedding_ms"] += (time.perf_counter() - started) * 1000
            timings["mixture_embedding_count"] += 1
            return vector

        if self._background_vector is None:
            self._background_vector = embed(background)
        observations, cache = [], {}
        sx, sy = working.width / mask.shape[1], working.height / mask.shape[0]

        def observe(box):
            if box in cache:
                return cache[box]
            occupancy = float(mask[_slice(box)].mean())
            entry = {"box": list(box), "foreground_fraction": occupancy, "accepted": False}
            cache[box] = entry
            if occupancy < self.policy.min_foreground_fraction:
                return {**entry, "reason": "background_dominated"}
            if timings["mixture_embedding_count"] >= self.policy.max_embeddings:
                return {**entry, "reason": "embedding_budget"}
            crop = working.crop(tuple(round(v * (sx if i % 2 == 0 else sy)) for i, v in enumerate(box)))
            query = embed(crop)
            started = time.perf_counter()
            ranking = self.memory._rank(query, products)
            candidates = ranking["candidates"][:3]
            background_score = float(np.dot(query, self._background_vector))
            timings["mixture_ranking_ms"] += (time.perf_counter() - started) * 1000
            entry.update(candidates=candidates, background_similarity=background_score)
            if not candidates:
                return {**entry, "reason": "no_candidates"}
            first = candidates[0]
            gap = first["similarity"] - candidates[1]["similarity"] if len(candidates) > 1 else 1.0
            strong = (first["similarity"] >= max(self.policy.min_similarity, self.memory.policy.auto_threshold)
                      and gap >= max(self.policy.margin, self.memory.policy.margin)
                      and first["similarity"] - background_score >= self.policy.background_margin
                      and first["sample_count"] >= self.memory.policy.min_samples)
            # Expose a plausible weak alternative to the aggregator; never count it.
            if first["similarity"] >= self.memory.policy.suggest_threshold:
                entry["candidate"] = first
            entry.update(accepted=strong, reason="strong" if strong else "weak_or_ambiguous")
            return entry

        for box, context in pairs:
            primary, expanded = observe(box), observe(context)
            stable = (primary["accepted"] and expanded["accepted"] and
                      primary["candidate"]["product_code"] == expanded["candidate"]["product_code"])
            observations.append({**primary, "accepted": bool(stable), "context": dict(expanded),
                                 "reason": "scale_stable" if stable else "unverified_pair"})
        started = time.perf_counter()
        decision = aggregate_evidence(observations, mask, self.policy)
        timings["mixture_aggregation_ms"] = (time.perf_counter() - started) * 1000
        # Convert internal analysis coordinates back to the original camera frame.
        def camera_box(box):
            return [round(roi[i % 2] + v * ((roi[2] - roi[0]) / mask.shape[1] if i % 2 == 0
                                          else (roi[3] - roi[1]) / mask.shape[0]))
                    for i, v in enumerate(box)]
        for observation in decision["regions"]:
            observation["bbox"] = camera_box(observation.pop("box"))
            observation["context"]["bbox"] = camera_box(observation["context"].pop("box"))
        for product in decision["products"]:
            product["boxes"] = [camera_box(box) for box in product["boxes"]]
        return {**result, **decision, "roi": list(roi)}, (mask, roi)

    def _debug(self, rgb, result, foreground, detections):
        self.debug_dir.mkdir(parents=True, exist_ok=True)
        preview = rgb.copy()
        preview.thumbnail((960, 960))
        scale_x, scale_y = preview.width / rgb.width, preview.height / rgb.height
        draw = ImageDraw.Draw(preview)
        def box_on_preview(box):
            return tuple(round(v * (scale_x if i % 2 == 0 else scale_y)) for i, v in enumerate(box))
        for detection in detections:
            if detection.get("bbox"):
                draw.rectangle(box_on_preview(detection["bbox"]), outline="blue", width=2)
        for index, region in enumerate(result["regions"]):
            draw.rectangle(box_on_preview(region["context"]["bbox"]), outline="orange", width=1)
            box = box_on_preview(region["bbox"])
            draw.rectangle(box, outline="lime" if region["accepted"] else "red", width=2)
            candidate = region.get("candidate", {})
            draw.text(box[:2], f"{index}:{candidate.get('product_code', '?')} "
                      f"{candidate.get('similarity', 0):.2f}", fill="yellow")
        # Fixed latest filenames bound runtime disk use. Save only on explicit opt-in.
        preview.save(self.debug_dir / "latest.jpg")
        if foreground:
            mask, _roi = foreground
            Image.fromarray(mask.astype(np.uint8) * 255).save(self.debug_dir / "latest-mask.png")
        else:
            Image.new("L", (1, 1)).save(self.debug_dir / "latest-mask.png")
        (self.debug_dir / "latest.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
