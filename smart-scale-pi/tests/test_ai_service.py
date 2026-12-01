"""YOLO transport keeps a usable class label when an optional field is null."""

import io

from ai_service import AIService


def test_class_name_survives_null_label():
    class Process:
        stdin = io.StringIO()

        def poll(self):
            return None

    service = AIService()
    service.process = Process()
    service._read_response = lambda timeout: {
        "ok": True, "class_name": "Banana", "label": None,
        "confidence": 0.8815, "inference_ms": 100.0,
        "detections": [{"label": "Banana", "confidence": 0.8815}],
    }
    prediction = service._predict_once("images/banana.jpg")
    assert prediction["class_name"] == prediction["label"] == "Banana"
