"""Catalog images are cached per SKU and never sent to the browser as remote URLs."""

import io
from unittest.mock import patch
from urllib.error import URLError

import pytest

import product_image_cache
import ui_server
from product_catalog import normalize_products, products_for_ai_label
from ui_demo import _demo_png
from ui_server import UIState


def products(*rows):
    return normalize_products(rows)


def test_null_or_missing_image_uses_placeholder_even_with_old_cache(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "banana.png").write_bytes(_demo_png((1, 2, 3)))
    rows = products(
        {"code": "banana", "name": "Banana", "image_url": None},
        {"code": "tomato", "name": "Tomato"},
    )
    assert [row["image_url"] for row in rows] == [None, None]
    with patch.object(ui_server, "PRODUCT_IMAGE_DIR", tmp_path), \
            patch.object(product_image_cache, "urlopen") as download:
        product_image_cache.sync_product_images(rows, "http://backend:8000", cache_dir=cache)
        state = UIState()
        state.set_catalog(rows)
        state.set_select_product(rows, "", 100)
        assert [row["product_image_url"] for row in state.get_state()["products"]] == [None, None]
        state.add_item("banana", "Banana", 100, 32000, 3200)
        assert state.get_state()["items"][0]["product_image_url"] is None
        download.assert_not_called()


@pytest.mark.parametrize("path,data,extension", [
    ("orange.jpg", b"\xff\xd8\xff" + b"image data" + b"\xff\xd9", ".jpg"),
    ("orange.jpeg", b"\xff\xd8\xff" + b"image data" + b"\xff\xd9", ".jpg"),
    ("orange.png", _demo_png((226, 112, 27)), ".png"),
    ("orange.webp", b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"data", ".webp"),
])
def test_download_url_and_reuse_valid_cache(tmp_path, path, data, extension):
    rows = products({"code": "cam_sanh", "name": "Cam Sành", "ai_label": "orange",
                     "image_url": f"/product-images/{path}"})
    cache = tmp_path / "cache"
    with patch.object(product_image_cache, "urlopen", return_value=io.BytesIO(data)) as download:
        product_image_cache.sync_product_images(rows, "http://backend:8000", cache_dir=cache)
        product_image_cache.sync_product_images(rows, "http://backend:8000", cache_dir=cache)
    assert download.call_count == 1
    request = download.call_args.args[0]
    assert request.full_url == f"http://backend:8000/product-images/{path}"
    assert (cache / f"cam_sanh{extension}").read_bytes() == data
    assert product_image_cache.cached_image_filename("cam_sanh", cache) == f"cam_sanh{extension}"
    with patch.object(ui_server, "PRODUCT_IMAGE_DIR", tmp_path):
        state = UIState()
        state.set_catalog(rows)
        state.set_select_product(rows, "orange", 320)
        assert state.get_state()["products"][0]["product_image_url"] == (
            f"/product-images/cache/cam_sanh{extension}")


def test_failed_download_keeps_old_image_and_catalog_offline(tmp_path):
    cache = tmp_path / "cache"
    rows = products({"code": "cam_sanh", "name": "Cam Sành", "ai_label": "orange",
                     "image_url": "/product-images/old.png"})
    with patch.object(product_image_cache, "urlopen", return_value=io.BytesIO(_demo_png((1, 2, 3)))):
        product_image_cache.sync_product_images(rows, "http://backend:8000", cache_dir=cache)
    product_image_cache.save_cached_catalog(rows, cache_dir=cache)
    changed = products({"code": "cam_sanh", "name": "Cam Sành", "ai_label": "orange",
                        "image_url": "/product-images/new.png"})
    with patch.object(product_image_cache, "urlopen", side_effect=URLError("offline")):
        product_image_cache.sync_product_images(changed, "http://backend:8000", cache_dir=cache)
    assert product_image_cache.cached_image_filename("cam_sanh", cache) == "cam_sanh.png"
    assert product_image_cache.load_cached_catalog(cache_dir=cache) == rows
    with patch.object(ui_server, "PRODUCT_IMAGE_DIR", tmp_path):
        assert ui_server.display_product(changed[0])["product_image_url"] == (
            "/product-images/cache/cam_sanh.png")


def test_failed_download_without_cache_uses_placeholder(tmp_path):
    rows = products({"code": "cam_sanh", "name": "Cam Sành",
                     "image_url": "/product-images/sanh.png"})
    with patch.object(product_image_cache, "urlopen", side_effect=URLError("offline")):
        product_image_cache.sync_product_images(rows, "http://backend:8000",
                                                cache_dir=tmp_path / "cache")
    with patch.object(ui_server, "PRODUCT_IMAGE_DIR", tmp_path):
        assert ui_server.display_product(rows[0])["product_image_url"] is None


def test_multiple_skus_same_label_get_distinct_cached_images(tmp_path):
    cache = tmp_path / "cache"
    rows = products(
        {"code": "cam_sanh", "name": "Cam Sành", "ai_label": "orange",
         "image_url": "/product-images/sanh.png"},
        {"code": "cam_vinh", "name": "Cam Vinh", "ai_label": "orange",
         "image_url": "/product-images/vinh.png"},
    )
    payloads = [_demo_png((226, 112, 27)), _demo_png((250, 177, 53))]
    with patch.object(product_image_cache, "urlopen", side_effect=[io.BytesIO(data) for data in payloads]):
        product_image_cache.sync_product_images(rows, "http://backend:8000", cache_dir=cache)
    with patch.object(ui_server, "PRODUCT_IMAGE_DIR", tmp_path):
        state = UIState()
        state.set_catalog(rows)
        state.set_select_product(products_for_ai_label("orange", rows), "orange", 320)
        urls = [row["product_image_url"] for row in state.get_state()["products"]]
    assert urls == ["/product-images/cache/cam_sanh.png", "/product-images/cache/cam_vinh.png"]
    assert (cache / "cam_sanh.png").read_bytes() != (cache / "cam_vinh.png").read_bytes()


def test_image_url_must_stay_on_backend_product_image_route(tmp_path):
    rows = products({"code": "banana", "name": "Banana",
                     "image_url": "https://other-host/product-images/banana.jpg"})
    with patch.object(product_image_cache, "urlopen") as download:
        product_image_cache.sync_product_images(rows, "http://backend:8000", cache_dir=tmp_path)
    download.assert_not_called()
    assert not list(tmp_path.iterdir())
