"""MobileNetV2 TFLite features for confirmed Product Memory images."""

import hashlib
import math
import threading
import time
from pathlib import Path

import numpy as np


MODEL_PATH = Path(__file__).resolve().parent / "models/product_memory_mobilenet_v2_1.0_224_quant.tflite"
MODEL_SHA256 = "f08d447cde49b4e0446428aa921aff0a14ea589fa9c5817b31f83128e9a43c1d"
FEATURE_TENSOR = "MobilenetV2/Logits/AvgPool"
EMBEDDING_DIM = 1280
PREPROCESS_VERSION = "rgb_bilinear_224_exif_v1"


class EmbeddingUnavailableError(RuntimeError):
    """The local feature extractor cannot be initialized."""


class EmbeddingExtractionError(RuntimeError):
    """An image cannot be embedded; callers can fall back to YOLO."""


def normalize_embedding(values):
    """Return a finite, unit-length float vector or reject an invalid result."""
    try:
        vector = [float(value) for value in values]
        if not vector or not all(math.isfinite(value) for value in vector):
            raise ValueError("Embedding must contain finite values")
        norm = math.sqrt(sum(value * value for value in vector))
        if not math.isfinite(norm) or norm <= 0:
            raise ValueError("Embedding has zero or invalid length")
        return [value / norm for value in vector]
    except (TypeError, OverflowError) as exc:
        raise ValueError("Invalid embedding") from exc


class MobileNetV2Extractor:
    """Return the 1280-d global average pool before MobileNetV2's classifier."""

    dimension = EMBEDDING_DIM

    def __init__(self, model_path=MODEL_PATH):
        from ai_edge_litert.interpreter import Interpreter

        self.model_path = Path(model_path)
        try:
            digest = hashlib.sha256(self.model_path.read_bytes()).hexdigest()
            if self.model_path == MODEL_PATH and digest != MODEL_SHA256:
                raise EmbeddingUnavailableError("Product Memory model checksum mismatch")
            self.interpreter = Interpreter(model_path=str(self.model_path), num_threads=2)
            self.interpreter.allocate_tensors()
            input_detail = self.interpreter.get_input_details()[0]
            feature = next(detail for detail in self.interpreter.get_tensor_details()
                           if detail["name"] == FEATURE_TENSOR)
            if (tuple(input_detail["shape"]) != (1, 224, 224, 3) or
                    input_detail["dtype"] != np.uint8 or
                    int(np.prod(feature["shape"])) != EMBEDDING_DIM):
                raise EmbeddingUnavailableError("Unexpected MobileNetV2 tensor layout")
            self.input_index = int(input_detail["index"])
            self.feature_index = int(feature["index"])
            self.input_scale, self.input_zero = input_detail["quantization"]
            self.feature_scale, self.feature_zero = feature["quantization"]
            if self.input_scale <= 0 or self.feature_scale <= 0:
                raise EmbeddingUnavailableError("Invalid MobileNetV2 quantization")
        except (OSError, StopIteration, ValueError) as exc:
            raise EmbeddingUnavailableError(f"Product Memory model unavailable: {exc}") from exc
        self.model_id = f"mobilenet_v2_1.0_224_quant_avgpool:{digest}:{PREPROCESS_VERSION}"
        self._lock = threading.Lock()

    def extract_embedding(self, image_path, timings=None):
        """Decode an image and return a finite L2-normalized float32 vector."""
        from PIL import Image, ImageOps

        try:
            started = time.perf_counter()
            with Image.open(image_path) as source:
                # exif_transpose copies the full frame even when orientation is normal.
                oriented = (ImageOps.exif_transpose(source)
                            if source.getexif().get(274, 1) not in (None, 1)
                            else source)
                image = oriented.convert("RGB")
            if timings is not None:
                timings["memory_image_read_ms"] = (time.perf_counter() - started) * 1000
            return self.extract_rgb(image, timings)
        except (OSError, ValueError, RuntimeError) as exc:
            raise EmbeddingExtractionError(f"Cannot embed {image_path}: {exc}") from exc

    def extract_rgb(self, image, timings=None):
        """Embed an RGB PIL image already held in memory, including a cropped region."""
        from PIL import Image

        try:
            started = time.perf_counter()
            image = image.resize((224, 224), Image.Resampling.BILINEAR)
            rgb = np.asarray(image, dtype=np.float32)
            # MobileNetV2's quantized input represents RGB / 127.5 - 1.
            normalized = rgb / 127.5 - 1.0
            quantized = np.clip(np.rint(normalized / self.input_scale + self.input_zero),
                                0, 255).astype(np.uint8)[None, ...]
            if timings is not None:
                timings["memory_preprocess_ms"] = (time.perf_counter() - started) * 1000
            started = time.perf_counter()
            with self._lock:
                self.interpreter.set_tensor(self.input_index, quantized)
                self.interpreter.invoke()
                feature = self.interpreter.get_tensor(self.feature_index).reshape(-1)
            if timings is not None:
                timings["memory_inference_ms"] = (time.perf_counter() - started) * 1000
            vector = (feature.astype(np.float32) - self.feature_zero) * self.feature_scale
            norm = float(np.linalg.norm(vector))
            if not math.isfinite(norm) or norm <= 0:
                raise ValueError("MobileNetV2 produced an invalid feature vector")
            return vector / norm
        except (OSError, ValueError, RuntimeError) as exc:
            raise EmbeddingExtractionError(f"Cannot embed RGB region: {exc}") from exc


_extractor = None
_extractor_lock = threading.Lock()


def extract_embedding(image_path):
    """Production entry point using the same extractor as Product Memory."""
    return create_extractor().extract_embedding(image_path)


def create_extractor():
    """Lazily initialize one thread-safe TFLite interpreter per process."""
    global _extractor
    with _extractor_lock:
        if _extractor is None:
            _extractor = MobileNetV2Extractor()
        return _extractor
