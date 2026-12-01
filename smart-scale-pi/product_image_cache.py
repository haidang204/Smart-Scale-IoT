"""Local cache for catalog images returned by the Device API."""

import json
import logging
import re
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

from product_catalog import normalize_products


CACHE_DIR = Path(__file__).resolve().parent / "product_images" / "cache"
CATALOG_FILE = "catalog.json"
MAX_IMAGE_BYTES = 5 * 1024 * 1024
CODE_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")
EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")


def _image_extension(data):
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    return None


def _valid_image(path):
    try:
        size = path.stat().st_size
        if not 12 <= size <= MAX_IMAGE_BYTES:
            return False
        with path.open("rb") as image:
            header = image.read(12)
        kind = _image_extension(header)
        return kind == path.suffix.lower() or (kind == ".jpg" and path.suffix.lower() == ".jpeg")
    except OSError:
        return False


def cached_image_filename(product_code, cache_dir=CACHE_DIR):
    """Return a safe cached filename, with or without a readable sidecar."""
    if not isinstance(product_code, str) or not CODE_PATTERN.fullmatch(product_code):
        return None
    sidecar = cache_dir / f"{product_code}.json"
    candidates = []
    try:
        metadata = json.loads(sidecar.read_text(encoding="utf-8"))
        filename = metadata.get("filename")
        if filename in {f"{product_code}{ext}" for ext in EXTENSIONS}:
            candidates.append(filename)
    except (OSError, ValueError, AttributeError):
        pass
    candidates.extend(f"{product_code}{ext}" for ext in EXTENSIONS)
    for filename in dict.fromkeys(candidates):
        if _valid_image(cache_dir / filename):
            return filename
    return None


def _atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".image-cache-", delete=False) as output:
        temp_path = Path(output.name)
        try:
            output.write(data)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise
    try:
        temp_path.replace(path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def _full_image_url(base_url, image_url):
    if not isinstance(base_url, str) or not isinstance(image_url, str) or not image_url.strip():
        return None
    base = urlsplit(base_url)
    url = urljoin(base_url.rstrip("/") + "/", image_url.strip())
    target = urlsplit(url)
    if (base.scheme not in {"http", "https"} or not base.netloc
            or target.scheme != base.scheme or target.netloc != base.netloc
            or target.username or target.password
            or not re.fullmatch(r"/product-images/[A-Za-z0-9._-]+", target.path)):
        return None
    return url


def sync_product_images(products, base_url, timeout=4.0, cache_dir=CACHE_DIR):
    """Download only missing or changed-URL images; keep old cache on failure."""
    for product in products:
        code = product.get("product_code")
        source = _full_image_url(base_url, product.get("image_url"))
        if not source or not isinstance(code, str) or not CODE_PATTERN.fullmatch(code):
            continue
        sidecar = cache_dir / f"{code}.json"
        try:
            metadata = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        filename = cached_image_filename(code, cache_dir)
        if metadata.get("source_url") == source and metadata.get("filename") == filename:
            continue
        try:
            request = Request(source, headers={"Accept": "image/jpeg,image/png,image/webp"})
            with urlopen(request, timeout=timeout) as response:
                image = response.read(MAX_IMAGE_BYTES + 1)
            if len(image) > MAX_IMAGE_BYTES:
                raise ValueError("Image exceeds cache limit")
            extension = _image_extension(image)
            if not extension or len(image) < 12:
                raise ValueError("Unsupported image format")
            new_filename = f"{code}{extension}"
            _atomic_write(cache_dir / new_filename, image)
            _atomic_write(sidecar, json.dumps({"source_url": source,
                                               "filename": new_filename}).encode("utf-8"))
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            logging.warning("Product image cache unavailable for %s: %s", code, exc)


def save_cached_catalog(products, cache_dir=CACHE_DIR):
    try:
        _atomic_write(cache_dir / CATALOG_FILE, json.dumps(products, ensure_ascii=False).encode("utf-8"))
    except OSError as exc:
        logging.warning("Cannot save cached product catalog: %s", exc)


def load_cached_catalog(cache_dir=CACHE_DIR):
    try:
        rows = json.loads((cache_dir / CATALOG_FILE).read_text(encoding="utf-8"))
        if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
            return normalize_products(rows)
    except (OSError, ValueError):
        pass
    return []
