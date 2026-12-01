"""One weighing cycle: recognize, preview, confirm once into a durable local cart."""

import logging
import hashlib
import os
import json
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from backend_service import _setting
from cart_service import CartService, CartError
from product_catalog import normalize_label, products_for_ai_label
from recognition_policy import (MemoryVotes, valid_stable_weight, memory_evidence_reason,
                                detection_geometry, memory_object_scene, separate_boxes,
                                single_cycle_memory, memory_proposal, box_overlap, resolve_weak_class_conflict,
                                competing_region_evidence, MemoryPreviewPolicy, memory_preview_evidence,
                                yolo_ui_eligible)
from memory_diagnostics import memory_log


ROOT = Path(__file__).resolve().parent
IMAGE_DIR = ROOT / "images"
LEARNED_SAMPLES_DIR = ROOT / "learned_samples"
SAFE_CODE = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")
SAMPLE_WRITE_LOCK = threading.Lock()
MAX_SAMPLES_PER_SKU = 50
MAX_SAMPLES_TOTAL = 5000


def save_learned_sample(product, image_path, ai_label, confidence, *, confirmation=None):
    """Copy a real cycle JPEG and its confirmation metadata; never touch the original."""
    code = product["product_code"]
    if not isinstance(code, str) or not SAFE_CODE.fullmatch(code):
        raise ValueError("Unsafe product code")
    if not isinstance(image_path, str):
        raise ValueError("Missing source image")
    source = ROOT / image_path
    if source.resolve().parent != IMAGE_DIR.resolve() or source.suffix.lower() not in {".jpg", ".jpeg"}:
        raise ValueError("Invalid source image path")
    content=source.read_bytes()
    if not content.startswith(b"\xff\xd8\xff") or not content.endswith(b"\xff\xd9"):
        raise ValueError("Invalid source JPEG")
    destination_dir = LEARNED_SAMPLES_DIR / code
    destination_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(content).hexdigest()
    # Refuse growth instead of deleting or evicting existing customer evidence.
    with SAMPLE_WRITE_LOCK:
        existing = list(destination_dir.glob('*.jpg')) + list(destination_dir.glob('*.jpeg'))
        for previous in existing:
            if hashlib.sha256(previous.read_bytes()).hexdigest() == digest:
                memory_log('SAMPLE', sample_saved=False, sku=code, reason='DUPLICATE_IMAGE')
                logging.info('SAMPLE_SAVED=False SKU=%s DECISION_REASON=DUPLICATE_IMAGE', code)
                return None
        total = sum(1 for p in LEARNED_SAMPLES_DIR.glob('*/*') if p.suffix.lower() in {'.jpg','.jpeg'})
        if len(existing) >= MAX_SAMPLES_PER_SKU or total >= MAX_SAMPLES_TOTAL:
            logging.warning('SAMPLE_SAVED=False SKU=%s DECISION_REASON=SAMPLE_LIMIT', code)
            return None
        return _write_learned_sample(product, image_path, ai_label, confidence,
                                     source, destination_dir, digest, confirmation)


def _write_learned_sample(product, image_path, ai_label, confidence,
                          source, destination_dir, digest, confirmation):
    stem = f"{datetime.now(timezone.utc):%Y%m%d_%H%M%S_%f}_{uuid4().hex[:8]}"
    saved = destination_dir / f"{stem}.jpg"
    metadata_path = destination_dir / f"{stem}.json"
    try:
        shutil.copyfile(source, saved)
        with saved.open('rb') as stream:
            os.fsync(stream.fileno())
        metadata = {
            "product_code": product['product_code'],
            "product_id": product.get("id"),
            "product_name": product["name"],
            "confirmed_at": datetime.now(timezone.utc).isoformat(),
            "source_image": image_path,
            "saved_sample": saved.relative_to(ROOT).as_posix() if saved.is_relative_to(ROOT) else str(saved),
            "ai_label_predicted": ai_label,
            "ai_label": product.get('ai_label'),
            "ai_confidence": confidence,
            "image_sha256": digest,
            "confirmation": confirmation or {},
            "confirmation_type": "manual_product_selection",
        }
        with metadata_path.open('w', encoding='utf-8') as stream:
            json.dump(metadata, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(destination_dir, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(directory)
        finally: os.close(directory)
    except (OSError, TypeError, ValueError):
        saved.unlink(missing_ok=True)
        metadata_path.unlink(missing_ok=True)
        raise
    return saved


def confidence_threshold():
    try:
        value = float(_setting("AI_CONFIDENCE_THRESHOLD") or "0.65")
        if 0 <= value <= 1:
            return value
    except ValueError:
        pass
    return 0.65


class KioskFlow:
    def __init__(self, ui, backend, products, require_confirmation=True, save_samples=True, cart=None, bbox_policy=None,
                 retrieval_ui=False, preview_policy=None, coverage_enabled=None, conflict_preview_enabled=None,
                 homogeneity_enabled=None, priority_policy=None, fusion70_policy=None, yolo_only=False):
        self.ui, self.backend = ui, backend
        self.yolo_only = yolo_only
        # Production does not consult experimental environment flags.
        if yolo_only:
            from recognition_policy import MemoryPriorityPolicy, Fusion70Policy
            retrieval_ui = False
            save_samples = False
            preview_policy = MemoryPreviewPolicy()
            priority_policy = MemoryPriorityPolicy()
            fusion70_policy = Fusion70Policy()
            coverage_enabled = conflict_preview_enabled = homogeneity_enabled = False
            bbox_policy = 'legacy'
            from yolo_only import saleable_products
            products = saleable_products(products)
        self.retrieval_ui = retrieval_ui
        self.preview_policy=preview_policy or MemoryPreviewPolicy.from_environment()
        self._preview_diagnostic={}
        from recognition_policy import MemoryPriorityPolicy
        self.priority_policy=priority_policy or MemoryPriorityPolicy.from_environment()
        from recognition_policy import Fusion70Policy
        self.fusion70_policy=fusion70_policy or Fusion70Policy.from_environment()
        self._fusion_choices=[]
        self._fusion70_diagnostic={}
        self.coverage_enabled=(_setting('PRODUCT_MEMORY_COVERAGE_ENABLED').lower() in {'1','true','yes','on'}
            if coverage_enabled is None else coverage_enabled)
        self.conflict_preview_enabled=(_setting('PRODUCT_MEMORY_CONFLICT_PREVIEW_ENABLED').lower() in {'1','true','yes','on'}
            if conflict_preview_enabled is None else conflict_preview_enabled)
        self.homogeneity_enabled=(_setting('PRODUCT_MEMORY_HOMOGENEITY_ENABLED').lower() in {'1','true','yes','on'}
            if homogeneity_enabled is None else homogeneity_enabled)
        logging.info('Memory Preview enabled=%s nearest=%s very_high=%s margin=%s; '
                     'strong gates unchanged; Add required',self.preview_policy.enabled,
                     self.preview_policy.nearest,self.preview_policy.very_high,self.preview_policy.margin)
        self.reference_products = list(products)
        self.products = [p for p in products if p.get("is_active", True)]
        self.memory_votes = MemoryVotes()
        mode = bbox_policy if bbox_policy is not None else _setting('PRODUCT_MEMORY_BBOX_POLICY')
        self.bbox_policy = mode if mode in {'legacy','shadow','enabled'} else 'shadow'
        self.catalog_revision = None
        self.require_confirmation = True  # Customer confirmation is mandatory for every addition.
        self.cart = cart if cart is not None else (getattr(ui, "cart", None) or CartService(":memory:"))
        self.cycle_token = None
        self._tray_empty = False
        self.save_samples = save_samples
        self._lock = threading.RLock()
        self.cycle_id = 0
        self.captured = False
        self.transaction_submitted = False
        self.phase = "IDLE"
        self.weight_g = None
        self.image_path = None
        self.confidence = 0.0
        self.ai_label = None
        self.candidate = None
        self.final_product_code = None
        self.selection_restricted = False
        self.session_id = None
        self.on_checkout = None
        self.on_retry = None
        self.on_sample_saved = None
        self.sample_validator = None
        self.suggested_codes = set()
        self.memory_result = None
        self.recognized_products = []
        self.mixture_blocked = False
        self.single_type_confirmed = False
        self._banana_debug_logged = False
        # On restart with an existing cart, require EMPTY before a fresh weighing.
        self.captured = bool(self.cart.snapshot()["consumed_cycles"])
        if self.captured and self.ui:
            self.ui.set_error("Giỏ đã được khôi phục", "Nhấc vật khỏi cân rồi cân lượt mới.")

    def catalog_snapshot(self):
        with self._lock:
            return list(self.reference_products)

    def apply_catalog(self, products, revision):
        """One lock replaces mappings; no cart/order/sample writes on catalog changes."""
        with self._lock:
            if self.yolo_only:
                from yolo_only import saleable_products
                products = saleable_products(products)
            old = self.candidate
            self.reference_products = list(products)
            self.suggested_codes = set()
            self.products = [p for p in products if p.get("is_active", True)]
            self.catalog_revision = revision
            logging.info("Catalog applied revision=%s reference=%s saleable=%s",revision,len(self.reference_products),len(self.products))
            if self.ui:
                self.ui.set_catalog(self.products)
            replacement = next((p for p in self.products if old and
                p["product_code"]==old["product_code"] and p.get("id")==old.get("id")),None)
            if old and self.phase=="PREVIEW" and (replacement is None or replacement != old):
                self.candidate = None
                self.phase = "LOW_CONFIDENCE"
                if self.ui:self.ui.set_low_confidence(self.products,self.weight_g)
            elif self.ui and self.phase in {"MANUAL_CATALOG","LOW_CONFIDENCE","SELECT_PRODUCT"}:
                if self.phase=="MANUAL_CATALOG":self.ui.set_manual_catalog(self.products,self.weight_g)
                elif self.phase=="LOW_CONFIDENCE":self.ui.set_low_confidence(self.products,self.weight_g)
                else:self.ui.set_select_product(products_for_ai_label(self.ai_label,self.products),self.ai_label,self.weight_g)

    def _checkout_issues(self, cart):
        by_code={p["product_code"]:p for p in self.products}
        issues=[]
        for item in cart["items"]:
            product=by_code.get(item["product_code"])
            if product is None or product.get("id")!=item.get("product_id"):
                issues.append(item["product_name"]+": hiện không bán hoặc danh mục đã thay đổi")
            elif product["price_per_kg"]!=item["price_per_kg"]:
                issues.append(item["product_name"]+": giá đã đổi; giỏ vẫn giữ giá cũ, cần kiểm tra trước khi chốt")
        return issues

    def empty(self):
        with self._lock:
            self._tray_empty = True
            self.cart.ensure_active()
            self.cycle_token = None
            if self.ui:
                self.ui.set_cycle_token(None)
            self.cycle_id += 1
            self.captured = False
            self.transaction_submitted = False
            self.phase = "IDLE"
            self.weight_g = self.image_path = self.candidate = self.final_product_code = None
            self.ai_label = None
            self.confidence = 0.0
            self.selection_restricted = False
            self.memory_result = None
            self.recognized_products = []
            self.mixture_blocked = False
            self.single_type_confirmed = False
            self._manual_selection = False
            self.suggested_codes = set()
            if self.ui:
                self.ui.set_idle()

    def moving(self):
        with self._lock:
            self._tray_empty = False
            if self.captured and not self.transaction_submitted and self.phase in {
                    "PREVIEW", "LOW_CONFIDENCE", "MANUAL_CATALOG", "SELECT_PRODUCT", "RECOGNIZING", "UNCERTAIN_MIXTURE"}:
                self.cycle_id += 1
                self.captured = False
                self.candidate = None
                self.cycle_token = None
                self.weight_g = None
                self.mixture_blocked = False
                self.single_type_confirmed = False
                self._manual_selection = False
                self.phase = "WEIGHING"
                if self.ui:
                    self.ui.set_cycle_token(None)
            if not self.captured and self.ui:
                self.ui.set_weighing()

    def begin(self, weight_g):
        with self._lock:
            if self.captured:
                return None
            self._tray_empty = False
            self.cart.ensure_active()
            if self.cart.snapshot()['status'] != 'ACTIVE':
                return None
            self.cycle_token = str(uuid4())
            if self.ui:
                self.ui.set_cycle_token(self.cycle_token)
            self.captured = True
            self.phase = "RECOGNIZING"
            self.suggested_codes = set()
            self._fusion_choices=[]
            self._fusion70_diagnostic={}
            self.weight_g = weight_g
            self._manual_selection = False
            self.single_type_confirmed = False
            self.image_path = self.candidate = self.final_product_code = None
            self.ai_label = None
            self.confidence = 0.0
            self.selection_restricted = False
            self.memory_result = None
            self.recognized_products = []
            self.session_id = self.cart.snapshot()["session_id"]
            if self.ui:
                self.ui.set_recognizing(weight_g)
            return self.cycle_id

    def error(self, cycle_id, message="Không nhận diện được sản phẩm", force=False):
        with self._lock:
            if cycle_id == self.cycle_id:
                if not force and (self.transaction_submitted or (getattr(self,"_manual_selection",False) and self.phase=="PREVIEW")):
                    return
                self.phase = "ERROR"
                if self.ui:
                    self.ui.set_error(message)

    def attach_capture(self, cycle_id, image_path):
        """Bind the JPEG before slow inference; late AI cannot substitute another image."""
        with self._lock:
            if cycle_id != self.cycle_id or not self._valid_manual_cycle():
                return False
            self.image_path = image_path
            return True

    def recognized(self, cycle_id, prediction, image_path, memory_result=None, timings=None):
        with self._lock:
            if self.yolo_only:
                return self._recognized_yolo_only(cycle_id, prediction, image_path)
            yolo_label = prediction.get("label") or prediction.get("class_name")
            debug_banana = (not self._banana_debug_logged and
                            normalize_label(prediction.get("class_name")) == "banana" and
                            isinstance(prediction.get('confidence'),(int,float)) and
                            prediction["confidence"] >= confidence_threshold())
            if debug_banana:
                self._banana_debug_logged = True
                logging.info("DEBUG yolo_label=%s", yolo_label)
                logging.info("DEBUG normalized_label=%s", normalize_label(yolo_label))
                logging.info("DEBUG confidence=%.4f", prediction["confidence"])
                logging.info("DEBUG matched_products=%s", [
                    product["product_code"] for product in products_for_ai_label(yolo_label, self.products)])
                logging.info("DEBUG detections=%s memory_status=%s", prediction.get("detections"),
                             memory_result.get("status") if memory_result else None)
            if cycle_id != self.cycle_id or self.phase != "RECOGNIZING":
                memory_log("IGNORED",cycle=cycle_id,active_cycle=self.cycle_id,phase=self.phase,reason="STALE_OR_ALREADY_HANDLED")
                if debug_banana:
                    logging.info("DEBUG phase_after_decision=%s skipped_cycle=%s active_cycle=%s",
                                 self.phase, cycle_id, self.cycle_id)
                return
            started = time.perf_counter()
            self._recognition_reason = "UNCLASSIFIED"
            self._recognition_source = "NONE"
            self._vote_diagnostic = None
            self._preview_diagnostic={}
            def update_ui(method, *args, **kwargs):
                ui_started = time.perf_counter()
                method(*args, **kwargs)
                if timings is not None:
                    timings["ui_state_update_ms"] = timings.get("ui_state_update_ms", 0) + (time.perf_counter() - ui_started) * 1000

            try:
                self._recognized_locked(prediction, image_path, memory_result, timings, update_ui)
            finally:
                if self.fusion70_policy.enabled:
                    d=self._fusion70_diagnostic
                    logging.info('FUSION FUSION_MODE=FUSION_70 YOLO_LABEL=%s YOLO_CONFIDENCE=%s '
                        'MEMORY_TOP1=%s MEMORY_NEAREST=%s MEMORY_MEAN=%s MEMORY_MARGIN=%s '
                        'YOLO_ELIGIBLE=%s MEMORY_ELIGIBLE=%s SCENE_STATUS=%s IMAGE_QUALITY_STATUS=%s '
                        'FUSION_DECISION=%s FINAL_SKU=%s FINAL_SOURCE=%s DECISION_REASON=%s CYCLE=%s',
                        yolo_label,prediction.get('confidence'),d.get('memory_top1'),d.get('memory_nearest'),
                        d.get('memory_mean'),d.get('memory_margin'),d.get('yolo_eligible',False),
                        d.get('memory_eligible',False),d.get('scene_status','UNVERIFIED'),
                        d.get('image_quality_status','UNASSESSED'),d.get('decision'),
                        (self.candidate or {}).get('product_code'),self._recognition_source,self._recognition_reason,cycle_id)
                diagnostic=self._preview_diagnostic
                logging.info('MEMORY_PREVIEW MEMORY_NEAREST=%s MEMORY_MEAN=%s MEMORY_MARGIN=%s '
                    'MEMORY_SAMPLE_COUNT=%s YOLO_CONFIDENCE=%s MEMORY_PREVIEW_ELIGIBLE=%s '
                    'MEMORY_PREVIEW_REASON=%s CYCLE=%s',diagnostic.get('nearest'),diagnostic.get('mean'),
                    diagnostic.get('margin'),diagnostic.get('sample_count',0),prediction.get('confidence'),
                    diagnostic.get('eligible',False),diagnostic.get('reason','NOT_EVALUATED'),cycle_id)
                if self.ui and hasattr(self.ui,'set_suggestions'):
                    suggestions=self._suggestions(prediction,memory_result)
                    self.suggested_codes={r['product']['product_code'] for r in suggestions}
                    self.ui.set_suggestions(suggestions,self.cycle_id)
                ranked = (memory_result or {}).get('candidates') or []
                first = ranked[0] if ranked else (memory_result or {}).get('candidate') or {}
                logging.info('RECOGNITION YOLO_LABEL=%s YOLO_CONFIDENCE=%s MEMORY_TOP1=%s '
                    'MEMORY_TOP2=%s MEMORY_SIMILARITY=%s MEMORY_MARGIN=%s MEMORY_SAMPLE_COUNT=%s '
                    'MEMORY_SUPPORT=%s FINAL_SKU=%s FINAL_SOURCE=%s DECISION_REASON=%s IMAGE=%s CYCLE=%s',
                    yolo_label, prediction.get('confidence'), first.get('product_code'),
                    ranked[1].get('product_code') if len(ranked)>1 else None,
                    first.get('similarity'), (memory_result or {}).get('margin'), first.get('sample_count',0),
                    first.get('support_count',0), (self.candidate or {}).get('product_code'),
                    self._recognition_source, self._recognition_reason, image_path, cycle_id)
                memory_log("FINAL",cycle=cycle_id,yolo_label=yolo_label,yolo_confidence=prediction.get("confidence"),
                    phase=self.phase,reason=self._recognition_reason,source=self._recognition_source,
                    ui_sku=(self.candidate or {}).get("product_code"),ui_product_id=(self.candidate or {}).get("id"),
                    memory_reason=(self._vote_diagnostic or {}).get("reason","NOT_EVALUATED"))
                if debug_banana:
                    logging.info("DEBUG phase_after_decision=%s candidate=%s", self.phase,
                                 self.candidate["product_code"] if self.candidate else None)
                if timings is not None:
                    timings["decision_ms"] = max(0.0, (time.perf_counter() - started) * 1000 - timings.get("ui_state_update_ms", 0) - timings.get("backend_request_ms", 0))

    def _recognized_yolo_only(self, cycle_id, prediction, image_path):
        """Use every validated box; ignore all legacy Memory evidence."""
        from yolo_only import classify_scene
        if cycle_id != self.cycle_id or self.phase != 'RECOGNIZING':
            return
        decision = classify_scene(prediction, confidence_threshold())
        self.image_path = image_path
        self.confidence = decision['confidence']
        self.ai_label = decision['label']
        self.memory_result = None
        self.candidate = None
        self.recognized_products = []
        quality = prediction.get('image_quality')
        if quality is not None and (quality.get('cycle_id') != cycle_id or
                quality.get('image_path') != image_path or
                quality.get('version') != 'capture_quality_v1' or not quality.get('usable')):
            self.phase = 'ERROR'
            if self.ui:
                self.ui.set_error('Cần kiểm tra lại ảnh sản phẩm',
                    'Đặt sản phẩm trọn trong vùng nhìn thấy rồi cân lại.')
            logging.info('YOLO_ONLY cycle=%s rejected current image quality=%s', cycle_id, quality.get('reason'))
            return
        state = decision['state']
        self.mixture_blocked = state in {'MULTI_CLASS', 'UNCERTAIN_MIXTURE'}
        if state == 'SINGLE_CLASS':
            matches = products_for_ai_label(self.ai_label, self.products)
            self.recognized_products = [p['product_code'] for p in matches]
            if len(matches) == 1:
                self.candidate = matches[0]
                self.phase = 'PREVIEW'
                if self.ui:self.ui.set_preview(self.candidate, self.weight_g, self.ai_label)
            elif matches:
                self.phase = 'SELECT_PRODUCT'
                self.selection_restricted = True
                if self.ui:self.ui.set_select_product(matches, self.ai_label, self.weight_g)
            else:
                self.phase = 'LOW_CONFIDENCE'
                if self.ui:
                    self.ui.set_low_confidence(self.products, self.weight_g)
                    self.ui.set_recognition_notice('Sản phẩm này chưa có trong danh sách bán. Vui lòng nhờ nhân viên hỗ trợ.')
        else:
            self.phase = state
            if self.ui:
                if state == 'MULTI_CLASS':self.ui.set_multi_class(self.weight_g)
                elif state == 'UNCERTAIN_MIXTURE':self.ui.set_uncertain_mixture(self.weight_g)
                else:self.ui.set_low_confidence(self.products, self.weight_g)
        logging.info('YOLO_ONLY cycle=%s boxes=%s classes=%s reason=%s phase=%s weight_g=%s',
                     cycle_id, decision['box_count'], decision['classes'], decision['reason'], self.phase, self.weight_g)

    def _suggestions(self, prediction, memory):
        if self.fusion70_policy.enabled:
            if self.phase!='LOW_CONFIDENCE':return []
            saleable={(p['product_code'],p.get('id')):p for p in self.products}
            return [dict(product=saleable[(r['product']['product_code'],r['product'].get('id'))],evidence=r['evidence'])
                for r in self._fusion_choices if (r['product']['product_code'],r['product'].get('id')) in saleable][:5]
        verification=prediction.get('bbox_verification') or {}
        if verification.get('cycle_id')!=self.cycle_id or verification.get('image_path')!=self.image_path:
            verification={}
        eligible_detections=[]
        for detection in prediction.get('detections') or []:
            eligible=yolo_ui_eligible(detection,memory,self.products,verification)
            logging.info('YOLO_UI LABEL=%s YOLO_CONFIDENCE=%s YOLO_UI_ELIGIBLE=%s CYCLE=%s',
                detection.get('label'),detection.get('confidence'),eligible,self.cycle_id)
            if eligible:eligible_detections.append(detection)
        if self.phase not in {'LOW_CONFIDENCE','UNCERTAIN_MIXTURE','SELECT_PRODUCT','PREVIEW'}:
            return []
        if self.phase=='PREVIEW' and self._recognition_source!='MEMORY_SUGGESTION':
            return []
        saleable={p['product_code']:p for p in self.products}
        rows=[];seen=set()
        for candidate in (memory or {}).get('retrieval_candidates',[]):
            code=candidate['product_code'];product=saleable.get(code)
            if (not candidate.get('suggestion_eligible') or not product or
                    candidate.get('product_id')!=product.get('id')):continue
            rows.append({'product':product,'evidence':candidate});seen.add(code)
        for detection in eligible_detections:
            for product in products_for_ai_label(detection.get('label'),self.products):
                if product['product_code'] not in seen:
                    rows.append({'product':product,'evidence':{'evidence_source':'YOLO',
                        'yolo_confidence':detection['confidence'],'decision_reason':'HUMAN_CHOICE_REQUIRED'}})
                    seen.add(product['product_code'])
        return rows[:5]

    def _recognized_locked(self, prediction, image_path, memory_result, timings, update_ui):
            bound_capture=self.image_path
            self.image_path = image_path
            self.confidence = prediction["confidence"]
            self.ai_label = prediction.get("label") or prediction.get("class_name")
            self.memory_result = memory_result
            detections = prediction.get("detections") or []
            geometry=detection_geometry(detections,confidence_threshold())
            self._preview_diagnostic=({} if self.fusion70_policy.enabled else
                memory_preview_evidence(self.preview_policy,memory_result,geometry,
                    prediction,self.reference_products,
                    self._valid_manual_cycle() and (bound_capture is None or bound_capture==image_path),
                    ROOT/image_path))
            # Evaluate learned evidence before early mixture returns, without
            # enabling an uncalibrated acceptance path on the physical kiosk.
            region_evidence=competing_region_evidence(geometry,memory_result)
            memory_log('REGION_ARBITRATION',cycle=self.cycle_id,**region_evidence)
            known = geometry['boxes']
            classes = {normalize_label(d["label"]) for d in known}
            memory_log("STABLE",cycle=self.cycle_id,weight_g=self.weight_g,yolo_label=self.ai_label,
                yolo_confidence=self.confidence,bbox_count=len(detections),eligible_bbox_count=len(known),
                distinct_classes=len(classes),class_labels="|".join(sorted(classes)))
            memory_log("GEOMETRY",cycle=self.cycle_id,class_ids="|".join(map(str,geometry['class_ids'])),
                groups=len(geometry['groups']),max_iou=geometry['max_iou'],overlapping_pairs=geometry['overlapping_pairs'],
                hard_mixed=geometry['hard_mixed'],ambiguous_classes=geometry['ambiguous_classes'],invalid=geometry['invalid_count'])
            for index, detection in enumerate(known):
                memory_log('DETECTION', cycle=self.cycle_id, index=index,
                    class_id=detection['class_id'], label=detection['label'],
                    confidence=detection['confidence'], bbox=str(detection['bbox']))
                for previous_index, previous in enumerate(known[:index]):
                    iou, containment = box_overlap(detection['bbox'], previous['bbox'])
                    memory_log('BOX_PAIR', cycle=self.cycle_id, a=previous_index, b=index,
                        iou=iou, containment=containment)
            ranked=(memory_result or {}).get("candidates") or ([memory_result["candidate"]]
                if memory_result and memory_result.get("candidate") else [])
            for index in (0,1):
                item=ranked[index] if len(ranked)>index else {}
                memory_log(f"STABLE_TOP{index+1}",cycle=self.cycle_id,sku=item.get("product_code"),
                    sim=item.get("similarity"),samples=item.get("sample_count",0),support=item.get("support_count",0))
            memory_log("STABLE_MEMORY",cycle=self.cycle_id,status=(memory_result or {}).get("status","unavailable"),
                margin=(memory_result or {}).get("margin"),evidence_reason=memory_evidence_reason(memory_result),
                auto_threshold=.95,required_support=3,min_samples=3,min_margin=.08,
                similarity_pass=bool(ranked and ranked[0].get("similarity",0)>=.95),
                samples_pass=bool(ranked and ranked[0].get("sample_count",0)>=3),
                support_pass=bool(ranked and ranked[0].get("support_count",0)>=3),
                margin_pass=((memory_result or {}).get("margin") or 0)>=.08)
            yolo_products = {p["product_code"]: p for d in known
                             for p in products_for_ai_label(d["label"], self.reference_products)}
            self.recognized_products = list(yolo_products)
            if self.fusion70_policy.enabled:
                self._recognized_fusion70(prediction,image_path,memory_result,geometry,bound_capture,update_ui)
                return
            if geometry['hard_mixed']:
                self._recognition_reason="SPATIALLY_DISTINCT_YOLO_CLASSES"
                self._block_mixture("MULTI_CLASS", update_ui)
                return
            coverage=prediction.get('foreground_coverage') or {}
            if (coverage.get('cycle_id')!=self.cycle_id or coverage.get('image_path')!=image_path or
                    coverage.get('version') not in {'foreground_coverage_v1','foreground_coverage_v2'}):
                coverage={}
            homogeneity=prediction.get('object_homogeneity') or {}
            if (homogeneity.get('cycle_id')!=self.cycle_id or homogeneity.get('image_path')!=image_path or
                    homogeneity.get('version')!='object_homogeneity_v1'):
                homogeneity={}
            scene=prediction.get('foreground_scene') or {}
            if scene.get('cycle_id')!=self.cycle_id or scene.get('image_path')!=image_path:scene={}
            if (not coverage.get('usable') or coverage.get('version')!='foreground_coverage_v2' or
                    not homogeneity.get('usable')):scene={}
            from recognition_policy import memory_priority_preview_evidence
            priority=memory_priority_preview_evidence(self.priority_policy,memory_result,geometry,
                prediction,self.reference_products,self._valid_manual_cycle() and
                (bound_capture is None or bound_capture==image_path),ROOT/image_path,scene)
            memory_log('PRIORITY_PREVIEW',cycle=self.cycle_id,**{k:v for k,v in priority.items()
                if k not in {'candidate','product'}})
            if priority['eligible']:
                self._preview_diagnostic=priority
                product=priority['product']
                self._recognition_source='MEMORY_PREVIEW'
                self._recognition_reason=priority['reason']
                self.recognized_products=[product['product_code']]
                self.candidate=product;self.phase='PREVIEW'
                if self.ui:update_ui(self.ui.set_preview,product,self.weight_g,self.ai_label,
                    memory_info={**priority['candidate'],'status':'preview',
                        'yolo_label':self.ai_label,'yolo_confidence':self.confidence})
                return
            if self.homogeneity_enabled and not (homogeneity.get('usable') and
                    homogeneity.get('status') in {'consistent','not_applicable'}):
                self._recognition_reason=homogeneity.get('reason','HOMOGENEITY_UNVERIFIED')
                self._block_mixture('UNCERTAIN_MIXTURE',update_ui)
                return
            contact_shadow_resolved=bool(self.homogeneity_enabled and homogeneity.get('usable') and
                homogeneity.get('status')=='consistent' and homogeneity.get('strong_pair_agreement') and
                coverage.get('version')=='foreground_coverage_v2' and coverage.get('usable') and
                coverage.get('attached_shadow_residual_only'))
            memory_log('FOREGROUND_FUSION',cycle=self.cycle_id,contact_shadow_resolved=contact_shadow_resolved,
                reason='CONTACT_SHADOW_WITH_PAIR_AGREEMENT' if contact_shadow_resolved else 'KEEP_FOREGROUND_EVIDENCE')
            # No SKU can be assigned by this route: a single unexplained object
            # with no detector evidence remains an ordinary manual selection.
            unidentified_single=bool(self.coverage_enabled and coverage.get('version')=='foreground_coverage_v2' and
                coverage.get('usable') and coverage.get('single_region_observed') and
                geometry['eligible_count']==0 and not geometry['invalid_count'] and
                prediction.get('source_status')!='FAILED' and
                (memory_result or {}).get('source_status')!='YOLO_UNAVAILABLE' and
                not (memory_result or {}).get('mixture_checked') and
                memory_object_scene((memory_result or {}).get('objects',[]))=='single_or_unknown' and
                (memory_result or {}).get('status') not in {'unknown','ambiguous','conflict','multi_class','uncertain_mixture'})
            from recognition_policy import memory_conflict_preview_evidence
            conflict=memory_conflict_preview_evidence(self.conflict_preview_enabled,memory_result,geometry,
                prediction,self.reference_products,self._valid_manual_cycle() and
                (bound_capture is None or bound_capture==image_path),ROOT/image_path,coverage,
                homogeneity if self.homogeneity_enabled else None)
            memory_log('CONFLICT_PREVIEW',cycle=self.cycle_id,eligible=conflict['eligible'],reason=conflict['reason'])
            # A failed/missing calibration fails closed only when the operator
            # explicitly enables this experimental veto. Old defaults remain.
            if self.coverage_enabled and not (coverage.get('usable') and
                    (coverage.get('status')=='verified' or coverage.get('memory_scene_eligible') and
                     (self._preview_diagnostic.get('eligible') or conflict['eligible']) or
                     contact_shadow_resolved or unidentified_single)):
                self._recognition_reason=coverage.get('reason','COVERAGE_CALIBRATION_REQUIRED')
                self._block_mixture('UNCERTAIN_MIXTURE',update_ui)
                return
            if unidentified_single and not self._preview_diagnostic.get('eligible'):
                self._recognition_reason='UNIDENTIFIED_SINGLE_REGION_CUSTOMER_CHOICE'
                self.memory_votes.reject_cycle(self.cycle_id,self._recognition_reason)
                self.candidate=self.final_product_code=None
                self.phase='LOW_CONFIDENCE'
                if self.ui:update_ui(self.ui.set_low_confidence,self.products,self.weight_g)
                return
            if conflict['eligible']:
                self._preview_diagnostic=conflict
                product=conflict['product']
                self._recognition_source='MEMORY_CONFLICT_PREVIEW'
                self._recognition_reason=conflict['reason']
                self.recognized_products=[product['product_code']]
                self.candidate=product;self.phase='PREVIEW'
                if self.ui:update_ui(self.ui.set_preview,product,self.weight_g,self.ai_label,
                    memory_info={**conflict['candidate'],'status':'preview',
                        'yolo_label':self.ai_label,'yolo_confidence':self.confidence})
                return
            if geometry['ambiguous_classes'] or geometry['invalid_count']:
                if self.bbox_policy=='enabled' and memory_result:
                    supported_scene=memory_object_scene(memory_result.get('objects',[]))
                    verified_codes={p.get('product_code') for p in memory_result.get('products',[]) if
                                    p.get('product_code') in {p['product_code'] for p in self.products}}
                    if (supported_scene=='multi_class' or memory_result.get('mixture_checked') and
                            memory_result.get('status')=='multi_class' and len(verified_codes)>=2):
                        self._recognition_reason='DISTINCT_SUPPORTED_MEMORY_SKUS'
                        self._block_mixture('MULTI_CLASS',update_ui)
                        return
                verification=prediction.get('bbox_verification') or {}
                if verification.get('cycle_id')!=self.cycle_id or verification.get('image_path')!=image_path:
                    verification={}
                resolution=resolve_weak_class_conflict(geometry,memory_result,verification,confidence_threshold())
                candidate=(memory_result or {}).get('candidate') or {}
                product=next((p for p in self.reference_products if
                    p['product_code']==candidate.get('product_code') and p.get('id')==candidate.get('product_id')),None)
                if resolution['action']=='continue_memory' and (product is None or
                        not (single_cycle_memory(memory_result) or memory_evidence_reason(memory_result)=='ACCEPTED') and
                        normalize_label(resolution.get('primary_label')) not in
                        {normalize_label(v) for v in candidate.get('corrected_labels',[])} |
                        {normalize_label((product or {}).get('ai_label'))}):
                    resolution=dict(action='keep_guard',reason='MEMORY_PRIMARY_IDENTITY_UNRESOLVED')
                memory_log('BBOX_FUSION',cycle=self.cycle_id,mode=self.bbox_policy,
                    action=resolution['action'],reason=resolution['reason'],
                    memory_sku=candidate.get('product_code'),memory_status=(memory_result or {}).get('status'))
                if self.bbox_policy=='enabled' and resolution['action']=='manual':
                    self._recognition_reason=resolution['reason']
                    self.memory_votes.reject_cycle(self.cycle_id,resolution['reason'])
                    self.phase='LOW_CONFIDENCE'
                    if self.ui:
                        update_ui(self.ui.set_low_confidence,self.products,self.weight_g)
                        self.ui.set_recognition_notice('Chưa đủ bằng chứng xác định sản phẩm. Vui lòng chọn đúng sản phẩm.')
                    return
                if not (self.bbox_policy=='enabled' and resolution['action']=='continue_memory'):
                    self._recognition_reason="AMBIGUOUS_YOLO_CLASS_REGIONS" if geometry['ambiguous_classes'] else "INVALID_DETECTION_GEOMETRY"
                    self._block_mixture("UNCERTAIN_MIXTURE",update_ui)
                    return
            if prediction.get('source_status')=='FAILED':
                self._recognition_reason='YOLO_UNAVAILABLE_SCENE_UNVERIFIED'
                self._block_mixture('UNCERTAIN_MIXTURE',update_ui)
                return
            if memory_result and memory_result.get("mixture_checked"):
                verified = [p for p in memory_result.get("products", [])
                            if p.get("product_code") in {p["product_code"] for p in self.products}]
                codes = {p["product_code"] for p in verified}
                # Preserve YOLO + Memory fusion, but require repeated Memory
                # evidence wholly outside the known box for a different SKU.
                distinct = [p["product_code"] for p in verified
                            if p["product_code"] not in yolo_products and any(
                                d.get("bbox") and p.get("boxes") and all(
                                    box[2] <= d["bbox"][0] or box[0] >= d["bbox"][2] or
                                    box[3] <= d["bbox"][1] or box[1] >= d["bbox"][3]
                                    for box in p["boxes"]) for d in known)]
                if (memory_result.get("status") == "multi_class" and len(codes) >= 2) or (yolo_products and distinct):
                    self._recognition_reason="MIXTURE_VERIFIER_DISTINCT_SKUS"
                    self.recognized_products = sorted(set(yolo_products) | codes)
                    self._block_mixture("MULTI_CLASS", update_ui)
                    return
                if (memory_result.get("status") != "auto" or len(codes) != 1 or
                        (yolo_products and not codes.issubset(yolo_products))):
                    self._recognition_reason="MIXTURE_VERIFIER_UNCERTAIN_OR_CONFLICT"
                    self.recognized_products = sorted(codes)
                    self._block_mixture("UNCERTAIN_MIXTURE", update_ui)
                    return
            if memory_result and memory_result.get("scene_checked"):
                scene=memory_object_scene(memory_result.get("objects",[]))
                if scene!='single_or_unknown':
                    self._recognition_reason="DISTINCT_SUPPORTED_MEMORY_SKUS" if scene=='multi_class' else "UNRESOLVED_MEMORY_REGIONS"
                    self._block_mixture("MULTI_CLASS" if scene=='multi_class' else "UNCERTAIN_MIXTURE",update_ui);return
            if self._preview_diagnostic.get('eligible'):
                product=self._preview_diagnostic['product']
                self._recognition_source='MEMORY_PREVIEW'
                self._recognition_reason=self._preview_diagnostic['reason']
                self.recognized_products=[product['product_code']]
                self.candidate=product;self.phase='PREVIEW'
                if self.ui:update_ui(self.ui.set_preview,product,self.weight_g,self.ai_label,
                    memory_info={**self._preview_diagnostic['candidate'],'status':'preview',
                        'yolo_label':self.ai_label,'yolo_confidence':self.confidence})
                return
            stable_memory = self.memory_votes.observe(self.cycle_id, memory_result)
            self._vote_diagnostic = self.memory_votes.last_diagnostic
            # Three identity-bound confirmed views can decide in this weighing.
            if single_cycle_memory(memory_result):
                stable_memory = True
                self._vote_diagnostic={**self._vote_diagnostic,'reason':'ACCEPTED_SINGLE_CYCLE',
                    'consistent':True,'matching_cycles':1,'window_seconds':0}
                memory_log('FUSION_SINGLE_CYCLE',**self._vote_diagnostic)
            if (str(prediction.get("status", "")).upper() in {"UNKNOWN", "AMBIGUOUS", "CONFLICT"} or
                    str((memory_result or {}).get("status", "")).lower() in {"unknown", "ambiguous", "conflict"}):
                self._recognition_reason="EXPLICIT_UNKNOWN_AMBIGUOUS_OR_CONFLICT"
                self.phase = "LOW_CONFIDENCE"
                if self.ui:
                    update_ui(self.ui.set_low_confidence,self.products,self.weight_g)
                    self.ui.set_recognition_notice("Chưa xác định chắc chắn sản phẩm. Vui lòng chọn sản phẩm thủ công.")
                return
            missing = (memory_result or {}).get('unmapped_candidates') or []
            if any(c.get('nearest_similarity',0)>=.80 and normalize_label(self.ai_label) in
                   {normalize_label(v) for v in c.get('corrected_labels',[])} for c in missing):
                self._recognition_reason='MEMORY_SKU_MISSING_FROM_CATALOG'
                self.phase='LOW_CONFIDENCE'
                if self.ui:
                    update_ui(self.ui.set_low_confidence,self.products,self.weight_g)
                    self.ui.set_recognition_notice('Mẫu đã học chưa có trong danh mục hiện tại. Vui lòng kiểm tra đồng bộ danh mục.')
                return
            if ((memory_result or {}).get('status')=='none' and any(
                    c.get('confirmed_identity_count',0)>=1 and c.get('nearest_similarity',0)>=.80 and
                    c.get('product_code') not in yolo_products and normalize_label(self.ai_label) in
                    {normalize_label(v) for v in c.get('corrected_labels',[])} for c in ranked)):
                self._recognition_reason='CONFIRMED_CORRECTION_CONFLICT'
                self.phase='LOW_CONFIDENCE'
                if self.ui:
                    update_ui(self.ui.set_low_confidence,self.products,self.weight_g)
                    self.ui.set_recognition_notice('Có bằng chứng mẫu đã sửa nhưng chưa đủ phân biệt. Vui lòng chọn đúng sản phẩm.')
                return
            # A low-scoring full-frame alternative is not an accepted SKU. In a
            # fragmented/overlapping scene it still prevents a confident YOLO
            # fallback; do not silently discard that evidence because status=none.
            if (memory_result and memory_result.get("status")=="none" and ranked and
                    ranked[0].get("product_code") not in yolo_products and
                    ranked[0].get("sample_count",0)>=3 and geometry['overlapping_pairs']):
                self._recognition_reason="WEAK_MEMORY_WITH_OVERLAPPING_DETECTIONS"
                self.phase="LOW_CONFIDENCE"
                if self.ui:
                    update_ui(self.ui.set_low_confidence,self.products,self.weight_g)
                    self.ui.set_recognition_notice("Chưa đủ bằng chứng xác định sản phẩm. Vui lòng chọn sản phẩm thủ công.")
                return
            if memory_result and memory_result.get("status") in {"auto", "suggest"}:
                memory_candidate = memory_result.get("candidate") or {}
                product = next((p for p in self.reference_products
                                if p["product_code"] == memory_candidate.get("product_code") and
                                (memory_candidate.get("product_id") is None or p.get("id")==memory_candidate["product_id"])), None)
                region = memory_result.get("bbox")
                distinct_region = region is not None and any(
                    d.get("bbox") and (region[2]<=d["bbox"][0] or region[0]>=d["bbox"][2] or
                    region[3]<=d["bbox"][1] or region[1]>=d["bbox"][3]) for d in known)
                conflict = bool(self.confidence >= confidence_threshold() and normalize_label(self.ai_label) and
                                memory_candidate.get("product_code") not in yolo_products)
                if conflict and distinct_region:
                    self._recognition_reason="YOLO_MEMORY_DISTINCT_REGION"
                    if memory_evidence_reason(memory_result)!="ACCEPTED":
                        self._block_mixture("UNCERTAIN_MIXTURE",update_ui);return
                    self.recognized_products=sorted(set(yolo_products)|{memory_candidate["product_code"]})
                    self._block_mixture("MULTI_CLASS", update_ui);return
                if product is None or not product.get("is_active",True):
                    self._recognition_reason="SKU_NOT_FOUND" if product is None else "SKU_NOT_FOR_SALE"
                    self.phase="LOW_CONFIDENCE"
                    if self.ui:
                        update_ui(self.ui.set_low_confidence,self.products,self.weight_g)
                        self.ui.set_recognition_notice("Sản phẩm nhận diện hiện không bán. Vui lòng nhờ nhân viên kiểm tra.")
                    return
                proposal = memory_proposal(memory_result)
                if proposal:
                    if self.retrieval_ui and not stable_memory:
                        # A corrected label is history, not proof that every
                        # foreground object in today's scene has that identity.
                        # Keep tentative retrieval selectable rather than assigning
                        # the total measured weight to its top-1 automatically.
                        self._recognition_source='MEMORY_SUGGESTION'
                        self._recognition_reason='RETRIEVAL_REQUIRES_CUSTOMER_CHOICE'
                        if conflict:
                            self._recognition_reason='RETRIEVAL_CONFLICT_SCENE_UNVERIFIED'
                            self._block_mixture('UNCERTAIN_MIXTURE',update_ui)
                        else:
                            self.phase='LOW_CONFIDENCE'
                            if self.ui:update_ui(self.ui.set_low_confidence,self.products,self.weight_g)
                        return
                    corrected_labels={normalize_label(v) for v in memory_candidate.get('corrected_labels',[])}
                    if conflict and not stable_memory and normalize_label(self.ai_label) not in corrected_labels:
                        # A weak full-scene match must not assign total grams over a
                        # strong class never corrected for this SKU (possibly a mixture).
                        self._recognition_reason='MEMORY_PROPOSAL_UNSEEN_YOLO_CONFLICT'
                        self._recognition_source='MEMORY_SUGGESTION'
                        self.phase='LOW_CONFIDENCE'
                        if self.ui:
                            update_ui(self.ui.set_low_confidence,self.products,self.weight_g)
                            self.ui.set_recognition_notice(f'Có thể là {product["name"]}, nhưng hình ảnh còn xung đột. '
                                'Nếu có nhiều loại, vui lòng cân riêng; nếu chỉ một loại, chọn đúng sản phẩm.')
                        return
                    self._recognition_reason='MEMORY_ACCEPTED_SINGLE_CYCLE' if stable_memory else 'MEMORY_PROPOSAL_CONFIRM_REQUIRED'
                    self._recognition_source='MEMORY' if stable_memory else 'MEMORY_SUGGESTION'
                    self.recognized_products=[product['product_code']]
                    self.candidate=product;self.phase='PREVIEW'
                    if self.ui:update_ui(self.ui.set_preview,product,self.weight_g,self.ai_label,
                        memory_info={**memory_candidate,'status':'auto' if stable_memory else 'suggest',
                                     'yolo_label':self.ai_label,'yolo_confidence':self.confidence})
                    return
                if (conflict or memory_result.get("scene_checked") and memory_candidate.get("product_code") not in yolo_products) and not stable_memory:
                    self._recognition_reason=self.memory_votes.last_reason
                    self.phase="LOW_CONFIDENCE"
                    if self.ui:
                        update_ui(self.ui.set_low_confidence,self.products,self.weight_g)
                        self.ui.set_recognition_notice("Kết quả nhận diện chưa thống nhất. Vui lòng chọn đúng sản phẩm.")
                    return
                if memory_candidate.get("product_code") not in yolo_products or not yolo_products:
                    self._recognition_reason="MEMORY_ACCEPTED"
                    self._recognition_source="MEMORY"
                    self.recognized_products=[product["product_code"]]
                    self.candidate=product;self.phase="PREVIEW"
                    if self.ui:update_ui(self.ui.set_preview,product,self.weight_g,self.ai_label,
                        memory_info={**memory_candidate,"status":memory_result["status"],"yolo_label":self.ai_label,"yolo_confidence":self.confidence})
                    return
            if self.confidence < confidence_threshold() or not normalize_label(self.ai_label):
                self._recognition_reason="YOLO_LOW_CONFIDENCE_OR_UNKNOWN_LABEL"
                self.phase = "LOW_CONFIDENCE"
                if self.ui:
                    update_ui(self.ui.set_low_confidence, self.products, self.weight_g)
                return
            references = products_for_ai_label(self.ai_label, self.reference_products)
            if references and not any(p.get("is_active",True) for p in references):
                self._recognition_reason="SKU_NOT_FOR_SALE"
                self.phase="LOW_CONFIDENCE"
                if self.ui:
                    update_ui(self.ui.set_low_confidence,self.products,self.weight_g)
                    self.ui.set_recognition_notice("Sản phẩm nhận diện hiện không bán.")
                return
            matches = products_for_ai_label(self.ai_label, self.products)
            if len(matches) > 1:
                self._recognition_reason="MULTIPLE_CATALOG_MATCHES"
                self.phase = "SELECT_PRODUCT"
                self.selection_restricted = True
                if self.ui:
                    update_ui(self.ui.set_select_product, matches, self.ai_label, self.weight_g)
            elif len(matches) == 1:
                self._recognition_reason="YOLO_CATALOG_MATCH"
                self._recognition_source="YOLO"
                self.candidate = matches[0]
                self.phase = "PREVIEW"
                if self.ui:
                    update_ui(self.ui.set_preview, self.candidate, self.weight_g, self.ai_label)
            else:
                self._recognition_reason="SKU_NOT_FOUND"
                self.phase = "LOW_CONFIDENCE"
                self.selection_restricted = False
                if self.ui:
                    update_ui(self.ui.set_low_confidence, self.products, self.weight_g)

    def _recognized_fusion70(self,prediction,image_path,memory,geometry,bound_capture,update_ui):
        from recognition_policy import fusion70_decision
        if self.fusion70_policy.background_free:
            quality=prediction.get('image_quality') or {}
            if (quality.get('version')!='capture_quality_v1' or quality.get('cycle_id')!=self.cycle_id or
                    quality.get('image_path')!=image_path):
                prediction={**prediction,'image_quality':dict(usable=False,reason='IMAGE_QUALITY_NOT_BOUND')}
        def bound(key,version):
            evidence=prediction.get(key) or {}
            return evidence if (evidence.get('cycle_id')==self.cycle_id and evidence.get('image_path')==image_path
                and evidence.get('version')==version) else {}
        if self.fusion70_policy.region_aware:
            prediction={**prediction,'region_fusion':bound('region_fusion','region_fusion_v1')}
        decision=fusion70_decision(self.fusion70_policy,memory,geometry,prediction,self.reference_products,
            self._valid_manual_cycle() and (bound_capture is None or bound_capture==image_path),ROOT/image_path,
            bound('foreground_coverage','foreground_coverage_v2'),bound('object_homogeneity','object_homogeneity_v1'),
            bound('foreground_scene','foreground_scene_v1'))
        self._fusion70_diagnostic=decision
        self._preview_diagnostic=dict(eligible=decision['decision']=='PREVIEW' and decision['memory_eligible'],reason=decision['reason'],
            nearest=decision.get('memory_nearest'),mean=decision.get('memory_mean'),margin=decision.get('memory_margin'),
            sample_count=decision.get('memory_sample_count',0))
        self._recognition_reason=decision['reason']
        action=decision['decision']
        if action=='PREVIEW':
            self.candidate=decision['product'];self.phase='PREVIEW'
            self._recognition_source=decision['source'];self.recognized_products=[self.candidate['product_code']]
            if self.ui:
                ranked=(memory or {}).get('candidates') or []
                info=next((c for c in ranked if c.get('product_code')==self.candidate['product_code']),{})
                update_ui(self.ui.set_preview,self.candidate,self.weight_g,self.ai_label,
                    memory_info={**info,'status':'preview'} if info and decision['memory_eligible'] else None)
        elif action=='IDENTITY_UNCERTAIN':
            self.memory_votes.reject_cycle(self.cycle_id,decision['reason'])
            self.candidate=self.final_product_code=None
            self.mixture_blocked=False;self.phase='LOW_CONFIDENCE'
            self._fusion_choices=decision['options'];self._recognition_source='FUSION_IDENTITY_CHOICE'
            if self.ui:
                update_ui(self.ui.set_low_confidence,self.products,self.weight_g,show_retry=False)
                if hasattr(self.ui,'set_recognition_notice'):
                    self.ui.set_recognition_notice('Chưa chắc danh tính sản phẩm. Vui lòng chọn đúng sản phẩm hoặc mở danh mục.')
        elif action in {'IMAGE_QUALITY_UNCERTAIN','INVALID'}:
            self.candidate=self.final_product_code=None;self.phase='ERROR'
            self.memory_votes.reject_cycle(self.cycle_id,decision['reason'])
            if self.ui:update_ui(self.ui.set_error,'Cần kiểm tra lại ảnh sản phẩm',
                'Đặt sản phẩm trọn trong vùng nhìn thấy rồi cân lại.' if decision['image_quality_status']=='POSSIBLE_CLIPPING'
                else 'Không đọc được ảnh hoặc ảnh thiếu chi tiết. Nhấc sản phẩm ra rồi cân lại.'
                if self.fusion70_policy.background_free
                else 'Chưa xác minh được vùng biên là sản phẩm hay nền/phản sáng. Kiểm tra ảnh nền hiệu chuẩn.'
                if decision['image_quality_status']=='UNVERIFIED_BOUNDARY_SOURCE'
                else 'Kiểm tra ánh sáng và ảnh nền hiệu chuẩn; nhấc sản phẩm ra rồi cân lại.')
        else:
            self._block_mixture('MULTI_CLASS' if action=='MULTI_CLASS' else 'UNCERTAIN_MIXTURE',update_ui)
        if self.ui and hasattr(self.ui,'set_recognition_context'):
            self.ui.set_recognition_context(action,decision['scene_status'],decision['image_quality_status'])

    def _block_mixture(self, phase, update_ui):
        reset_votes=phase=="MULTI_CLASS"
        memory_log("MIXTURE",reason=getattr(self,"_recognition_reason","MIXTURE_CONFLICT"),phase=phase,
            cycle=self.cycle_id,votes_reset=reset_votes)
        if reset_votes:self.memory_votes = MemoryVotes()
        else:
            # Record an unresolved cycle without discarding all prior observations.
            # If this cycle was already observed, revoke its vote rather than double-count it.
            self.memory_votes.reject_cycle(self.cycle_id,self._recognition_reason)
            self._vote_diagnostic=self.memory_votes.last_diagnostic
        self.mixture_blocked = True  # Proven mixtures stay latched until EMPTY; uncertainty needs explicit attestation.
        self.candidate = self.final_product_code = None
        self.phase = phase
        if self.ui:
            if phase == "MULTI_CLASS":
                update_ui(self.ui.set_multi_class)
            else:
                update_ui(self.ui.set_uncertain_mixture, self.weight_g)

    def _valid_manual_cycle(self):
        if not (self.captured and not self._tray_empty and not self.transaction_submitted
                and self.cycle_token and valid_stable_weight(self.weight_g)):
            return False
        cart = self.cart.snapshot()
        return cart["status"] == "ACTIVE" and cart["session_id"] == self.session_id

    def select(self, product_code):
        with self._lock:
            if not self._valid_manual_cycle() or self.mixture_blocked:
                return False
            if self.phase not in {"SELECT_PRODUCT", "MANUAL_CATALOG", "LOW_CONFIDENCE", "PREVIEW"}:
                return False
            product = next((p for p in self.products if p["product_code"] == product_code), None)
            if product is None or (self.selection_restricted and
                                   product_code not in self.suggested_codes and
                                   product not in products_for_ai_label(self.ai_label, self.products)):
                return False
            self.candidate = product
            self._manual_selection = True
            logging.info('FINAL_SKU=%s FINAL_SOURCE=MANUAL DECISION_REASON=CUSTOMER_SELECTED',product['product_code'])
            memory_log("UI_SELECTION",cycle=self.cycle_id,source="MANUAL",yolo_label=self.ai_label,
                ui_sku=product["product_code"],ui_product_id=product.get("id"),reason="CUSTOMER_SELECTED")
            self.phase = "PREVIEW"
            if self.ui:
                self.ui.set_preview(product, self.weight_g, self.ai_label)
            return True

    def confirm(self):
        with self._lock:
            if not self._valid_manual_cycle() or self.phase != "PREVIEW" or self.candidate is None:
                memory_log("CONFIRM",reason="NO_STABLE_SNAPSHOT")
                return False
            return self._submit(self.candidate,
                                manual=bool(getattr(self, "_manual_selection", False)))

    def choose_again(self):
        return self.open_catalog()

    def open_catalog(self):
        with self._lock:
            if not self._valid_manual_cycle() or self.mixture_blocked:
                return False
            if self.phase not in {"PREVIEW", "SELECT_PRODUCT", "LOW_CONFIDENCE"}:
                return False
            self.phase = "MANUAL_CATALOG"
            self.selection_restricted = False
            if self.ui:
                self.ui.set_manual_catalog(self.products, self.weight_g)
            return True

    def confirm_single_type(self):
        """Explicit customer attestation can resolve uncertainty, never proven mixtures."""
        with self._lock:
            if self.phase != "UNCERTAIN_MIXTURE" or not self._valid_manual_cycle():
                return False
            self.single_type_confirmed = True
            self.mixture_blocked = False
            self.selection_restricted = False
            self.candidate = None
            self.phase = "MANUAL_CATALOG"
            if self.ui:
                self.ui.set_manual_catalog(self.products,self.weight_g)
            return True

    def retry(self):
        with self._lock:
            if self.phase != "LOW_CONFIDENCE":
                return False
            self.captured = False
            self.phase = "WEIGHING"
            if self.ui:
                self.ui.set_weighing()
            weight = self.weight_g
        if self.on_retry is not None:
            self.on_retry(weight)
        return True

    def _submit(self, product, manual=False, timings=None):
        if self.phase != "PREVIEW" or not self._valid_manual_cycle():
            return False
        if self.mixture_blocked or self.phase in {"MULTI_CLASS", "UNCERTAIN_MIXTURE"}:
            return False
        if self.transaction_submitted:
            return False
        current = next((p for p in self.products if p["product_code"]==product["product_code"] and p.get("id")==product.get("id")), None)
        if current is None:
            return False
        try:
            cart = self.cart.add(product, self.weight_g, self.cycle_token, self.session_id,
                                 revision=getattr(self, "_action_revision", None),
                                 image_path=self.image_path, confidence=self.confidence)
        except (CartError, OSError) as exc:
            self.error(self.cycle_id, str(exc), force=True)
            return False
        self.transaction_submitted = True
        self.final_product_code = product["product_code"]
        self.phase = "RESULT"
        if self.ui:
            self.ui.show_added(next(i for i in cart["items"] if i["product_code"] == product["product_code"]))
        if manual and self.save_samples and not self.yolo_only:
            try:
                quality = None
                if self.sample_validator is not None:
                    if type(product.get('id')) is not int or product['id']<=0:
                        raise ValueError('INVALID_ENROLLMENT_IDENTITY')
                    quality=self.sample_validator(product,ROOT/self.image_path)
                saved_sample=save_learned_sample(product,self.image_path,self.ai_label,self.confidence,
                    confirmation=dict(cycle_token=self.cycle_token,session_id=self.session_id,
                                      weight_g=str(self.weight_g),action='add_to_cart',
                                      single_type_confirmed=self.single_type_confirmed,
                                      learning_scope='whole_roi_scene',
                                      **({'quality':quality} if quality is not None else {})))
                if saved_sample is not None:
                    logging.info('SAMPLE_SAVED=True SKU=%s PRODUCT_ID=%s IMAGE=%s',
                                 product['product_code'],product.get('id'),saved_sample)
                    if self.on_sample_saved is not None:
                        try:self.on_sample_saved(saved_sample)
                        except Exception:
                            logging.exception('EMBEDDING_SAVED=False SKU=%s DECISION_REASON=REFRESH_FAILED; confirmed JPEG retained',
                                              product['product_code'])
            except Exception as exc:
                if self.ui and hasattr(self.ui,'set_learning_status'):
                    self.ui.set_learning_status(dict(state='FAILED',sku=product['product_code'],
                                                     reason=str(exc)))
                logging.warning('SAMPLE_SAVED=False SKU=%s DECISION_REASON=SAVE_OR_EMBEDDING_FAILED',product['product_code'])
                logging.warning("Cannot save confirmed training sample for %s: %s",self.final_product_code,exc)

        return True

    def dispatch_action(self, action, payload):
        """Serialize HTTP mutations with recognition; reject old tabs/replayed requests."""
        with self._lock:
            cart = self.cart.snapshot()
            if payload["session_id"] != cart["session_id"] or payload["revision"] != cart["revision"]:
                return False
            payments = getattr(self.ui, 'payments', None)
            if action.startswith('payment_') and payments is None:
                return False
            if payments and (action.startswith('payment_') or action == 'complete_session'):
                try:
                    if action in {'payment_start', 'complete_session'}:
                        if self._checkout_issues(cart):
                            return False
                        accepted = payments.begin(cart['session_id'], cart['revision'],
                            payload.get('payment_method'), self.products, _setting('DEVICE_ID') or None)
                    else:
                        accepted = payments.action(action.removeprefix('payment_'), cart['session_id'],
                            cart['revision'], payload.get('confirmed') is True)
                    if accepted:
                        # Invalidate any in-flight recognition without touching AI policy.
                        self.cycle_id += 1
                        self.captured = not self._tray_empty
                        self.cycle_token = None
                        self.candidate = None
                        self.ui.set_cycle_token(None)
                        self.ui.clear_added()
                    return accepted
                except (CartError, ValueError):
                    return False
            if action in {"remove_item", "undo_item", "cancel_session", "complete_session"}:
                try:
                    if action in {"remove_item", "undo_item"}:
                        self.cart.remove(payload["product_code"], cart["session_id"], cart["revision"],
                                         undo=action == "undo_item")
                        if self.phase == "RESULT":
                            self.ui.clear_added()
                    else:
                        if action=="complete_session" and self._checkout_issues(cart):
                            if self.ui:self.ui.set_error("Giỏ hàng cần kiểm tra", "; ".join(self._checkout_issues(cart)))
                            return False
                        self.cart.finish(cart["session_id"], cart["revision"], cancel=action == "cancel_session",
                                         products=self.products, device_id=_setting("DEVICE_ID") or None)
                        if action == "complete_session" and self.on_checkout:
                            self.on_checkout()
                        # Keep the physical removal latch. Do not re-add the same object.
                        self.cycle_id += 1
                        self.captured = not self._tray_empty
                        self.cycle_token = None
                        self.phase = "CLOSED"
                        self.candidate = None
                        self.ui.set_cycle_token(None)
                        self.ui.show_closed(cancelled=action == "cancel_session")
                        if action == "cancel_session" and self._tray_empty:
                            self.cart.ensure_active()
                    return True
                except CartError:
                    return False
            if cart["status"] != "ACTIVE" or not self.cycle_token or payload.get("cycle_token") != self.cycle_token:
                return False
            self._action_revision = payload["revision"]
            try:
                if action == "select":
                    return self.select(payload["product_code"])
                return bool(getattr(self, action)())
            finally:
                self._action_revision = None
