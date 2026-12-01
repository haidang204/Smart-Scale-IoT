"""Main dispatch / HTTP integration with fake inference; no real accuracy claims."""

import importlib.util
import json
import sys
import types
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from PIL import Image

from cart_service import CartService
from kiosk_flow import KioskFlow
from mixture_detection import MixtureVerifier, uncertain_result
from ui_server import UIServer, UIState


ROOT = Path(__file__).resolve().parents[1]
PRODUCTS = [{"product_code": code, "name": code, "ai_label": None, "price_per_kg": 100000}
            for code in ("product_a", "product_b")]


def evidence(status):
    if status == "uncertain_mixture":
        return uncertain_result("overlap")
    products = [{"product_code": p["product_code"], "similarity": .99, "sample_count": 1,
                 "boxes": [[10 + index * 60, 10, 50 + index * 60, 90]], "support_count": 2}
                for index, p in enumerate(PRODUCTS if status == "multi_class" else PRODUCTS[:1])]
    return {"mixture_checked": True, "status": status, "products": products,
            "candidate": products[0], "reason": "fake_evidence"}


class Backend:
    def __init__(self):
        self.calls = []

    def get_order_products(self):
        return PRODUCTS

    def create_transaction(self, **payload):
        self.calls.append(payload)
        return {"product_name": payload["product_code"], "weight_g": payload["weight_g"],
                "price_per_kg": 100000, "total_price": 100000}


class LocalUI(UIState):
    url = "http://local-test.invalid"

    def start(self):
        pass

    def stop(self):
        pass

    def set_action_handler(self, flow):
        self.flow = flow


@pytest.fixture
def dispatch(monkeypatch, tmp_path):
    class AI:
        load_ms = 0

        def start(self):
            pass

        def close(self):
            pass

        def predict(self, _image):
            return {"class_name": None, "label": None, "confidence": 0,
                    "detections": [], "inference_ms": 1}

    class Reader:
        def __iter__(self):
            return iter([types.SimpleNamespace(kind="STATE", state="EMPTY"),
                         types.SimpleNamespace(kind="WEIGHT", weight=1000, status="STABLE"),
                         types.SimpleNamespace(kind="WEIGHT", weight=1000, status="STABLE")])

        def close(self):
            pass

    ai = types.ModuleType("ai_service")
    ai.AIService, ai.AIServiceError = AI, RuntimeError
    camera = types.ModuleType("camera_service")
    camera.capture_frame = lambda _weight: (ROOT / "images/test.jpg", Image.new("RGB", (200, 200)))
    serial = types.ModuleType("serial_reader")
    serial.read_events = Reader
    for name, module in (("ai_service", ai), ("camera_service", camera), ("serial_reader", serial)):
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location("mixture_main_test", ROOT / "main.py")
    main = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main)
    backend, ui = Backend(), LocalUI()
    class LocalCatalog:
        def __init__(self,*args,**kwargs):pass
        def load_cache(self):return False
        def start(self):pass
        def stop(self):pass
    monkeypatch.setattr(main, "CatalogSync", LocalCatalog)
    monkeypatch.setattr(main, "load_cached_catalog", lambda:PRODUCTS)
    monkeypatch.setattr(main, "BackendService", lambda: backend)
    monkeypatch.setattr(main, "UIServer", lambda **kwargs: ui)
    monkeypatch.setattr(main, "CartService", lambda: ui.cart)
    monkeypatch.setattr(ui.cart, "close", lambda: None)
    monkeypatch.setattr(main, "save_cached_catalog", lambda _products: None)
    monkeypatch.setattr(main, "sync_product_images", lambda *_args: None)
    monkeypatch.setenv("REQUIRE_CUSTOMER_CONFIRMATION", "false")
    monkeypatch.setenv("PRODUCT_MEMORY_MIXTURE_ENABLED", "true")
    memory = types.SimpleNamespace(refresh=lambda: None,match_scene=lambda *args,**kwargs:evidence("auto"))
    monkeypatch.setattr(main, "create_extractor", lambda: object())
    monkeypatch.setattr(main, "ProductMemory", lambda _extractor: memory)
    # main now owns a background enrollment worker. Fake-dispatch tests must
    # never scan or write the operator's real sample bank.
    monkeypatch.setattr(main,"EnrollmentService",lambda *args,**kwargs: types.SimpleNamespace(
        memory=memory,samples_dir=tmp_path/'samples',start=lambda:None,stop=lambda:None,submit=lambda _:None))
    return main, memory, backend, ui


@pytest.mark.parametrize('failed_source',['yolo','memory'])
def test_sources_fail_independently_in_real_main_dispatch(dispatch,monkeypatch,failed_source):
    main,memory,backend,ui=dispatch
    products=[dict(id=901,product_code='new_item',name='New',ai_label=None,price_per_kg=20000),
              dict(id=902,product_code='native',name='Native',ai_label='carrot',price_per_kg=10000)]
    monkeypatch.setattr(main,'load_cached_catalog',lambda:products)
    monkeypatch.setenv('PRODUCT_MEMORY_MIXTURE_ENABLED','false')
    called=[]
    def rank(*args,**kwargs):
        called.append(True)
        if failed_source=='memory':raise RuntimeError('extractor down')
        return dict(status='none',candidates=[],retrieval_candidates=[dict(product_code='new_item',
            product_id=901,suggestion_eligible=True,nearest_similarity=.89)])
    memory.match_scene=rank
    def predict(self,path):
        if failed_source=='yolo':raise RuntimeError('YOLO down')
        return dict(class_name='carrot',confidence=.94,inference_ms=1,detections=[
            dict(label='carrot',confidence=.94,bbox=[10,10,100,100])])
    monkeypatch.setattr(main.AIService,'predict',predict)
    main.run(research=True)
    assert called==[True] and not backend.calls
    if failed_source=='yolo':
        assert ui.get_state()['state']=='UNCERTAIN_MIXTURE'
        assert ui.get_state()['suggestions'][0]['product_code']=='new_item'
    else:
        assert ui.get_state()['state']=='PREVIEW'
        assert ui.get_state()['product']['product_code']=='native'


@pytest.mark.parametrize("status,expected", [
    ("multi_class", "MULTI_CLASS"), ("uncertain_mixture", "UNCERTAIN_MIXTURE"), ("auto", "PREVIEW"),
])
def test_main_dispatch_invokes_memory_verification_with_zero_yolo(dispatch, monkeypatch, status, expected):
    main, memory, backend, ui = dispatch
    calls = []
    verifier = types.SimpleNamespace(analyze=lambda rgb, products, detections, timings:
                                    calls.append(detections) or evidence(status))
    monkeypatch.setattr(main, "MixtureVerifier", types.SimpleNamespace(from_environment=lambda m:
                        verifier if m is memory else None))
    main.run(research=True)
    assert calls == [[]]  # Duplicate stable packet does not cause a second scan.
    assert ui.get_state()["state"] == expected
    assert not backend.calls
    assert len(ui.get_state()["items"]) == len(backend.calls)


def test_disabled_flag_keeps_full_scene_memory_path(dispatch, monkeypatch):
    main, memory, backend, ui = dispatch
    calls = []
    monkeypatch.setenv("PRODUCT_MEMORY_MIXTURE_ENABLED", "false")
    def factory(_memory):
        pytest.fail("Disabled feature must not initialize, segment or embed extra regions")
    monkeypatch.setattr(main, "MixtureVerifier", types.SimpleNamespace(from_environment=factory))
    memory.match_scene = lambda image, rgb, products, detections, timings: calls.append([(0,0,*rgb.size)]) or {
        "status": "auto", "candidate": evidence("auto")["candidate"]}
    main.run(research=True)
    assert calls == [[(0, 0, 200, 200)]]
    assert ui.get_state()["state"] == "PREVIEW"
    assert not backend.calls


@pytest.mark.parametrize("failure", ["initialization", "inference"])
def test_enabled_feature_errors_block_instead_of_falling_back_to_yolo(dispatch, monkeypatch, failure):
    main, _memory, backend, ui = dispatch
    def fail(*_args):
        raise RuntimeError("simulated extractor failure")
    if failure == "initialization":
        monkeypatch.setattr(main, "create_extractor", fail)
        monkeypatch.setattr(main, "MixtureVerifier", types.SimpleNamespace(
            from_environment=lambda memory: MixtureVerifier(memory)))
    else:
        monkeypatch.setattr(main, "MixtureVerifier", types.SimpleNamespace(
            from_environment=lambda memory: types.SimpleNamespace(analyze=fail)))
    main.run(research=True)
    assert ui.get_state()["state"] == "UNCERTAIN_MIXTURE"
    assert not backend.calls
    assert not ui.get_state()["items"]


@pytest.mark.parametrize("status,expected", [
    ("multi_class", "MULTI_CLASS"), ("uncertain_mixture", "UNCERTAIN_MIXTURE"),
])
def test_http_actions_cannot_post_mixture_or_add_to_cart(status, expected):
    ui, backend = UIServer(port=0), Backend()
    flow = KioskFlow(ui, backend, PRODUCTS, require_confirmation=False, save_samples=False)
    ui.set_action_handler(flow)
    # Preserve already purchased items while rejecting the current weighing.
    ui.add_item("previous", "Previous item", 100, 10000, 1000)
    ui.start()
    try:
        cycle = flow.begin(1000)
        flow.recognized(cycle, {"class_name": None, "confidence": 0, "detections": []},
                        "images/test.jpg", evidence(status))
        for path in ("confirm-product", "select-product", "open-catalog", "choose-again", "retry"):
            snapshot = ui.get_state()
            payload = json.dumps({"session_id": snapshot["session_id"], "revision": snapshot["revision"],
                                  "cycle_token": snapshot["cycle_token"], "product_code": "product_a"}).encode()
            with pytest.raises(HTTPError) as caught:
                urlopen(Request(ui.url + "/api/" + path, data=payload, method="POST"), timeout=2)
            assert caught.value.code == 409
            caught.value.close()
        with urlopen(ui.url + "/api/state", timeout=2) as response:
            snapshot = json.load(response)
        assert snapshot["state"] == expected
        assert snapshot["grand_total"] == 1000
        assert [p["product_code"] for p in snapshot["items"]] == ["previous"]
        assert not backend.calls
        assert not flow.transaction_submitted
    finally:
        ui.stop()
