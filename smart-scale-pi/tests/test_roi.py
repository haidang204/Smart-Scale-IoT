"""Geometry, fallback, and RGB/JPEG parity independent of camera hardware."""
import json

import pytest
from PIL import Image, ImageChops, ImageDraw

from roi import apply_roi, load_config, overlay, save_config, validate_config


def config():
    return {"version": 1, "mode": "polygon_letterbox",
            "points": [[.2, .2], [.8, .2], [.9, .8], [.1, .8]]}


@pytest.mark.parametrize("points", [
    [[0, 0], [1, 1], [1, 0], [0, 1]],  # crossed
    [[0, 0], [0, 0], [1, 1], [0, 1]],  # duplicate
    [[0, 0], [1, 0], [.4, .2], [0, 1]],  # concave
    [[0, 0], [1.01, 0], [1, 1], [0, 1]],
    [[0, 0], [float('nan'), 0], [1, 1], [0, 1]],
    [[0, 0], [True, 0], [1, 1], [0, 1]],
    [[0, 0], [.01, 0], [.01, .01], [0, .01]],
])
def test_reject_invalid_geometry(points):
    data = config()
    data["points"] = points
    with pytest.raises(ValueError):
        validate_config(data)


def test_roundtrip_and_bad_file_fallback(tmp_path):
    path = tmp_path / 'roi.json'
    assert load_config(path) is None
    for text in ('{', '[]', '{"version":2}', '{"version":1,"mode":"bad"}'):
        path.write_text(text)
        assert load_config(path) is None
    save_config(config(), path)
    assert load_config(path) == config()
    assert not path.with_name('roi.json.tmp').exists()
    with pytest.raises(ValueError):
        save_config({}, path)
    assert json.loads(path.read_text()) == config()


def test_polygon_removes_background_preserves_color_and_aspect():
    source = Image.new('RGB', (640, 480), 'blue')
    draw = ImageDraw.Draw(source)
    # An RGB red square inside ROI must remain red and square after letterbox.
    draw.rectangle((280, 200, 319, 239), fill=(255, 0, 0))
    result = apply_roi(source, config())
    assert result.mode == 'RGB' and result.size == (640, 480)
    assert result.getpixel((0, 0)) == (255, 255, 255)
    pixels = result.load()
    red = [(x, y) for y in range(480) for x in range(640)
           if pixels[x, y][0] > 240 and pixels[x, y][1] < 15 and pixels[x, y][2] < 15]
    xs, ys = zip(*red)
    # Thresholded Lanczos edges can differ by two raster pixels.
    assert abs((max(xs)-min(xs)) - (max(ys)-min(ys))) <= 2
    assert source.getpixel((0, 0)) == (0, 0, 255)
    assert ImageChops.difference(overlay(source, config()), source).getbbox()


def test_full_frame_fallback_keeps_all_edges():
    source = Image.new('RGB', (640, 480), (255, 0, 0))
    assert ImageChops.difference(source, apply_roi(source, None)).getbbox() is None
