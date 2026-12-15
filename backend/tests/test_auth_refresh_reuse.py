import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.core.security import generate_refresh_token, hash_token
from app.models.enums import UserRole
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.services.auth_session import (
    REUSE_GRACE_SECONDS,
    issue_tokens,
    rotate_refresh_token,
)
from sqlalchemy import select

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL not set",
)


async def _user(db) -> User:
    user = User(
        email=f"reuse-{uuid.uuid4()}@example.com",
        first_name="Ada",
        last_name="Lovelace",
        hashed_password="x",
        role=UserRole.user,
    )
    db.add(user)
    await db.commit()
    return user


async def test_immediate_reuse_returns_error_but_keeps_replacement(db_session) -> None:
    user = await _user(db_session)
    issued = await issue_tokens(db_session, user)
    rotated, _ = await rotate_refresh_token(db_session, raw_refresh_token=issued.refresh_token)

    # A second tab or a lost rotate response replays the token inside the
    # grace window: the request fails but the replacement stays usable.
    with pytest.raises(ValueError):
        await rotate_refresh_token(db_session, raw_refresh_token=issued.refresh_token)

    await rotate_refresh_token(db_session, raw_refresh_token=rotated.refresh_token)


async def test_reuse_after_grace_revokes_family(db_session) -> None:
    user = await _user(db_session)
    issued = await issue_tokens(db_session, user)
    rotated, _ = await rotate_refresh_token(db_session, raw_refresh_token=issued.refresh_token)

    result = await db_session.execute(
        select(RefreshToken).where(RefreshToken.token_hash == hash_token(issued.refresh_token))
    )
    stale = result.scalar_one()
    stale.revoked_at = datetime.now(timezone.utc) - timedelta(seconds=REUSE_GRACE_SECONDS + 50)
    await db_session.commit()

    with pytest.raises(ValueError):
        await rotate_refresh_token(db_session, raw_refresh_token=issued.refresh_token)

    # The fresh token from the compromised family must be dead too.
    with pytest.raises(ValueError):
        await rotate_refresh_token(db_session, raw_refresh_token=rotated.refresh_token)

    result = await db_session.execute(select(RefreshToken).where(RefreshToken.user_id == user.id))
    rows = result.scalars().all()
    assert rows
    assert all(row.revoked_at is not None for row in rows)


async def test_rotate_missing_token_raises(db_session) -> None:
    with pytest.raises(ValueError, match="Invalid refresh token"):
        await rotate_refresh_token(db_session, raw_refresh_token="no-such-token")


async def test_rotate_expired_token_raises(db_session) -> None:
    user = await _user(db_session)
    raw = generate_refresh_token()
    db_session.add(
        RefreshToken(
            id=uuid.uuid4(),
            user_id=user.id,
            token_hash=hash_token(raw),
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        )
    )
    await db_session.commit()

    with pytest.raises(ValueError, match="expired"):
        await rotate_refresh_token(db_session, raw_refresh_token=raw)


async def test_rotate_inactive_user_raises(db_session) -> None:
    user = await _user(db_session)
    issued = await issue_tokens(db_session, user)
    user.is_active = False
    await db_session.commit()

    with pytest.raises(ValueError, match="inactive"):
        await rotate_refresh_token(db_session, raw_refresh_token=issued.refresh_token)


async def test_rotate_revoked_token_raises(db_session) -> None:
    user = await _user(db_session)
    issued = await issue_tokens(db_session, user)
    result = await db_session.execute(
        select(RefreshToken).where(RefreshToken.token_hash == hash_token(issued.refresh_token))
    )
    stored = result.scalar_one()
    stored.revoked_at = datetime.now(timezone.utc)
    await db_session.commit()

    with pytest.raises(ValueError, match="revoked"):
        await rotate_refresh_token(db_session, raw_refresh_token=issued.refresh_token)


async def test_issue_tokens_purges_only_expired_rows(db_session) -> None:
    # A15: expired rows are deleted at issue; revoked-but-unexpired rows stay
    # for reuse detection.
    user = await _user(db_session)
    now = datetime.now(timezone.utc)
    expired_id = uuid.uuid4()
    revoked_id = uuid.uuid4()
    db_session.add_all(
        [
            RefreshToken(
                id=expired_id,
                user_id=user.id,
                token_hash="expired-hash",
                expires_at=now - timedelta(days=1),
            ),
            RefreshToken(
                id=revoked_id,
                user_id=user.id,
                token_hash="revoked-hash",
                expires_at=now + timedelta(days=1),
                revoked_at=now,
            ),
        ]
    )
    await db_session.commit()

    await issue_tokens(db_session, user)

    result = await db_session.execute(
        select(RefreshToken.id).where(RefreshToken.user_id == user.id)
    )
    ids = set(result.scalars().all())
    assert expired_id not in ids
    assert revoked_id in ids
