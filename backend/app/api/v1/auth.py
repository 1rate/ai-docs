import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.cookies import clear_auth_cookies, set_auth_cookies
from app.core.rate_limit import rate_limit_by_ip
from app.core.security import (
    DUMMY_PASSWORD_HASH,
    decode_access_token,
    hash_password,
    verify_password,
)
from app.db.session import get_db
from app.models.enums import UserRole
from app.models.user import User
from app.schemas.auth import LoginRequest, MessageResponse, RegisterRequest, TokenResponse
from app.schemas.user import UserRead
from app.services.auth_session import (
    issue_tokens,
    revoke_refresh_token,
    rotate_refresh_token,
)
from app.services.token_blacklist import blacklist_access_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

_login_limit = rate_limit_by_ip(
    "auth_login",
    limit=settings.rate_limit_login_limit,
    window_seconds=settings.rate_limit_login_window_seconds,
)
_register_limit = rate_limit_by_ip(
    "auth_register",
    limit=settings.rate_limit_register_limit,
    window_seconds=settings.rate_limit_register_window_seconds,
)
_refresh_limit = rate_limit_by_ip(
    "auth_refresh",
    limit=settings.rate_limit_refresh_limit,
    window_seconds=settings.rate_limit_refresh_window_seconds,
)


def _set_session_cookies(response: Response, issued) -> None:
    set_auth_cookies(
        response,
        access_token=issued.access_token,
        refresh_token=issued.refresh_token,
        access_expires_at=issued.access_expires_at,
        refresh_expires_at=issued.refresh_expires_at,
    )


@router.post("/register", response_model=UserRead, status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(_register_limit),
) -> User:
    existing = await db.execute(select(User).where(User.email == body.email.lower()))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered",
        )

    user = User(
        email=body.email.lower(),
        first_name=body.first_name.strip(),
        last_name=body.last_name.strip(),
        hashed_password=await asyncio.to_thread(hash_password, body.password),
        role=UserRole.user,
    )
    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered",
        ) from None
    await db.refresh(user)
    return user


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(_login_limit),
) -> TokenResponse:
    result = await db.execute(select(User).where(User.email == body.email.lower()))
    user = result.scalar_one_or_none()
    password_valid = await asyncio.to_thread(
        verify_password,
        body.password,
        user.hashed_password if user is not None else DUMMY_PASSWORD_HASH,
    )
    if user is None or not password_valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User is inactive",
        )

    user.last_login_at = datetime.now(timezone.utc)
    issued = await issue_tokens(db, user)
    _set_session_cookies(response, issued)
    return TokenResponse(
        access_token=issued.access_token,
        access_expires_at=issued.access_expires_at,
        refresh_expires_at=issued.refresh_expires_at,
    )


@router.post("/login/form", response_model=TokenResponse)
async def login_form(
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
    _: None = Depends(_login_limit),
) -> TokenResponse:
    return await login(
        LoginRequest(email=form_data.username, password=form_data.password),
        response,
        db,
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(_refresh_limit),
) -> "TokenResponse | JSONResponse":
    raw_refresh: Optional[str] = request.cookies.get(settings.refresh_cookie_name)
    if not raw_refresh:
        error_response = JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"detail": "Refresh token missing"},
        )
        clear_auth_cookies(error_response)
        return error_response
    try:
        issued, _user = await rotate_refresh_token(db, raw_refresh_token=raw_refresh)
    except ValueError as exc:
        # Return the response instead of raising: headers set on the injected
        # Response are dropped when an exception propagates to middleware.
        error_response = JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED, content={"detail": str(exc)}
        )
        clear_auth_cookies(error_response)
        return error_response

    _set_session_cookies(response, issued)
    return TokenResponse(
        access_token=issued.access_token,
        access_expires_at=issued.access_expires_at,
        refresh_expires_at=issued.refresh_expires_at,
    )


@router.post("/logout", response_model=MessageResponse)
async def logout(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    access_token = request.cookies.get(settings.access_cookie_name)
    auth_header = request.headers.get("Authorization")
    if not access_token and auth_header and auth_header.lower().startswith("bearer "):
        access_token = auth_header.split(" ", 1)[1].strip()

    if access_token:
        try:
            payload = decode_access_token(access_token)
            jti = payload.get("jti")
            exp = payload.get("exp")
            if jti and exp is not None:
                expires_at = (
                    exp
                    if isinstance(exp, datetime)
                    else datetime.fromtimestamp(int(exp), tz=timezone.utc)
                )
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                await blacklist_access_token(jti=str(jti), expires_at=expires_at)
        except (jwt.PyJWTError, ValueError, TypeError):
            pass
        except Exception as exc:  # Redis must never block logout (#24)
            logger.warning("Failed to blacklist access token: %s", exc)

    raw_refresh = request.cookies.get(settings.refresh_cookie_name)
    if raw_refresh:
        try:
            await revoke_refresh_token(db, raw_refresh)
        except Exception as exc:  # DB must never block logout (#24)
            logger.warning("Failed to revoke refresh token: %s", exc)

    clear_auth_cookies(response)
    return MessageResponse(detail="Logged out")


@router.get("/me", response_model=UserRead)
async def me(current_user: User = Depends(get_current_user)) -> User:
    return current_user
