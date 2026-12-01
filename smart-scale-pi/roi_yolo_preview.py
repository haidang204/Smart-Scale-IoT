"""Run with AI_PYTHON: exact installed NCNN preprocessing, without model/inference."""
import argparse
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace


def render(source, output):
    import cv2
    import torch
    import ultralytics
    from ultralytics.engine.predictor import BasePredictor
    from ai_worker import IMAGE_SIZE

    bgr = cv2.imread(str(source))
    if bgr is None:
        raise ValueError('Cannot decode candidate JPEG')
    # Use the actual method executed by the production worker. NCNN is static,
    # fp32 CPU; no model constructor or weights are loaded for this preview.
    predictor = object.__new__(BasePredictor)
    predictor.imgsz = [IMAGE_SIZE, IMAGE_SIZE]
    predictor.args = SimpleNamespace(rect=True)
    predictor.model = SimpleNamespace(format='ncnn', dynamic=False, stride=32, fp16=False)
    predictor.device = torch.device('cpu')
    tensor = predictor.preprocess([bgr])
    if list(tensor.shape) != [1, 3, IMAGE_SIZE, IMAGE_SIZE]:
        raise ValueError('Unexpected NCNN preprocessing shape')
    rgb = tensor[0].permute(1, 2, 0).mul(255).round().byte().numpy()
    from PIL import Image
    Image.fromarray(rgb).save(output)
    metadata = dict(ultralytics=ultralytics.__version__, decoded_size=[bgr.shape[1], bgr.shape[0]],
                    tensor_shape=list(tensor.shape), tensor_dtype=str(tensor.dtype),
                    tensor_rgb_range=[float(tensor.min()), float(tensor.max())],
                    tensor_sha256=hashlib.sha256(tensor.numpy().tobytes()).hexdigest(),
                    jpeg_sha256=hashlib.sha256(Path(source).read_bytes()).hexdigest(),
                    predictor_source_sha256=hashlib.sha256(Path(__import__('inspect').getfile(BasePredictor)).read_bytes()).hexdigest())
    Path(output).with_suffix('.json').write_text(json.dumps(metadata, indent=2))
    return metadata


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('jpeg', type=Path)
    parser.add_argument('png', type=Path)
    args = parser.parse_args()
    print(json.dumps(render(args.jpeg, args.png)))
