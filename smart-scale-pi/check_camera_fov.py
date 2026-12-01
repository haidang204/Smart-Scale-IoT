"""Hardware-only check; run with the main Smart Scale app stopped.

Example: timeout 120s .venv/bin/python check_camera_fov.py --count 100 --interval 0.5
This does not open UART, start AI, or send anything to the backend.
"""

import argparse
from datetime import datetime
import json
import logging
from pathlib import Path
import time

from PIL import Image, ImageChops, ImageStat

import camera_service
from roi import apply_roi


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=30)
    parser.add_argument("--interval", type=float, default=0.2)
    args = parser.parse_args()
    if args.count < 2 or args.interval < 0:
        parser.error("count must be >= 2 and interval must be >= 0")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    output = Path(__file__).resolve().parent / "images" / (
        "camera_check_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    camera_service.IMAGE_DIR = output
    service = camera_service.CameraService()
    results = []
    started = time.monotonic()
    try:
        service.start()
        camera = service._camera  # Diagnostic access only; production API is unchanged.
        configuration = camera.camera_configuration()
        print("ACTUAL CONFIG:", configuration, flush=True)
        full = tuple(camera.camera_controls["ScalerCrop"][1])
        assert full == (0, 0, 3280, 2464), full
        time.sleep(1)  # Let automatic exposure settle before the first JPEG.
        previous_timestamp = None
        paths = set()
        roi_size = apply_roi(Image.new('RGB', (640,480)), service._roi).size
        for index in range(args.count):
            metadata = camera.capture_metadata()
            crop = tuple(metadata["ScalerCrop"])
            x, y, width, height = crop
            # Allow only the tiny centred trim needed to preserve 4:3.
            assert 3272 <= width <= 3280 and 2456 <= height <= 2464, crop
            assert abs(2 * x + width - 3280) <= 4, crop
            assert abs(2 * y + height - 2464) <= 4, crop
            timestamp = metadata["SensorTimestamp"]
            assert previous_timestamp is None or timestamp > previous_timestamp
            previous_timestamp = timestamp
            capture_started = time.monotonic()
            path, rgb = service.capture_frame(100 + index)
            elapsed = time.monotonic() - capture_started
            assert rgb.mode == "RGB" and rgb.size == roi_size
            with Image.open(path) as jpeg:
                jpeg.load()
                assert jpeg.format == "JPEG" and jpeg.size == roi_size
                # Lossy JPEG can differ slightly; this detects wrong geometry
                # or channel order relative to the RGB passed to Product Memory.
                jpeg_rgb_mae = sum(ImageStat.Stat(
                    ImageChops.difference(jpeg.convert("RGB"), rgb)).mean) / 3
                assert jpeg_rgb_mae < 10, jpeg_rgb_mae
            assert path not in paths and f"_weight_{100 + index}g.jpg" in path.name
            paths.add(path)
            results.append({"file": str(path), "crop": crop,
                            "sensor_timestamp": timestamp, "capture_seconds": elapsed,
                            "jpeg_rgb_mae": jpeg_rgb_mae})
            print(f"{index + 1}/{args.count}: crop={crop} JPEG/RGB={roi_size} "
                  f"ROI={roi_size} capture={elapsed:.3f}s {path.name}", flush=True)
            time.sleep(args.interval)
        report = {"configuration": configuration, "full_sensor_crop": full,
                  "roi_config": service._roi,
                  "roi_image_size": roi_size,
                  "elapsed_seconds": time.monotonic() - started, "captures": results}
        (output / "report.json").write_text(json.dumps(report, default=str, indent=2) + "\n")
        print(f"PASS: {len(results)} captures; full-FOV sensor, ROI JPEG/RGB parity. "
              f"Report and images: {output}", flush=True)
    finally:
        service.close()


if __name__ == "__main__":
    from camera_session import camera_session
    with camera_session(collector=True):
        main()
