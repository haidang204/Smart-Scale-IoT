"""Device API and dispatch checks that run without Pi-only packages."""

import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import backend_service  # noqa: E402
from backend_service import BackendDeliveryUnknown, BackendService, BackendServiceError  # noqa: E402


class DeviceHandler(BaseHTTPRequestHandler):
    requests = []

    def log_message(self, *_args):
        pass

    def _reply(self, status, value):
        body = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.requests.append(("GET", self.path, self.headers.get("X-Device-Key"), None))
        if self.headers.get("X-Device-Key") != "test-key":
            self._reply(401, {"detail": "Unauthorized"})
            return
        self._reply(200, [{"code": "banana", "name": "Banana", "price_per_kg": 32000}])

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.requests.append(("POST", self.path, self.headers.get("X-Device-Key"), data))
        if self.headers.get("X-Device-Key") != "test-key":
            self._reply(401, {"detail": "Unauthorized"})
            return
        self._reply(201, {
            "id": 1, "product_name": "Banana", "weight_g": data["weight_g"],
            "price_per_kg": 32000, "total_price": 5120,
        })


class BackendServiceTests(unittest.TestCase):
    def setUp(self):
        DeviceHandler.requests = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), DeviceHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.config = patch.dict(os.environ, {
            "BACKEND_BASE_URL": f"http://127.0.0.1:{self.server.server_port}",
            "DEVICE_API_KEY": "test-key",
        })
        self.config.start()

    def tearDown(self):
        self.config.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def test_catalog_and_transaction_payload(self):
        backend = BackendService()
        self.assertEqual(backend.get_products()[0]["code"], "banana")
        result = backend.create_transaction(" Banana ", 160.0, 0.9287, "images/test.jpg")
        self.assertEqual(result["total_price"], 5120)
        self.assertEqual(DeviceHandler.requests, [
            ("GET", "/device/products", "test-key", None),
            ("POST", "/device/transactions", "test-key", {
                "product_code": "banana", "weight_g": 160.0,
                "confidence": 0.9287, "image_path": "images/test.jpg",
            }),
        ])

    def test_authentication_error_does_not_expose_key(self):
        with patch.dict(os.environ, {"DEVICE_API_KEY": "incorrect-secret"}):
            with self.assertRaises(BackendServiceError) as caught:
                BackendService().get_products()
        self.assertIn("HTTP 401", str(caught.exception))
        self.assertNotIn("incorrect-secret", str(caught.exception))

    def test_reads_local_dotenv_without_extra_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text(
                f"BACKEND_BASE_URL=http://127.0.0.1:{self.server.server_port}\n"
                "DEVICE_API_KEY=test-key\n", encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True), patch.object(backend_service, "ENV_FILE", env_file):
                self.assertEqual(BackendService().get_products()[0]["code"], "banana")

    def test_lost_post_response_is_uncertain_and_never_retried(self):
        with patch.object(backend_service, "urlopen", side_effect=URLError("offline")) as send:
            with self.assertRaises(BackendDeliveryUnknown):
                BackendService().create_transaction("banana", 160.0, 0.9287, "images/test.jpg")
        self.assertEqual(send.call_count, 1)


class FakeReader:
    def __init__(self, events):
        self.events = iter(events)
        self.closed = False

    def __iter__(self):
        return self.events

    def close(self):
        self.closed = True


class MainDispatchTests(unittest.TestCase):
    def test_one_post_per_cycle_only_for_known_accepted_result_and_continue_after_error(self):
        def event(kind, state=None, weight=None, status=None):
            return types.SimpleNamespace(kind=kind, state=state, weight=weight, status=status)

        events = []
        for _ in range(5):
            events.extend([
                event("STATE", state="EMPTY"),
                event("STATE", state="MOVING"),
                event("STATE", state="STABLE"),
                event("WEIGHT", weight=160.0, status="STABLE"),
                event("WEIGHT", weight=160.0, status="STABLE"),
                event("STATE", state="STABLE"),
            ])
        reader = FakeReader(events)

        class FakeAI:
            load_ms = 0.0
            predictions = iter([
                (" Banana ", 0.8403), ("apple", 0.40), (None, 0.90),
                ("orange", 0.97), ("banana", 0.93),
            ])

            def start(self):
                pass

            def predict(self, _image_path):
                name, confidence = next(self.predictions)
                return {"class_name": name, "confidence": confidence, "inference_ms": 100.0,
                        "detections": ([{"label": name, "confidence": confidence, "bbox": [10,10,80,80]}] if name else [])}

            def close(self):
                pass

        class FakeBackend:
            calls = []

            def get_order_products(self):
                return [{"id": index+1, "code": code, "name": code.title(), "ai_label": code, "price_per_kg": 32000}
                        for index,code in enumerate(("banana", "orange"))]

            def create_transaction(self, **payload):
                self.calls.append(payload)
                if payload["product_code"] == "orange":
                    raise BackendServiceError("Device API unavailable or timed out")
                return {"product_name": "Banana", "weight_g": 160.0,
                        "price_per_kg": 32000, "total_price": 5120}

        from ui_server import UIState

        class FakeUI(UIState):
            url = "http://127.0.0.1:8080"

            def __init__(self):
                super().__init__()
                self.calls = []

            def set_preview(self, product, *args, **kwargs):
                self.calls.append(("PREVIEW", product))

            def start(self):
                self.calls.append(("start",))

            def stop(self):
                self.calls.append(("stop",))

            def set_idle(self):
                self.calls.append(("IDLE",))

            def set_weighing(self):
                self.calls.append(("WEIGHING",))

            def set_recognizing(self, weight=None):
                self.calls.append(("RECOGNIZING", weight))

            def set_action_handler(self, handler):
                self.handler = handler

            def set_submitting(self):
                self.calls.append(("SUBMITTING",))

            def set_low_confidence(self, products, weight):
                self.calls.append(("LOW_CONFIDENCE",))

            def session_id(self):
                return 0

            def add_item(self, product_code, product_name, weight_g, price_per_kg, total_price, session_id):
                self.calls.append(("RESULT", {"product_code": product_code}))

            def set_error(self, message, hint=None):
                self.calls.append(("ERROR", message))

        camera_calls = []
        ai_module = types.ModuleType("ai_service")
        ai_module.AIService = FakeAI
        ai_module.AIServiceError = type("AIServiceError", (Exception,), {})
        camera_module = types.ModuleType("camera_service")
        camera_module.capture_frame = lambda weight: (camera_calls.append(weight) or ROOT / "images" / "test.jpg", None)
        serial_module = types.ModuleType("serial_reader")
        serial_module.read_events = lambda: reader
        with patch.dict(sys.modules, {
            "ai_service": ai_module, "camera_service": camera_module,
            "serial_reader": serial_module,
        }):
            spec = importlib.util.spec_from_file_location("pi_main_test", ROOT / "main.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

        backend = FakeBackend()
        ui = FakeUI()
        local_catalog=types.SimpleNamespace(load_cache=lambda:False,start=lambda:None,stop=lambda:None)
        with patch.object(module, "CatalogSync", return_value=local_catalog), \
                patch.object(module, "load_cached_catalog", return_value=module.normalize_products(backend.get_order_products())), \
                patch.object(module, "create_extractor", side_effect=AssertionError("Memory initialized in production")), \
                patch.object(module, "ProductMemory", side_effect=AssertionError("Memory index initialized")), \
                patch.object(module, "EnrollmentService", side_effect=AssertionError("Enrollment initialized")), \
                patch.object(module, "recognition_verifiers", side_effect=AssertionError("Legacy verifiers initialized")), \
                patch.object(module, "inspect_capture", return_value=dict(version='capture_quality_v1',usable=True)), \
                patch.object(module, "BackendService", return_value=backend), \
                patch.object(module, "UIServer", return_value=ui), \
                patch.object(module, "CartService", return_value=ui.cart), \
                patch.object(module, "sync_product_images"), \
                patch.object(module, "save_cached_catalog"), \
                patch.dict(os.environ, {"REQUIRE_CUSTOMER_CONFIRMATION": "false", "PRODUCT_MEMORY_FUSION_70_ENABLED":"true",
                                        "PRODUCT_MEMORY_BACKGROUND_FREE_ENABLED":"true", "PRODUCT_MEMORY_REGION_AWARE_ENABLED":"true",
                                        "PRODUCT_MEMORY_MIXTURE_ENABLED":"true", "PRODUCT_MEMORY_PREVIEW_ENABLED":"true"}):
            with redirect_stdout(io.StringIO()) as output:
                module.run()

        self.assertTrue(reader.closed)
        self.assertEqual(len(camera_calls), 5)
        self.assertEqual(backend.calls, [])
        self.assertIn("Customer display:", output.getvalue())
        self.assertEqual(sum(call[0] == "PREVIEW" for call in ui.calls), 2)
        self.assertEqual([call[1]["product_code"] for call in ui.calls if call[0] == "PREVIEW"], ["banana", "banana"])
        self.assertEqual(sum(call[0] == "LOW_CONFIDENCE" for call in ui.calls), 3)
        self.assertEqual(sum(call[0] == "RECOGNIZING" for call in ui.calls), 10)
        self.assertEqual(ui.calls[0], ("start",))
        self.assertEqual(ui.calls[-1], ("stop",))


if __name__ == "__main__":
    unittest.main()
