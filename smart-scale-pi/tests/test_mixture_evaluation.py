"""The offline harness must preserve ground truth and distinguish fake evidence."""

import json

import pytest
from PIL import Image, ImageDraw

from evaluate_mixtures import evaluate, load_manifest


def manifest(tmp_path):
    background = Image.new("RGB", (180, 180), (30, 30, 30))
    background.save(tmp_path / "empty.png")
    enrollment = background.copy()
    ImageDraw.Draw(enrollment).rectangle((20, 20, 160, 160), fill="red")
    enrollment.save(tmp_path / "enrollment.png")
    query = background.copy()
    draw = ImageDraw.Draw(query)
    draw.rectangle((20, 20, 160, 160), fill="red")
    for y in range(25, 160, 4):
        draw.line((22, y, 158, y), fill=(180, 0, 0))
    query.save(tmp_path / "query.png")
    data = {
        "schema_version": 1, "calibration": {"background": "empty.png", "roi": [0, 0, 1, 1]},
        "products": [{"product_code": "new_a", "name": "A", "ai_label": None,
                      "confirmed_images": ["enrollment.png"]}],
        "cases": [{"id": "one", "image": "query.png", "source_type": "synthetic_pixels",
                   "arrangement": "single", "yolo_detections": [],
                   "ground_truth": {"products": ["new_a"], "expected": "single"}}],
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(data))
    return path, data


def test_manifest_rejects_missing_truth_source_and_enrollment_leakage(tmp_path):
    path, data = manifest(tmp_path)
    assert load_manifest(path)[0]["cases"][0]["yolo_detections"] == []
    data["cases"][0]["image"] = "enrollment.png"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="leakage"):
        load_manifest(path)
    data["cases"][0]["image"] = "query.png"
    data["cases"][0]["source_type"] = "unlabelled"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="source_type"):
        load_manifest(path)


def test_fake_extractor_report_never_claims_real_mixture_validation(tmp_path):
    class Extractor:
        model_id = "FAKE-harness-test"

        def extract_embedding(self, path):
            with Image.open(path) as image:
                return self.extract_rgb(image.convert("RGB"))

        def extract_rgb(self, image):
            red, green, blue = image.resize((1, 1)).getpixel((0, 0))
            return [1, 0] if red > green * 2 else [0, 1]

    path, _data = manifest(tmp_path)
    output = tmp_path / "report.json"
    report = evaluate(path, output, repeat=2, extractor=Extractor())
    assert report["real_mixture_cases"] == 0
    assert report["production_validated"] is False
    assert set(report["summaries"]) == {"synthetic_pixels"}
    assert report["summaries"]["synthetic_pixels"]["exact"] == 2
    assert len(report["runs"]) == 2
    assert json.loads(output.read_text()) == report


def test_harness_counts_dangerous_single_acceptance_on_labelled_mixture(tmp_path, monkeypatch):
    import evaluate_mixtures

    path, data = manifest(tmp_path)
    data["products"].append({"product_code": "new_b", "name": "B", "ai_label": None,
                             "confirmed_images": ["enrollment.png"]})
    data["cases"][0]["ground_truth"] = {"products": ["new_a", "new_b"], "expected": "multi_class"}
    path.write_text(json.dumps(data))

    class Extractor:
        model_id = "FAKE-failure-test"

        def extract_embedding(self, _path):
            return [1, 0]

    monkeypatch.setattr(evaluate_mixtures.MixtureVerifier, "analyze", lambda *_args: {
        "status": "auto", "products": [{"product_code": "new_a"}], "reason": "fake_bad_decision",
        "timings": {"mixture_total_ms": 1},
    })
    report = evaluate(path, tmp_path / "report.json", extractor=Extractor())
    assert report["summaries"]["synthetic_pixels"]["unsafe_single_acceptances"] == 1
    assert report["summaries"]["synthetic_pixels"]["exact"] == 0
