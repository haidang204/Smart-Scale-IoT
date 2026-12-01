"""Run customer UI scenarios without STM32, camera, AI, or a real backend."""

import argparse
import json
import struct
import threading
import zlib
from pathlib import Path

from backend_service import BackendServiceError
from kiosk_flow import KioskFlow
from product_catalog import normalize_products
from ui_server import UIServer
from payments import PaymentService
from money import line_amount


PRODUCTS = normalize_products([
    {"code": "banana", "name": "Banana", "ai_label": "banana", "price_per_kg": 32000,
     "image_url": None},
    {"code": "cam_sanh", "name": "Cam Sành", "ai_label": "orange", "price_per_kg": 50000,
     "image_url": "/product-images/demo-cam-sanh.jpg"},
    {"code": "cam_vinh", "name": "Cam Vinh", "ai_label": "orange", "price_per_kg": 60000,
     "image_url": "/product-images/demo-cam-vinh.png"},
    {"code": "apple", "name": "Apple", "ai_label": "apple", "price_per_kg": 45000},
    {"code": "tomato", "name": "Tomato", "ai_label": "tomato", "price_per_kg": 40000},
    {"code": "toi_phan_rang", "name": "Tỏi Phan Rang", "ai_label": None,
     "price_per_kg": 100000, "image_url": "/product-images/1ac24ae66e2047b4a91c4e6bc5a97ed7.jpg"},
])
# Explicit synthetic IDs for this RAM-only demo; never a source of production mapping.
for demo_id, product in enumerate(PRODUCTS, start=10001):
    product["id"] = demo_id

CATALOG_CACHE = Path(__file__).resolve().parent / "product_images" / "cache" / "catalog.json"
SCENARIOS = (
    "single", "multi-sku", "low-confidence", "multi-class",
    "same-class", "backend-error", "cart", "manual-learning",
    "learned-product", "learned-product-uncertain",
)


class DemoBackend:
    """Fabricate transaction responses locally; this class has no HTTP client."""

    def __init__(self, products=PRODUCTS):
        self.products = {product["product_code"]: product for product in products}
        self.calls = []
        self.fail = False

    def create_transaction(self, product_code, weight_g, confidence, image_path):
        self.calls.append(product_code)
        if self.fail:
            raise BackendServiceError("Demo transaction failure")
        product = self.products[product_code]
        return {"product_name": product["name"], "weight_g": weight_g,
                "price_per_kg": product["price_per_kg"],
                "total_price": line_amount(weight_g, product["price_per_kg"])}


class DemoScenario:
    def __init__(self, ui, products=PRODUCTS):
        self.ui = ui
        self.backend = DemoBackend(products)
        self.flow = KioskFlow(ui, self.backend, products, require_confirmation=False,
                              save_samples=False)
        ui.set_catalog(products)
        self.flow.on_retry = self.retry

    def weigh(self, label, confidence=0.94, weight_g=320.0, detections=None,
              memory_result=None):
        self.flow.empty()
        self.flow.moving()
        cycle = self.flow.begin(weight_g)
        # Simulated detections need explicit geometry, just like the real worker.
        detections=[{**d,"bbox":d.get("bbox",[40+i*140,40,140+i*140,140])}
                    for i,d in enumerate(detections if detections is not None else [
                        {"label":label,"confidence":confidence}])]
        self.flow.recognized(cycle, {
            "class_name": label,
            "confidence": confidence,
            "detections": detections,
        }, "images/demo.jpg", memory_result)

    def retry(self, weight_g):
        # A second simulated inference makes the THỬ LẠI button demonstrable.
        cycle = self.flow.begin(weight_g)
        self.flow.recognized(cycle, {
            "class_name": "orange", "confidence": 0.94,
            "detections": [{"label": "orange", "confidence": 0.94,"bbox":[40,40,140,140]}],
        }, "images/demo-retry.jpg")

    def run(self, scenario):
        if scenario == "single":
            self.weigh("banana")
        elif scenario == "multi-sku":
            self.weigh("orange")
        elif scenario == "low-confidence":
            self.weigh("orange", confidence=0.42)
        elif scenario == "multi-class":
            self.weigh("orange", detections=[
                {"label": "Orange", "confidence": 0.94},
                {"label": "Apple", "confidence": 0.86},
            ])
        elif scenario == "same-class":
            self.weigh("orange", detections=[
                {"label": "Orange", "confidence": score} for score in (0.94, 0.87, 0.82)
            ])
        elif scenario == "backend-error":
            self.backend.fail = True
            self.weigh("banana")
        elif scenario == "cart":
            self.weigh("banana", weight_g=500.0)
            self.flow.confirm()
            self.weigh("orange", weight_g=300.0)
            self.flow.select("cam_sanh")
            self.flow.confirm()
            self.weigh("tomato", weight_g=250.0)
            self.flow.confirm()
        elif scenario == "manual-learning":
            try:
                cached_products = normalize_products(json.loads(CATALOG_CACHE.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError):
                cached_products = []
            if cached_products:
                self.flow.products = cached_products
                self.backend.products = {p["product_code"]: p for p in cached_products}
                self.ui.set_catalog(cached_products)
            self.weigh("Ginger", confidence=0.42)
            self.ui.set_low_confidence(self.flow.products, self.flow.weight_g,
                                       self.flow.ai_label, self.flow.confidence,
                                       show_retry=False)
        elif scenario in {"learned-product", "learned-product-uncertain"}:
            self.flow.require_confirmation = True
            status = "auto" if scenario == "learned-product" else "suggest"
            similarity = 0.97 if status == "auto" else 0.84
            self.weigh("Ginger", confidence=0.42, memory_result={
                "status": status,
                "candidate": {"product_code": "toi_phan_rang",
                              "product_name": "Tỏi Phan Rang",
                              "similarity": similarity, "sample_count": 1},
            })
        else:
            raise ValueError(f"Unknown scenario: {scenario}")
        return self.ui.get_state()


def _demo_png(color):
    """Small colored test image; never fetched from the real Backend."""
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    width = height = 48
    pixels = b"".join(b"\x00" + bytes(color) * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(pixels))
            + chunk(b"IEND", b""))


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=SCENARIOS, default="single")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)

    ui = UIServer(port=args.port)
    def offline_demo_backend():
        raise BackendServiceError('Demo offline; no network client')
    payments = PaymentService(ui.cart, backend_factory=offline_demo_backend)
    ui.payments = payments
    payments.start()
    demo = DemoScenario(ui)
    ui.set_action_handler(demo.flow)
    ui.start()
    try:
        snapshot = demo.run(args.scenario)
        print(f"UI demo ({args.scenario}): {ui.url} — {snapshot['state']} (Ctrl+C to stop)", flush=True)
        threading.Event().wait()
    except KeyboardInterrupt:
        print("\nUI demo stopped.", flush=True)
    finally:
        ui.stop()
        payments.stop()


if __name__ == "__main__":
    main()
