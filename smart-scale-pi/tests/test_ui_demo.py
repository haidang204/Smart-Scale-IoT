"""Demo scenarios use the real kiosk flow with a local fabricated transaction provider."""

from pathlib import Path
from unittest.mock import patch

import pytest

import kiosk_flow
import ui_server
from ui_demo import DemoScenario
from ui_server import UIState


@pytest.fixture(autouse=True)
def fixed_threshold():
    with patch("kiosk_flow.confidence_threshold", return_value=0.65):
        yield


def demo(scenario):
    state = UIState()
    controller = DemoScenario(state)
    with patch("ui_demo.CATALOG_CACHE", Path("/nonexistent/demo-test-catalog.json")):
        snapshot = controller.run(scenario)
    return controller, state, snapshot


def test_single_previews_banana_until_customer_confirms():
    controller, state, snapshot = demo("single")
    assert snapshot["state"] == "PREVIEW" and not snapshot["items"]
    assert controller.flow.confirm()
    snapshot = state.get_state()
    assert not controller.backend.calls
    assert snapshot["state"] == "RESULT"
    assert snapshot["items"][0]["price_per_kg"] == 32000
    assert snapshot["grand_total"] == 10240


def test_manual_learning_reaches_result_without_real_sample(tmp_path):
    with patch.object(kiosk_flow, "LEARNED_SAMPLES_DIR", tmp_path / "learned_samples"):
        controller, state, snapshot = demo("manual-learning")
        assert snapshot["state"] == "LOW_CONFIDENCE"
        assert snapshot["ai_label"] == "Ginger"
        assert snapshot["confidence"] == 0.42
        assert snapshot["show_retry"] is False
        assert "products" not in snapshot
        assert controller.backend.calls == []
        assert controller.flow.final_product_code is None

        assert controller.flow.open_catalog()
        catalog = state.get_state()
        assert catalog["state"] == "MANUAL_CATALOG"
        garlic = next(p for p in catalog["products"] if p["product_code"] == "toi_phan_rang")
        assert garlic["name"] == "Tỏi Phan Rang"
        assert garlic["ai_label"] is None
        assert all(part.casefold() in garlic["name"].casefold() for part in ("Tỏi", "Phan Rang"))

        assert controller.flow.select("toi_phan_rang")
        assert controller.flow.confirm()
        snapshot = state.get_state()
    assert not controller.backend.calls
    assert controller.flow.final_product_code == "toi_phan_rang"
    assert snapshot["state"] == "RESULT"
    assert snapshot["items"][0]["product_code"] == "toi_phan_rang"
    assert not (tmp_path / "learned_samples").exists()


@pytest.mark.parametrize("scenario,status", [
    ("learned-product", "auto"),
    ("learned-product-uncertain", "suggest"),
])
def test_learned_product_demos_show_preview_without_writing(tmp_path, scenario, status):
    with patch.object(kiosk_flow, "LEARNED_SAMPLES_DIR", tmp_path / "learned_samples"):
        controller, state, snapshot = demo(scenario)
        assert snapshot["state"] == "PREVIEW"
        assert snapshot["product"]["product_code"] == "toi_phan_rang"
        assert snapshot["product"]["ai_label"] is None
        assert snapshot["memory"]["status"] == status
        assert snapshot["memory"]["sample_count"] == 1
        assert snapshot["memory"]["yolo_label"] == "Ginger"
        assert not controller.backend.calls
        assert controller.flow.confirm()
        assert state.get_state()["state"] == "RESULT"
        assert controller.flow.final_product_code == "toi_phan_rang"
    assert not (tmp_path / "learned_samples").exists()


@pytest.mark.parametrize("code,price,total", [
    ("cam_sanh", 50000, 16000),
    ("cam_vinh", 60000, 19200),
])
def test_multi_sku_has_two_cards_and_selected_price(code, price, total):
    controller, state, snapshot = demo("multi-sku")
    assert snapshot["state"] == "SELECT_PRODUCT"
    assert [p["product_code"] for p in snapshot["products"]] == ["cam_sanh", "cam_vinh"]
    assert [p["price_per_kg"] for p in snapshot["products"]] == [50000, 60000]
    assert controller.backend.calls == []
    assert controller.flow.select(code)
    assert controller.flow.confirm()
    result = state.get_state()
    assert result["state"] == "RESULT"
    assert result["items"][0]["price_per_kg"] == price
    assert result["grand_total"] == total


def test_multi_sku_resolves_cached_jpg_by_product_code(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    image = b"\xff\xd8\xff" + b"cached image" + b"\xff\xd9"
    (cache / "cam_sanh.jpg").write_bytes(image)
    (cache / "cam_vinh.jpg").write_bytes(image)
    with patch.object(ui_server, "PRODUCT_IMAGE_DIR", tmp_path):
        _, _, snapshot = demo("multi-sku")
        assert [product["product_image_url"] for product in snapshot["products"]] == [
            "/product-images/cache/cam_sanh.jpg",
            "/product-images/cache/cam_vinh.jpg",
        ]
        (cache / "cam_vinh.jpg").unlink()
        _, _, snapshot = demo("multi-sku")
        assert snapshot["products"][1]["product_image_url"] is None


def test_low_confidence_never_posts_until_customer_action():
    controller, state, snapshot = demo("low-confidence")
    assert snapshot["state"] == "LOW_CONFIDENCE"
    assert snapshot["items"] == []
    assert controller.backend.calls == []
    assert controller.flow.retry()
    assert state.get_state()["state"] == "SELECT_PRODUCT"
    assert controller.backend.calls == []


def test_low_confidence_customer_can_select_product():
    controller, state, _ = demo("low-confidence")
    assert controller.flow.select("cam_sanh")
    assert controller.flow.confirm()
    assert state.get_state()["grand_total"] == 16000


def test_multi_class_blocks_transaction_and_message_is_exact():
    controller, _, snapshot = demo("multi-class")
    assert snapshot["state"] == "MULTI_CLASS"
    assert snapshot["items"] == []
    assert controller.backend.calls == []
    html = (Path(__file__).resolve().parents[1] / "ui" / "index.html").read_text(encoding="utf-8")
    assert "Vui lòng cân riêng từng loại" in html
    assert "Vui lòng tách riêng từng loại và cân lại." in html


def test_three_same_class_detections_are_one_type():
    controller, _, snapshot = demo("same-class")
    assert snapshot["state"] == "SELECT_PRODUCT"
    assert len(snapshot["products"]) == 2
    assert controller.backend.calls == []


def test_offline_backend_still_allows_local_cart_after_confirmation():
    controller, state, snapshot = demo("backend-error")
    assert snapshot["state"] == "PREVIEW"
    assert controller.flow.confirm()
    assert state.get_state()["grand_total"] == 10240
    assert not controller.backend.calls


def test_cart_three_weighings_and_complete_session():
    now = [0.0]
    state = UIState(clock=lambda: now[0])
    controller = DemoScenario(state)
    snapshot = controller.run("cart")
    assert not controller.backend.calls
    assert [item["product_code"] for item in snapshot["items"]] == [
        "banana", "cam_sanh", "tomato",
    ]
    assert [item["total_price"] for item in snapshot["items"]] == [16000, 15000, 10000]
    assert snapshot["grand_total"] == 41000
    assert state.complete_session()
    assert state.get_state()["state"] == "IDLE"
    assert state.get_state()["items"] == []
    now[0] = 2.0
    assert state.get_state()["state"] == "IDLE"
    assert state.get_state()["cart_status"] == "COMPLETED"
