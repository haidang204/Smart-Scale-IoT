# Private provisioning of the production model

**No model artifacts are included in this source export, including weights, NCNN graph, metadata or generated loader.** Redistribution approval was not established, even for a private GitHub repository. The production Pi model is unchanged.

The source selects `models/produce_yolo11n_640_ncnn_model` relative to the project root in [ai_worker.py](ai_worker.py). [ai_service.py](ai_service.py) launches the worker at `/home/pi/fruit_cam_test/.venv/bin/python`. It requires YOLO11n NCNN CPU detect at640×640 and these exact class IDs:

| ID | Class |
|---:|---|
| 0 | banana |
| 1 | carrot |
| 2 | chilli |
| 3 | cucumber |
| 4 | mango |
| 5 | tomato |

Provision the complete original bundle through an owner-approved private channel after rights review. There is no verified public download for these custom-trained weights. Generic pretrained YOLO11n does not replace this six-class bundle. Do not fetch or re-export production weights automatically.

| Required bundle artifact | Bytes | SHA256 |
|---|---:|---|
| metadata.yaml | 480 | c813cdaf70cc33c2b575ee349436e01c7b6b7bdd04823b6862a0bfc03ab6a8c3 |
| model.ncnn.bin | 10494216 | 8364367d6fc49ce43360444eab6b3fd7aa37eb6bdc68bab32c9f73f0cb5709c2 |
| model.ncnn.param | 22704 | ff73323a6e09e6b0469f8856bc47be70528c410c6c3a1419ec41d7b2bd05756c |
| model_ncnn.py | 735 | a52c59ae9a88ffe02b22a1faa34052a6cbc3d24ad77e7dc675267a9ed9036e8a |

The source validator requires nonempty metadata.yaml, model.ncnn.param and model.ncnn.bin, detect/640×640/YOLO11n/six-class metadata and matching names after warmup. Preserve model_ncnn.py as part of the original four-file bundle. These four hashes match the recorded Stable bundle; hashing is not an inference test.

On a NEW destination installation only, once the operator has obtained the authorized files:

```bash
mkdir -p models/produce_yolo11n_640_ncnn_model
# Place the four authorized files into that exact directory, then:
sha256sum models/produce_yolo11n_640_ncnn_model/*
```

Compare every filename, size and hash above before starting Main. Keep the local bundle ignored by Git. If a hash/class/shape differs, stop provisioning and request the intended bundle; do not change source/ROI to accommodate it. This source package cannot perform recognition until the matching model and worker dependencies are supplied.

Metadata declares Ultralytics/AGPL-3.0; it identifies a local training dataset path without a verified dataset source/license grant. The [official licensing page](https://www.ultralytics.com/license) describes AGPL and Enterprise options; it does not establish the owner's training-data/weights permissions. Owner review of dataset rights, applicable terms and project licensing remains HOLD. No project license grant is invented by this export. Model exclusion also does not settle the licensing terms of later deployments using Ultralytics. See [licensing notes](docs/LICENSING_NOTES.md).

Legacy YOLOv8, FV.h5/FV.tflite, Product Memory TFLite, datasets and training/debug/calibration image artifacts are excluded. Optional research integration tests require separate assets and dependencies. Current ROI geometry remains included as configuration, not training data.
