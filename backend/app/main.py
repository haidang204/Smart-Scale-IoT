import re
import hashlib
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from app.api import auth, catalog, dashboard, device, orders, products, transactions
from app.core.config import get_settings
from app.services import product_images
from app.api import payments
from app.api import admin_reports


app = FastAPI(title="Smart Scale API", version="0.1.0")
# Capability is bound to source loaded by this process.
_gate_source = Path(__file__).parent / "services" / "transactions.py"
app.info_legacy_write_gate = {
    "version": "legacy-write-disabled/1",
    "source_sha256": hashlib.sha256(_gate_source.read_bytes()).hexdigest(),
}
_original_openapi = app.openapi

def release_openapi():
    schema = _original_openapi()
    schema["info"]["x-legacy-write-gate"] = app.info_legacy_write_gate
    return schema

app.openapi = release_openapi
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-Device-Key", "If-None-Match", "Last-Event-ID"],
    expose_headers=["ETag", "X-Catalog-Revision"],
)
app.include_router(auth.router)
app.include_router(products.router)
app.include_router(transactions.router)
app.include_router(dashboard.router)
app.include_router(device.router)
app.include_router(orders.router)
app.include_router(catalog.router)
app.include_router(payments.device_router)
app.include_router(payments.admin_router)
app.include_router(payments.webhook_router)
app.include_router(admin_reports.router)


@app.get("/product-images/{filename}", include_in_schema=False)
def get_product_image(filename: str) -> FileResponse:
    if not re.fullmatch(r"[0-9a-f]{32}\.(?:jpg|jpeg|png|webp)", filename):
        raise HTTPException(status_code=404, detail="Image not found")
    path = product_images.IMAGE_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Image not found")
    return FileResponse(path, media_type=product_images.IMAGE_TYPES[path.suffix], headers={"X-Content-Type-Options": "nosniff"})


@app.get("/health", tags=["health"])
def health() -> dict[str, str]:
    return {"status": "ok"}
