"""Check that NCNN class names stay compatible with Device API labels."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import ai_worker


class TensorValue:
    def __init__(self, value):
        self.value = value

    def item(self):
        return self.value


class Scores:
    def __init__(self, values):
        self.values = values

    def __getitem__(self, index):
        return TensorValue(self.values[index])

    def argmax(self):
        return TensorValue(max(range(len(self.values)), key=self.values.__getitem__))


class Boxes:
    def __init__(self):
        self.conf = Scores([0.9, 0.8])
        self.cls = Scores([0, 1])
        self.xyxy = [SimpleNamespace(tolist=lambda: [0, 0, 10, 10]),
                     SimpleNamespace(tolist=lambda: [20, 0, 30, 10])]

    def __len__(self):
        return 2


def test_worker_uses_model_names_and_backend_label_format():
    result = SimpleNamespace(
        names={0: "Green_Orange", 1: "Bitter Gourd"},
        speed={"inference": 12.5},
        boxes=Boxes(),
    )
    model = SimpleNamespace(predict=lambda **_kwargs: [result])
    with patch.object(Path, "is_file", return_value=True):
        prediction = ai_worker.predict(model, "image.jpg")
    assert prediction["class_name"] == prediction["label"] == "green_orange"
    assert [d["label"] for d in prediction["detections"]] == [
        "green_orange", "bitter_gourd",
    ]
    assert prediction["detections"][1]["bbox"] == [20, 0, 30, 10]
