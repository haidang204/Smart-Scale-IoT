"""Sync the Device API product catalog and images without starting the kiosk."""

import json
import logging

from backend_service import BackendService, BackendServiceError
from product_catalog import normalize_products
from catalog_sync import validate_snapshot, save_snapshot, CACHE_PATH
from product_image_cache import (
    CACHE_DIR,
    _full_image_url,
    cached_image_filename,
    save_cached_catalog,
    sync_product_images,
)


def _cached_source(product_code):
    """Return the source URL only when its recorded image is still valid."""
    filename = cached_image_filename(product_code, CACHE_DIR)
    if filename is None:
        return None
    try:
        metadata = json.loads((CACHE_DIR / f"{product_code}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(metadata, dict) and metadata.get("filename") == filename:
        return metadata.get("source_url")
    return None


def run():
    backend = BackendService()
    snapshot,etag = backend.get_catalog()
    reference = validate_snapshot(snapshot)
    save_snapshot(CACHE_PATH,snapshot,etag)
    products = [p for p in reference if p.get("is_active",True)]
    save_cached_catalog(products)

    sources = {}
    before = {}
    without_image = 0
    for product in products:
        code = product["product_code"]
        if product["image_url"] is None:
            without_image += 1
            continue
        sources[code] = _full_image_url(backend.base_url, product["image_url"])
        before[code] = _cached_source(code)

    sync_product_images(products, backend.base_url)
    downloaded = sum(
        source is not None and before[code] != source and _cached_source(code) == source
        for code, source in sources.items()
    )
    reused = sum(source is not None and before[code] == source for code, source in sources.items())

    print(f"Tổng số Product: {len(products)}")
    print(f"Số ảnh tải mới: {downloaded}")
    print(f"Số ảnh dùng cache: {reused}")
    print(f"Số Product không có ảnh: {without_image}")
    print(f"Đường dẫn cache: {CACHE_DIR}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        run()
    except BackendServiceError as exc:
        logging.error("Không thể đồng bộ catalog: %s", exc)
        raise SystemExit(1) from None
