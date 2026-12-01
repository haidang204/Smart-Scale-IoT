"""Synthetic pixels + fake embeddings prove software policy, NOT real recognition."""

import json
from dataclasses import replace

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter

from kiosk_flow import KioskFlow
from mixture_detection import (
    MixturePolicy, MixtureVerifier, aggregate_evidence, mixture_enabled,
)
from product_memory import ProductMemory
from ui_server import UIState


CATALOG = [
    {"product_code": code, "name": code, "ai_label": None, "price_per_kg": 100000}
    for code in ("product_A", "product_B", "product_C")
]
# Actual catalog codes are lower-case. Deliberately use generic identities here;
# neither the verifier nor its aggregation contains garlic/chilli special cases.
CATALOG = [{**p, "product_code": p["product_code"].lower()} for p in CATALOG]
COLORS = [(220, 35, 35), (35, 220, 35), (35, 35, 220)]


class PixelExtractor:
    """An oracle for test colours, explicitly not a vision model."""
    model_id = "FAKE-colour-oracle-v1"

    def __init__(self):
        self.calls = 0

    def extract_embedding(self, path):
        with Image.open(path) as source:
            return self.extract_rgb(source.convert("RGB"))

    def extract_rgb(self, image):
        self.calls += 1
        array = np.asarray(image, dtype=float)
        counts = np.array([(array[:, :, i] > np.max(np.delete(array, i, axis=2), axis=2) + 60).sum()
                           for i in range(3)], dtype=float)
        total = counts.sum()
        if total < 1:
            return [0, 0, 0, 1]
        if counts.max() / total < .77:
            return [*(counts / total), 0]
        vector = [0, 0, 0, 0]
        vector[int(counts.argmax())] = 1
        return vector


def scene(layout, touching=True, size=360):
    image = Image.new("RGB", (size, size), (35, 35, 35))
    draw = ImageDraw.Draw(image)
    rows, columns = len(layout), len(layout[0])
    for row, cells in enumerate(layout):
        for col, identity in enumerate(cells):
            x1, y1 = 36 + col * 288 // columns, 36 + row * 288 // rows
            x2, y2 = 36 + (col + 1) * 288 // columns, 36 + (row + 1) * 288 // rows
            gap = 0 if touching else 3
            draw.rectangle((x1 + gap, y1 + gap, x2 - gap - 1, y2 - gap - 1), fill=COLORS[identity])
            # Texture makes focus testing meaningful, while preserving identity.
            for y in range(y1 + 6, y2 - gap, 7):
                draw.line((x1 + 6, y, x2 - gap - 4, y), fill=tuple(c - 12 for c in COLORS[identity]))
    return image


@pytest.fixture
def verifier(tmp_path):
    extractor = PixelExtractor()
    for i, product in enumerate(CATALOG):
        folder = tmp_path / product["product_code"]
        folder.mkdir()
        image = folder / "confirmed.jpg"
        scene([[i]]).save(image)
        image.with_suffix(".json").write_text(json.dumps({
            "product_code": product["product_code"], "product_name": product["name"],
            "confirmation_type": "manual_product_selection",
        }))
    memory = ProductMemory(extractor, tmp_path)
    return MixtureVerifier(memory, Image.new("RGB", (360, 360), (35, 35, 35)), (0, 0, 1, 1))


@pytest.mark.parametrize("count", [10, 20])
def test_many_objects_same_new_product_are_one_type(verifier, count):
    query = scene([[0] * 5 for _ in range(count // 5)], touching=False)
    result = verifier.analyze(query, CATALOG, detections=[])
    assert result["status"] == "auto", result
    assert [p["product_code"] for p in result["products"]] == ["product_a"]
    assert result["candidate"]["sample_count"] == 1


@pytest.mark.parametrize("layout,touching", [
    ([[0, 0, 1]] * 3, False),                         # two separated groups
    ([[0, 1, 0], [1, 0, 1], [0, 1, 0]], False),     # interleaved objects
    ([[0, 1, 0], [1, 0, 1], [0, 1, 0]], True),      # one connected foreground
    ([[0, 1, 2], [0, 1, 2], [0, 1, 2]], True),      # arbitrary 3 products
])
def test_supported_new_products_without_any_yolo(verifier, layout, touching):
    result = verifier.analyze(scene(layout, touching), CATALOG, detections=[])
    expected = {f"product_{'abc'[i]}" for row in layout for i in row}
    assert result["status"] == "multi_class", result
    assert {p["product_code"] for p in result["products"]} == expected
    assert all(p["support_count"] >= 2 for p in result["products"])


def test_overlap_ambiguous_embeddings_fail_closed(verifier):
    # Every small patch contains both test appearances, like unresolved overlap.
    query = scene([[i % 2 for i in range(36)] for _ in range(18)])
    result = verifier.analyze(query, CATALOG, detections=[])
    assert result["status"] == "uncertain_mixture"
    assert result["products"] == []


def test_background_blur_and_bad_calibration_do_not_become_a_product(verifier):
    assert verifier.analyze(verifier.background, CATALOG)["status"] == "uncertain_mixture"
    blurred = scene([[0]]).filter(ImageFilter.GaussianBlur(18))
    assert verifier.analyze(blurred, CATALOG)["status"] == "uncertain_mixture"
    verifier.roi = None
    assert verifier.analyze(scene([[0]]), CATALOG)["reason"] == "calibration_required"
    verifier.roi = (0, 0, 1, 1)
    assert verifier.analyze(Image.new("RGB", (100, 100)), CATALOG)["reason"] == "calibration_size_mismatch"


def observation(code, box, accepted=True, similarity=.99):
    return {"candidate": {"product_code": code, "similarity": similarity, "sample_count": 1},
            "box": box, "accepted": accepted}


def test_repeated_regions_merge_by_product_and_do_not_count_as_instances():
    mask = np.ones((60, 60), dtype=bool)
    items = [observation("a", [0, 0, 30, 60]), observation("a", [30, 0, 60, 60])]
    result = aggregate_evidence(items * 3, mask, MixturePolicy())
    assert result["status"] == "auto"
    assert len(result["products"]) == 1
    assert result["products"][0]["support_count"] == 2


def test_weak_or_lone_alternative_never_creates_false_multi_class():
    mask = np.ones((60, 60), dtype=bool)
    items = [observation("a", [0, 0, 30, 60]), observation("a", [30, 0, 60, 60])]
    for accepted in (False, True):
        result = aggregate_evidence(items + [observation("b", [0, 0, 10, 10], accepted, .82)],
                                    mask, MixturePolicy())
        assert result["status"] == "uncertain_mixture"
        assert [p["product_code"] for p in result["products"]] == ["a"]


def test_uncertain_patch_not_hidden_by_confident_larger_crop():
    mask = np.ones((60, 60), dtype=bool)
    result = aggregate_evidence([
        observation("a", [0, 0, 30, 60]), observation("a", [30, 0, 60, 60]),
        {"box": [0, 0, 20, 20], "accepted": False},
    ], mask, MixturePolicy())
    assert result["status"] == "uncertain_mixture"


def test_overlapping_opposing_evidence_is_uncertain_not_two_products():
    mask = np.ones((60, 60), dtype=bool)
    result = aggregate_evidence([
        observation(code, box) for code in ("a", "b")
        for box in ([0, 0, 30, 60], [30, 0, 60, 60])
    ], mask, MixturePolicy())
    assert result["status"] == "uncertain_mixture"
    assert result["reason"] == "conflicting_regions"


def test_similar_templates_margin_blocks_confident_identity(verifier):
    verifier.memory.refresh()
    verifier.memory.samples["product_b"] = verifier.memory.samples["product_a"]
    verifier.memory.refresh = lambda: None
    result = verifier.analyze(scene([[0]]), CATALOG)
    assert result["status"] == "uncertain_mixture"


def test_negative_background_similarity_rejects_scale_texture(verifier):
    verifier.memory.refresh()
    verifier.memory.refresh = lambda: None
    # A degenerate extractor matches the tray and every product equally well.
    verifier.memory.extractor.extract_rgb = lambda _rgb: [1, 0, 0, 0]
    result = verifier.analyze(scene([[0]]), CATALOG)
    assert result["status"] == "uncertain_mixture"
    assert not result["products"]


def test_regions_budget_ram_reuse_and_debug(verifier, tmp_path):
    verifier.memory.refresh()
    extractor = verifier.memory.extractor
    calls = extractor.calls
    verifier.debug_dir = tmp_path / "debug"
    timings = {}
    result = verifier.analyze(scene([[0, 1, 0]] * 3), CATALOG, timings=timings)
    assert extractor.calls - calls == timings["mixture_embedding_count"] <= 28
    assert len(result["regions"]) <= 13
    assert timings["mixture_foreground_ms"] >= 0
    assert timings["mixture_embedding_ms"] > 0
    assert timings["mixture_ranking_ms"] > 0
    assert timings["mixture_total_ms"] > 0
    assert (tmp_path / "debug/latest.jpg").is_file()
    assert (tmp_path / "debug/latest-mask.png").is_file()
    debug = json.loads((tmp_path / "debug/latest.json").read_text())
    assert "bbox" in debug["regions"][0]
    assert "context" in debug["regions"][0]
    assert "candidates" in debug["regions"][0]
    calls = extractor.calls
    verifier.analyze(scene([[0]]), CATALOG, timings=timings)
    # The only reuse across frames is the immutable calibrated background vector.
    assert extractor.calls - calls <= 26
    verifier.policy = replace(verifier.policy, max_embeddings=2)
    result = verifier.analyze(scene([[0]]), CATALOG)
    assert result["status"] == "uncertain_mixture"
    assert result["timings"]["mixture_embedding_count"] <= 2


def test_flag_default_off_and_explicit_opt_in(monkeypatch):
    monkeypatch.setenv("PRODUCT_MEMORY_MIXTURE_ENABLED", "")
    assert not mixture_enabled()
    monkeypatch.setenv("PRODUCT_MEMORY_MIXTURE_ENABLED", "false")
    assert not mixture_enabled()
    monkeypatch.setenv("PRODUCT_MEMORY_MIXTURE_ENABLED", "true")
    assert mixture_enabled()


def test_embedding_failure_is_uncertain_not_legacy_fallback(verifier):
    verifier.memory.extractor.extract_rgb = lambda _rgb: (_ for _ in ()).throw(RuntimeError("bad tensor"))
    result = verifier.analyze(scene([[0]]), CATALOG)
    assert result["status"] == "uncertain_mixture"


def test_stale_scene_and_missing_templates_abstain(verifier):
    changed = Image.new("RGB", (360, 360), "white")
    result = verifier.analyze(changed, CATALOG)
    assert result["status"] == "uncertain_mixture"
    assert result["reason"] == "foreground_at_roi_boundary_or_scene_changed"
    assert result["timings"]["mixture_embedding_count"] == 0
    result = verifier.analyze(scene([[0]]), [])
    assert result["reason"] == "no_learned_products"
    assert result["timings"]["mixture_embedding_count"] == 0


def test_debug_boxes_use_camera_coordinates_with_roi_and_downsampling(verifier):
    query = scene([[0, 1, 0], [1, 0, 1], [0, 1, 0]]).resize((720, 540))
    verifier.background = verifier.background.resize(query.size)
    verifier.roi = (.05, .05, .95, .95)
    result = verifier.analyze(query, CATALOG)
    assert result["status"] == "multi_class"
    assert result["roi"] == [36, 27, 684, 513]
    assert all(65 <= box[0] < box[2] <= 655 and 45 <= box[1] < box[3] <= 495
               for product in result["products"] for box in product["boxes"])


def test_environment_calibration_validation(monkeypatch, tmp_path):
    background = tmp_path / "empty.jpg"
    Image.new("RGB", (360, 360)).save(background)
    monkeypatch.setenv("PRODUCT_MEMORY_MIXTURE_BACKGROUND", str(background))
    monkeypatch.setenv("PRODUCT_MEMORY_MIXTURE_ROI", "0.1,0.2,0.8,0.9")
    monkeypatch.setenv("PRODUCT_MEMORY_MIXTURE_DEBUG_DIR", "")
    verifier = MixtureVerifier.from_environment(None)
    assert verifier.background.size == (360, 360)
    assert verifier.roi == (.1, .2, .8, .9)
    for invalid in ("", "0,0,nan,1", "0,0,2,1", "0.9,0,0.1,1"):
        monkeypatch.setenv("PRODUCT_MEMORY_MIXTURE_ROI", invalid)
        assert MixtureVerifier.from_environment(None).roi is None


def test_experimental_same_sku_memory_and_yolo_deduplicate(verifier):
    products = [{**p, "ai_label": "banana" if p["product_code"] == "product_a" else None}
                for p in CATALOG]
    result = verifier.analyze(scene([[0]]), products)
    ui, backend = UIState(), RecordingBackend()
    flow = KioskFlow(ui, backend, products, save_samples=False)
    cycle = flow.begin(200)
    flow.recognized(cycle, {"class_name": "banana", "confidence": .99, "detections": [
        {"label": "banana", "confidence": .99, "bbox": [30, 30, 330, 330]}]}, "images/test.jpg", result)
    assert flow.phase == "PREVIEW"
    assert flow.recognized_products == ["product_a"]
    assert not backend.calls


class RecordingBackend:
    def __init__(self):
        self.calls = []

    def create_transaction(self, **payload):
        self.calls.append(payload)
        return {"product_name": payload["product_code"], "weight_g": payload["weight_g"],
                "price_per_kg": 100000, "total_price": 100000}


@pytest.mark.parametrize("require_confirmation", [False, True])
@pytest.mark.parametrize("layout,expected", [
    ([[0, 1, 0], [1, 0, 1], [0, 1, 0]], "MULTI_CLASS"),
    ([[i % 2 for i in range(36)] for _ in range(18)], "UNCERTAIN_MIXTURE"),
])
def test_verifier_to_transaction_guard_no_yolo(verifier, require_confirmation, layout, expected):
    result = verifier.analyze(scene(layout), CATALOG, detections=[])
    ui, backend = UIState(), RecordingBackend()
    flow = KioskFlow(ui, backend, CATALOG, require_confirmation, save_samples=False)
    cycle = flow.begin(1000)
    prediction = {"class_name": None, "label": None, "confidence": 0, "detections": []}
    flow.recognized(cycle, prediction, "images/test.jpg", result)
    assert flow.phase == ui.get_state()["state"] == expected
    assert flow.candidate is flow.final_product_code is None
    assert not flow.confirm()
    assert not flow.select("product_a")
    assert not flow.open_catalog()
    assert not flow.choose_again()
    assert not flow.retry()
    assert not flow._submit(CATALOG[0], manual=True)
    flow.moving()
    if expected == "MULTI_CLASS":
        assert flow.begin(1000) is None  # Proven mixtures still require EMPTY.
    else:
        assert flow.cycle_token is None and not flow.confirm_single_type()
        assert flow.begin(1000) is not None  # A new STABLE cycle must be recognized again.
    flow.error(cycle)
    assert not flow._submit(CATALOG[0])
    assert not backend.calls
    assert not ui.get_state()["items"]
    flow.empty()
    assert not flow.mixture_blocked
    assert flow.memory_result is None
    assert flow.recognized_products == []
    assert ui.get_state()["state"] == "IDLE"
    new_cycle = flow.begin(1000)
    single = verifier.analyze(scene([[0]]), CATALOG, detections=[])
    flow.recognized(cycle, prediction, "images/stale.jpg", result)
    assert flow.phase == "RECOGNIZING"
    flow.recognized(new_cycle, prediction, "images/single.jpg", single)
    assert flow.phase == "PREVIEW"
    assert not backend.calls
    assert flow.confirm()
    assert flow.phase == "RESULT"
    assert not backend.calls
    assert len(ui.get_state()["items"]) == 1


def test_known_yolo_multi_class_retains_priority_over_uncertain_memory():
    from mixture_detection import uncertain_result

    flow = KioskFlow(UIState(), RecordingBackend(), CATALOG, False)
    cycle = flow.begin(1000)
    prediction = {"class_name": "banana", "confidence": .99, "detections": [
        {"label": "Banana", "confidence": .99,"bbox":[0,0,80,80]},
        {"label": "Orange", "confidence": .98,"bbox":[100,0,180,80]}]}
    flow.recognized(cycle, prediction, "images/test.jpg", uncertain_result("blur"))
    assert flow.phase == "MULTI_CLASS"
    assert not flow.backend.calls


def test_experimental_fusion_preserves_learned_product_plus_banana(verifier):
    products = CATALOG[:2] + [{"product_code": "banana", "name": "Banana", "ai_label": "banana", "price_per_kg": 32000}]
    # Memory can identify A at left, but has no active template for the YOLO object.
    result = verifier.analyze(scene([[0, 0, 2]] * 3), products)
    assert result["status"] == "uncertain_mixture"
    assert [p["product_code"] for p in result["products"]] == ["product_a"]
    flow = KioskFlow(UIState(), RecordingBackend(), products, False)
    cycle = flow.begin(1000)
    flow.recognized(cycle, {"class_name": "banana", "confidence": .99, "detections": [
        {"label": "banana", "confidence": .99, "bbox": [230, 30, 330, 330]}]}, "images/test.jpg", result)
    assert flow.phase == "MULTI_CLASS"
    assert set(flow.recognized_products) == {"banana", "product_a"}
    assert not flow.backend.calls
