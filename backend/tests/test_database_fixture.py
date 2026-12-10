import pytest
from sqlalchemy import text


@pytest.mark.asyncio
async def test_database_fixture_executes_select(db_session) -> None:
    result = await db_session.execute(text("SELECT 1"))
    assert result.scalar_one() == 1
