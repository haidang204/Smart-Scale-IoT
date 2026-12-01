"""Offline, labelled image evaluation. Never imports camera/YOLO/backend clients.

Only manually confirmed *single-product* enrollment photos enter the temporary
Product Memory. Query images never enter enrollment. Synthetic results are
reported separately and cannot establish real-mixture recognition performance.
"""

import argparse
import hashlib
import json
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image

from embedding_service import create_extractor
from mixture_detection import MixtureVerifier
from product_memory import ProductMemory, SAFE_CODE


def load_manifest(path):
    path = Path(path).resolve()
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1 or not data.get("products") or not data.get("cases"):
        raise ValueError("Need schema_version=1, products, and labelled cases")
    base = path.parent
    codes, enrollment_hashes, ids = set(), set(), set()
    for product in data["products"]:
        code = product["product_code"]
        if not SAFE_CODE.fullmatch(code) or code in codes or not product.get("confirmed_images"):
            raise ValueError("Each product needs a unique safe code and confirmed enrollment images")
        codes.add(code)
        for image in product["confirmed_images"]:
            enrollment_hashes.add(hashlib.sha256((base / image).read_bytes()).hexdigest())
    if set(data["calibration"]) != {"background", "roi"}:
        raise ValueError("Calibration needs background and roi")
    roi = data["calibration"]["roi"]
    if (len(roi) != 4 or not all(np.isfinite(v) for v in roi) or
            not (0 <= roi[0] < roi[2] <= 1 and 0 <= roi[1] < roi[3] <= 1)):
        raise ValueError("ROI must be normalized x1,y1,x2,y2")
    if not (base / data["calibration"]["background"]).is_file():
        raise ValueError("Missing empty-tray calibration image")
    for case in data["cases"]:
        if not SAFE_CODE.fullmatch(case["id"]) or case["id"] in ids:
            raise ValueError("Case IDs must be safe and unique")
        ids.add(case["id"])
        if case["source_type"] not in {"real_capture", "synthetic_composite", "synthetic_pixels"}:
            raise ValueError("Case source_type must explicitly distinguish real/synthetic images")
        truth = case["ground_truth"]
        if (not truth["products"] or len(set(truth["products"])) != len(truth["products"]) or
                not set(truth["products"]).issubset(codes)):
            raise ValueError("Ground truth must list distinct enrolled product codes")
        if truth["expected"] not in {"single", "multi_class", "uncertain_mixture"}:
            raise ValueError("Invalid ground-truth verdict")
        if (truth["expected"] == "single") != (len(truth["products"]) == 1) and truth["expected"] != "uncertain_mixture":
            raise ValueError("Expected verdict contradicts the product list")
        digest = hashlib.sha256((base / case["image"]).read_bytes()).hexdigest()
        if digest in enrollment_hashes:
            raise ValueError("Query/enrollment leakage: use a different capture for testing")
    return data, base


def evaluate(manifest, output, repeat=1, debug_dir=None, extractor=None):
    if not 1 <= repeat <= 100:
        raise ValueError("repeat must be between 1 and 100")
    data, base = load_manifest(manifest)
    extractor = extractor or create_extractor()
    rows = []
    with tempfile.TemporaryDirectory(prefix="scale-mixture-eval-") as directory:
        samples = Path(directory)
        for product in data["products"]:
            folder = samples / product["product_code"]
            folder.mkdir()
            for index, source in enumerate(product["confirmed_images"]):
                target = folder / f"{index}.jpg"
                with Image.open(base / source) as image:
                    image.convert("RGB").save(target, quality=95)
                target.with_suffix(".json").write_text(json.dumps({
                    "product_code": product["product_code"], "product_name": product["name"],
                    "confirmation_type": "manual_product_selection",
                }), encoding="utf-8")
        products = [{**p, "ai_label": p.get("ai_label")} for p in data["products"]]
        memory = ProductMemory(extractor, samples)
        memory.refresh()  # Enrollment/index time is not query latency.
        with Image.open(base / data["calibration"]["background"]) as source:
            background = source.convert("RGB")
        verifier = MixtureVerifier(memory, background, tuple(data["calibration"]["roi"]))
        for case in data["cases"]:
            verifier.debug_dir = Path(debug_dir) / case["id"] if debug_dir else None
            with Image.open(base / case["image"]) as source:
                rgb = source.convert("RGB")
            for iteration in range(repeat):
                result = verifier.analyze(rgb, products, case.get("yolo_detections", []))
                actual = "single" if result["status"] == "auto" else result["status"]
                recognized = sorted(p["product_code"] for p in result["products"])
                truth = case["ground_truth"]
                exact = actual == truth["expected"] and (
                    actual == "uncertain_mixture" or recognized == sorted(truth["products"]))
                unsafe = actual == "single" and (
                    len(truth["products"]) > 1 or recognized != sorted(truth["products"]) or
                    truth["expected"] == "uncertain_mixture")
                rows.append({"id": case["id"], "iteration": iteration, "source_type": case["source_type"],
                             "arrangement": case["arrangement"], "ground_truth": truth,
                             "actual": actual, "recognized": recognized, "exact": exact,
                             "unsafe_single_acceptance": unsafe, "reason": result["reason"],
                             "timings": result["timings"]})
    summaries = {}
    for source_type in sorted({r["source_type"] for r in rows}):
        subset = [r for r in rows if r["source_type"] == source_type]
        latency = [r["timings"]["mixture_total_ms"] for r in subset]
        summaries[source_type] = {
            "runs": len(subset), "exact": sum(r["exact"] for r in subset),
            "unsafe_single_acceptances": sum(r["unsafe_single_acceptance"] for r in subset),
            "abstentions": sum(r["actual"] == "uncertain_mixture" for r in subset),
            "p50_ms": float(np.percentile(latency, 50)), "p95_ms": float(np.percentile(latency, 95)),
        }
    report = {"model_id": extractor.model_id, "summaries": summaries, "runs": rows,
              "real_mixture_cases": len({r["id"] for r in rows if r["source_type"] == "real_capture"
                                         and len(r["ground_truth"]["products"]) > 1}),
              "production_validated": False}
    Path(output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--debug-dir", type=Path)
    args = parser.parse_args()
    try:
        report = evaluate(args.manifest, args.output, args.repeat, args.debug_dir)
    except (OSError, ValueError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps({"summaries": report["summaries"], "real_mixture_cases": report["real_mixture_cases"],
                      "production_validated": False}, ensure_ascii=False, indent=2))
    return 1 if any(not row["exact"] for row in report["runs"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
