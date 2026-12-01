"""Opt-in current-image region evidence. No reference images or online crop labels.

Colour components are proposals, not objects or SKU evidence. Only reviewed,
confirmed object crops can localize learned identities. Unknown proposals can
veto assignment of the complete weight; they cannot label or train anything.
"""
import hashlib
import json
import time
from pathlib import Path

import numpy as np
from PIL import Image,ImageFilter

from embedding_service import normalize_embedding
from mixture_detection import foreground_components
from object_memory_research import object_view,_version
from recognition_policy import box_overlap,detection_geometry


VERSION='region_fusion_v1'


def object_evidence(region,detections):
    """Proposal confidence is not object existence. No model score comparison.

    A localized confirmed identity or detector corroborates a region. Otherwise
    require an enclosed, compact body with substantial interior support. Colour
    partitions inside the same detector are parts, not independent objects.
    """
    x1,y1,x2,y2=region['bbox'];area=(x2-x1)*(y2-y1)
    overlaps=[]
    for d in detections:
        a,b,c,e=d['bbox']
        fraction=max(0,min(x2,c)-max(x1,a))*max(0,min(y2,e)-max(y1,b))/max(1,area)
        overlaps.append(dict(label=d['label'],confidence=d['confidence'],region_fraction=fraction,
            iou=box_overlap(region['bbox'],d['bbox'])[0],containment=box_overlap(region['bbox'],d['bbox'])[1]))
    supported=any(d['confidence']>=.70 and d['region_fraction']>=.60 for d in overlaps)
    localized=bool((region.get('candidates') or [{}])[0].get('eligible'))
    density=region.get('density',region['area']*16/max(1,area))
    interior=max(0,1-region.get('boundary_pixels',0)/max(1,region['area']))
    body=(min(x2-x1,y2-y1)>=32 and density>=.45 and
          interior>=.80 and region.get('white_rim_fraction',0)>=.55)
    inside_detector=any(d['confidence']>=.70 and d['region_fraction']>=.60 for d in overlaps)
    part=region.get('proposal_source')=='CONNECTED_CHROMATIC_PART' and inside_detector
    credible=localized or supported or body
    return dict(credible=credible,independent=credible and not part,
        kind='LOCALIZED_CONFIRMED_OBJECT' if localized else 'DETECTOR_SUPPORTED_PART' if part else
             'DETECTOR_SUPPORTED_BODY' if supported else 'INTERIOR_BODY_PROPOSAL' if body else 'UNVERIFIED_PROPOSAL',
        reason='CORROBORATED_REGION' if localized or supported else 'ENCLOSED_INTERIOR_BODY' if body else
               'INSUFFICIENT_INDEPENDENT_OBJECT_EVIDENCE',
        interior_fraction=interior,density=density,localized_identity=localized,
        detector_support=[d for d in overlaps if d['confidence']>=.70 and d['region_fraction']>=.60],
        detector_overlap=overlaps)


def propose_regions(rgb, config=None):
    """Bounded class-agnostic colour/neutral-dark proposals in the current frame.

    A bright, low-chroma local rim distinguishes enclosed tray content from
    border-connected floor/desk bands. Rejected proposals remain in diagnostics.
    Pale objects, touching objects and objects outside the decal may be missed.
    """
    from roi import apply_roi
    small=rgb.convert('RGB').resize((160,120),Image.Resampling.BILINEAR)
    hsv=np.asarray(small.convert('HSV'),dtype=float)/255
    from mixture_detection import _lab
    chroma=_lab(np.asarray(small,dtype=np.float32))[:,:,1:]
    valid=np.asarray(apply_roi(Image.new('RGB',(640,480),'black'),config)
                     .resize((160,120),Image.Resampling.NEAREST))[:,:,0]<128
    interior=np.asarray(Image.fromarray(valid.astype('uint8')*255).filter(ImageFilter.MinFilter(3)))>0
    interior[[0,-1],:]=False;interior[:,[0,-1]]=False
    edge=valid & ~interior
    selected=valid & ((hsv[:,:,1]>=.25)|(hsv[:,:,2]<=.40))
    selected=np.asarray(Image.fromarray(selected.astype('uint8')*255).filter(ImageFilter.MedianFilter(3)))>0
    white=valid & (hsv[:,:,1]<.20) & (hsv[:,:,2]>.5)
    regions=[];rejected=[]
    for c in foreground_components(selected,24,include_pixels=True):
        mask=np.zeros(valid.shape,bool);yy,xx=zip(*c.pop('pixels'));mask[yy,xx]=True
        # One component can contain touching products. Seek two substantial
        # chromatically distinct connected parts; brightness alone never splits
        # a dark body from its highlight/shadow. Fragmentary skin spots fail the
        # connected support test. This remains a proposal, never a SKU label.
        values=chroma[mask]
        first=values[np.argmax(np.linalg.norm(values-values.mean(axis=0),axis=1))]
        second=values[np.argmax(np.linalg.norm(values-first,axis=1))]
        centers=np.stack([first,second])
        for _ in range(6):
            labels=np.argmin(np.linalg.norm(values[:,None,:]-centers[None,:,:],axis=2),axis=1)
            if not all((labels==i).any() for i in (0,1)):break
            centers=np.stack([values[labels==i].mean(axis=0) for i in (0,1)])
        parts=[]
        if np.linalg.norm(centers[0]-centers[1])>=25:
            for index in (0,1):
                part=np.zeros(mask.shape,bool);part[mask]=labels==index
                for child in foreground_components(part,max(24,round(c['area']*.15)),include_pixels=True):
                    a,b,d,e=child['bbox']
                    if min(d-a,e-b)>=8 and child['area']/((d-a)*(e-b))>=.4:parts.append(child)
        if len(parts)>=2 and sum(part['area'] for part in parts)>=c['area']*.65:
            # Reuse the same enclosure checks on each part below. Their rim
            # may include another product, so also retain parent enclosure.
            c['chromatic_parts']=parts
        dilated=np.asarray(Image.fromarray(mask.astype('uint8')*255).filter(ImageFilter.MaxFilter(7)))>0
        rim=dilated & ~mask & valid
        surround=float((rim & white).sum()/max(1,rim.sum()))
        x1,y1,x2,y2=c['bbox'];density=c['area']/((x2-x1)*(y2-y1))
        contact=int((mask & edge).sum())
        major=max(x2-x1,y2-y1);minor=min(x2-x1,y2-y1)
        aspect=major/max(1,minor)
        # Two boundary-strip geometries: diffuse side bands, or a very thin
        # band spanning most of the view and following the ROI edge. A small
        # edge object does not satisfy the span/contact conjunction.
        view_span=160 if x2-x1>=y2-y1 else 120
        broad_edge_band=(major>=.65*view_span and minor<=.07*120 and
                         aspect>8 and contact>=.4*major)
        edge_strip=contact>=4 and (density<.4 and aspect>3 or broad_edge_band)
        c.update(bbox=[v*4 for v in c['bbox']],white_rim_fraction=surround,density=density,boundary_pixels=contact)
        if min(x2-x1,y2-y1)>=4 and density>=.25 and surround>=.55 and not edge_strip:
            children=c.pop('chromatic_parts',[])
            if children:
                for part in children:
                    part.pop('pixels')
                    regions.append(dict(area=part['area'],bbox=[v*4 for v in part['bbox']],
                        white_rim_fraction=surround,proposal_source='CONNECTED_CHROMATIC_PART',
                        parent_bbox=c['bbox'],boundary_pixels=contact))
            else:regions.append(c)
        else:
            c.pop('chromatic_parts',None)
            rejected.append({**c,'reason':'DIFFUSE_ELONGATED_BOUNDARY_STRIP' if edge_strip else 'REGION_NOT_LOCALLY_ENCLOSED_OR_TOO_THIN'})
    return regions,rejected


class RegionFusionVerifier:
    MAX_REGIONS=4

    def __init__(self,extractor,bank_path,root=None):
        self.extractor=extractor
        self.root=Path(root or Path(__file__).resolve().parent).resolve()
        self.bank_path=Path(bank_path)
        self.bank=None;self.error=None
        try:
            bank=json.loads(self.bank_path.read_text())
            if bank.get('object_model_id')!=_version(extractor,(0,)) or bank.get('rotations')!=[0]:
                raise ValueError('OBJECT_MODEL_OR_PREPROCESS_MISMATCH')
            for r in bank['records']:
                path=(self.root/r['image']).resolve()
                if not path.is_relative_to(self.root):raise ValueError('SOURCE_OUTSIDE_ROOT')
                if hashlib.sha256(path.read_bytes()).hexdigest()!=r['sha256']:raise ValueError('SOURCE_CHANGED')
                metadata=path.with_suffix('.json')
                if hashlib.sha256(metadata.read_bytes()).hexdigest()!=r['metadata_sha256']:raise ValueError('METADATA_CHANGED')
                meta=json.loads(metadata.read_text())
                if (r.get('label_source')!='offline_visual_review_of_confirmed_scene' or
                    meta.get('confirmation_type')!='manual_product_selection' or
                    meta.get('product_code')!=r['sku'] or meta.get('product_id')!=r['product_id'] or not r.get('capture_id')):
                    raise ValueError('UNCONFIRMED_REGION_SOURCE')
                for obj in r['objects']:
                    with Image.open(path) as original:object_view(original,obj['bbox'])
                    normalized=normalize_embedding(obj['vector'])
                    if (len(normalized)!=extractor.dimension or
                            not np.allclose(normalized,obj['vector'],atol=1e-6,rtol=0)):
                        raise ValueError('INVALID_VECTOR')
            self.bank=bank
        except (OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
            self.error=str(exc)

    def rank(self,rgb,box,products,query_sha,allowed_hashes=None,embed=None):
        view,_=object_view(rgb,box)
        query=np.asarray(normalize_embedding((embed or self.extractor.extract_rgb)(view)))
        catalog={p['product_code']:p for p in products}
        grouped={}
        for r in self.bank['records']:
            p=catalog.get(r['sku'])
            if (not p or not p.get('is_active',True) or p.get('id')!=r['product_id'] or
                r['sha256']==query_sha or allowed_hashes is not None and r['sha256'] not in allowed_hashes):continue
            score=max(float(query@np.asarray(o['vector'])) for o in r['objects'])
            captures=grouped.setdefault(r['sku'],{})
            captures[r['capture_id']]=max(captures.get(r['capture_id'],-1),score)
        rows=[]
        for sku,scores in grouped.items():
            values=sorted(scores.values(),reverse=True)
            rows.append(dict(sku=sku,product_id=catalog[sku]['id'],nearest=values[0],
                mean=float(np.mean(values[:3])),capture_count=len(values)))
        rows.sort(key=lambda r:r['nearest'],reverse=True)
        if rows:
            rows[0]['margin']=rows[0]['nearest']-rows[1]['nearest'] if len(rows)>1 else None
            rows[0]['eligible']=bool(rows[0]['margin'] is not None and rows[0]['nearest']>=.85 and rows[0]['margin']>=.10)
        return rows

    def analyze(self,rgb,detections,memory,products,image_path,config=None,allowed_hashes=None,homogeneity=None):
        start=time.perf_counter()
        result=dict(version=VERSION,usable=False,status='uncertain',reason='REGION_SEARCH_UNAVAILABLE',
            regions=[],rejected=[],embedding_calls=0,object_model_id=(self.bank or {}).get('object_model_id'))
        try:
            geometry=detection_geometry(detections)
            if geometry['hard_mixed'] or (homogeneity or {}).get('reason')=='REGION_APPEARANCE_DISAGREEMENT':
                result.update(usable=True,status='no_additional_evidence',reason='EXISTING_SPATIAL_GUARD_SUFFICIENT')
                return result
            proposals,rejected=propose_regions(rgb,config)
            result.update(proposals=proposals,rejected=rejected)
            if len(proposals)<=1:
                result.update(usable=True,status='no_additional_evidence',reason='NO_SEPARATE_CURRENT_IMAGE_REGIONS')
                return result
            for region in proposals:region['object_evidence']=object_evidence(region,geometry['boxes'])
            credible=[r for r in proposals if r['object_evidence']['credible']]
            if len(credible)>self.MAX_REGIONS:
                result.update(usable=True,reason='INDEPENDENT_BODY_BUDGET_EXCEEDED');return result
            # Multiple hypotheses, not just source disagreement, justify model work.
            if self.bank is None:
                if len(credible)<=1:
                    result.update(usable=True,status='no_additional_evidence',reason='ONLY_UNVERIFIED_EXTRA_PROPOSALS')
                    return result
                result.update(error=self.error,reason='OBJECT_BANK_UNAVAILABLE_WITH_MULTIPLE_PROPOSALS');return result
            sha=hashlib.sha256(Path(image_path).read_bytes()).hexdigest()
            cache={}
            def embed(view):
                key=hashlib.sha256(view.tobytes()).digest()
                if key not in cache:
                    cache[key]=self.extractor.extract_rgb(view)
                    result['embedding_calls']+=1
                return cache[key]
            selected=sorted(proposals,key=lambda r:(r['object_evidence']['credible'],r['area']),reverse=True)[:self.MAX_REGIONS]
            result['unsearched_proposals']=[r for r in proposals if r not in selected]
            for region in selected:
                rows=self.rank(rgb,region['bbox'],products,sha,allowed_hashes,embed)
                result['regions'].append({**region,'candidates':rows})
            # Replace the old pixel-fragment exceptions by one evidence stage.
            # Weak proposals remain observable, but cannot create a scene veto.
            active=[];weak=[]
            for region in result['regions']:
                region['object_evidence']=object_evidence(region,geometry['boxes'])
                (active if region['object_evidence']['credible'] else weak).append(region)
            result['unverified_regions']=weak
            result['regions']=active
            if len(active)<=1:
                result.update(usable=True,status='no_additional_evidence',reason='NO_CORROBORATED_ADDITIONAL_OBJECT')
                return result
            from mixture_detection import ObjectHomogeneityVerifier
            from types import SimpleNamespace
            hg=ObjectHomogeneityVerifier(SimpleNamespace(extract_rgb=embed)).analyze(rgb,[dict(label='region',confidence=.5,
                bbox=r['bbox']) for r in active],background_free=True)
            result['appearance']=hg
            # A detector identity and a learned identity must be spatially
            # distinct; differing global predictions alone never prove mixture.
            for a in result['regions']:
                top=(a['candidates'] or [{}])[0]
                if not top.get('eligible') or not a['object_evidence']['independent']:continue
                for det in geometry['boxes']:
                    if det['confidence']<.70:continue
                    iou,contain=box_overlap(a['bbox'],det['bbox'])
                    if iou>.05 or contain>.10:continue
                    from product_catalog import products_for_ai_label
                    options=products_for_ai_label(det['label'],products)
                    if not options or top['sku'] in {p['product_code'] for p in options}:continue
                    # Detector must be supported by a different current-image
                    # region, with joint appearance difference, not background.
                    for b in result['regions']:
                        if b is a:continue
                        _,coverage=box_overlap(b['bbox'],det['bbox'])
                        if coverage<.60:continue
                        ai=result['regions'].index(a);bi=result['regions'].index(b)
                        pair=next((p for p in hg.get('pairs',[]) if {p['a'],p['b']}=={ai,bi}),{})
                        if pair.get('different'):
                            result.update(usable=True,status='multi_class',reason='SPATIALLY_DISTINCT_YOLO_AND_OBJECT_MEMORY',
                                localized_sku=top['sku'],detector_label=det['label'])
                            return result
            independent=[r for r in active if r['object_evidence']['independent']]
            difference=any(p.get('different') for p in hg.get('pairs',[]))
            if not independent or hg.get('usable') and not difference:
                result.update(usable=True,status='no_additional_evidence',reason='CURRENT_REGIONS_APPEARANCE_CONSISTENT')
            else:result.update(usable=True,reason='CORROBORATED_BODIES_NOT_HOMOGENEOUS')
            return result
        except Exception as exc:
            result.update(reason='REGION_SEARCH_ERROR',error=type(exc).__name__);return result
        finally:result['analysis_ms']=(time.perf_counter()-start)*1000
