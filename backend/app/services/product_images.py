"""Validate and store product images outside the database."""

from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from starlette.datastructures import UploadFile


IMAGE_DIR = Path(__file__).resolve().parents[2] / "uploads" / "products"
IMAGE_URL_PREFIX = "/product-images/"
MAX_IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".png": "image/png", ".webp": "image/webp",
}


def valid_image_bytes(extension: str, data: bytes) -> bool:
    if extension in {".jpg", ".jpeg"}:
        return data.startswith(b"\xff\xd8\xff")
    if extension == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    return extension == ".webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP"


async def save_product_image(image: UploadFile) -> str:
    extension = Path(image.filename or "").suffix.lower()
    if extension not in IMAGE_TYPES:
        raise HTTPException(status_code=422, detail="Ảnh phải có định dạng jpg, jpeg, png hoặc webp.")
    data = await image.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=422, detail="Ảnh phải nhỏ hơn hoặc bằng 5 MB.")
    if not valid_image_bytes(extension, data):
        raise HTTPException(status_code=422, detail="Nội dung ảnh không khớp định dạng file.")
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid4().hex}{extension}"
    with (IMAGE_DIR / filename).open("xb") as stored:
        stored.write(data)
    return IMAGE_URL_PREFIX + filename


def remove_product_image(image_url: str | None) -> None:
    if image_url and image_url.startswith(IMAGE_URL_PREFIX):
        filename = image_url.removeprefix(IMAGE_URL_PREFIX)
        if len(filename) == 32 + len(Path(filename).suffix) and all(char in "0123456789abcdef" for char in filename[:32]) and Path(filename).suffix in IMAGE_TYPES:
            try:
                (IMAGE_DIR / filename).unlink(missing_ok=True)
            except OSError:
                pass
