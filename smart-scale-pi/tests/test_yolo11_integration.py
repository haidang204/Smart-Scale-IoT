"""Export contract plus simulated six-class -> official SKU -> local cart tests."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import yaml

import ai_worker
from kiosk_flow import KioskFlow
from product_catalog import normalize_products, products_for_ai_label
from ui_server import UIState


class SingleBox:
    def __init__(self, class_id):
        self.conf = np.array([.91])
        self.cls = np.array([class_id])
        self.xyxy = np.array([[100., 50., 250., 300.]])

    def __len__(self):
        return 1


def test_deployed_export_contract():
    metadata = ai_worker.validate_model_files()
    assert metadata['names'] == {0: 'banana', 1: 'carrot', 2: 'chilli',
                                 3: 'cucumber', 4: 'mango', 5: 'tomato'}
    assert metadata['imgsz'] == [640, 640]
    assert Path(ai_worker.MODEL_PATH).name == 'produce_yolo11n_640_ncnn_model'


@pytest.mark.parametrize('class_id,label', ai_worker.CLASS_NAMES.items())
def test_six_class_adapter_uses_roi_path_and_official_sku_not_class_id(tmp_path, class_id, label):
    image = tmp_path / 'already_cropped_roi.jpg'
    image.write_bytes(b'file-transport-test')
    model_result = SimpleNamespace(names=ai_worker.CLASS_NAMES, speed={'inference': 390.},
                                   boxes=SingleBox(class_id))
    model = SimpleNamespace(predict=Mock(return_value=[model_result]))
    prediction = ai_worker.predict(model, image)
    assert prediction['label'] == prediction['class_name'] == label
    assert prediction['detections'][0]['bbox'] == [100, 50, 250, 300]
    kwargs = model.predict.call_args.kwargs
    assert kwargs['source'] == str(image) and kwargs['imgsz'] == 640
    assert prediction['status'] == 'ACCEPTED'
    # IDs deliberately unrelated to the model's class IDs.
    products = normalize_products([{'id': 900+class_id, 'code': 'sku_'+label,
        'name': label, 'ai_label': label, 'price_per_kg': 32000}])
    assert products_for_ai_label(label, products)[0]['id'] != class_id
    ui, backend = UIState(), Mock()
    flow = KioskFlow(ui, backend, products, save_samples=False)
    cycle = flow.begin(500)
    flow.recognized(cycle, prediction, str(image))
    assert flow.phase == 'PREVIEW' and not ui.get_state()['items']
    flow.recognized(cycle, prediction, str(image))
    assert flow.begin(500) is None
    assert flow.confirm() and not flow.confirm()
    item = ui.get_state()['items'][0]
    assert item['product_id'] == 900+class_id and item['product_code'] == 'sku_'+label
    assert item['total_price'] == 16000 and item['addition_count'] == 1
    backend.create_transaction.assert_not_called()


@pytest.mark.parametrize('label', ['chilli', 'mango'])
def test_missing_mapping_in_old_cache_does_not_invent_sku(label):
    products = normalize_products([{'code': 'capsicum', 'name': 'Capsicum',
                                    'ai_label': 'capsicum', 'price_per_kg': 70000}])
    assert not products_for_ai_label(label, products)
    ui = UIState()
    flow = KioskFlow(ui, None, products, save_samples=False)
    cycle = flow.begin(500)
    flow.recognized(cycle, {'class_name': label, 'confidence': .95,
                            'detections': [{'label': label, 'confidence': .95,
                                            'bbox': [10, 10, 100, 100]}]}, 'roi.jpg')
    assert flow.phase == 'LOW_CONFIDENCE' and flow.candidate is None
    assert not flow.confirm() and not ui.get_state()['items']


@pytest.mark.parametrize('corruption', ['names', 'imgsz', 'missing_bin', 'empty_param'])
def test_bad_export_refused(tmp_path, monkeypatch, corruption):
    metadata = ai_worker.validate_model_files()
    (tmp_path/'model.ncnn.bin').write_bytes(b'bin')
    (tmp_path/'model.ncnn.param').write_text('param')
    if corruption == 'names':
        metadata['names'][0] = 'old_label'
    elif corruption == 'imgsz':
        metadata['imgsz'] = [320, 320]
    elif corruption == 'missing_bin':
        (tmp_path/'model.ncnn.bin').unlink()
    elif corruption == 'empty_param':
        (tmp_path/'model.ncnn.param').write_text('')
    (tmp_path/'metadata.yaml').write_text(yaml.safe_dump(metadata))
    monkeypatch.setattr(ai_worker, 'MODEL_PATH', str(tmp_path))
    with pytest.raises(ValueError):
        ai_worker.validate_model_files()
