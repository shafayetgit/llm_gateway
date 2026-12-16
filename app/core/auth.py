import hmac
from typing import Annotated

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.db import get_session_factory
from app.core.security import hash_api_key
from app.models.api_key import ApiKey

bearer_scheme = HTTPBearer(auto_error=False)
secret_header_scheme = APIKeyHeader(name="X-Secret", auto_error=False)


async def verify_api_key(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Security(bearer_scheme)
    ],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_session_factory)
    ],
) -> ApiKey:
    """Validates incoming client API key using a short-lived DB session.

    Opens and closes the session strictly around the lookup so pooled DB
    connections are never held across slow upstream LLM or streaming calls.
    """
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )

    raw_key = credentials.credentials
    hashed = hash_api_key(raw_key)

    async with session_factory() as db:
        result = await db.execute(
            select(ApiKey).where(ApiKey.key_hash == hashed, ApiKey.is_active == True)
        )
        api_key_obj = result.scalar_one_or_none()

    if not api_key_obj:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or inactive API key",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return api_key_obj


async def verify_admin_secret(
    secret: Annotated[str | None, Security(secret_header_scheme)],
) -> str:
    """Validates secret key for administrative endpoints using constant-time comparison."""
    if not secret or not hmac.compare_digest(secret, settings.secret_key):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing Secret",
        )
    return secret
