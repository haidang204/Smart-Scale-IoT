"""Persistent NCNN inference process. Standard output is JSON lines only."""

import json
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path

from backend_service import _setting
from product_catalog import normalize_label


MODEL_PATH = str(Path(__file__).resolve().parent / "models/produce_yolo11n_640_ncnn_model")
IMAGE_SIZE = 640
CLASS_NAMES = {0: "banana", 1: "carrot", 2: "chilli",
               3: "cucumber", 4: "mango", 5: "tomato"}


def validate_model_files():
    """Reject missing exports or metadata inconsistent with the deployed model."""
    import yaml

    folder = Path(MODEL_PATH)
    for name in ("metadata.yaml", "model.ncnn.param", "model.ncnn.bin"):
        if not (folder / name).is_file() or (folder / name).stat().st_size == 0:
            raise ValueError(f"Missing or empty NCNN model file: {folder / name}")
    metadata = yaml.safe_load((folder / "metadata.yaml").read_text(encoding="utf-8"))
    if (not isinstance(metadata, dict) or metadata.get("task") != "detect"
            or metadata.get("imgsz") != [IMAGE_SIZE, IMAGE_SIZE]
            or metadata.get("names") != CLASS_NAMES
            or "YOLO11n" not in metadata.get("description", "")):
        raise ValueError("Expected YOLO11n detect, 640x640, and the six configured classes")
    return metadata


def confidence_threshold():
    try:
        threshold = float(_setting("AI_CONFIDENCE_THRESHOLD") or "0.65")
        if 0 <= threshold <= 1:
            return threshold
    except ValueError:
        pass
    return 0.65


def send(payload):
    sys.__stdout__.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.__stdout__.flush()


def predict(model, image):
    image_path = Path(image)
    if not image_path.is_file():
        raise FileNotFoundError(f"Image not found: {image_path}")

    with redirect_stdout(sys.stderr):
        started = time.perf_counter()
        result = model.predict(
            source=str(image_path), imgsz=IMAGE_SIZE, conf=0.25,
            device="cpu", verbose=False,
        )[0]

    predict_ms = (time.perf_counter() - started) * 1000
    inference_ms = float(result.speed["inference"])
    boxes = result.boxes
    if boxes is None or len(boxes) == 0:
        return {"ok": True, "class_name": None, "confidence": 0.0,
                "label": None, "status": "LOW_CONFIDENCE", "detections": [],
                "inference_ms": inference_ms, "predict_ms": predict_ms}

    best = int(boxes.conf.argmax().item())
    confidence = float(boxes.conf[best].item())
    class_id = int(boxes.cls[best].item())
    class_name = normalize_label(result.names[class_id])
    detections = [
        {"label": normalize_label(result.names[int(boxes.cls[index].item())]),
         "confidence": float(boxes.conf[index].item()),
         "bbox": [float(value) for value in boxes.xyxy[index].tolist()]}
        for index in range(len(boxes))
    ]
    return {"ok": True, "class_name": class_name,
            "label": class_name, "status": "ACCEPTED" if confidence >= confidence_threshold() else "LOW_CONFIDENCE",
            "confidence": confidence, "inference_ms": inference_ms,
            "predict_ms": predict_ms,
            "detections": detections}


def main():
    try:
        with redirect_stdout(sys.stderr):
            import numpy as np
            from ultralytics import YOLO

            started = time.perf_counter()
            validate_model_files()
            model = YOLO(MODEL_PATH, task="detect")
            # Ultralytics initializes its NCNN backend on the first prediction.
            model.predict(source=np.zeros((IMAGE_SIZE, IMAGE_SIZE, 3), dtype=np.uint8),
                          imgsz=IMAGE_SIZE, conf=0.25, device="cpu", verbose=False)
            if model.names != CLASS_NAMES:
                raise ValueError(f"Unexpected model classes after NCNN loading: {model.names}")
            load_ms = (time.perf_counter() - started) * 1000
    except Exception as exc:
        send({"ready": False, "error": f"Model initialization failed: {exc}"})
        return 1

    send({"ready": True, "load_ms": round(load_ms, 1)})
    for line in sys.stdin:
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(request.get("image"), str):
                raise ValueError("Request must contain an image path")
            send(predict(model, request["image"]))
        except Exception as exc:
            send({"ok": False, "error": str(exc)})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
