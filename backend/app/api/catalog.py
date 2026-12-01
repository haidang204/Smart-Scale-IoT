from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse

from app.api.deps import DbSession, require_device_key
from app.core.config import get_settings
from app.schemas.catalog import CatalogRevision, CatalogSnapshot
from app.services.catalog import catalog_etag, catalog_events, catalog_revision, catalog_snapshot, etag_matches

router = APIRouter(prefix="/device/catalog", tags=["device catalog"], dependencies=[Depends(require_device_key)])


def cache_headers(revision: str, *, credential: str = "X-Device-Key") -> dict[str, str]:
    return {"ETag": catalog_etag(revision), "X-Catalog-Revision": revision,
            "Cache-Control": "private, no-cache, must-revalidate", "Vary": credential}


@router.get("", response_model=CatalogSnapshot, responses={304: {"description": "Catalog unchanged"}, 503: {"description": "Catalog revision unavailable"}})
def get_catalog(db: DbSession, request: Request, response: Response) -> CatalogSnapshot | Response:
    if request.headers.get("if-none-match"):
        revision = catalog_revision(db)
        if etag_matches(request.headers.get("if-none-match"), catalog_etag(revision)):
            return Response(status_code=304, headers=cache_headers(revision))
    snapshot = catalog_snapshot(db)
    response.headers.update(cache_headers(snapshot.revision))
    return snapshot


@router.get("/revision", response_model=CatalogRevision, responses={304: {"description": "Revision unchanged"}})
def get_revision(db: DbSession, request: Request, response: Response) -> CatalogRevision | Response:
    revision = catalog_revision(db)
    headers = cache_headers(revision)
    if etag_matches(request.headers.get("if-none-match"), catalog_etag(revision)):
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return CatalogRevision(revision=revision)


@router.get("/events", response_class=StreamingResponse, responses={200: {"content": {"text/event-stream": {}}}, 503: {"description": "Catalog revision unavailable"}})
def events(db: DbSession, request: Request) -> StreamingResponse:
    # Fail with a normal 503 before sending stream headers when not migrated.
    catalog_revision(db)
    bind = db.get_bind()
    db.rollback()  # No pooled connection held for the stream lifetime.
    settings = get_settings()
    return StreamingResponse(
        catalog_events(bind, request, poll_seconds=settings.catalog_event_poll_seconds,
                       max_seconds=settings.catalog_sse_max_seconds),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
