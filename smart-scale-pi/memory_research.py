"""Offline-only embedding experiments. Nothing here is imported by the kiosk.

All methods use the unchanged MobileNetV2 interpreter. Versioned experimental
features belong in a new evaluation directory, never learned_samples/embeddings.json.
"""
import hashlib
import json
import math
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageEnhance, ImageFilter, ImageOps

from embedding_service import normalize_embedding

METHODS = ('A_full', 'B_bbox', 'B_foreground', 'C_full_foreground',
           'D_augmentation', 'D_enrollment_bank', 'E_prototype_nn', 'E_foreground_prototype_nn')
VERSION = 'memory_research_v1'


def unit(vector):
    return np.asarray(normalize_embedding(vector), dtype=np.float32)


def square(image, size=224):
    """Aspect preserving resize with white padding, applied to both data roles."""
    return ImageOps.pad(image.convert('RGB'), (size,size), method=Image.Resampling.BILINEAR,
                        color=(255,255,255), centering=(.5,.5))


def bbox_crop(image, detections):
    """Union all valid hypotheses, with context; never trust the strongest box alone."""
    width,height=image.size; boxes=[]
    for row in detections:
        try:
            box=[float(v) for v in row['bbox']]
            if (len(box)!=4 or not all(math.isfinite(v) for v in box) or
                    float(row.get('confidence',0))<.25):continue
            a,b,c,d=box
            if c>a and d>b:boxes.append((max(0,a),max(0,b),min(width,c),min(height,d)))
        except (KeyError,TypeError,ValueError):continue
    if not boxes:return image.copy(),dict(valid=False,reason='NO_VALID_BBOX')
    a=min(b[0] for b in boxes);b=min(b[1] for b in boxes)
    c=max(b[2] for b in boxes);d=max(b[3] for b in boxes)
    dx=max(4,(c-a)*.08);dy=max(4,(d-b)*.08)
    crop=(max(0,int(a-dx)),max(0,int(b-dy)),min(width,math.ceil(c+dx)),min(height,math.ceil(d+dy)))
    if crop[2]<=crop[0] or crop[3]<=crop[1]:return image.copy(),dict(valid=False,reason='EMPTY_BBOX')
    return image.crop(crop),dict(valid=True,bbox=list(crop),box_count=len(boxes),
                                area_fraction=(crop[2]-crop[0])*(crop[3]-crop[1])/(width*height))


def components(mask, minimum=12):
    """Four-connected components on a small analysis image; no new dependency."""
    mask=np.asarray(mask,dtype=bool);seen=np.zeros(mask.shape,dtype=bool);result=[]
    height,width=mask.shape
    for y,x in zip(*np.nonzero(mask)):
        if seen[y,x]:continue
        stack=[(int(y),int(x))];seen[y,x]=True;points=[]
        while stack:
            yy,xx=stack.pop();points.append((yy,xx))
            for ny,nx in ((yy-1,xx),(yy+1,xx),(yy,xx-1),(yy,xx+1)):
                if 0<=ny<height and 0<=nx<width and mask[ny,nx] and not seen[ny,nx]:
                    seen[ny,nx]=True;stack.append((ny,nx))
        if len(points)>=minimum:
            ys,xs=zip(*points)
            result.append(dict(points=points,bbox=[min(xs),min(ys),max(xs)+1,max(ys)+1],area=len(points)))
    return sorted(result,key=lambda c:c['area'],reverse=True)


def foreground_crop(image):
    """Research heuristic for a pale decal, including its observed color cast.

    Estimate bright neutral surface per image. Chromaticity rejects neutral
    shadows; a dark luminance branch retains dark objects. No assumption that
    pale/white produce is separable by color. Edge components are discarded and
    reported, which may discard truncated products too. Counts never prove SKU count.
    """
    small=image.convert('RGB').copy();small.thumbnail((160,120),Image.Resampling.BILINEAR)
    pixels=np.asarray(small,dtype=np.float32);light=pixels.mean(axis=2)
    bright=pixels[light>=np.percentile(light,55)]
    background=np.median(bright,axis=0)
    chroma=pixels/np.maximum(light[...,None],1)
    base=background/max(float(background.mean()),1)
    delta=np.max(np.abs(chroma-base),axis=2)
    mask=(delta>.10)|(light<float(background.mean())*.55)
    mask=np.asarray(Image.fromarray(mask.astype(np.uint8)*255).filter(ImageFilter.MedianFilter(3)))>0
    groups=components(mask,minimum=max(12,int(mask.size*.002)))
    height,width=mask.shape;kept=[];edge=0
    for group in groups:
        a,b,c,d=group['bbox']
        if a<=1 or b<=1 or c>=width-1 or d>=height-1:edge+=1
        else:kept.append(group)
    selected=np.zeros(mask.shape,dtype=bool)
    for group in kept:
        for y,x in group['points']:selected[y,x]=True
    info=dict(valid=bool(kept),components=len(kept),edge_components=edge,
              foreground_fraction=float(selected.mean()),background_rgb=background.tolist(),
              color_distance_threshold=.10,dark_luminance_ratio=.55)
    if not kept:return image.copy(),info,Image.fromarray(selected.astype(np.uint8)*255)
    ys,xs=np.nonzero(selected);sx=image.width/width;sy=image.height/height
    a,b,c,d=int(xs.min()*sx),int(ys.min()*sy),math.ceil((xs.max()+1)*sx),math.ceil((ys.max()+1)*sy)
    dx=max(4,int((c-a)*.08));dy=max(4,int((d-b)*.08))
    box=(max(0,a-dx),max(0,b-dy),min(image.width,c+dx),min(image.height,d+dy))
    info['bbox']=list(box)
    # Retain shadows/context inside the crop; do not hallucinate erased object pixels.
    return image.crop(box),info,Image.fromarray(selected.astype(np.uint8)*255)


def augment(image):
    """Eight views of ONE origin; same transforms for enrollment and query."""
    rgb=image.convert('RGB')
    views=[('original',rgb)]
    for angle in (90,180,270):views.append((f'rotate_{angle}',rgb.rotate(angle,expand=True,fillcolor='white')))
    for value in (.9,1.1):views.append((f'brightness_{value}',ImageEnhance.Brightness(rgb).enhance(value)))
    for value in (.9,1.1):
        changed=rgb.resize((round(rgb.width*value),round(rgb.height*value)),Image.Resampling.BILINEAR)
        canvas=Image.new('RGB',rgb.size,'white')
        canvas.paste(changed,((rgb.width-changed.width)//2,(rgb.height-changed.height)//2))
        views.append((f'scale_{value}',canvas))
    return views


def feature_version(extractor,method):
    if method not in METHODS:raise ValueError('Unknown experimental method')
    from pathlib import Path
    code_hash=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]
    return f'{extractor.model_id}:{VERSION}:{code_hash}:{method}'


def features(extractor,image,method,detections=(),role='query'):
    """List of vectors for ONE original source. Augmentation does not increase support."""
    if method not in METHODS:raise ValueError('Unknown method')
    if role not in {'query','enrollment'}:raise ValueError('Unknown data role')
    info={};views=[]
    if method in {'A_full','E_prototype_nn'}:
        views=[('full',image)]
    elif method=='B_bbox':
        crop,info=bbox_crop(image,detections);views=[('bbox',square(crop))]
    elif method in {'B_foreground','E_foreground_prototype_nn'}:
        crop,info,_=foreground_crop(image);views=[('foreground',square(crop))]
    elif method=='D_augmentation':views=augment(image)
    elif method=='D_enrollment_bank':
        # Canonical preprocessing is identical; only stored enrollment gets extra
        # synthetic views. All eight views still belong to ONE confirmed source.
        views=augment(image) if role=='enrollment' else [('original',image)]
    elif method=='C_full_foreground':
        crop,info,_=foreground_crop(image)
        full=unit(extractor.extract_rgb(image));region=unit(extractor.extract_rgb(square(crop)))
        return [unit(np.concatenate((full,region)))],{**info,'extractor_calls':2,'views':['full','foreground']}
    vectors=[unit(extractor.extract_rgb(view)) for _,view in views]
    return vectors,{**info,'extractor_calls':len(views),'views':[name for name,_ in views]}


@dataclass
class Origin:
    sku:str
    product_id:int
    sha256:str
    capture_id:str
    vectors:list
    corrected_label:str=None


def rank(query,origins,method):
    """One score/support per original JPEG; prototypes cannot add evidence."""
    grouped={}
    seen=set()
    for origin in origins:
        identity=(origin.sku,origin.sha256)
        if identity in seen:continue
        seen.add(identity)
        matrix=np.stack(origin.vectors)
        score=float(np.max(np.stack(query)@matrix.T))
        grouped.setdefault(origin.sku,[]).append((score,origin))
    candidates=[]
    for sku,rows in grouped.items():
        scores=sorted((s for s,_ in rows),reverse=True);nearest=scores[0]
        mean=float(np.mean(scores[:3]));prototype=None
        if method in {'E_prototype_nn','E_foreground_prototype_nn'}:
            # Equal source weight, independent of the number of augmented views.
            center=unit(np.mean([unit(np.mean(o.vectors,axis=0)) for _,o in rows],axis=0))
            prototype=float(np.max(np.stack(query)@center))
            mean=.5*prototype+.5*nearest
        support=[o for s,o in rows if s>=.95]
        candidates.append(dict(product_code=sku,product_id=rows[0][1].product_id,
            similarity=mean,nearest_similarity=nearest,prototype_similarity=prototype,
            sample_count=len(rows),support_count=len(support),confirmed_identity_count=len(rows),
            confirmed_support=len(support),confirmed_capture_support=len({o.capture_id for o in support if o.capture_id}),
            corrected_labels=sorted({o.corrected_label for _,o in rows if o.corrected_label})))
    candidates.sort(key=lambda c:c['similarity'],reverse=True)
    if not candidates:return dict(status='none',candidates=[],reason='NO_ENROLLMENT')
    first=candidates[0];gap=first['similarity']-candidates[1]['similarity'] if len(candidates)>1 else 1.
    nearest_gap=first['nearest_similarity']-max((c['nearest_similarity'] for c in candidates[1:]),default=0)
    proposal=first['nearest_similarity']>=.80 and nearest_gap>=.08
    auto=first['similarity']>=.95 and gap>=.08
    strong=auto and first['confirmed_capture_support']>=3
    return dict(status='auto' if auto else 'suggest' if proposal or first['similarity']>=.80 else 'none',
        candidate=first,candidates=candidates,margin=gap,proposal_margin=nearest_gap,
        proposal_eligible=proposal,single_cycle_eligible=strong,suggest_threshold=.80,
        scene_checked=True,objects=[],reason='EXPERIMENTAL_FIXED_GATES')


def fingerprint(image):
    rgb=np.asarray(image.convert('RGB').resize((32,32),Image.Resampling.BILINEAR),dtype=np.float32)
    gray=np.asarray(image.convert('L').resize((9,8),Image.Resampling.BILINEAR))
    return rgb,gray[:,1:]>gray[:,:-1]


def near_duplicate(image,other):
    """A conservative view-level screen, not proof of different physical specimens."""
    a,ha=fingerprint(image);b,hb=fingerprint(other)
    mae=float(np.mean(np.abs(a-b)));distance=int(np.count_nonzero(ha!=hb))
    return dict(near=mae<=3 and distance<=4,mae_255=mae,dhash_distance=distance)


def split_audit(enrollment,queries,require_independent=False):
    """Role/provenance and near-view checks; never silently claim specimen independence."""
    accepted=[];excluded=[]
    for query in queries:
        reasons=[]
        if query.get('augmentation_of'):reasons.append('AUGMENTED_QUERY')
        for source in enrollment:
            if query['sha256']==source['sha256']:reasons.append('IDENTICAL_ENROLLMENT_HASH')
            if query.get('origin_sha256')==source['sha256']:reasons.append('ENROLLMENT_DERIVATIVE')
            if query.get('specimen_id') and query.get('specimen_id')==source.get('specimen_id'):
                reasons.append('SAME_SPECIMEN')
            comparison=near_duplicate(query['rgb'],source['rgb'])
            if comparison['near']:reasons.append('NEAR_ENROLLMENT_VIEW')
        for previous in accepted:
            if near_duplicate(query['rgb'],previous['rgb'])['near']:reasons.append('NEAR_QUERY_VIEW')
        if require_independent and (not query.get('specimen_id') or any(not s.get('specimen_id') for s in enrollment)):
            reasons.append('UNVERIFIED_SPECIMEN_SPLIT')
        if reasons:excluded.append(dict(image=query['image'],reasons=sorted(set(reasons))))
        else:accepted.append(query)
    return accepted,excluded


def metric_summary(rows):
    """All rates have explicit denominators; unseen SKUs count as ranking failures."""
    singles=[r for r in rows if r['scene']=='single' and r.get('truth_sku')]
    def correct(row,sku):return sku==row.get('truth_sku')
    auto=[r for r in singles if r['source']=='MEMORY' and r['phase']=='PREVIEW']
    proposals=[r for r in singles if r['source']=='MEMORY_SUGGESTION' and r['phase']=='PREVIEW']
    n=len(singles)
    def rate(count):return count/n if n else None
    return dict(denominator=n,top1_accuracy=rate(sum(correct(r,r['top1']) for r in singles)),
        correct_proposal_rate=rate(sum(correct(r,r['sku']) for r in proposals)),
        wrong_proposal_rate=rate(sum(not correct(r,r['sku']) for r in proposals)),
        auto_correct_rate=rate(sum(correct(r,r['sku']) for r in auto)),
        auto_wrong_rate=rate(sum(not correct(r,r['sku']) for r in auto)),
        manual_rate=rate(sum(r['phase']!='PREVIEW' for r in singles)),
        wrong_preview_rate=rate(sum(r['phase']=='PREVIEW' and not correct(r,r['sku']) for r in singles)),
        mixed_count=sum(r['scene']=='mixed' for r in rows),
        mixed_preview_count=sum(r['scene']=='mixed' and r['phase']=='PREVIEW' for r in rows))
