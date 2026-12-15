import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
import pytest
from app.api import deps
from app.core.config import settings
from app.core.security import create_access_token
from app.models.enums import UserRole
from app.models.user import User
from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials

from tests.conftest import StatementSession


def _request(cookie_token: str | None = None) -> Request:
    headers = []
    if cookie_token:
        headers.append((b"cookie", f"access_token={cookie_token}".encode()))
    return Request({"type": "http", "headers": headers, "client": ("10.0.0.5", 1234)})


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


class _Db(StatementSession):
    """Statement-interpreting fake (review finding): the User.id WHERE clause
    is really evaluated against the row, so dropping the filter fails here."""

    def __init__(self, user):
        super().__init__({User: [user]} if user is not None else {})


def _user(**overrides) -> SimpleNamespace:
    base = {"id": uuid.uuid4(), "role": UserRole.user, "is_active": True}
    base.update(overrides)
    return SimpleNamespace(**base)


def _valid_token(user_id) -> str:
    token, _jti, _exp = create_access_token(subject=str(user_id), role="user")
    return token


async def _call(token=None, db_user=None, *, via_cookie=False, bearer_token=None):
    request = _request(token if via_cookie else None)
    bearer = (
        _bearer(bearer_token if bearer_token is not None else (token if not via_cookie else None))
        if (bearer_token is not None or (token and not via_cookie))
        else None
    )
    return await deps.get_current_user(request, bearer=bearer, db=_Db(db_user))


@pytest.mark.asyncio
@pytest.fixture(autouse=True)
def _not_blacklisted(monkeypatch):
    async def check(_jti):
        return False

    monkeypatch.setattr(deps, "is_access_token_blacklisted", check)


async def test_get_current_user_without_token_is_401() -> None:
    with pytest.raises(HTTPException) as exc:
        await _call(token=None)
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_get_current_user_with_garbage_token_is_401() -> None:
    with pytest.raises(HTTPException) as exc:
        await _call(token="not-a-jwt")
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_get_current_user_with_non_uuid_sub_is_401() -> None:
    token, _jti, _exp = create_access_token(subject="not-a-uuid", role="user")
    with pytest.raises(HTTPException) as exc:
        await _call(token=token, db_user=_user())
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_get_current_user_without_jti_is_401() -> None:
    future = datetime.now(timezone.utc) + timedelta(minutes=5)
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "role": "user", "type": "access", "exp": future},
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )
    with pytest.raises(HTTPException) as exc:
        await _call(token=token, db_user=_user())
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_get_current_user_blacklisted_token_is_401(monkeypatch) -> None:
    async def blacklisted(_jti):
        return True

    monkeypatch.setattr(deps, "is_access_token_blacklisted", blacklisted)
    user = _user()
    with pytest.raises(HTTPException) as exc:
        await _call(token=_valid_token(user.id), db_user=user)
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_get_current_user_redis_down_fails_closed_401(monkeypatch) -> None:
    # A9 contract (fixed): dead blacklist store -> 401 fail-closed, never 500,
    # never let a possibly-revoked token through.
    async def redis_down(_jti):
        raise ConnectionError("redis down")

    monkeypatch.setattr(deps, "is_access_token_blacklisted", redis_down)
    user = _user()
    with pytest.raises(HTTPException) as exc:
        await _call(token=_valid_token(user.id), db_user=user)
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_get_current_user_missing_user_is_401() -> None:
    with pytest.raises(HTTPException) as exc:
        await _call(token=_valid_token(uuid.uuid4()), db_user=None)
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_get_current_user_inactive_user_is_401() -> None:
    user = _user(is_active=False)
    with pytest.raises(HTTPException) as exc:
        await _call(token=_valid_token(user.id), db_user=user)
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_get_current_user_accepts_cookie_and_bearer(monkeypatch) -> None:
    async def not_blacklisted(_jti):
        return False

    monkeypatch.setattr(deps, "is_access_token_blacklisted", not_blacklisted)
    user = _user()
    token = _valid_token(user.id)
    assert await _call(token=token, db_user=user, via_cookie=True) is user
    assert await _call(token=token, db_user=user) is user


@pytest.mark.asyncio
async def test_get_current_admin_rejects_non_admin_403_and_allows_admin() -> None:
    with pytest.raises(HTTPException) as exc:
        await deps.get_current_admin(current_user=_user(role=UserRole.user))
    assert exc.value.status_code == 403

    admin = _user(role=UserRole.admin)
    assert await deps.get_current_admin(current_user=admin) is admin


@pytest.mark.asyncio
async def test_get_current_user_expired_token_is_401() -> None:
    user = _user()
    token, _j, _e = create_access_token(
        subject=str(user.id), role="user", expires_delta=timedelta(minutes=-5)
    )
    with pytest.raises(HTTPException) as exc:
        await _call(token=token, db_user=user)
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_get_current_user_refresh_type_token_is_401() -> None:
    user = _user()
    future = datetime.now(timezone.utc) + timedelta(minutes=5)
    token = jwt.encode(
        {
            "sub": str(user.id),
            "role": "user",
            "type": "refresh",
            "jti": str(uuid.uuid4()),
            "exp": future,
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )
    with pytest.raises(HTTPException) as exc:
        await _call(token=token, db_user=user)
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_bearer_takes_precedence_over_cookie() -> None:
    # _extract_access_token prefers Bearer: valid cookie + invalid Bearer -> 401.
    user = _user()
    good = _valid_token(user.id)
    with pytest.raises(HTTPException) as exc:
        await _call(token=good, db_user=user, via_cookie=True, bearer_token="garbage.token.here")
    assert exc.value.status_code == 401
