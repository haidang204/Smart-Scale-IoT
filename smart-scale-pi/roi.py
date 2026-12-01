"""One normalized polygon ROI shared by calibration and production capture."""

import json
import logging
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps, ImageFilter

CONFIG_PATH = Path(__file__).resolve().parent / "roi_config.json"
OUTPUT_SIZE = (640, 480)


def validate_config(data):
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("ROI version must be 1")
    if data.get("mode") not in {"polygon_letterbox", "polygon_crop"}:
        raise ValueError("ROI mode must be polygon_letterbox or polygon_crop")
    size = data.get('frame_size')
    if size is not None and (not isinstance(size, list) or len(size) != 2 or
            any(type(v) is not int or v < 2 for v in size)):
        raise ValueError('frame_size must contain two integer dimensions >= 2')
    if data['mode'] == 'polygon_crop':
        if size is None:
            raise ValueError('polygon_crop requires frame_size; reselect if capture size changes')
        padding = data.get('padding_px', 0)
        if type(padding) is not int or not 0 <= padding <= 32:
            raise ValueError('padding_px must be an integer from 0 to 32')
        color = data.get('mask_color', [255, 255, 255])
        if not isinstance(color, list) or len(color) != 3 or any(type(v) is not int or not 0 <= v <= 255 for v in color):
            raise ValueError('mask_color must be three RGB bytes')
    points = data.get("points")
    if not isinstance(points, list) or len(points) != 4:
        raise ValueError("Select four visible corners clockwise: TL, TR, BR, BL")
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError("Each corner must contain x,y")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or
               not math.isfinite(v) or not 0 <= v <= 1 for v in point):
            raise ValueError("Coordinates must be finite normalized numbers in [0,1]")
    crosses = []
    for i in range(4):
        a, b, c = points[i], points[(i + 1) % 4], points[(i + 2) % 4]
        crosses.append((b[0]-a[0])*(c[1]-b[1]) - (b[1]-a[1])*(c[0]-b[0]))
    area = sum(points[i][0]*points[(i+1)%4][1] -
               points[(i+1)%4][0]*points[i][1] for i in range(4)) / 2
    if min(crosses) <= 1e-6 or area < 0.01:
        raise ValueError("ROI must be a convex clockwise polygon with area >= 1%")
    return data


def load_config(path=CONFIG_PATH):
    try:
        data = validate_config(json.loads(Path(path).read_text(encoding="utf-8")))
        logging.info("Camera ROI loaded: %s", path)
        return data
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        logging.warning("ROI unavailable (%s): %s; using FULL FRAME letterbox", path, exc)
        return None


def save_config(data, path=CONFIG_PATH):
    validate_config(data)
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def pixel_points(config, size):
    w, h = size
    return [(round(x*(w-1)), round(y*(h-1))) for x, y in config["points"]]


def polygon_mask(config, size):
    """Full-frame pixel mask, including only explicitly approved padding."""
    validate_config(config)
    if config['mode'] == 'polygon_crop' and tuple(config['frame_size']) != tuple(size):
        raise ValueError('ROI reference frame size changed; reselect corners before capture')
    mask = Image.new('L', size, 0)
    ImageDraw.Draw(mask).polygon(pixel_points(config, size), fill=255)
    padding = config.get('padding_px', 0) if config['mode'] == 'polygon_crop' else 0
    if padding:
        mask = mask.filter(ImageFilter.MaxFilter(2 * padding + 1))
    return mask


def content_mask(config, output_size):
    """Validity geometry independent of mask RGB, in the captured JPEG coordinates."""
    if config is not None and config['mode'] == 'polygon_crop':
        mask = polygon_mask(config, tuple(config['frame_size']))
        mask = mask.crop(mask.getbbox())
        if mask.size != tuple(output_size):
            raise ValueError('ROI mask and captured image use different geometry')
        return mask
    # Preserve legacy rasterization/letterbox edge semantics exactly.
    transformed = apply_roi(Image.new('RGB', OUTPUT_SIZE, 'black'), config)
    return transformed.getchannel('R').point(lambda value: 255 if value < 128 else 0)


def apply_roi(rgb, config):
    """Mask outside the tray, crop its bounding box, then uniformly letterbox.

    No perspective warp: physical tray aspect ratio is unknown, and a warp of
    the tray plane would distort elevated products. Input and output are RGB.
    """
    rgb = rgb.convert("RGB")
    if config is not None and config['mode'] == 'polygon_crop':
        mask = polygon_mask(config, rgb.size)
        background = Image.new('RGB', rgb.size, tuple(config.get('mask_color', [255, 255, 255])))
        return Image.composite(rgb, background, mask).crop(mask.getbbox())
    if config is not None:
        points = pixel_points(config, rgb.size)
        mask = Image.new("L", rgb.size)
        ImageDraw.Draw(mask).polygon(points, fill=255)
        background = Image.new("RGB", rgb.size, "white")
        rgb = Image.composite(rgb, background, mask)
        xs, ys = zip(*points)
        rgb = rgb.crop((min(xs), min(ys), max(xs)+1, max(ys)+1))
    return ImageOps.pad(rgb, OUTPUT_SIZE, method=Image.Resampling.LANCZOS, color="white")


def overlay(rgb, config):
    result = rgb.copy().convert("RGB")
    draw = ImageDraw.Draw(result)
    if config is None:
        draw.rectangle((1, 1, result.width-2, result.height-2), outline="red", width=3)
        draw.text((10, 10), "FULL FRAME - ROI NOT CONFIGURED", fill="red")
    else:
        points = pixel_points(config, result.size)
        draw.line(points + [points[0]], fill="lime", width=3)
        for i, (x, y) in enumerate(points):
            draw.ellipse((x-4, y-4, x+4, y+4), fill="red")
            draw.text((x+6, y+6), str(i+1), fill="red")
    return result
