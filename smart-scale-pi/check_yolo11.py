"""Read-only inference/catalog audit; never opens UART or writes backend/cart data.

Use --capture for one real camera ROI JPEG, or pass existing JPEGs as arguments.
Only new captures and this script's JSON report are written to a new output folder.
"""
import argparse
from datetime import datetime
import json
import logging
import math
from pathlib import Path
import statistics
import time

from ai_service import AIService
from ai_worker import CLASS_NAMES, MODEL_PATH, IMAGE_SIZE
from backend_service import BackendService, BackendServiceError
from product_catalog import normalize_products, products_for_ai_label
from product_image_cache import load_cached_catalog


def mapping_report(products):
    return {label: [{"product_id": p.get("id"), "sku": p["product_code"],
                     "price_per_kg": p["price_per_kg"]}
                    for p in products_for_ai_label(label, products)]
            for label in CLASS_NAMES.values()}


def validate_prediction(prediction, size):
    width, height = size
    for detection in prediction["detections"]:
        if detection["label"] not in CLASS_NAMES.values():
            raise ValueError(f"Unexpected YOLO11n label: {detection['label']}")
        x1, y1, x2, y2 = detection["bbox"]
        if (not all(math.isfinite(v) for v in (x1, y1, x2, y2)) or
                not 0 <= x1 < x2 <= width or not 0 <= y1 < y2 <= height):
            raise ValueError(f"Bounding box outside input JPEG {size}: {detection['bbox']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("images", nargs="*", type=Path)
    parser.add_argument("--capture", action="store_true")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--output-dir", type=Path, default=Path("calibration") / (
        "yolo11_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f")))
    args = parser.parse_args()
    if not 1 <= args.repeat <= 20:
        parser.error("repeat must be in [1,20]")
    # Exclusive folder prevents overwriting any prior images/reports.
    args.output_dir.mkdir(parents=True, exist_ok=False)
    report = {"model_path": MODEL_PATH, "input_size": IMAGE_SIZE, "classes": CLASS_NAMES,
              "catalog_source": "cache", "mapping": {}, "images": [], "camera": "not_requested"}
    products = load_cached_catalog()
    report["cached_mapping"] = mapping_report(products)
    try:
        products = normalize_products(BackendService().get_products())
        report["catalog_source"] = "live_GET_device_products"
    except BackendServiceError as exc:
        report["catalog_error"] = str(exc)
    report["mapping"] = mapping_report(products)
    images = list(args.images)
    if args.capture:
        import camera_service
        camera_service.IMAGE_DIR = args.output_dir
        camera = camera_service.CameraService()
        try:
            camera.start()
            time.sleep(2)
            path, rgb = camera.capture_frame(0)
            report["camera"] = {"roi_jpeg": str(path), "rgb_size": rgb.size,
                                "configuration": camera._camera.camera_configuration(),
                                "roi": camera._roi}
            images.append(path)
        except Exception as exc:
            report["camera"] = {"error": str(exc)}
        finally:
            camera.close()
    ai = AIService()
    try:
        started = time.perf_counter()
        ai.start()
        report["load_ms"] = ai.load_ms
        report["startup_wall_ms"] = (time.perf_counter()-started)*1000
        print(f"MODEL: {MODEL_PATH}; input={IMAGE_SIZE}; classes={CLASS_NAMES}", flush=True)
        for path in images:
            result = {"file": str(path.resolve()), "runs": []}
            try:
                from PIL import Image
                with Image.open(path) as source:
                    result["image_size"] = source.size
                for _ in range(args.repeat):
                    started = time.perf_counter()
                    prediction = ai.predict(path.resolve())
                    prediction["request_wall_ms"] = (time.perf_counter()-started)*1000
                    validate_prediction(prediction, result["image_size"])
                    result["runs"].append(prediction)
                result["median_inference_ms"] = statistics.median(r["inference_ms"] for r in result["runs"])
                result["median_request_ms"] = statistics.median(r["request_wall_ms"] for r in result["runs"])
                print(json.dumps(result, ensure_ascii=False), flush=True)
            except Exception as exc:
                result["error"] = str(exc)
            report["images"].append(result)
    except Exception as exc:
        report["model_error"] = str(exc)
        raise
    finally:
        ai.close()
        (args.output_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False,
            indent=2, default=str) + "\n", encoding="utf-8")
        print(f"REPORT: {args.output_dir / 'report.json'}", flush=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
