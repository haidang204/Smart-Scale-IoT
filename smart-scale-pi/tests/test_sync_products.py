"""The standalone sync reports downloads and cache reuse without kiosk dependencies."""

import io
from contextlib import redirect_stdout
from unittest.mock import patch

import product_image_cache
import sync_products
from ui_demo import _demo_png


def test_sync_reports_new_reused_and_missing_images(tmp_path):
    rows = [
        {"product_id":101,"product_code": "orange", "name": "Orange", "price_per_kg_vnd":30000,"is_active":True,"image_url": "/product-images/orange.png"},
        {"product_id":102,"product_code": "banana", "name": "Banana", "price_per_kg_vnd":20000,"is_active":True,"image_url": None},
    ]

    class FakeBackend:
        base_url = "http://backend:8000"

        def get_catalog(self):
            return {"revision":"1","items":rows}, '"catalog-1"'

    cache = tmp_path / "cache"
    with patch.object(sync_products, "CACHE_PATH",tmp_path/"snapshot.json"), \
            patch.object(sync_products, "BackendService", return_value=FakeBackend()), \
            patch.object(sync_products, "CACHE_DIR", cache), \
            patch.object(product_image_cache, "CACHE_DIR", cache), \
            patch.object(sync_products, "save_cached_catalog",
                         side_effect=lambda products: product_image_cache.save_cached_catalog(products, cache)), \
            patch.object(sync_products, "sync_product_images",
                         side_effect=lambda products, base_url: product_image_cache.sync_product_images(
                             products, base_url, cache_dir=cache)), \
            patch.object(product_image_cache, "urlopen",
                         return_value=io.BytesIO(_demo_png((1, 2, 3)))) as download:
        first, second = io.StringIO(), io.StringIO()
        with redirect_stdout(first):
            sync_products.run()
        with redirect_stdout(second):
            sync_products.run()

    assert download.call_count == 1
    assert "Số ảnh tải mới: 1" in first.getvalue()
    assert "Số ảnh dùng cache: 0" in first.getvalue()
    assert "Số ảnh tải mới: 0" in second.getvalue()
    assert "Số ảnh dùng cache: 1" in second.getvalue()
    assert "Số Product không có ảnh: 1" in second.getvalue()
    assert "Tổng số Product: 2" in second.getvalue()
    assert str(cache) in second.getvalue()
    assert product_image_cache.load_cached_catalog(cache) == [
        {"id":101,"is_active":True, "product_code": "orange", "name": "Orange", "ai_label": None,
         "price_per_kg":30000, "image_url": "/product-images/orange.png"},
        {"id":102,"is_active":True, "product_code": "banana", "name": "Banana", "ai_label": None,
         "price_per_kg":20000, "image_url": None},
    ]
