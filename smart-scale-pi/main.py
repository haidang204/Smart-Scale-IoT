"""Capture and classify once per stable weighing cycle."""

import logging
import time

from ai_service import AIService, AIServiceError
from ai_worker import CLASS_NAMES
from backend_service import BackendService, BackendServiceError, _setting
from backend_connection import get_manager
from bbox_verification import BackgroundVerifier
from memory_diagnostics import memory_log
import camera_service
from camera_service import capture_frame
from embedding_service import create_extractor
from kiosk_flow import KioskFlow, confidence_threshold
from mixture_detection import (MixtureVerifier, mixture_enabled, uncertain_result,
                               ForegroundCoverageVerifier, ObjectHomogeneityVerifier)
from product_image_cache import load_cached_catalog, save_cached_catalog, sync_product_images
from product_catalog import normalize_products, products_for_ai_label, normalize_label
from product_memory import ProductMemory, memory_regions
from catalog_sync import CatalogSync
from serial_reader import read_events
from ui_server import UIServer
from cart_service import CartService
from order_sync import OrderSyncWorker
from payments import PaymentService
from camera_session import camera_session, CameraBusyError
from enrollment_service import EnrollmentService, check_sample_quality
from capture_quality import inspect_capture


def recognition_verifiers(flow, memory, extractor):
    """Select mutually exclusive pipelines before reading legacy reference settings."""
    if flow.fusion70_policy.background_free:
        return None, None, None, ObjectHomogeneityVerifier(extractor)
    mixture=MixtureVerifier.from_environment(memory) if mixture_enabled() else None
    path=_setting('PRODUCT_MEMORY_BBOX_BACKGROUND')
    bbox=BackgroundVerifier.from_record(path) if path else BackgroundVerifier()
    coverage=ForegroundCoverageVerifier.from_environment()
    homogeneous=ObjectHomogeneityVerifier(extractor) if (
        flow.homogeneity_enabled or flow.priority_policy.enabled or flow.fusion70_policy.enabled) else None
    return mixture,bbox,coverage,homogeneous


def background_free_evidence(image, rgb, detections, verifier, cycle, relative_path,
                             region_verifier=None,memory=None,products=()):
    from roi import load_config
    quality=inspect_capture(image,rgb,load_config())
    homogeneous=verifier.analyze(rgb,detections,background_free=True)
    bind=dict(cycle_id=cycle,image_path=relative_path)
    result=dict(image_quality={**quality,**bind},object_homogeneity={**homogeneous,**bind})
    if region_verifier is not None:
        result['region_fusion']={**region_verifier.analyze(rgb,detections,memory,products,image,load_config(),
            homogeneity=homogeneous),**bind}
    return result


def configure_logging():
    """Camera imports may install a WARNING handler before the CLI starts."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s", force=True)


def save_region_capture_debug(image,rgb,evidence):
    """Opt-in exact current input, no reference/masks and no enrollment writes."""
    import json,hashlib
    started=time.perf_counter()
    try:
        path=image.with_name(image.stem+'_region_rgb.png')
        rgb.save(path,compress_level=1)
        record=dict(image_path=str(image),image_sha256=hashlib.sha256(image.read_bytes()).hexdigest(),
            rgb_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),evidence=evidence)
        image.with_name(image.stem+'_region_debug.json').write_text(json.dumps(record,indent=2))
    except (OSError,ValueError):
        logging.warning('Region capture debug unavailable; decision unchanged')
    return (time.perf_counter()-started)*1000


def save_foreground_debug(image_path,rgb,coverage):
    """Retain exact post-ROI RGB/masks for opt-in acceptance, never enrollment."""
    from PIL import Image
    started=time.perf_counter()
    try:
        rgb.save(image_path.with_name(image_path.stem+'_fusion_rgb.png'),compress_level=1)
        for name in ['mask','raw_mask','shadow_mask','unfiltered_mask','background_mask','surface_mask']:
            value=coverage.get(name)
            if hasattr(value,'shape'):
                Image.fromarray((value*255).astype('uint8')).save(
                    image_path.with_name(image_path.stem+'_fusion_'+name+'.png'))
    except OSError:
        logging.warning('Foreground debug export failed; recognition evidence unchanged')
    return (time.perf_counter()-started)*1000


def run(*, research=False) -> None:
    """Production is YOLO-only. Research must be explicitly invoked from Python."""
    connections = get_manager(_setting('BACKEND_BASE_URL'), activate_pending=True)
    # Every client, including retries/SSE, is pinned to this address for this run.
    def backend_factory():
        return BackendService(base_url=connections.active_url)
    ai = AIService()
    reader = read_events()
    cart = CartService()
    outbox = OrderSyncWorker(cart, backend_factory=backend_factory)
    outbox.start()
    ui = UIServer(cart=cart)
    ui.connection_manager = connections
    payments = PaymentService(cart, backend_factory=backend_factory)
    ui.payments = payments
    payments.start()
    try:
        ui.start()
        ui.set_idle()
        print(f"Customer display: {ui.url}", flush=True)
    except OSError as exc:
        logging.error("Customer display unavailable: %s", exc)
        ui = None
    backend = None
    products = load_cached_catalog()
    if not research:
        from yolo_only import saleable_products
        products = saleable_products(products)
    try:
        backend = backend_factory()
    except BackendServiceError:
        logging.warning("Backend configuration unavailable; using cached catalog")
    if ui and hasattr(ui, "set_catalog"):
        ui.set_catalog(products)
    for label in CLASS_NAMES.values():
        matches = products_for_ai_label(label, products)
        if not matches:
            logging.warning("AI catalog mapping missing: %s; configure ai_label and SKU/price in Admin Web", label)
        else:
            logging.info("AI catalog mapping %s -> %s", label, [
                {"product_id": p.get("id"), "sku": p["product_code"],
                 "price_per_kg": p["price_per_kg"]} for p in matches])
    require_confirmation = True  # Every weighing requires an explicit add-to-cart action.
    flow = KioskFlow(ui, backend, products, require_confirmation, cart=cart,retrieval_ui=research,yolo_only=not research)
    flow.on_checkout = outbox.notify
    catalog = CatalogSync(flow.apply_catalog,
                          on_status=ui.set_catalog_status if ui else None,
                          backend_factory=backend_factory,
                          on_images=lambda rows: sync_product_images(
                              [p for p in rows if p.get("is_active",True)], connections.active_url))
    catalog.load_cache()
    catalog.start()
    enrollment = memory = extractor = None
    mixture = bbox_verifier = coverage_verifier = homogeneity_verifier = region_verifier = None
    if research:
        enrollment = None
        extractor_failed = False
        try:
            extractor = create_extractor()
            memory = ProductMemory(extractor) if extractor is not None else None
        except Exception:
            logging.exception("Product Memory initialization failed; continuing with YOLO")
            memory = None
            extractor_failed = True
        if memory is None:
            logging.info("Product Memory inactive: no validated embedding extractor")
        if memory is not None or extractor_failed:
            from product_memory import ROOT as samples_root
            initial_memory = memory
            def memory_factory():
                return initial_memory if initial_memory is not None else ProductMemory(create_extractor())
            enrollment=EnrollmentService(memory_factory,samples_root,flow.catalog_snapshot,
                on_status=ui.set_learning_status if ui else None)
            flow.on_sample_saved=enrollment.submit
            enrollment.start()
        mixture,bbox_verifier,coverage_verifier,homogeneity_verifier=recognition_verifiers(
            flow,memory,extractor if memory is not None else None)
        region_verifier=None
        if flow.fusion70_policy.region_aware:
            from region_fusion import RegionFusionVerifier
            region_verifier=RegionFusionVerifier(extractor if memory is not None else None,
                _setting('PRODUCT_MEMORY_OBJECT_BANK') or 'object-bank-not-configured.json')
            logging.info('Background-free region search=ON reviewed_object_bank=%s error=%s; trial only',
                bool(region_verifier.bank),region_verifier.error)
        logging.info('Foreground coverage veto=%s conflict_preview=%s calibration=%s; experimental opt-in',
            flow.coverage_enabled,flow.conflict_preview_enabled,
            bool(coverage_verifier and coverage_verifier.reference.usable))
        logging.info('Object homogeneity=%s foreground_method=%s; no SKU identity inferred from appearance alone',
            flow.homogeneity_enabled,coverage_verifier.VERSION if coverage_verifier else 'OFF')
        logging.info('Memory priority preview=%s weak=%s medium=%s fair=%s margin=%s; trial only, Add required',
            flow.priority_policy.enabled,flow.priority_policy.weak_nearest,flow.priority_policy.medium_nearest,
            flow.priority_policy.fair_nearest,flow.priority_policy.margin)
        logging.info('Fusion mode=%s YOLO recognition=%s Memory nearest=%s margin=%s; strong/detection unchanged',
            'FUSION_70_BACKGROUND_FREE' if flow.fusion70_policy.background_free else 'FUSION_70' if flow.fusion70_policy.enabled else 'LEGACY',flow.fusion70_policy.yolo_threshold,
            flow.fusion70_policy.memory_threshold,flow.fusion70_policy.margin)
        if enrollment is not None:
            flow.sample_validator=lambda product,path: check_sample_quality(
                path, enrollment.samples_dir/product['product_code'],bbox_verifier)
        logging.info('Weak bbox policy=%s reference=%s',flow.bbox_policy,bbox_verifier.provenance if bbox_verifier else 'SKIPPED_BACKGROUND_FREE')
        if flow.fusion70_policy.background_free:
            logging.info('BACKGROUND_FREE reference loading, bbox background, mixture segmenter, foreground coverage/scene, boundary calibration and debug masks SKIPPED; Add required')
        logging.info("Experimental Product Memory mixture verification: %s", "ON" if mixture else "OFF")
    else:
        logging.info('Recognition mode=YOLO_ONLY; Product Memory and enrollment disabled')
    if ui:
        ui.set_action_handler(flow)
    stable_at = None
    def process_weight(weight):
        nonlocal stable_at, memory
        cycle_started = stable_at if stable_at is not None else time.perf_counter()
        stable_at = None
        cycle_id = flow.begin(weight)
        if cycle_id is None:
            return
        timings = {"uart_stable_received_ms": 0.0,
                   "stable_to_weight_ms": (time.perf_counter() - cycle_started) * 1000}
        try:
            started = time.perf_counter()
            image, rgb = capture_frame(weight)
            relative_path = image.relative_to(image.parent.parent).as_posix()
            flow.attach_capture(cycle_id, relative_path)
            logging.info('CAPTURE CYCLE=%s IMAGE=%s WEIGHT_G=%s', cycle_id, relative_path, weight)
            timings["camera_capture_ms"] = (time.perf_counter() - started) * 1000
            started = time.perf_counter()
            try:
                prediction = ai.predict(image)
                prediction['source_status']='OK'
            except Exception:
                logging.exception('YOLO unavailable; requiring manual product selection')
                prediction=dict(class_name=None,label=None,confidence=0.0,inference_ms=0.0,
                                status='LOW_CONFIDENCE',detections=[],source_status='FAILED')
            timings["yolo_request_ms"] = (time.perf_counter() - started) * 1000
            if not research:
                # Current-frame checks are independent of learned identity and references.
                from roi import load_config
                quality = inspect_capture(image, rgb, load_config())
                prediction['image_quality'] = dict(quality, cycle_id=cycle_id, image_path=relative_path)
                timings['image_quality_ms'] = quality.get('analysis_ms', 0)
            if bbox_verifier is not None and flow.bbox_policy!='legacy':
                verification_started=time.perf_counter()
                try:
                    verification=bbox_verifier.verify(rgb,prediction.get('detections') or [],confidence_threshold())
                except Exception:
                    logging.exception('Bbox verification unavailable; retaining existing guards')
                    verification=dict(usable=False,rows=[],provenance='verification_failed')
                verification.update(cycle_id=cycle_id,image_path=relative_path)
                prediction['bbox_verification']=verification
                for row in verification['rows']:
                    memory_log('BBOX_EVIDENCE',cycle=cycle_id,**{**row,'bbox':str(row.get('bbox'))},
                               reference=verification['provenance'])
                timings['bbox_verification_ms']=(time.perf_counter()-verification_started)*1000
            timings["yolo_inference_ms"] = prediction["inference_ms"]
            timings["yolo_predict_ms"] = prediction.get("predict_ms", prediction["inference_ms"])
            timings["yolo_preprocess_postprocess_ms"] = max(
                0.0, timings["yolo_predict_ms"] - timings["yolo_inference_ms"])
            reference_products = flow.catalog_snapshot()
            if enrollment is not None:
                memory = enrollment.memory
                if mixture is not None:mixture.memory=memory
            memory_result = None
            known_detections = [d for d in prediction.get("detections", [])
                                if d["confidence"] >= confidence_threshold()]
            known_classes = {normalize_label(d["label"]) for d in known_detections}
            if memory is not None:
                try:
                    memory_result = memory.match_scene(image, rgb, reference_products,
                                                       prediction.get("detections") or [], timings=timings)
                except Exception:
                    logging.exception("Product Memory failed; requiring customer confirmation")
            # Retrieval survives either source failure; absent YOLO cannot
            # certify a homogeneous scene or grant strong recognition.
            if not flow.fusion70_policy.background_free and prediction['source_status']=='FAILED' and memory_result is not None:
                memory_result={**memory_result,'source_status':'YOLO_UNAVAILABLE'}
            if mixture is not None and len(known_classes) <= 1:
                # The experimental segmenter can veto a mixed/uncertain tray,
                # but cannot bypass the full-frame YOLO/Memory conflict policy.
                try:
                    verification = mixture.analyze(rgb, reference_products,
                                                   prediction.get("detections") or [], timings)
                    if verification.get("status") != "auto":
                        memory_result = {**(memory_result or {}), **verification}
                except Exception:
                    logging.exception("Mixture verification unavailable; blocking this cycle")
                    memory_result = {**(memory_result or {}), **uncertain_result("verification_failed")}
            if flow.fusion70_policy.background_free:
                if enrollment is not None and enrollment.memory is not None:
                    homogeneity_verifier.extractor=enrollment.memory.extractor
                evidence=background_free_evidence(image,rgb,prediction.get('detections') or [],
                    homogeneity_verifier,cycle_id,relative_path,region_verifier,memory_result,reference_products)
                prediction.update(evidence)
                if region_verifier is not None and _setting('PRODUCT_MEMORY_DEBUG').lower() in {'1','true','yes','on'}:
                    timings['region_capture_debug_ms']=save_region_capture_debug(image,rgb,evidence)
                for name,value in evidence.items():
                    memory_log(name.upper(),cycle=cycle_id,**value)
                    timings[name+'_ms']=value.get('analysis_ms',0)
            elif coverage_verifier is not None or flow.conflict_preview_enabled or flow.homogeneity_enabled or flow.priority_policy.enabled or flow.fusion70_policy.enabled:
                try:
                    coverage=(coverage_verifier.analyze(rgb,prediction.get('detections') or [],
                        return_mask=homogeneity_verifier is not None)
                        if coverage_verifier is not None else dict(usable=False,reason='COVERAGE_CALIBRATION_REQUIRED'))
                except Exception:
                    logging.exception('Foreground verification unavailable; keeping guard')
                    coverage=dict(usable=False,reason='COVERAGE_ERROR')
                if homogeneity_verifier is not None:
                    # Reuse the unchanged thread-safe extractor. Source failure
                    # cannot grant homogeneity; the verifier fails closed.
                    if enrollment is not None and enrollment.memory is not None:
                        homogeneity_verifier.extractor=enrollment.memory.extractor
                    homogeneity=homogeneity_verifier.analyze(rgb,prediction.get('detections') or [],coverage)
                    homogeneity.update(cycle_id=cycle_id,image_path=relative_path)
                    prediction['object_homogeneity']=homogeneity
                    if flow.priority_policy.enabled or flow.fusion70_policy.enabled:
                        scene=homogeneity_verifier.analyze_scene(rgb,prediction.get('detections') or [],coverage,homogeneity)
                        scene.update(cycle_id=cycle_id,image_path=relative_path)
                        prediction['foreground_scene']=scene
                        memory_log('FOREGROUND_SCENE',cycle=cycle_id,**scene)
                        timings['foreground_scene_ms']=scene.get('analysis_ms',0)
                    memory_log('OBJECT_HOMOGENEITY',cycle=cycle_id,**homogeneity)
                    timings['object_homogeneity_ms']=homogeneity.get('analysis_ms',0)
                if flow.fusion70_policy.enabled and _setting('PRODUCT_MEMORY_DEBUG').lower() in {'1','true','yes','on'}:
                    timings['foreground_debug_export_ms']=save_foreground_debug(image,rgb,coverage)
                # Array masks are internal feature inputs, never log payloads.
                coverage={k:v for k,v in coverage.items() if not hasattr(v,'shape')}
                coverage.update(cycle_id=cycle_id,image_path=relative_path)
                prediction['foreground_coverage']=coverage
                memory_log('FOREGROUND_COVERAGE',cycle=cycle_id,**coverage)
                for index,region in enumerate(coverage.get('background_regions',[])):
                    memory_log('BOUNDARY_BACKGROUND',cycle=cycle_id,index=index,
                        **{k:str(v) if isinstance(v,list) else v for k,v in region.items()})
                for index,region in enumerate(coverage.get('boundary_regions',[])):
                    memory_log('BOUNDARY_REGION',cycle=cycle_id,index=index,
                        bbox=str(region['bbox']),area=region['area'],boundary_pixels=region['boundary_pixels'],
                        detector_support=str(region['detector_support']),body_supported=region['body_supported'],
                        alpha_median=region['alpha_median'],chroma_median=region['chroma_median'])
                memory_log('FOREGROUND_STAGE',cycle=cycle_id,**coverage.get('stage_ms',{}))
                timings['foreground_coverage_ms']=coverage.get('analysis_ms',0)
            logging.info('AI_SOURCES YOLO_STATUS=%s MEMORY_STATUS=%s BANK_REVISION=%s',
                prediction['source_status'],(memory_result or {}).get('status','UNAVAILABLE'),
                (memory_result or {}).get('bank_revision'))
            print(f"AI: {prediction['class_name']} {prediction['confidence']:.2%}", flush=True)
            flow.recognized(cycle_id, prediction, relative_path, memory_result, timings=timings)
        except Exception:
            logging.exception("Capture or AI failed")
            flow.error(cycle_id)
        finally:
            timings["stable_to_ui_ms"] = (time.perf_counter() - cycle_started) * 1000
            logging.info("PERF cycle=%s %s", cycle_id, " ".join(
                f"{key.removesuffix('_ms')}={value:.1f}" + (" ms" if key.endswith("_ms") else "")
                for key, value in timings.items()))
    flow.on_retry = process_weight
    try:
        try:
            camera_started = time.perf_counter()
            getattr(camera_service, "start_camera", lambda: None)()
            logging.info("PERF camera_warmup=%.1f ms", (time.perf_counter() - camera_started) * 1000)
        except Exception:
            logging.exception("Camera warmup failed; retrying on capture")
        try:
            ai.start()
            print(f"AI model ready: {ai.load_ms:.1f} ms", flush=True)
        except AIServiceError as exc:
            print(f"AI ERROR: {exc}", flush=True)
            if ui:
                ui.set_error("Không nhận diện được sản phẩm")
        for event in reader:
            if event.kind == "STATE":
                print(f"STATE -> {event.state}", flush=True)
                if event.state == "EMPTY":
                    flow.empty()
                elif event.state == "MOVING":
                    flow.moving()
                elif event.state == "STABLE" and not flow.captured and ui:
                    stable_at = time.perf_counter()
                    ui.set_recognizing()
                elif event.state == "STABLE" and not flow.captured:
                    stable_at = time.perf_counter()
            elif event.kind == "WEIGHT" and event.status == "STABLE":
                process_weight(event.weight)
            elif event.kind == "ERROR":
                logging.error("STM32 reported: %s", event.state)
                if ui:
                    ui.set_error("Cân tạm thời không sẵn sàng")
    finally:
        catalog.stop()
        if enrollment is not None:enrollment.stop()
        reader.close()
        ai.close()
        getattr(camera_service, "close_camera", lambda: None)()
        if ui:
            ui.stop()
        outbox.stop()
        payments.stop()
        cart.close()


if __name__ == "__main__":
    configure_logging()
    try:
        with camera_session():
            run()
    except CameraBusyError as exc:
        logging.error('%s', exc)
        raise SystemExit(2) from None
    except KeyboardInterrupt:
        print("\nStopped.")
