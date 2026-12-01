"""Normalize the Device API catalog and map model labels to saleable SKUs."""

import re


def normalize_label(value):
    """Match the Device API ai_label format: lowercase, trim, spaces to underscores."""
    return re.sub(r"\s+", "_", str(value or "").strip().lower())


def normalize_product(raw, include_inactive=False):
    code = str(raw.get("product_code") or raw.get("code") or "").strip().lower()
    if not code or not raw.get("name") or (not include_inactive and raw.get("is_active", True) is False):
        return None
    return {
        "id": raw.get("product_id", raw.get("id")),
        "product_code": code,
        "name": str(raw["name"]),
        "ai_label": normalize_label(raw.get("ai_label")) or None,
        "price_per_kg": raw.get("price_per_kg_vnd", raw.get("price_per_kg")),
        "image_url": raw.get("image_url") or None,
        **({"is_active":raw["is_active"]} if "is_active" in raw else {}),
    }


def normalize_products(rows, include_inactive=False):
    return [product for row in rows if (product := normalize_product(row, include_inactive)) is not None]


def products_for_ai_label(label, products):
    key = normalize_label(label)
    return [product for product in products if key and product["ai_label"] == key]
