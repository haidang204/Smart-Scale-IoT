"""Talk to one long-lived YOLO NCNN worker over JSON lines."""

import json
import logging
import math
import select
import subprocess
from pathlib import Path

from ai_worker import MODEL_PATH, CLASS_NAMES, IMAGE_SIZE


AI_PYTHON = "/home/pi/fruit_cam_test/.venv/bin/python"
WORKER_SCRIPT = Path(__file__).resolve().parent / "ai_worker.py"


class AIServiceError(Exception):
    pass


class WorkerDiedError(AIServiceError):
    pass


class AIService:
    def __init__(self):
        self.process = None
        self.load_ms = None

    def start(self):
        if self.process is not None and self.process.poll() is None:
            return
        self.close()
        try:
            self.process = subprocess.Popen(
                [AI_PYTHON, "-u", str(WORKER_SCRIPT)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, bufsize=1,
            )
            response = self._read_response(timeout=120)
            if response.get("ready") is not True:
                raise AIServiceError(response.get("error", "Worker did not become ready"))
            self.load_ms = float(response["load_ms"])
            logging.info("AI model ready: YOLO11n NCNN path=%s input=%sx%s classes=%s",
                         MODEL_PATH, IMAGE_SIZE, IMAGE_SIZE, CLASS_NAMES)
        except (OSError, ValueError, KeyError, TypeError, AIServiceError) as exc:
            self.close()
            raise AIServiceError(f"AI worker startup failed: {exc}") from exc

    def _read_response(self, timeout):
        if self.process is None or self.process.stdout is None:
            raise WorkerDiedError("AI worker is not running")
        if not select.select([self.process.stdout], [], [], timeout)[0]:
            raise AIServiceError(f"AI worker timed out after {timeout} s")
        line = self.process.stdout.readline()
        if not line:
            raise WorkerDiedError(
                f"AI worker exited (code {self.process.poll()})"
            )
        try:
            response = json.loads(line)
        except json.JSONDecodeError as exc:
            raise AIServiceError(f"Malformed JSON from AI worker: {line.strip()!r}") from exc
        if not isinstance(response, dict):
            raise AIServiceError("AI worker returned a non-object JSON response")
        return response

    def _predict_once(self, image_path):
        if self.process is None or self.process.poll() is not None:
            raise WorkerDiedError("AI worker has stopped")
        try:
            self.process.stdin.write(json.dumps({"image": str(image_path)}) + "\n")
            self.process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise WorkerDiedError(f"Cannot send image to AI worker: {exc}") from exc

        response = self._read_response(timeout=60)
        if response.get("ok") is not True:
            raise AIServiceError(str(response.get("error", "AI inference failed")))
        try:
            class_name = response["class_name"]
            confidence = float(response["confidence"])
            inference_ms = float(response["inference_ms"])
            predict_ms = float(response.get("predict_ms", inference_ms))
            if (class_name is not None and not isinstance(class_name, str)) or not (
                math.isfinite(confidence) and 0 <= confidence <= 1
                and math.isfinite(inference_ms) and inference_ms >= 0
                and math.isfinite(predict_ms) and predict_ms >= 0
            ):
                raise ValueError("Invalid prediction values")
        except (KeyError, TypeError, ValueError) as exc:
            raise AIServiceError(f"Malformed AI result: {exc}") from exc
        detections = response.get("detections", [])
        try:
            if not isinstance(detections, list):
                raise ValueError("Invalid detections")
            detections = [{"label": str(item["label"]), "confidence": float(item["confidence"]),
                           **({"bbox": [float(value) for value in item["bbox"]]}
                              if "bbox" in item else {})} for item in detections]
            if any(not 0 <= item["confidence"] <= 1 or not math.isfinite(item["confidence"])
                   for item in detections):
                raise ValueError("Invalid detection confidence")
            if any("bbox" in item and (len(item["bbox"]) != 4 or
                   not all(math.isfinite(value) for value in item["bbox"]) or
                   item["bbox"][0] >= item["bbox"][2] or item["bbox"][1] >= item["bbox"][3])
                   for item in detections):
                raise ValueError("Invalid detection bbox")
        except (KeyError, TypeError, ValueError) as exc:
            raise AIServiceError(f"Malformed AI detections: {exc}") from exc
        return {"class_name": class_name, "label": response.get("label") or class_name,
                "confidence": confidence, "inference_ms": inference_ms,
                "predict_ms": predict_ms,
                "status": response.get("status", "ACCEPTED"), "detections": detections}

    def predict(self, image_path):
        for attempt in range(2):
            try:
                self.start()
                return self._predict_once(image_path)
            except WorkerDiedError:
                self.close()
                if attempt == 1:
                    raise
            except AIServiceError:
                self.close()
                raise

    def close(self):
        process = self.process
        self.process = None
        if process is None:
            return
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if process.stdout is not None:
            process.stdout.close()
