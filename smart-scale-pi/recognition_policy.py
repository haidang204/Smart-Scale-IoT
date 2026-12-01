"""Independent gates for cosine evidence; never compare it numerically to YOLO confidence."""
from collections import deque
from memory_diagnostics import memory_log
import time
import math
from dataclasses import dataclass


@dataclass(frozen=True)
class MemoryPreviewPolicy:
    """Opt-in tentative preview; never relax strong recognition or cart confirmation."""
    enabled: bool = False
    nearest: float = .90
    very_high: float = .95
    margin: float = .08

    @classmethod
    def from_environment(cls):
        from backend_service import _setting
        def number(key,default,floor):
            try:
                v=float(_setting(key) or default)
                return v if math.isfinite(v) and floor<=v<=1 else default
            except (ValueError,TypeError):return default
        return cls(_setting('PRODUCT_MEMORY_PREVIEW_ENABLED').lower() in {'1','true','yes','on'},
                   number('PRODUCT_MEMORY_PREVIEW_NEAREST',.90,.90),
                   number('PRODUCT_MEMORY_PREVIEW_VERY_HIGH',.95,.95),
                   number('PRODUCT_MEMORY_PREVIEW_MARGIN',.08,.08))


def memory_preview_evidence(policy, memory, geometry, prediction, products, valid_cycle, query_path):
    """Tentative experimental acceptance, not a proof of homogeneous foreground.

    Unknown/multiple regions and strong detector conflicts keep their old guard.
    A lone weak detection is not, by itself, evidence of an additional SKU.
    """
    memory=memory or {}
    ranked=sorted(memory.get('candidates') or [],key=lambda c:c.get('nearest_similarity',0),reverse=True)
    c=ranked[0] if ranked else {}
    nearest=c.get('nearest_similarity',0)
    margin=nearest-ranked[1].get('nearest_similarity',0) if len(ranked)>=2 else None
    result=dict(eligible=False,reason='DISABLED',candidate=c,nearest=nearest,
                mean=c.get('similarity'),margin=margin,sample_count=c.get('sample_count',0))
    def reject(reason):return {**result,'reason':reason}
    if not policy.enabled:return result
    if not c:return reject('MEMORY_UNAVAILABLE')
    if not valid_cycle:return reject('INVALID_CYCLE')
    from pathlib import Path
    if (not memory.get('preview_query_validated') or
            memory.get('query_image_path')!=str(Path(query_path).resolve())):
        return reject('QUERY_IMAGE_UNVERIFIED')
    if not c.get('nearest_identity_confirmed') or c.get('confirmed_identity_count',0)<1:
        return reject('UNCONFIRMED_NEAREST_VIEW')
    product=next((p for p in products if p.get('product_code')==c.get('product_code') and
                  type(p.get('id')) is int and p['id']==c.get('product_id')),None)
    if product is None:return reject('SKU_OR_PRODUCT_ID_MISMATCH')
    if not product.get('is_active',True):return reject('SKU_INACTIVE')
    if not math.isfinite(nearest) or nearest<policy.nearest:return reject('NEAREST_BELOW_PREVIEW_THRESHOLD')
    if margin is None or not math.isfinite(margin):return reject('MARGIN_UNAVAILABLE')
    if margin<policy.margin:return reject('LOW_NEAREST_MARGIN')
    if prediction.get('source_status')=='FAILED' or memory.get('source_status')=='YOLO_UNAVAILABLE':
        return reject('YOLO_FAILED_SCENE_UNVERIFIED')
    if (geometry['invalid_count'] or geometry['hard_mixed'] or geometry['ambiguous_classes'] or
            len(geometry['groups'])>1 or geometry['eligible_count']>1 or memory.get('bbox') is not None):
        return reject('UNRESOLVED_DETECTION_REGIONS')
    if not memory.get('scene_checked') or memory_object_scene(memory.get('objects',[]))!='single_or_unknown':
        return reject('UNRESOLVED_MEMORY_REGIONS')
    if any(o.get('status') in {'auto','suggest'} and o.get('candidate',{}).get('product_code')
           not in {None,c.get('product_code')} for o in memory.get('objects',[])):
        return reject('UNRESOLVED_MEMORY_REGIONS')
    if memory.get('mixture_checked'):
        return reject('MIXTURE_VERIFIER_GUARD_REQUIRED')
    if memory.get('status') in {'unknown','ambiguous','conflict','multi_class','uncertain_mixture'}:
        return reject('EXPLICIT_SCENE_UNCERTAINTY')
    if str(prediction.get('status','')).upper() in {'UNKNOWN','AMBIGUOUS','CONFLICT'}:
        return reject('EXPLICIT_SCENE_UNCERTAINTY')
    # Include every detector box, not just prediction top-1 confidence.
    detector_conf=max([prediction.get('confidence',0)]+[b['confidence'] for b in geometry['boxes']])
    from product_catalog import products_for_ai_label
    strong_boxes=[b for b in geometry['boxes'] if b['confidence']>=.65]
    if detector_conf>=.65:
        supported=bool(strong_boxes) and all(any(p.get('id')==product['id'] and
            p['product_code']==product['product_code'] for p in products_for_ai_label(b['label'],products))
            for b in strong_boxes)
        if not supported:return reject('STRONG_YOLO_CONFLICT_REQUIRES_VALIDATION')
    return {**result,'eligible':True,'reason':'VERY_HIGH_NEAREST_PREVIEW' if nearest>=policy.very_high
            else 'HIGH_NEAREST_WEAK_YOLO_PREVIEW','product':product}


def memory_conflict_preview_evidence(enabled, memory, geometry, prediction, products,
                                     valid_cycle, query_path, coverage, homogeneity=None):
    """Experimental conflict preview, gated independently of strong recognition.

    Foreground is a veto, not an identity classifier. A single compact region
    and consistent appearance are required in addition to correction history.
    """
    result=dict(eligible=False,reason='DISABLED')
    def reject(reason):return {**result,'reason':reason}
    if not enabled:return result
    if (not coverage.get('usable') or not coverage.get('memory_scene_eligible') or
            coverage.get('version') not in {'foreground_coverage_v1','foreground_coverage_v2'}):
        return reject('CONFLICT_SCENE_UNVERIFIED')
    if coverage.get('version')=='foreground_coverage_v2' and not (
            (homogeneity or {}).get('version')=='object_homogeneity_v1' and
            homogeneity.get('usable') and homogeneity.get('status')=='consistent'):
        return reject('CONFLICT_HOMOGENEITY_UNVERIFIED')
    if (geometry['hard_mixed'] or geometry['invalid_count'] or
            competing_region_evidence(geometry,memory)['region_hypotheses']!=1):
        return reject('CONFLICT_UNRESOLVED_REGIONS')
    # The single-region check above permits competing labels, not distinct
    # objects. Reuse all identity/query/catalog/source gates without treating
    # the detector's alternative labels as independent product identities.
    neutral_prediction={**prediction,'confidence':0,'detections':[]}
    evidence=memory_preview_evidence(MemoryPreviewPolicy(True,.90,.95,.10),memory,
        detection_geometry([]),neutral_prediction,products,valid_cycle,query_path)
    if not evidence['eligible']:return evidence
    c=evidence['candidate']
    if not math.isfinite(c.get('similarity',0)) or c.get('similarity',0)<.85:return reject('CONFLICT_MEAN_BELOW_THRESHOLD')
    if c.get('confirmed_capture_count',0)<2:return reject('CONFLICT_NEEDS_TWO_CONFIRMED_CAPTURES')
    from product_catalog import normalize_label
    corrections={normalize_label(v) for v in c.get('confirmed_corrected_labels',[])}
    conflicts={normalize_label(b['label']) for b in geometry['boxes'] if b['confidence']>=.65}
    if not conflicts or not conflicts.issubset(corrections):return reject('CONFLICT_CORRECTION_HISTORY_REQUIRED')
    return {**evidence,'reason':'CONFIRMED_CORRECTION_SINGLE_REGION_PREVIEW'}


@dataclass(frozen=True)
class MemoryPriorityPolicy:
    """Operator trial only. Independent from strong and original preview gates."""
    enabled: bool = False
    weak_nearest: float = .85
    medium_nearest: float = .88
    fair_nearest: float = .90
    margin: float = .10

    @classmethod
    def from_environment(cls):
        from backend_service import _setting
        values=[]
        for name,default in [('WEAK_NEAREST',.85),('MEDIUM_NEAREST',.88),('FAIR_NEAREST',.90),('MARGIN',.10)]:
            try:value=float(_setting('PRODUCT_MEMORY_PRIORITY_'+name) or default)
            except (ValueError,TypeError):value=default
            values.append(value if math.isfinite(value) and default<=value<=1 else default)
        return cls(_setting('PRODUCT_MEMORY_PRIORITY_PREVIEW_ENABLED').lower() in {'1','true','yes','on'},*values)


def memory_priority_preview_evidence(policy, memory, geometry, prediction, products,
                                     valid_cycle, query_path, scene):
    """Confirmed Memory may win below 0.80 YOLO, only after scene verification.

    No detector coverage requirement is imposed on an out-of-model product.
    Raw hard-mixed, invalid, source, object-Memory and identity vetoes remain.
    Higher YOLO confidence stays with the separate correction-history policy.
    """
    result=dict(eligible=False,reason='PRIORITY_DISABLED')
    if not policy.enabled:return result
    if geometry['invalid_count'] or geometry['hard_mixed']:
        return {**result,'reason':'PRIORITY_MIXED_OR_INVALID'}
    if geometry['ambiguous_classes'] and competing_region_evidence(geometry,memory)['region_hypotheses']>1:
        return {**result,'reason':'UNRESOLVED_CROSS_CLASS_REGIONS'}
    confidence=max([prediction.get('confidence',0)]+[b['confidence'] for b in geometry['boxes']])
    if not math.isfinite(confidence):return {**result,'reason':'INVALID_YOLO_CONFIDENCE'}
    band=('weak' if confidence<.45 else 'medium' if confidence<.65 else 'fair' if confidence<.80
          else 'strong' if confidence<.90 else 'very_strong')
    result.update(yolo_band=band,yolo_confidence=confidence)
    if confidence>=.80:return {**result,'reason':'HIGH_YOLO_REQUIRES_CONFLICT_PREVIEW'}
    if scene.get('version')!='foreground_scene_v1' or not scene.get('eligible'):
        return {**result,'reason':scene.get('reason','PRIORITY_SCENE_UNVERIFIED')}
    threshold=policy.weak_nearest if confidence<.45 else policy.medium_nearest if confidence<.65 else policy.fair_nearest
    # Reuse every confirmed identity, query, catalog, source and local-Memory
    # gate. Only detector-region arbitration is supplied by scene evidence.
    neutral={**prediction,'confidence':0,'detections':[]}
    evidence=memory_preview_evidence(MemoryPreviewPolicy(True,threshold,.95,policy.margin),
        memory,detection_geometry([]),neutral,products,valid_cycle,query_path)
    return {**evidence,'threshold':threshold,'yolo_confidence':confidence,'yolo_band':band,
            'reason':'CONFIRMED_MEMORY_COHERENT_SCENE_PREVIEW' if evidence['eligible'] else evidence['reason']}


def yolo_ui_eligible(detection, memory, products, verification=None):
    """UI candidate thresholds do not filter raw geometry/detection evidence."""
    confidence=detection.get('confidence',0)
    if confidence<.45:return False
    if confidence>=.65:return True
    from product_catalog import products_for_ai_label
    mapped={(p.get('id'),p['product_code']) for p in products_for_ai_label(detection.get('label'),products)}
    if any((c.get('product_id'),c.get('product_code')) in mapped and
           c.get('confirmed_identity_count',0)>=1 and c.get('nearest_similarity',0)>=.80
           for c in (memory or {}).get('candidates',[])):return True
    return bool((verification or {}).get('usable') and any(
        r.get('bbox')==detection.get('bbox') and r.get('coherent_foreground') is True and
        r.get('foreground_fraction',0)>=.15 for r in verification.get('rows',[])))


@dataclass(frozen=True)
class Fusion70Policy:
    """Separate operator trial; detection/strong recognition remain unchanged."""
    enabled: bool = False
    yolo_threshold: float = .70
    memory_threshold: float = .70
    margin: float = .10
    background_free: bool = False
    region_aware: bool = False

    @classmethod
    def from_environment(cls):
        from backend_service import _setting
        background_free=_setting('PRODUCT_MEMORY_BACKGROUND_FREE_ENABLED').lower() in {'1','true','yes','on'}
        return cls(enabled=background_free or _setting('PRODUCT_MEMORY_FUSION_70_ENABLED').lower() in {'1','true','yes','on'},
                   background_free=background_free,
                   region_aware=background_free and _setting('PRODUCT_MEMORY_REGION_AWARE_ENABLED').lower() in {'1','true','yes','on'})


def fusion70_decision(policy, memory, geometry, prediction, products, valid_cycle, query_path,
                      coverage, homogeneity, scene):
    """One terminal decision table after scene/quality validation.

    Identity disagreement is a customer choice, not proof of multiple products.
    A missing detector is normal; a failed source/scene verifier is not proof
    of homogeneous contents. No score is interpreted as the other model's probability.
    """
    from product_catalog import products_for_ai_label
    result=dict(mode='FUSION_70_BACKGROUND_FREE' if policy.background_free else 'FUSION_70' if policy.enabled else 'LEGACY',decision='DISABLED',
        scene_status='UNVERIFIED',image_quality_status='UNASSESSED',yolo_eligible=False,
        memory_eligible=False,options=[],reason='DISABLED')
    ranked=sorted((memory or {}).get('candidates') or [],key=lambda c:c.get('nearest_similarity',0),reverse=True)
    first=ranked[0] if ranked else {}
    result.update(memory_top1=first.get('product_code'),memory_nearest=first.get('nearest_similarity'),
        memory_mean=first.get('similarity'),memory_sample_count=first.get('sample_count',0),
        memory_margin=(first.get('nearest_similarity',0)-ranked[1].get('nearest_similarity',0)) if len(ranked)>1 else None)
    def stop(decision,reason,**fields):return {**result,'decision':decision,'reason':reason,**fields}
    if not policy.enabled:return result
    if not valid_cycle:return stop('INVALID','INVALID_CYCLE_OR_CAPTURE')
    try:
        confidence=float(prediction.get('confidence',0))
        if not math.isfinite(confidence) or not 0<=confidence<=1:raise ValueError('Invalid confidence')
    except (ValueError,TypeError):return stop('SCENE_UNCERTAIN','INVALID_YOLO_CONFIDENCE')
    if geometry['hard_mixed'] or memory_object_scene((memory or {}).get('objects',[]))=='multi_class':
        return stop('MULTI_CLASS','DISTINCT_SUPPORTED_SKUS',scene_status='MULTI_SKU')
    if geometry['invalid_count']:return stop('SCENE_UNCERTAIN','INVALID_DETECTION_GEOMETRY')
    if not policy.background_free and (prediction.get('source_status')=='FAILED' or (memory or {}).get('source_status')=='YOLO_UNAVAILABLE'):
        return stop('SCENE_UNCERTAIN','YOLO_SOURCE_FAILED')
    if (memory or {}).get('mixture_checked'):
        return stop('MULTI_CLASS' if memory.get('status')=='multi_class' else 'SCENE_UNCERTAIN',
                    'EXISTING_MIXTURE_VERIFIER_GUARD')
    if homogeneity.get('usable') and homogeneity.get('reason')=='REGION_APPEARANCE_DISAGREEMENT':
        return stop('SCENE_UNCERTAIN','REGION_APPEARANCE_DISAGREEMENT')
    if policy.background_free:
        quality=prediction.get('image_quality') or {}
        if not quality.get('usable'):
            return stop('IMAGE_QUALITY_UNCERTAIN',quality.get('reason','IMAGE_UNVERIFIED'),
                        image_quality_status=quality.get('status','INVALID_IMAGE'))
        if policy.region_aware:
            regions=prediction.get('region_fusion') or {}
            if not regions.get('usable'):
                return stop('SCENE_UNCERTAIN',regions.get('reason','REGION_SEARCH_UNAVAILABLE'),image_quality_status='VALID')
            if regions.get('status')=='multi_class':
                return stop('MULTI_CLASS',regions['reason'],scene_status='MULTI_SKU',image_quality_status='VALID')
            if regions.get('status')!='no_additional_evidence':
                return stop('SCENE_UNCERTAIN',regions.get('reason','UNVERIFIED_INDEPENDENT_REGIONS'),image_quality_status='VALID')
        hypotheses=competing_region_evidence(geometry,memory)['region_hypotheses']
        if hypotheses>1 and (not homogeneity.get('usable') or homogeneity.get('status')!='consistent'):
            return stop('SCENE_UNCERTAIN',homogeneity.get('reason','OBJECT_REGIONS_UNVERIFIED'),image_quality_status='VALID')
        if geometry['ambiguous_classes'] and hypotheses>1:
            return stop('SCENE_UNCERTAIN','UNRESOLVED_DISTINCT_CLASS_REGIONS',image_quality_status='VALID')
    elif not coverage.get('usable'):
        return stop('IMAGE_QUALITY_UNCERTAIN',coverage.get('reason','CALIBRATION_UNAVAILABLE'),
                    image_quality_status='UNVERIFIED_REFERENCE_OR_LIGHTING')
    if not policy.background_free and coverage.get('boundary'):
        if (coverage.get('boundary_evidence_version')=='boundary_provenance_v1' and
                not coverage.get('clipping_suspected')):
            return stop('IMAGE_QUALITY_UNCERTAIN','BOUNDARY_FOREGROUND_SOURCE_UNVERIFIED',
                        image_quality_status='UNVERIFIED_BOUNDARY_SOURCE')
        return stop('IMAGE_QUALITY_UNCERTAIN','POSSIBLE_CLIPPING_OR_EDGE_FOREGROUND',
                    image_quality_status='POSSIBLE_CLIPPING')
    if not policy.background_free and geometry['ambiguous_classes'] and competing_region_evidence(geometry,memory)['region_hypotheses']>1:
        return stop('SCENE_UNCERTAIN','UNRESOLVED_DISTINCT_CLASS_REGIONS',image_quality_status='VALID')
    if not policy.background_free and not homogeneity.get('usable'):
        return stop('SCENE_UNCERTAIN','HOMOGENEITY_UNAVAILABLE',image_quality_status='VALID')
    no_disagreement=(homogeneity.get('status') in {'consistent','not_applicable'} or
        homogeneity.get('reason')=='OVERLAPPING_REGIONS_UNVERIFIED' and scene.get('eligible'))
    if not policy.background_free and not no_disagreement:return stop('SCENE_UNCERTAIN',homogeneity.get('reason','APPEARANCE_UNVERIFIED'),image_quality_status='VALID')
    scene_verified=(scene.get('version')=='foreground_scene_v1' and scene.get('eligible') or
        homogeneity.get('status')=='consistent' and (coverage.get('status')=='verified' or
        coverage.get('attached_shadow_residual_only') and homogeneity.get('strong_pair_agreement')))
    if not policy.background_free and not scene_verified:return stop('SCENE_UNCERTAIN','FOREGROUND_SCENE_UNVERIFIED',image_quality_status='VALID')
    if memory_object_scene((memory or {}).get('objects',[]))!='single_or_unknown':
        return stop('SCENE_UNCERTAIN','CONFLICTING_LOCAL_MEMORY',image_quality_status='VALID')
    result.update(scene_status='NO_DETECTED_MIXTURE_EVIDENCE' if policy.background_free else 'VERIFIED_FOR_TENTATIVE_PREVIEW',image_quality_status='VALID')
    identity_memory=None if (memory or {}).get('source_status')=='FAILED' else memory
    identity_prediction={**prediction,'confidence':0,'detections':[]}
    if policy.background_free:
        # Source availability is logged independently. A YOLO exception must
        # not invalidate a successfully decoded, cycle-bound Memory query.
        identity_prediction['source_status']='OK'
    evidence=memory_preview_evidence(MemoryPreviewPolicy(True,policy.memory_threshold,.95,policy.margin),
        identity_memory,detection_geometry([]),identity_prediction,products,True,query_path)
    result.update(memory_eligible=evidence['eligible'],memory_nearest=evidence.get('nearest'),
        memory_mean=evidence.get('mean'),memory_margin=evidence.get('margin'),
        memory_top1=evidence.get('candidate',{}).get('product_code'),memory_reason=evidence['reason'])
    if evidence['reason'] in {'UNRESOLVED_MEMORY_REGIONS','MIXTURE_VERIFIER_GUARD_REQUIRED','EXPLICIT_SCENE_UNCERTAINTY'}:
        return stop('SCENE_UNCERTAIN',evidence['reason'])
    options={}
    for box in geometry['boxes']:
        if box['confidence']<policy.yolo_threshold:continue
        for product in products_for_ai_label(box['label'],products):
            if product.get('is_active',True):
                options[product['product_code']]=dict(product=product,evidence=dict(evidence_source='YOLO',
                    yolo_confidence=box['confidence'],decision_reason='FUSION_70_CUSTOMER_CHOICE'))
    result['yolo_eligible']=bool(options)
    if evidence['eligible']:
        product=evidence['product']
        memory_option=dict(product=product,evidence={**evidence['candidate'],
            'evidence_source':'MEMORY_NEAREST','decision_reason':'FUSION_70_CUSTOMER_CHOICE'})
        if not options:return stop('PREVIEW','FUSION_70_MEMORY_ONLY',product=product,source='MEMORY_PREVIEW')
        if set(options)=={product['product_code']}:
            return stop('PREVIEW','FUSION_70_IDENTITY_AGREEMENT',product=product,source='FUSION_AGREEMENT')
        options[product['product_code']]=memory_option
        return stop('IDENTITY_UNCERTAIN','FUSION_70_SOURCE_DISAGREEMENT',options=list(options.values()))
    if evidence['reason']=='QUERY_IMAGE_UNVERIFIED':
        return stop('IMAGE_QUALITY_UNCERTAIN',evidence['reason'],image_quality_status='UNVERIFIED_QUERY')
    if (evidence['reason'] in {'SKU_INACTIVE','SKU_OR_PRODUCT_ID_MISMATCH','UNCONFIRMED_NEAREST_VIEW'} and
            math.isfinite(evidence.get('nearest',0)) and evidence.get('nearest',0)>=policy.memory_threshold):
        # Invalid Memory cannot acquire a new identity through YOLO fallback.
        return stop('IDENTITY_UNCERTAIN',evidence['reason'],options=list(options.values()))
    if len(options)==1:
        product=next(iter(options.values()))['product']
        return stop('PREVIEW','FUSION_70_YOLO_ONLY',product=product,source='YOLO')
    return stop('IDENTITY_UNCERTAIN','FUSION_70_VARIETY_OR_LOW_EVIDENCE',options=list(options.values()))


def confidence_band(confidence, strong_threshold=.65):
    """Descriptive tiers; the detector's 0.25 cutoff remains unchanged.

    The midpoint separates weak/medium hypotheses, not product acceptance.
    Neither weak nor medium evidence is removed on this classification alone.
    """
    try:
        value = float(confidence)
        if not math.isfinite(value):return 'invalid'
        if value < .25:return 'below_detector'
        if value >= strong_threshold:return 'strong'
        return 'weak' if value < (.25+strong_threshold)/2 else 'medium'
    except (ValueError, TypeError):
        return 'invalid'


def resolve_weak_class_conflict(geometry, memory, verification, strong_threshold=.65):
    """Let calibrated weak-region evidence and existing Memory gates be judged together."""
    if geometry['hard_mixed'] or geometry['invalid_count']:
        return dict(action='keep_guard', reason='STRONG_MIXTURE_OR_INVALID_GEOMETRY')
    if (memory or {}).get('mixture_checked'):
        return dict(action='keep_guard', reason='MIXTURE_VERIFIER_GUARD_REQUIRED')
    strong_labels={b['label'] for b in geometry['boxes'] if confidence_band(b['confidence'],strong_threshold)=='strong'}
    if len(strong_labels)!=1:
        return dict(action='keep_guard', reason='NO_UNIQUE_STRONG_PRIMARY_LABEL')
    primary=next(iter(strong_labels))
    alternatives=[b for b in geometry['boxes'] if b['label']!=primary]
    if not alternatives:
        return dict(action='keep_guard', reason='NO_CLASS_CONFLICT')
    if any(confidence_band(b['confidence'],strong_threshold)!='weak' for b in alternatives):
        return dict(action='keep_guard', reason='MEDIUM_OR_STRONG_CLASS_CONFLICT')
    if not verification or not verification.get('usable'):
        return dict(action='keep_guard', reason='BACKGROUND_NOT_VERIFIED')
    # Match observations by geometry, never by a preferred label or list position.
    rows=verification.get('rows',[])
    if any(not any(r.get('background_consistent') is True and r.get('band')=='weak' and
                   r.get('bbox')==b['bbox'] for r in rows) for b in alternatives):
        return dict(action='keep_guard', reason='WEAK_BOX_HAS_FOREGROUND_OR_UNKNOWN')
    scene=memory_object_scene((memory or {}).get('objects',[]))
    if scene!='single_or_unknown':
        return dict(action='keep_guard', reason='CONFLICTING_MEMORY_REGIONS')
    candidate=(memory or {}).get('candidate') or {}
    sufficient=(single_cycle_memory(memory) or memory_proposal(memory) or
                memory_evidence_reason(memory)=='ACCEPTED')
    return dict(action='continue_memory' if sufficient else 'manual',
                reason='VERIFIED_WEAK_BACKGROUND_MEMORY_READY' if sufficient else
                       'VERIFIED_WEAK_BACKGROUND_MEMORY_INSUFFICIENT',
                sku=candidate.get('product_code'), primary_label=primary)


def box_overlap(a, b):
    """IoU and intersection/smaller-area; containment is not spatial separation."""
    intersection=max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))
    area_a=(a[2]-a[0])*(a[3]-a[1]);area_b=(b[2]-b[0])*(b[3]-b[1])
    return intersection/(area_a+area_b-intersection),intersection/min(area_a,area_b)


def separate_boxes(a, b):
    iou,containment=box_overlap(a,b)
    return iou<=.10 and containment<=.25


def detection_geometry(detections, strong_threshold=.65):
    """Group overlapping same-class hypotheses; counts alone never establish SKU count.

    Worker labels are mapped back to its validated class table. Optional class_id
    must agree; no worker protocol or model weights are changed here.
    """
    from ai_worker import CLASS_NAMES
    from product_catalog import normalize_label
    ids={name:identifier for identifier,name in CLASS_NAMES.items()}
    boxes=[];invalid=0
    for detection in detections:
        try:
            label=normalize_label(detection.get('label'))
            confidence=float(detection.get('confidence',0))
            box=list(map(float,detection['bbox']))
            if (len(box)!=4 or not all(math.isfinite(v) for v in box+[confidence]) or
                    box[2]<=box[0] or box[3]<=box[1] or not label):raise ValueError('invalid box')
            identifier=ids.get(label)
            if 'class_id' in detection and detection['class_id']!=identifier:raise ValueError('class ID mismatch')
            if confidence>=.25:boxes.append(dict(label=label,class_id=identifier,confidence=confidence,bbox=box))
        except (KeyError,TypeError,ValueError,OverflowError):invalid+=1
    parents=list(range(len(boxes)))
    def root(index):
        while parents[index]!=index:index=parents[index]
        return index
    overlaps=[]
    for i,a in enumerate(boxes):
        for j,b in enumerate(boxes[:i]):
            iou,containment=box_overlap(a['bbox'],b['bbox'])
            overlaps.append(iou)
            if a['label']==b['label'] and (iou>=.25 or containment>=.60):parents[root(i)]=root(j)
    grouped={}
    for i,box in enumerate(boxes):grouped.setdefault(root(i),[]).append(box)
    groups=[]
    for members in grouped.values():
        best=max(members,key=lambda item:item['confidence'])
        groups.append({**best,'member_count':len(members),'bbox':[
            min(m['bbox'][0] for m in members),min(m['bbox'][1] for m in members),
            max(m['bbox'][2] for m in members),max(m['bbox'][3] for m in members)]})
    groups.sort(key=lambda item:item['confidence'],reverse=True)
    distinct_pairs=[(a,b) for i,a in enumerate(boxes) for b in boxes[:i] if a['label']!=b['label']]
    hard_mixed=any(min(a['confidence'],b['confidence'])>=strong_threshold and
        separate_boxes(a['bbox'],b['bbox']) for a,b in distinct_pairs)
    return dict(boxes=boxes,groups=groups,raw_count=len(detections),eligible_count=len(boxes),
        class_count=len({b['label'] for b in boxes}),class_ids=sorted({b['class_id'] for b in boxes if b['class_id'] is not None}),
        max_iou=max(overlaps,default=0),overlapping_pairs=sum(v>=.25 for v in overlaps),
        hard_mixed=hard_mixed,ambiguous_classes=bool(distinct_pairs and not hard_mixed),invalid_count=invalid)


def memory_object_scene(objects):
    """Weak/overlapping crop disagreement is uncertainty, not proof of multiple SKUs."""
    candidates=[r for r in objects if r.get('candidate') and r.get('status') in {'auto','suggest'}]
    codes={r['candidate']['product_code'] for r in candidates}
    if len(codes)<=1:return 'single_or_unknown'
    strong=[r for r in candidates if memory_evidence_reason(r)=='ACCEPTED' and r.get('bbox')]
    if any(a['candidate']['product_code']!=b['candidate']['product_code'] and
            separate_boxes(a['bbox'],b['bbox']) for i,a in enumerate(strong) for b in strong[:i]):return 'multi_class'
    return 'uncertain'


def competing_region_evidence(geometry, memory):
    """Shadow evidence only: a region hypothesis is never an object/purity count.

    Require all pairs to have similar extents; connected-component chaining and
    containment of a small box cannot merge hypotheses. These geometry cutoffs
    describe competition, not calibrated SKU acceptance. Keep raw guards intact.
    """
    boxes=geometry['boxes']
    def compatible(a,b):
        iou,containment=box_overlap(a['bbox'],b['bbox'])
        return iou>=.85 and containment>=.95
    clusters=[]
    for index,box in enumerate(boxes):
        cluster=next((c for c in clusters if all(compatible(box,boxes[j]) for j in c)),None)
        if cluster is None:clusters.append([index])
        else:cluster.append(index)
    competition=any(len({boxes[i]['label'] for i in c})>1 for c in clusters)
    scene=memory_object_scene((memory or {}).get('objects',[]))
    blocked=(geometry['invalid_count'] or geometry['hard_mixed'] or scene!='single_or_unknown'
             or (memory or {}).get('mixture_checked'))
    candidate=(memory or {}).get('candidate') or {}
    ready=memory_proposal(memory) or single_cycle_memory(memory)
    reason=('DISTINCT_OR_UNVERIFIED_REGIONS' if blocked or len(clusters)!=1 else
            'COMPETING_LABELS_MEMORY_RETRIEVED' if competition and ready else
            'COMPETING_LABELS_MEMORY_INSUFFICIENT' if competition else 'NO_CROSS_CLASS_COMPETITION')
    return dict(mode='shadow',region_hypotheses=len(clusters),competing_labels=competition,
                clusters=clusters,reason=reason,memory_sku=candidate.get('product_code'),
                memory_ready=bool(ready),strong_memory=single_cycle_memory(memory),
                purity_verified=False,action='keep_guard',
                deployment_gate='MISSING_INDEPENDENT_NEGATIVE_AND_OCCLUSION_VALIDATION')


class MemoryVotes:
    def __init__(self):
        self.votes=deque(maxlen=2)

    def reject_cycle(self, cycle_id, reason):
        """Keep earlier history but an unresolved cycle cannot bridge two good votes."""
        self.votes=deque((v for v in self.votes if v[0]!=cycle_id),maxlen=2)
        self.votes.append((cycle_id,None,time.monotonic()))
        self.last_reason='SCENE_UNRESOLVED'
        self.last_diagnostic=dict(cycle=cycle_id,sku=None,evidence_reason=reason,
            reason=self.last_reason,cycles=len(self.votes),matching_cycles=0,
            consistent=False,window_seconds=120)
        memory_log('FUSION',**self.last_diagnostic)

    def observe(self, cycle_id, result):
        candidate=(result or {}).get('candidate') or {}
        reason=memory_evidence_reason(result)
        # Keep the existing decision gates independent of diagnostic labels.
        strong=bool(result and result.get('status')=='auto' and
            candidate.get('similarity',0)>=.95 and candidate.get('sample_count',0)>=3 and
            candidate.get('support_count',0)>=3 and result.get('margin',0)>=.08)
        code=(candidate.get('product_id'),candidate.get('product_code')) if strong else None
        now=time.monotonic()
        if not self.votes or self.votes[-1][0]!=cycle_id:
            self.votes.append((cycle_id,code,now))
        stable=bool(strong and len(self.votes)==2 and all(c==code and now-t<=120 for _,c,t in self.votes))
        self.last_reason='ACCEPTED' if stable else 'INCONSISTENT_CYCLES' if strong else reason
        self.last_diagnostic=dict(cycle=cycle_id,sku=candidate.get('product_code'),
            evidence_reason=reason,reason=self.last_reason,cycles=len(self.votes),
            matching_cycles=sum(c==code and c is not None and now-t<=120 for _,c,t in self.votes),
            consistent=stable,window_seconds=120)
        memory_log('FUSION',**self.last_diagnostic)
        return stable


def memory_evidence_reason(result):
    result=result or {};candidate=result.get('candidate') or {}
    threshold=.95
    minimum=3
    support=3
    margin=.08
    if not candidate:return result.get('reason','NOT_ENOUGH_SAMPLES')
    if candidate.get('sample_count',0)<minimum:return 'NOT_ENOUGH_SAMPLES'
    if result.get('status')!='auto' or candidate.get('similarity',0)<threshold:
        if result.get('margin',0)<margin:return 'LOW_MARGIN'
        return 'LOW_SIMILARITY'
    if candidate.get('support_count',0)<support:return 'LOW_SIMILARITY'
    if result.get('margin',0)<margin:return 'LOW_MARGIN'
    return 'ACCEPTED'


def single_cycle_memory(result):
    """A single weighing still requires three distinct, identity-bound strong views."""
    candidate=(result or {}).get('candidate') or {}
    return bool((result or {}).get('single_cycle_eligible') and
                candidate.get('confirmed_support',0)>=3 and
                candidate.get('confirmed_capture_support',0)>=3 and
                memory_evidence_reason(result)=='ACCEPTED')


def memory_proposal(result):
    """Tentative preview only: retain the existing 0.80/0.08 suggestion floors."""
    candidate=(result or {}).get('candidate') or {}
    return bool((result or {}).get('proposal_eligible') and
                candidate.get('confirmed_identity_count',0)>=1 and
                candidate.get('nearest_similarity',0)>=max(.80,result.get('suggest_threshold',.80)) and
                result.get('proposal_margin',0)>=.08)


def valid_stable_weight(weight):
    """Only a finite positive measured weight can back a manual selection."""
    import math
    if isinstance(weight, bool):
        return False
    try:
        value = float(weight)
        return math.isfinite(value) and value > 0
    except (ValueError, TypeError, OverflowError):
        return False
