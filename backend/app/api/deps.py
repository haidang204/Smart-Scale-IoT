import secrets
from typing import Annotated

from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.config import get_settings
from app.core.security import decode_access_token
from app.models.admin import Admin


DbSession = Annotated[Session, Depends(get_db)]
bearer = HTTPBearer(auto_error=False)


def require_admin(db: DbSession, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> Admin:
    error = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or missing access token", headers={"WWW-Authenticate": "Bearer"})
    if credentials is None:
        raise error
    try:
        admin_id = decode_access_token(credentials.credentials)
    except ValueError:
        raise error from None
    admin = db.get(Admin, admin_id)
    if admin is None:
        raise error
    return admin


CurrentAdmin = Annotated[Admin, Depends(require_admin)]


def require_device_key(x_device_key: Annotated[str | None, Header(alias="X-Device-Key")] = None) -> None:
    if not secrets.compare_digest(x_device_key or "", get_settings().device_api_key):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or missing device key")
