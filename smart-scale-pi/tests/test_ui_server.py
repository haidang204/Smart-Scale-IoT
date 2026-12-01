"""Customer UI server tests that do not import camera, UART, or NCNN."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import ui_server  # noqa: E402
from ui_server import UIServer, UIState
from kiosk_flow import KioskFlow


def post(server, path, **extra):
    state = server.get_state()
    payload = {"session_id": state["session_id"], "revision": state["revision"],
               "cycle_token": state["cycle_token"], **extra}
    return Request(server.url + path, data=json.dumps(payload).encode(), method="POST")  # noqa: E402


class UIStateTests(unittest.TestCase):
    def test_cart_uses_backend_total_and_survives_idle(self):
        now = [0.0]
        state = UIState(clock=lambda: now[0])
        self.assertEqual(state.get_state()["state"], "IDLE")
        self.assertEqual(state.get_state()["items"], [])
        state.set_weighing()
        state.set_recognizing(484.1)
        session = state.session_id()
        self.assertTrue(state.add_item("banana", "Chuối", 484.1, 32000, 15491, session, product_id=101))
        state.set_idle()
        self.assertEqual(state.get_state()["state"], "RESULT")
        now[0] = 4.0
        snapshot = state.get_state()
        self.assertEqual(snapshot["state"], "IDLE")
        self.assertEqual(snapshot["grand_total"], 15491)
        self.assertEqual(snapshot["items"][0]["product_name"], "Chuối")
        self.assertIsNone(snapshot["items"][0]["product_image_url"])
        state.set_weighing()
        state.set_recognizing(320.0)
        state.add_item("orange", "Cam", 320.0, 45000, 14400, session, product_id=205)
        self.assertEqual(state.get_state()["grand_total"], 29891)
        self.assertEqual(len(state.get_state()["items"]), 2)

    def test_result_hold_next_result_and_completion(self):
        now = [10.0]
        state = UIState(clock=lambda: now[0])
        session = state.session_id()
        state.add_item("banana", "Banana", 484.1, 32000, 15491, session, product_id=101)
        state.add_item("orange", "Orange", 320.0, 45000, 14400, session, product_id=205)
        state.set_idle()
        self.assertEqual(state.get_state()["product_name"], "Banana")
        now[0] = 14.0
        self.assertEqual(state.get_state()["product_name"], "Orange")
        self.assertTrue(state.complete_session())
        self.assertEqual(state.get_state()["state"], "IDLE")
        self.assertEqual(state.get_state()["items"], [])
        self.assertEqual(state.get_state()["grand_total"], 0)
        self.assertFalse(state.add_item("apple", "Apple", 100.0, 1000, 100, session))
        state.set_weighing()
        self.assertEqual(state.get_state()["state"], "WEIGHING")
        now[0] = 16.0
        self.assertEqual(state.get_state()["state"], "WEIGHING")
        self.assertFalse(state.complete_session())


class UIServerTests(unittest.TestCase):
    def test_open_catalog_http_includes_unlabeled_product_and_selects_code(self):
        from kiosk_flow import KioskFlow
        from product_catalog import normalize_products

        class Backend:
            def __init__(self):
                self.calls = []

            def create_transaction(self, **payload):
                self.calls.append(payload)
                return {"product_name": "Cherry Mỹ", "weight_g": payload["weight_g"],
                        "price_per_kg": 120000, "total_price": 38400}

        products = normalize_products([
            {"code": "banana", "name": "Banana", "ai_label": "banana", "price_per_kg": 32000},
            {"code": "cherry_my", "name": "Cherry Mỹ", "ai_label": None, "price_per_kg": 120000},
        ])
        server = UIServer(port=0)
        backend = Backend()
        flow = KioskFlow(server, backend, products, save_samples=False)
        server.set_action_handler(flow)
        server.start()
        try:
            cycle = flow.begin(320)
            flow.recognized(cycle, {"class_name": "strawberry", "confidence": .4}, "images/missing.jpg")
            request = post(server, "/api/open-catalog")
            with urlopen(request, timeout=2) as response:
                self.assertTrue(json.load(response)["accepted"])
            state = server.get_state()
            self.assertEqual(state["state"], "MANUAL_CATALOG")
            self.assertEqual([p["product_code"] for p in state["products"]], ["banana", "cherry_my"])
            request = post(server, "/api/select-product", product_code="cherry_my")
            with urlopen(request, timeout=2) as response:
                self.assertTrue(json.load(response)["accepted"])
            self.assertEqual(server.get_state()["state"], "PREVIEW")
            self.assertEqual(server.get_state()["items"], [])
            request = post(server, "/api/confirm-product")
            with urlopen(request, timeout=2) as response:
                self.assertTrue(json.load(response)["accepted"])
            with self.assertRaises(HTTPError) as duplicate:
                urlopen(request, timeout=2)
            duplicate.exception.close()
            self.assertEqual(backend.calls, [])
            self.assertEqual(server.get_state()["items"][0]["product_code"], "cherry_my")
            self.assertEqual(server.get_state()["state"], "RESULT")
        finally:
            server.stop()

    def test_product_action_validates_code_and_submits_once(self):
        from kiosk_flow import KioskFlow
        from product_catalog import normalize_products

        class Backend:
            calls = []

            def create_transaction(self, **payload):
                self.calls.append(payload)
                return {"product_name": "Banana", "weight_g": 200,
                        "price_per_kg": 32000, "total_price": 6400}

        server = UIServer(port=0)
        backend = Backend()
        products = normalize_products([{"code": "banana", "name": "Banana", "ai_label": "banana", "price_per_kg": 32000}])
        flow = KioskFlow(server, backend, products)
        server.set_action_handler(flow)
        server.start()
        try:
            cycle = flow.begin(200)
            flow.recognized(cycle, {"class_name": "Banana", "confidence": .9}, "images/a.jpg")
            bad = post(server, "/api/select-product", product_code="other")
            with self.assertRaises(HTTPError) as error:
                urlopen(bad, timeout=2)
            self.assertEqual(error.exception.code, 409)
            error.exception.close()
            self.assertEqual(backend.calls, [])
            request = post(server, "/api/confirm-product")
            with urlopen(request, timeout=2) as response:
                self.assertTrue(json.load(response)["accepted"])
            with self.assertRaises(HTTPError) as error:
                urlopen(request, timeout=2)
            self.assertEqual(error.exception.code, 409)
            error.exception.close()
            self.assertEqual(backend.calls, [])
            self.assertEqual(server.get_state()["grand_total"], 6400)
        finally:
            server.stop()

    def test_http_routes_and_complete_session(self):
        server = UIServer(port=0)
        server.set_action_handler(KioskFlow(server, None, [{"id":101,"product_code":"banana","name":"Banana","ai_label":"banana","price_per_kg":32000}], save_samples=False))
        server.start()
        try:
            with urlopen(server.url + "/api/state", timeout=2) as response:
                self.assertEqual(json.load(response)["items"], [])
            server.add_item("banana", "Banana", 484.1, 32000, 15491, product_id=101)
            with urlopen(server.url + "/api/state", timeout=2) as response:
                state = json.load(response)
                self.assertEqual(state["grand_total"], 15491)
                self.assertNotIn("confidence", state)
                self.assertNotIn("image_path", state["items"][0])
            for path in ("/", "/style.css", "/app.js"):
                with urlopen(server.url + path, timeout=2) as response:
                    self.assertEqual(response.status, 200)
                    self.assertTrue(response.read())
            request = post(server, "/api/complete-session")
            with urlopen(request, timeout=2) as response:
                self.assertTrue(json.load(response)["completed"])
            with urlopen(server.url + "/api/state", timeout=2) as response:
                self.assertEqual(json.load(response)["state"], "IDLE")
            with self.assertRaises(HTTPError) as error:
                urlopen(server.url + "/missing", timeout=2)
            self.assertEqual(error.exception.code, 404)
            error.exception.close()
        finally:
            server.stop()

    def test_product_images_only_serve_safe_files(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ui_server, "PRODUCT_IMAGE_DIR", Path(directory)):
            Path(directory, "banana.jpg").write_bytes(b"image bytes")
            server = UIServer(port=0)
            server.start()
            try:
                server.add_item("banana", "Banana", 484.1, 32000, 15491, product_id=101)
                self.assertEqual(server.get_state()["items"][0]["product_image_url"], "/product-images/banana.jpg")
                with urlopen(server.url + "/product-images/banana.jpg", timeout=2) as response:
                    self.assertEqual(response.read(), b"image bytes")
                    self.assertEqual(response.headers["Content-Type"], "image/jpeg")
                for path in ("/product-images/../ui_server.py", "/product-images/%2e%2e%2fui_server.py",
                             "/product-images/banana.jpg/extra", "/product-images/missing.jpg"):
                    with self.assertRaises(HTTPError) as error:
                        urlopen(server.url + path, timeout=2)
                    self.assertEqual(error.exception.code, 404)
                    error.exception.close()
            finally:
                server.stop()

    def test_cached_backend_image_is_served_from_local_cache(self):
        from product_catalog import normalize_products
        from ui_demo import _demo_png

        with tempfile.TemporaryDirectory() as directory, patch.object(
            ui_server, "PRODUCT_IMAGE_DIR", Path(directory)
        ):
            image = _demo_png((226, 112, 27))
            cache = Path(directory) / "cache"
            cache.mkdir()
            (cache / "cam_sanh.png").write_bytes(image)
            rows = normalize_products([{"code": "cam_sanh", "name": "Cam Sành",
                                        "image_url": "/product-images/sanh.png"}])
            server = UIServer(port=0)
            server.set_catalog(rows)
            server.start()
            try:
                server.set_select_product(rows, "orange", 320)
                url = server.get_state()["products"][0]["product_image_url"]
                self.assertEqual(url, "/product-images/cache/cam_sanh.png")
                with urlopen(server.url + url, timeout=2) as response:
                    self.assertEqual(response.headers["Content-Type"], "image/png")
                    self.assertEqual(response.read(), image)
                with self.assertRaises(HTTPError) as error:
                    urlopen(server.url + "/product-images/cache/../cam_sanh.png", timeout=2)
                self.assertEqual(error.exception.code, 404)
                error.exception.close()
            finally:
                server.stop()


if __name__ == "__main__":
    unittest.main()
