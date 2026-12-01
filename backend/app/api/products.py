import re
import unicodedata

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from starlette.datastructures import UploadFile

from app.api.deps import CurrentAdmin, DbSession
from app.core.ai_labels import AI_LABELS
from app.core.product_codes import product_code_from_name
from app.models.product import Product
from app.schemas.product import ProductCreate, ProductRead, ProductUpdate
from app.services.product_images import remove_product_image, save_product_image
from app.api.catalog import cache_headers
from app.schemas.catalog import CatalogRevision
from app.services.catalog import catalog_etag, catalog_revision, etag_matches


router = APIRouter(prefix="/products", tags=["products"])

DUPLICATE_PRODUCT_DETAIL = "Sản phẩm với tên/mã tương ứng đã tồn tại."


def normalized_product_name(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


async def product_request_data(request: Request) -> tuple[dict[str, object], UploadFile | None]:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    if content_type == "application/json":
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid JSON") from None
        return data, None
    if content_type != "multipart/form-data":
        raise HTTPException(status_code=415, detail="Use JSON or multipart/form-data")
    form = await request.form()
    image = form.get("image")
    if image is not None and not isinstance(image, UploadFile):
        raise HTTPException(status_code=422, detail="Image must be an uploaded file")
    data: dict[str, object] = {key: value for key, value in form.items() if key != "image"}
    if data.get("ai_label") == "":
        data["ai_label"] = None
    price = data.get("price_per_kg")
    if isinstance(price, str) and re.fullmatch(r"-?\d+", price):
        data["price_per_kg"] = int(price)
    active = data.get("is_active")
    if isinstance(active, str) and active.lower() in {"true", "false"}:
        data["is_active"] = active.lower() == "true"
    return data, image


def validate_payload(model: type[ProductCreate] | type[ProductUpdate], data: dict[str, object]) -> ProductCreate | ProductUpdate:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_context=False)) from None


@router.get("/ai-labels", response_model=list[str])
def list_ai_labels(_admin: CurrentAdmin, response: Response) -> list[str]:
    response.headers["Cache-Control"] = "no-store"
    return list(AI_LABELS)


@router.get("", response_model=list[ProductRead])
def list_products(db: DbSession, _admin: CurrentAdmin) -> list[Product]:
    return list(db.scalars(select(Product).where(Product.is_deleted.is_(False)).order_by(Product.id)))


@router.get("/catalog-revision", response_model=CatalogRevision, responses={304: {"description": "Revision unchanged"}})
def admin_catalog_revision(db: DbSession, _admin: CurrentAdmin, request: Request, response: Response) -> CatalogRevision | Response:
    revision = catalog_revision(db)
    headers = cache_headers(revision, credential="Authorization")
    if etag_matches(request.headers.get("if-none-match"), catalog_etag(revision)):
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return CatalogRevision(revision=revision)


@router.get("/{product_id}", response_model=ProductRead)
def get_product(product_id: int, db: DbSession, _admin: CurrentAdmin) -> Product:
    product = db.get(Product, product_id)
    if product is None or product.is_deleted:
        raise HTTPException(status_code=404, detail="Product not found")
    return product


@router.post("", response_model=ProductRead, status_code=status.HTTP_201_CREATED)
async def create_product(request: Request, db: DbSession, _admin: CurrentAdmin) -> Product:
    data, image = await product_request_data(request)
    body = validate_payload(ProductCreate, data)
    assert isinstance(body, ProductCreate)
    code = product_code_from_name(body.name)
    normalized_name = normalized_product_name(body.name)
    matches = [
        product for product in db.scalars(select(Product))
        if product.code == code or normalized_product_name(product.name) == normalized_name
    ]
    if any(product.is_active and not product.is_deleted for product in matches) or len(matches) > 1:
        raise HTTPException(status_code=409, detail=DUPLICATE_PRODUCT_DETAIL)

    restoring = bool(matches)
    product = matches[0] if restoring else Product(code=code, **body.model_dump())
    old_image_url = product.image_url
    if restoring:
        product.name = body.name
        product.price_per_kg = body.price_per_kg
        product.ai_label = body.ai_label
        product.is_deleted = False
        product.is_active = True
    if image is not None:
        product.image_url = await save_product_image(image)
    if not restoring:
        db.add(product)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if image is not None:
            remove_product_image(product.image_url)
        raise HTTPException(status_code=409, detail=DUPLICATE_PRODUCT_DETAIL) from None
    except Exception:
        db.rollback()
        if image is not None:
            remove_product_image(product.image_url)
        raise
    if image is not None and restoring:
        remove_product_image(old_image_url)
    db.refresh(product)
    return product


@router.patch("/{product_id}", response_model=ProductRead)
async def update_product(product_id: int, request: Request, db: DbSession, _admin: CurrentAdmin) -> Product:
    product = db.get(Product, product_id)
    if product is None or product.is_deleted:
        raise HTTPException(status_code=404, detail="Product not found")
    data, image = await product_request_data(request)
    body = validate_payload(ProductUpdate, data)
    changes = body.model_dump(exclude_unset=True)
    if any(value is None for key, value in changes.items() if key != "ai_label"):
        raise HTTPException(status_code=422, detail="Product fields cannot be null")
    for key, value in changes.items():
        setattr(product, key, value)
    old_image_url = product.image_url
    if image is not None:
        product.image_url = await save_product_image(image)
    try:
        db.commit()
    except Exception:
        db.rollback()
        if image is not None:
            remove_product_image(product.image_url)
        raise
    if image is not None:
        remove_product_image(old_image_url)
    db.refresh(product)
    return product


@router.delete("/{product_id}")
def delete_product(product_id: int, db: DbSession, _admin: CurrentAdmin) -> dict[str, str]:
    product = db.get(Product, product_id)
    if product is None or product.is_deleted:
        raise HTTPException(status_code=404, detail="Product not found")
    product.is_deleted = True
    product.is_active = False
    db.commit()
    return {"message": "Product deleted successfully"}
