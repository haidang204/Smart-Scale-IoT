"""Product Memory policy and cache tests use a deterministic injectable extractor."""

import json
from PIL import Image, ImageDraw

from embedding_service import normalize_embedding
from product_memory import MemoryPolicy, ProductMemory, memory_regions


class Extractor:
    model_id = "test-extractor-v1"

    def __init__(self):
        self.calls = []

    def extract_embedding(self, path):
        self.calls.append(path.name)
        vectors = {"garlic": [1, 0], "near": [0.85, 0.5268],
                   "other": [0, 1], "between": [0.9, 0.4359]}
        return normalize_embedding(vectors[path.read_text()])


def sample(root, code, name, stem, kind):
    folder = root / code
    folder.mkdir(exist_ok=True)
    image = folder / f"{stem}.jpg"
    image.write_text(kind)
    image.with_suffix(".json").write_text(json.dumps({
        "product_code": code, "product_name": name,
        "confirmation_type": "manual_product_selection",
    }))
    return image


def catalog(*codes):
    return [{"product_code": code, "name": code, "ai_label": None} for code in codes]


def test_one_shot_policy_default_and_config(monkeypatch):
    monkeypatch.setenv("PRODUCT_MEMORY_MIN_SAMPLES", "1")
    assert MemoryPolicy.from_environment().min_samples == 1
    monkeypatch.setenv("PRODUCT_MEMORY_MIN_SAMPLES", "3")
    assert MemoryPolicy.from_environment().min_samples == 3


def test_no_samples_and_bad_image_are_safe(tmp_path):
    extractor = Extractor()
    memory = ProductMemory(extractor, tmp_path)
    query = tmp_path / "query.jpg"
    query.write_text("garlic")
    assert memory.match(query, catalog("garlic"))["status"] == "none"
    query.write_text("invalid")
    assert memory.match(query, catalog("garlic"))["status"] == "none"


def test_one_sample_high_similarity_auto_and_null_ai_label_matches(tmp_path):
    sample(tmp_path, "garlic", "Garlic", "one", "garlic")
    query = tmp_path / "query.jpg"
    query.write_text("garlic")
    result = ProductMemory(Extractor(), tmp_path).match(query, catalog("garlic"))
    assert result["status"] == "auto"
    assert result["candidate"]["sample_count"] == 1
    assert result["candidate"]["product_code"] == "garlic"


def test_one_sample_medium_suggest_and_close_second_blocks_auto(tmp_path):
    sample(tmp_path, "garlic", "Garlic", "one", "garlic")
    query = tmp_path / "query.jpg"
    query.write_text("garlic")
    memory = ProductMemory(Extractor(), tmp_path)
    assert memory.match(query, catalog("garlic"))["status"] == "auto"
    query.write_text("near")
    assert memory.match(query, catalog("garlic"))["status"] == "suggest"
    query.write_text("other")
    assert memory.match(query, catalog("garlic"))["status"] == "none"
    sample(tmp_path, "similar", "Similar", "one", "garlic")
    query.write_text("garlic")
    result = memory.match(query, catalog("garlic", "similar"))
    assert result["status"] == "suggest"
    assert len(result["candidates"]) == 2


def test_only_new_sample_is_embedded_and_cache_reloads(tmp_path):
    sample(tmp_path, "garlic", "Garlic", "one", "garlic")
    query = tmp_path / "query.jpg"
    query.write_text("garlic")
    extractor = Extractor()
    memory = ProductMemory(extractor, tmp_path)
    memory.match(query, catalog("garlic"))
    assert extractor.calls.count("one.jpg") == 1
    memory.match(query, catalog("garlic"))
    assert extractor.calls.count("one.jpg") == 1
    sample(tmp_path, "garlic", "Garlic", "two", "garlic")
    memory.match(query, catalog("garlic"))
    assert extractor.calls.count("one.jpg") == 1
    assert extractor.calls.count("two.jpg") == 1
    second = Extractor()
    ProductMemory(second, tmp_path).match(query, catalog("garlic"))
    assert second.calls == ["query.jpg"]


def test_corrupt_sample_and_metadata_are_skipped(tmp_path):
    sample(tmp_path, "garlic", "Garlic", "good", "garlic")
    sample(tmp_path, "garlic", "Garlic", "bad", "invalid")
    wrong = sample(tmp_path, "garlic", "Garlic", "wrong", "garlic")
    wrong.with_suffix(".json").write_text("not json")
    query = tmp_path / "query.jpg"
    query.write_text("garlic")
    memory = ProductMemory(Extractor(), tmp_path)
    result = memory.match(query, catalog("garlic"))
    assert result["candidate"]["sample_count"] == 1
    assert memory.errors == 2


def test_region_strategy_is_bounded_and_excludes_known_box():
    detections = [{"label": "banana", "confidence": .94, "bbox": [60, 10, 95, 90]}]
    regions = memory_regions((100, 100), detections, .65)
    assert 1 <= len(regions) <= 2
    assert any(box[2] <= 60 for box in regions)
    assert all(box[2] <= 60 or box[0] >= 95 or box[3] <= 10 or box[1] >= 90
               for box in regions)
    assert memory_regions((100, 100), [], .65) == [(0, 0, 100, 100)]


def test_learned_garlic_is_found_in_free_region_beside_banana(tmp_path):
    class RegionExtractor(Extractor):
        def extract_rgb(self, rgb):
            self.calls.append("rgb-region")
            pixel = rgb.getpixel((rgb.width // 2, rgb.height // 2))
            return [1, 0] if pixel[0] > pixel[1] else [0, 1]

    sample(tmp_path, "toi_phan_rang", "Tỏi Phan Rang", "one", "garlic")
    rgb = Image.new("RGB", (100, 100), "red")
    ImageDraw.Draw(rgb).rectangle((60, 0, 99, 99), fill="yellow")
    banana = [{"label": "banana", "confidence": .94, "bbox": [60, 10, 95, 90]}]
    regions = memory_regions(rgb.size, banana, .65)
    extractor = RegionExtractor()
    result = ProductMemory(extractor, tmp_path).match_regions(
        rgb, catalog("toi_phan_rang"), regions)
    assert result["status"] == "auto"
    assert result["candidate"]["product_code"] == "toi_phan_rang"
    assert result["bbox"][2] <= banana[0]["bbox"][0]
    assert extractor.calls.count("rgb-region") <= 2
