"""Restricted ASGI listener for a future tunnel: webhook only, no Admin/API/docs."""
from fastapi import FastAPI

from app.api.payments import webhook_router

app = FastAPI(title="Smart Scale SePay receiver", docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(webhook_router)
