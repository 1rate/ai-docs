import asyncio
import logging
import uuid
from typing import Optional

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.rate_limit import enforce_rate_limit
from app.core.security import decode_access_token
from app.db.session import get_db
from app.models.enums import UserRole
from app.models.user import User
from app.services.token_blacklist import is_access_token_blacklisted

logger = logging.getLogger(__name__)

bearer_scheme = HTTPBearer(auto_error=False)


def _extract_access_token(
    request: Request,
    bearer: Optional[HTTPAuthorizationCredentials],
) -> Optional[str]:
    if bearer and bearer.credentials:
        return bearer.credentials
    return request.cookies.get(settings.access_cookie_name)


async def get_current_user(
    request: Request,
    bearer: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    token = _extract_access_token(request, bearer)
    if not token:
        raise credentials_exception

    try:
        payload = decode_access_token(token)
        subject: Optional[str] = payload.get("sub")
        jti: Optional[str] = payload.get("jti")
        if subject is None or jti is None:
            raise credentials_exception
        user_id = uuid.UUID(subject)
    except (jwt.PyJWTError, ValueError):
        raise credentials_exception from None

    try:
        blacklisted = await asyncio.wait_for(is_access_token_blacklisted(jti), timeout=3)
    except Exception as exc:
        # Fail closed (A9 contract): a dead blacklist store must not let a
        # possibly-revoked token through, and must not surface as a 500.
        logger.warning("Token blacklist check failed: %s", exc)
        raise credentials_exception from None
    if blacklisted:
        raise credentials_exception

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        raise credentials_exception
    return user


async def get_current_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    if current_user.role != UserRole.admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin role required",
        )
    return current_user


async def rate_limit_document_upload(
    admin: User = Depends(get_current_admin),
) -> User:
    await enforce_rate_limit(
        key=f"rate:documents_upload:{admin.id}",
        limit=settings.rate_limit_documents_upload_limit,
        window_seconds=settings.rate_limit_documents_upload_window_seconds,
    )
    return admin


async def rate_limit_chat_messages(
    user: User = Depends(get_current_user),
) -> User:
    await enforce_rate_limit(
        key=f"rate:chat:{user.id}",
        limit=settings.rate_limit_chat_limit,
        window_seconds=settings.rate_limit_chat_window_seconds,
    )
    return user
