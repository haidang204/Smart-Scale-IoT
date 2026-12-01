"""Business decisions without hardware or a live Device API."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import kiosk_flow

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend_service import BackendServiceError
from kiosk_flow import KioskFlow
from product_catalog import normalize_label, normalize_products, products_for_ai_label
from ui_server import UIState


CATALOG = normalize_products([
    {"code": "banana", "name": "Banana", "ai_label": "banana", "price_per_kg": 32000},
    {"product_code": "pomelo_green", "name": "Green", "ai_label": "Pomelo", "price_per_kg": 65000},
    {"product_code": "pomelo_tantrieu", "name": "Tan Trieu", "ai_label": "pomelo", "price_per_kg": 48000},
    {"code": "orange", "name": "Orange", "ai_label": "orange", "price_per_kg": 45000},
    {"code": "apple", "name": "Apple", "ai_label": "apple", "price_per_kg": 50000},
    {"code": "cherry_my", "name": "Cherry Mỹ", "ai_label": None, "price_per_kg": 120000},
])


class Backend:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def create_transaction(self, **payload):
        self.calls.append(payload)
        if self.fail:
            raise BackendServiceError("offline")
        return {"product_name": payload["product_code"], "weight_g": payload["weight_g"],
                "price_per_kg": 32000, "total_price": 7777}


def predict(label, confidence, *classes):
    return {"class_name": label, "confidence": confidence,
            "detections": [{"label": name, "confidence": score,"bbox":[i*100,0,i*100+80,80]}
                           for i,(name, score) in enumerate(classes)]}


def setup(require_confirmation=True, fail=False):
    ui, backend = UIState(), Backend(fail)
    flow = KioskFlow(ui, backend, CATALOG, require_confirmation)
    return flow, ui, backend


def test_catalog_alias_fallback_normalization_and_many_skus():
    assert normalize_label("  Pomelo_GREEN ") == "pomelo_green"
    assert products_for_ai_label(" BANANA ", CATALOG)[0]["product_code"] == "banana"
    assert len(products_for_ai_label("pomelo", CATALOG)) == 2
    assert CATALOG[0]["ai_label"] == "banana"
    assert CATALOG[-1]["ai_label"] is None
    assert products_for_ai_label("cherry_my", CATALOG) == []
    assert products_for_ai_label(None, CATALOG) == []


def test_model_and_backend_label_variants_map_to_same_products():
    products = normalize_products([
        {"code": "green_orange_a", "name": "Green Orange A", "ai_label": "Green Orange"},
        {"code": "green_orange_b", "name": "Green Orange B", "ai_label": "GREEN_ORANGE"},
        {"code": "bitter_gourd", "name": "Bitter Gourd", "ai_label": "bitter_gourd"},
        {"code": "banana", "name": "Banana", "ai_label": "Banana"},
    ])
    for variants, expected, codes in [
        (("Green_Orange", "Green Orange", "green_orange", "GREEN_ORANGE"),
         "green_orange", ["green_orange_a", "green_orange_b"]),
        (("Bitter_Gourd", "bitter gourd", "bitter_gourd"),
         "bitter_gourd", ["bitter_gourd"]),
        (("Banana", "banana"), "banana", ["banana"]),
    ]:
        for variant in variants:
            assert normalize_label(variant) == expected
            assert [p["product_code"] for p in products_for_ai_label(variant, products)] == codes


def test_manual_catalog_includes_unlabeled_active_product_only():
    products = normalize_products([
        {"code": "cherry_my", "name": "Cherry Mỹ", "ai_label": None, "price_per_kg": 120000},
        {"code": "hidden", "name": "Hidden", "ai_label": None, "is_active": False},
    ])
    flow = KioskFlow(UIState(), Backend(), products)
    cycle = flow.begin(200)
    flow.recognized(cycle, predict("strawberry", .4), "images/missing.jpg")
    assert flow.open_catalog()
    assert [p["product_code"] for p in flow.ui.get_state()["products"]] == ["cherry_my"]
    assert not flow.select("hidden")


def test_preview_correction_then_one_post_and_empty_reset():
    flow, ui, backend = setup()
    cycle = flow.begin(320)
    assert flow.begin(320) is None
    flow.recognized(cycle, predict("banana", .9, ("banana", .9)), "images/a.jpg")
    assert ui.get_state()["state"] == "PREVIEW"
    assert not backend.calls
    assert flow.choose_again()
    assert flow.select("apple")
    assert not ui.get_state()["items"]
    assert flow.confirm()
    assert not flow.select("banana")
    assert not flow.confirm()
    assert not backend.calls
    assert ui.get_state()["items"][0]["product_code"] == "apple"
    assert ui.get_state()["grand_total"] == 16000
    flow.empty()
    assert not flow.transaction_submitted
    assert flow.begin(200) == cycle + 1


def test_banana_8815_matches_catalog_even_with_null_optional_label(caplog, monkeypatch):
    monkeypatch.setenv("AI_CONFIDENCE_THRESHOLD", "0.65")
    products = normalize_products([{
        "product_code": "banana", "name": "Banana", "ai_label": "banana",
        "price_per_kg": 32000,
    }])
    ui = UIState()
    flow = KioskFlow(ui, Backend(), products)
    cycle = flow.begin(83.7)
    prediction = {"class_name": "Banana", "label": None,
                  "confidence": 0.8815,
                  "detections": [{"label": "Banana", "confidence": 0.8815,"bbox":[0,0,80,80]}]}
    with caplog.at_level("INFO"):
        flow.recognized(cycle, prediction, "images/banana.jpg", memory_result=None,
                        timings={})
    state = ui.get_state()
    assert normalize_label(flow.ai_label) == "banana"
    assert flow.candidate["product_code"] == "banana"
    assert flow.phase == state["state"] == "PREVIEW"
    assert state["product"]["name"] == "Banana"
    assert "DEBUG matched_products=['banana']" in caplog.text
    assert "DEBUG phase_after_decision=PREVIEW" in caplog.text
    flow.empty()
    next_cycle = flow.begin(84.0)
    with caplog.at_level("INFO"):
        flow.recognized(next_cycle, prediction, "images/banana2.jpg", timings={})
    assert caplog.text.count("DEBUG yolo_label=") == 1


def test_many_skus_selection_validation():
    flow, ui, backend = setup()
    cycle = flow.begin(320)
    flow.recognized(cycle, predict("pomelo", .9, ("pomelo", .9)), "images/a.jpg")
    state = ui.get_state()
    assert state["state"] == "SELECT_PRODUCT"
    assert len(state["products"]) == 2
    assert not flow.select("banana")
    assert not flow.select("missing")
    assert not backend.calls
    assert flow.open_catalog()
    assert ui.get_state()["state"] == "MANUAL_CATALOG"
    assert "cherry_my" in [p["product_code"] for p in ui.get_state()["products"]]
    assert flow.select("pomelo_green")
    assert flow.confirm()
    assert not backend.calls


def test_same_class_objects_auto_flow_and_multiple_classes_block():
    flow, ui, backend = setup(require_confirmation=False)
    cycle = flow.begin(320)
    flow.recognized(cycle, predict("orange", .91, ("orange", .91), ("Orange", .87), ("orange", .82)), "images/a.jpg")
    assert flow.confirm()
    assert not backend.calls
    assert ui.get_state()["items"][0]["weight_g"] == "320"
    flow.empty()
    cycle = flow.begin(300)
    flow.recognized(cycle, predict("orange", .91, ("orange", .91), ("apple", .8)), "images/b.jpg")
    assert ui.get_state()["state"] == "MULTI_CLASS"
    assert not backend.calls
    flow.empty()
    assert ui.get_state()["state"] == "IDLE"


def test_region_memory_merges_with_yolo_without_false_multi_class():
    products = CATALOG + normalize_products([{"product_code": "toi_phan_rang",
        "name": "Tỏi Phan Rang", "ai_label": None, "price_per_kg": 100000}])
    flow = KioskFlow(UIState(), Backend(), products)
    banana = {"class_name": "banana", "confidence": .94,
              "detections": [{"label": "banana", "confidence": .94,
                              "bbox": [60, 10, 95, 90]}]}
    orange_banana = {"class_name": "banana", "confidence": .94,
                     "detections": banana["detections"] + [
                         {"label": "orange", "confidence": .88,
                          "bbox": [5, 10, 40, 90]}]}
    garlic = {"status": "auto", "margin":.2,"candidate": {
        "product_code": "toi_phan_rang", "similarity": .97, "sample_count": 3,"support_count":3},
        "bbox": [0, 0, 50, 100]}

    cycle = flow.begin(200)
    flow.recognized(cycle, banana, "images/a.jpg")
    assert flow.phase == "PREVIEW" and flow.candidate["product_code"] == "banana"
    flow.empty()

    cycle = flow.begin(200)
    flow.recognized(cycle, orange_banana, "images/a.jpg", garlic)
    assert flow.phase == "MULTI_CLASS" and not flow.recognized_products == ["toi_phan_rang"]
    flow.empty()

    cycle = flow.begin(200)
    flow.recognized(cycle, {"class_name": "grape", "confidence": .40,
                            "detections": []}, "images/a.jpg", garlic)
    assert flow.phase == "PREVIEW" and flow.candidate["product_code"] == "toi_phan_rang"
    flow.empty()

    cycle = flow.begin(200)
    flow.recognized(cycle, banana, "images/a.jpg", garlic)
    assert flow.phase == "MULTI_CLASS"
    assert set(flow.recognized_products) == {"banana", "toi_phan_rang"}
    flow.empty()

    same = {"status": "auto", "candidate": {"product_code": "banana",
            "similarity": .97, "sample_count": 1}, "bbox": [0, 0, 50, 100]}
    cycle = flow.begin(200)
    flow.recognized(cycle, banana, "images/a.jpg", same)
    assert flow.phase == "PREVIEW" and flow.recognized_products == ["banana"]
    flow.empty()

    cycle = flow.begin(200)
    flow.recognized(cycle, banana, "images/a.jpg", {"status": "none", "candidates": []})
    assert flow.phase == "PREVIEW" and flow.recognized_products == ["banana"]


def test_low_confidence_retry_and_backend_error():
    flow, ui, backend = setup(fail=True)
    cycle = flow.begin(320)
    flow.recognized(cycle, predict("apple", .42, ("apple", .42)), "images/a.jpg")
    assert ui.get_state()["state"] == "LOW_CONFIDENCE"
    assert not backend.calls
    assert flow.retry()
    cycle = flow.begin(320)
    flow.recognized(cycle, predict("banana", .9, ("banana", .9)), "images/b.jpg")
    assert flow.confirm()
    assert ui.get_state()["state"] == "RESULT"
    assert ui.get_state()["items"]
    assert not backend.calls
    assert not flow.confirm()


def test_manual_correction_saves_image_metadata_and_posts_once(tmp_path):
    source_dir = tmp_path / "images"
    source_dir.mkdir()
    source = source_dir / "camera.jpg"
    image_bytes = b"\xff\xd8\xffcamera bytes\xff\xd9"
    source.write_bytes(image_bytes)
    with patch.object(kiosk_flow, "ROOT", tmp_path), patch.object(kiosk_flow, "IMAGE_DIR", source_dir), \
            patch.object(kiosk_flow, "LEARNED_SAMPLES_DIR", tmp_path / "learned_samples"):
        flow, ui, backend = setup()
        cycle = flow.begin(320)
        flow.recognized(cycle, predict("strawberry", .42, ("strawberry", .42)), "images/camera.jpg")
        assert flow.open_catalog()
        assert "cherry_my" in [p["product_code"] for p in ui.get_state()["products"]]
        assert flow.select("cherry_my")
        assert flow.confirm()
        assert flow.final_product_code == "cherry_my"
        assert not flow.select("cherry_my")
        assert not backend.calls
        assert ui.get_state()["items"][0]["product_code"] == "cherry_my"
        assert ui.get_state()["items"][0]["weight_g"] == "320"
        assert ui.get_state()["items"][0]["additions"][0]["confidence"] == .42
        assert ui.get_state()["state"] == "RESULT"
        saved_dir = tmp_path / "learned_samples" / "cherry_my"
        sample = next(saved_dir.glob("*.jpg"))
        metadata = json.loads(sample.with_suffix(".json").read_text(encoding="utf-8"))
        assert sample.read_bytes() == source.read_bytes() == image_bytes
        assert metadata == {
            "product_code": "cherry_my", "product_name": "Cherry Mỹ", "product_id":None,
            "confirmed_at": metadata["confirmed_at"], "source_image": "images/camera.jpg",
            "saved_sample": sample.relative_to(tmp_path).as_posix(),
            "ai_label_predicted": "strawberry", "ai_confidence": .42,
            "confirmation_type": "manual_product_selection",
            "ai_label": None,
            "image_sha256": __import__('hashlib').sha256(image_bytes).hexdigest(),
            "confirmation": dict(action='add_to_cart',cycle_token=flow.cycle_token,
                                 session_id=flow.session_id,weight_g='320',
                                 single_type_confirmed=False,learning_scope='whole_roi_scene'),
        }
        assert "price_per_kg" not in metadata
        flow.empty()
        assert flow.final_product_code is None
        assert flow.begin(200) == cycle + 1


def test_missing_image_warns_but_transaction_continues(tmp_path, caplog):
    with patch.object(kiosk_flow, "ROOT", tmp_path), patch.object(kiosk_flow, "IMAGE_DIR", tmp_path / "images"), \
            patch.object(kiosk_flow, "LEARNED_SAMPLES_DIR", tmp_path / "learned_samples"):
        flow, ui, backend = setup()
        cycle = flow.begin(100)
        flow.recognized(cycle, predict("apple", .4), "images/missing.jpg")
        assert flow.select("cherry_my")
        assert flow.confirm()
        assert not backend.calls
        assert ui.get_state()["state"] == "RESULT"
        assert not (tmp_path / "learned_samples").exists()
        assert "Cannot save confirmed training sample" in caplog.text


def test_memory_suggestion_keeps_yolo_data_and_confirms_once(tmp_path):
    with patch.object(kiosk_flow, "ROOT", tmp_path), patch.object(kiosk_flow, "IMAGE_DIR", tmp_path / "images"), \
            patch.object(kiosk_flow, "LEARNED_SAMPLES_DIR", tmp_path / "learned_samples"):
        flow, ui, backend = setup(require_confirmation=False)
        cycle = flow.begin(320)
        memory = {"status": "suggest", "candidate": {
            "product_code": "cherry_my", "product_name": "Cherry Mỹ",
            "similarity": .84, "sample_count": 3}}
        flow.recognized(cycle, predict("ginger", .42), "images/missing.jpg", memory)
        state = ui.get_state()
        assert state["state"] == "PREVIEW"
        assert state["product"]["ai_label"] is None
        assert state["memory"]["yolo_label"] == "ginger"
        assert state["memory"]["yolo_confidence"] == .42
        assert state["memory"]["product_code"] == "cherry_my"
        assert not backend.calls
        assert flow.confirm()
        assert not flow.confirm()
        assert not backend.calls
        assert flow.final_product_code == "cherry_my"
        flow.empty()
        assert flow.memory_result is None
        assert flow.final_product_code is None


def test_memory_auto_uses_catalog_sku_once_when_confirmation_disabled():
    flow, ui, backend = setup(require_confirmation=False)
    cycle = flow.begin(320)
    memory = {"status": "auto", "candidate": {
        "product_code": "cherry_my", "product_name": "Cherry Mỹ",
        "similarity": .97, "sample_count": 4}}
    flow.recognized(cycle, predict("ginger", .42), "images/missing.jpg", memory)
    assert ui.get_state()["state"] == "PREVIEW"
    assert flow.confirm()
    assert flow.final_product_code == "cherry_my"
    assert not backend.calls
    flow.recognized(cycle, predict("ginger", .42), "images/missing.jpg", memory)
    assert not backend.calls


def test_manual_confirmation_embeds_first_sample_for_next_cycle(tmp_path):
    from product_memory import ProductMemory

    class Extractor:
        model_id = "one-shot-test"

        def extract_embedding(self, _image_path):
            return [1.0, 0.0]

    image_dir = tmp_path / "images"
    image_dir.mkdir()
    (image_dir / "camera.jpg").write_bytes(b"\xff\xd8\xffcamera bytes\xff\xd9")
    samples_dir = tmp_path / "learned_samples"
    with patch.object(kiosk_flow, "ROOT", tmp_path), patch.object(kiosk_flow, "IMAGE_DIR", image_dir), \
            patch.object(kiosk_flow, "LEARNED_SAMPLES_DIR", samples_dir):
        flow, _, backend = setup()
        memory = ProductMemory(Extractor(), samples_dir)
        flow.on_sample_saved = lambda _: memory.refresh()
        cycle = flow.begin(320)
        flow.recognized(cycle, predict("ginger", .42), "images/camera.jpg")
        assert flow.select("cherry_my")
        assert flow.confirm()
        assert not backend.calls
        cache = samples_dir / "cherry_my" / "embeddings.json"
        assert cache.is_file()
        result = memory.match(image_dir / "camera.jpg", CATALOG)
        assert result["status"] == "auto"
        assert result["candidate"]["sample_count"] == 1
        flow.empty()
        (image_dir / "again.jpg").write_bytes(b"\xff\xd8\xffanother sample\xff\xd9")
        cycle = flow.begin(320)
        flow.recognized(cycle, predict("ginger", .42), "images/again.jpg", result)
        assert flow.confirm()
        assert not backend.calls
        # Accepting an AI preview does not silently enroll its own prediction.
        assert len(memory.samples["cherry_my"]) == 1


def test_ai_auto_result_and_backend_failure_make_no_sample(tmp_path):
    with patch.object(kiosk_flow, "ROOT", tmp_path), patch.object(kiosk_flow, "IMAGE_DIR", tmp_path / "images"), \
            patch.object(kiosk_flow, "LEARNED_SAMPLES_DIR", tmp_path / "learned_samples"):
        flow, _, backend = setup(require_confirmation=False)
        cycle = flow.begin(100)
        flow.recognized(cycle, predict("banana", .9), "images/missing.jpg")
        assert not backend.calls
        assert not (tmp_path / "learned_samples").exists()
        flow.empty()
        flow, _, backend = setup(fail=True)
        cycle = flow.begin(100)
        flow.recognized(cycle, predict("apple", .4), "images/missing.jpg")
        assert flow.select("cherry_my")
        assert flow.confirm()
        assert not backend.calls
        assert not (tmp_path / "learned_samples").exists()
