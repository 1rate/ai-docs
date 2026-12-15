import os

# Settings default to production; tests run the dev profile.
os.environ.setdefault("APP_ENV", "dev")

import app.models  # noqa: F401  (registers tables on Base.metadata)
import pytest
import pytest_asyncio
from app.db.base import Base
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

# alembic_version must survive: the schema comes from migrations, not from Base.metadata.
TRUNCATE_EXCLUDED_TABLES = {"alembic_version"}


async def truncate_tables(engine) -> None:
    # Built from model metadata, so the list follows model additions/removals; no hardcoded names.
    tables = sorted(
        table.name
        for table in Base.metadata.sorted_tables
        if table.name not in TRUNCATE_EXCLUDED_TABLES
    )
    assert tables, "no ORM tables registered — import app.models first"
    statement = text(
        "TRUNCATE TABLE " + ", ".join(f'"{name}"' for name in tables) + " RESTART IDENTITY CASCADE"
    )
    async with engine.begin() as connection:
        await connection.execute(text("CREATE EXTENSION IF NOT EXISTS citext"))
        await connection.execute(statement)


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    """Session against the test DB, which must already be migrated.

    CI runs `alembic upgrade head` first; the fixture only truncates tables so a
    model change without a matching migration fails instead of hiding behind create_all.
    """
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")

    engine = create_async_engine(TEST_DATABASE_URL)
    await truncate_tables(engine)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            yield session
    finally:
        await truncate_tables(engine)
        await engine.dispose()
