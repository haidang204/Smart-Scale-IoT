"""Camera remains configured across cycles and closes on shutdown."""

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.mark.parametrize('roi_mode', ['polygon_letterbox', 'polygon_crop'])
@pytest.mark.parametrize("sensor_size,crop_max,output_size,error", [
    ((1640, 1232), (0, 0, 3280, 2464), (640, 480), None),
    ((640, 480), (0, 0, 3280, 2464), (640, 480), "sensor mode"),
    ((1640, 1232), (1000, 752, 1280, 960), (640, 480), "field of view"),
    ((1640, 1232), (0, 0, 3280, 2464), (640, 400), "output size"),
])
def test_camera_starts_once_and_captures_twice(tmp_path, sensor_size, crop_max, output_size, error, roi_mode):
    cameras = []

    class FakePicamera2:
        def __init__(self):
            self.starts = 0
            self.closes = 0
            cameras.append(self)

        camera_properties = {"PixelArraySize": (3280, 2464)}
        camera_controls = {"ScalerCrop": (
            (0, 0, 128, 128), crop_max, (0, 2, 3280, 2460))}

        def create_preview_configuration(self, **kwargs):
            assert kwargs["sensor"] == {"output_size": (1640, 1232), "bit_depth": 10}
            assert kwargs["main"] == {
                "size": (640, 480), "format": "BGR888", "preserve_ar": True}
            assert kwargs["buffer_count"] == 4
            assert kwargs["controls"] == {"FrameRate": 30}
            assert kwargs["raw"] is None
            return kwargs

        def configure(self, configuration):
            self.configuration = configuration
            self.configuration["sensor"]["output_size"] = sensor_size
            self.configuration["main"]["size"] = output_size

        def camera_configuration(self):
            return self.configuration

        def set_controls(self, controls):
            assert controls == {"ScalerCrop": (0, 0, 3280, 2464)}

        def start(self):
            self.starts += 1

        def capture_request(self):
            from PIL import Image

            class Request:
                def make_image(self, stream):
                    assert stream == "main"
                    return Image.new("RGB", (640, 480), (255, 0, 0))

                def save(self, stream, path):
                    assert stream == "main"
                    Path(path).write_bytes(b"\xff\xd8\xffframe\xff\xd9")

                def release(self):
                    pass

            return Request()

        def close(self):
            self.closes += 1

    camera_module = types.ModuleType("picamera2")
    camera_module.Picamera2 = FakePicamera2
    source = Path(__file__).resolve().parents[1] / "camera_service.py"
    with patch.dict(sys.modules, {"picamera2": camera_module}):
        spec = importlib.util.spec_from_file_location("camera_service_test", source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    with patch.object(module, "IMAGE_DIR", tmp_path):
        from PIL import Image, ImageChops
        from roi import apply_roi, save_config
        roi_path = tmp_path / "roi.json"
        roi_config = {"version": 1, "mode": roi_mode, "frame_size": [640,480],
                      "points": [[.2, .2], [.8, .2], [.9, .8], [.1, .8]]}
        save_config(roi_config, roi_path)
        camera = module.CameraService(roi_path=roi_path)
        if error:
            with pytest.raises(RuntimeError, match=error):
                camera.start()
            assert cameras[0].closes == 1
            assert cameras[0].starts == 0
            assert camera._camera is None
            return
        camera.start()
        first = camera.capture_image(100)
        second = camera.capture_image(200)
        assert first != second
        assert first.is_file() and second.is_file()
        path, rgb = camera.capture_frame(300)
        expected = apply_roi(Image.new("RGB", (640, 480), (255, 0, 0)), roi_config)
        assert ImageChops.difference(rgb, expected).getbbox() is None
        with Image.open(path) as jpeg:
            assert jpeg.size == rgb.size and jpeg.mode == "RGB"
            # JPEG is lossy but channel ordering and geometry must agree.
            assert jpeg.getpixel((320, 240))[0] > 240
            assert jpeg.getpixel((320, 240))[2] < 15
        full = camera.capture_full_frame()
        assert full.getpixel((0, 0)) == (255, 0, 0)
        assert len(cameras) == cameras[0].starts == 1
        assert cameras[0].closes == 0
        camera.close()
        assert cameras[0].closes == 1
