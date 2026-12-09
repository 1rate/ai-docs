import os
import uuid
from datetime import datetime, timedelta, timezone

import app.models  # noqa: F401 - register every model on Base.metadata
import pytest
from app.core.security import hash_token
from app.db.base import Base
from app.models.enums import UserRole
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.services.auth_session import (
    REUSE_GRACE_SECONDS,
    issue_tokens,
    rotate_refresh_token,
)
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL not set",
)


@pytest.fixture
async def db():
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS citext"))
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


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


async def test_immediate_reuse_returns_error_but_keeps_replacement(db) -> None:
    user = await _user(db)
    issued = await issue_tokens(db, user)
    rotated, _ = await rotate_refresh_token(db, raw_refresh_token=issued.refresh_token)

    # A second tab or a lost rotate response replays the token inside the
    # grace window: the request fails but the replacement stays usable.
    with pytest.raises(ValueError):
        await rotate_refresh_token(db, raw_refresh_token=issued.refresh_token)

    await rotate_refresh_token(db, raw_refresh_token=rotated.refresh_token)

    await db.execute(delete(User).where(User.id == user.id))
    await db.commit()


async def test_reuse_after_grace_revokes_family(db) -> None:
    user = await _user(db)
    issued = await issue_tokens(db, user)
    rotated, _ = await rotate_refresh_token(db, raw_refresh_token=issued.refresh_token)

    result = await db.execute(
        select(RefreshToken).where(RefreshToken.token_hash == hash_token(issued.refresh_token))
    )
    stale = result.scalar_one()
    stale.revoked_at = datetime.now(timezone.utc) - timedelta(seconds=REUSE_GRACE_SECONDS + 50)
    await db.commit()

    with pytest.raises(ValueError):
        await rotate_refresh_token(db, raw_refresh_token=issued.refresh_token)

    # The fresh token from the compromised family must be dead too.
    with pytest.raises(ValueError):
        await rotate_refresh_token(db, raw_refresh_token=rotated.refresh_token)

    result = await db.execute(select(RefreshToken).where(RefreshToken.user_id == user.id))
    rows = result.scalars().all()
    assert rows
    assert all(row.revoked_at is not None for row in rows)

    await db.execute(delete(User).where(User.id == user.id))
    await db.commit()
