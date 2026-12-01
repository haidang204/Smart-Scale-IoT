"""Capture one JPEG from the Pi Camera V2 for a stable weight."""

import math
import logging
from datetime import datetime
from pathlib import Path
import threading

from picamera2 import Picamera2
from roi import CONFIG_PATH, OUTPUT_SIZE, apply_roi, load_config


IMAGE_DIR = Path(__file__).resolve().parent / "images"
SENSOR_SIZE = (1640, 1232)  # IMX219 2x2 binning, full sensor field of view.


class CameraService:
    """Keep the configured camera warm across weighing cycles."""

    def __init__(self, roi_path=CONFIG_PATH):
        self._camera = None
        self._lock = threading.Lock()
        self._roi = load_config(roi_path)

    def start(self):
        with self._lock:
            if self._camera is not None:
                return
            camera = Picamera2()
            try:
                camera.configure(
                    camera.create_preview_configuration(
                        main={"size": OUTPUT_SIZE, "format": "BGR888", "preserve_ar": True},
                        sensor={"output_size": SENSOR_SIZE, "bit_depth": 10},
                        raw=None,
                        buffer_count=4,
                        controls={"FrameRate": 30},
                    )
                )
                configuration = camera.camera_configuration()
                sensor = configuration["sensor"]
                if sensor["output_size"] != SENSOR_SIZE or sensor["bit_depth"] != 10:
                    raise RuntimeError(f"Full-FOV sensor mode was not selected: {sensor}")
                if configuration["main"]["size"] != OUTPUT_SIZE:
                    raise RuntimeError(f"Unexpected camera output size: {configuration['main']}")
                # ScalerCrop uses full-resolution sensor coordinates. The maximum
                # must cover the entire array, not just the 640x480 mode's centre.
                full_crop = (0, 0, *camera.camera_properties["PixelArraySize"])
                crop_limits = camera.camera_controls["ScalerCrop"]
                if tuple(crop_limits[1]) != full_crop:
                    raise RuntimeError(f"Sensor mode crops the field of view: {crop_limits}")
                # Preserve aspect ratio in the ISP: 3280x2464 -> 3280x2460 -> 640x480.
                # No digital zoom or resizing of an already cropped camera image.
                camera.set_controls({"ScalerCrop": full_crop})
                logging.info(
                    "Camera Preview sensor=%s main=%s buffer_count=%s "
                    "ScalerCrop maximum=%s default=%s (aspect ratio preserved)",
                    sensor, configuration["main"], configuration["buffer_count"],
                    crop_limits[1], crop_limits[2],
                )
                camera.start()
            except Exception:
                camera.close()
                raise
            self._camera = camera

    def capture_image(self, weight: float) -> Path:
        return self.capture_frame(weight)[0]

    def capture_full_frame(self):
        """Uncropped RGB main stream for calibration; same stable sensor mode."""
        self.start()
        with self._lock:
            request = self._camera.capture_request()
            try:
                return request.make_image("main").convert("RGB")
            finally:
                request.release()

    def capture_frame(self, weight: float):
        """Crop and resize once for both the saved JPEG and the RGB AI frame."""
        if not math.isfinite(weight) or weight < 0:
            raise ValueError("weight must be a nonnegative finite number")
        self.start()
        IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        image_path = IMAGE_DIR / f"{timestamp}_weight_{weight:g}g.jpg"
        with self._lock:
            try:
                request = self._camera.capture_request()
                try:
                    rgb = request.make_image("main").convert("RGB")
                    rgb = apply_roi(rgb, self._roi)
                    rgb.save(str(image_path), format="JPEG")
                finally:
                    request.release()
            except Exception:
                image_path.unlink(missing_ok=True)
                raise
        return image_path, rgb

    def close(self):
        with self._lock:
            camera, self._camera = self._camera, None
            if camera is not None:
                camera.close()


_default_camera = CameraService()


def capture_image(weight: float) -> Path:
    return _default_camera.capture_image(weight)


def capture_frame(weight: float):
    return _default_camera.capture_frame(weight)


def start_camera():
    _default_camera.start()


def close_camera():
    _default_camera.close()
