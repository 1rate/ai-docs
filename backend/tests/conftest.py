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


# --- Statement-interpreting fake session (docs C1/I11 lesson) -----------------
# Executes the WHERE/ORDER/LIMIT of the real statement against in-memory rows,
# so deleting a filter from production code fails the test — unlike a fake
# that returns a pre-baked result and ignores the query.


class FakeResult:
    def __init__(self, rows=(), one=None):
        self._rows = list(rows)
        self._one = one

    def scalar_one_or_none(self):
        from sqlalchemy.exc import MultipleResultsFound

        if self._one is not None:
            return self._one
        if len(self._rows) > 1:
            raise MultipleResultsFound("multiple rows returned by scalar_one_or_none")
        return self._rows[0] if self._rows else None

    def scalar_one(self):
        from sqlalchemy.exc import MultipleResultsFound, NoResultFound

        if self._one is not None:
            return self._one
        if not self._rows:
            raise NoResultFound("no row returned by scalar_one")
        if len(self._rows) > 1:
            raise MultipleResultsFound("multiple rows returned by scalar_one")
        return self._rows[0]

    def scalars(self):
        return self

    def unique(self):
        return self

    def all(self):
        return list(self._rows)


def _clause_matches(row, clause) -> bool:
    # BooleanClauseList (AND/OR tree): preserve the operator instead of
    # flattening OR into AND (review finding, conftest latent risk).
    clauses = getattr(clause, "clauses", None)
    if clauses is not None:
        op = getattr(clause.operator, "__name__", str(clause.operator))
        results = [_clause_matches(row, sub) for sub in clauses]
        if "or" in op:
            return any(results)
        if "and" in op:
            return all(results)
        raise AssertionError(f"StatementSession: unsupported boolean operator {op!r}")
    left = clause.left
    column = getattr(left, "key", None) or getattr(left, "name", None)
    if column is None:
        raise AssertionError(f"StatementSession: unsupported clause (no column): {clause!r}")
    right = clause.right
    value = getattr(right, "value", right)
    if not hasattr(right, "value"):
        value = str(right).lower() not in ("false", "0")
    actual = getattr(row, column, None)
    op = getattr(clause.operator, "__name__", str(clause.operator))
    if op in ("eq", "=="):
        return actual == value
    if op.endswith("is_"):
        return actual is value
    if op.endswith("ne"):
        return actual != value
    if op in ("in_op", "in"):
        return actual in (value or [])
    if op in ("notin_op", "not_in"):
        return actual not in (value or [])
    if op.endswith("ge"):
        return actual is not None and actual >= value
    if op.endswith("lt"):
        return actual is not None and actual < value
    if op.endswith("le"):
        return actual is not None and actual <= value
    if op.endswith("gt"):
        return actual is not None and actual > value
    raise AssertionError(f"StatementSession: unsupported operator {op!r} in {clause!r}")


def _matches(row, statement) -> bool:
    clause = getattr(statement, "whereclause", None)
    return True if clause is None else _clause_matches(row, clause)


def _bind_value(clause, default):
    if clause is None:
        return default
    return getattr(clause, "value", default)


class StatementSession:
    """AsyncSession fake over dict[entity, rows] that runs the statement's
    filters, ordering and pagination instead of returning a canned result."""

    def __init__(self, rows_by_entity=None):
        self.rows: dict[type, list] = {
            entity: list(rows) for entity, rows in (rows_by_entity or {}).items()
        }
        self.added: list = []
        self.deleted: list = []
        self.commits = 0
        self.rollbacks = 0

    def _entity_rows(self, entity):
        return self.rows.setdefault(entity, [])

    async def execute(self, statement):
        from sqlalchemy import Delete, Update

        descriptions = getattr(statement, "column_descriptions", None)
        if descriptions:
            entity = descriptions[0]["entity"]
        else:
            # Update/Delete: recover the mapped class from the target table
            table = statement.table
            entity = next(
                (
                    cls
                    for cls in list(self.rows)
                    if getattr(cls, "__tablename__", None) == table.name
                ),
                None,
            )
            if entity is None:
                from app.db.base import Base

                entity = next(
                    (m.class_ for m in Base.registry.mappers if m.local_table.name == table.name),
                    None,
                )
        if isinstance(statement, Delete):
            rows = self._entity_rows(entity)
            kept = [r for r in rows if not _matches(r, statement)]
            removed = [r for r in rows if _matches(r, statement)]
            self.rows[entity] = kept
            self.deleted.extend(removed)
            return FakeResult()
        if isinstance(statement, Update):
            values = statement._values  # dict column-name -> bind/value
            for row in self._entity_rows(entity):
                if _matches(row, statement):
                    for column, bound in values.items():
                        key = getattr(column, "key", column)
                        setattr(row, key, getattr(bound, "value", bound))
            return FakeResult()
        if entity is None:
            # count()-style select: recover the single FROM entity so rows of
            # other entities in a mixed session are not counted.
            froms = list(getattr(statement, "_froms", None) or [])
            if len(froms) == 1:
                table_name = getattr(froms[0], "name", None)
                entity = next(
                    (cls for cls in self.rows if getattr(cls, "__tablename__", None) == table_name),
                    None,
                )
        if entity:
            rows = [r for r in self._entity_rows(entity) if _matches(r, statement)]
        else:
            rows = [r for vals in self.rows.values() for r in vals if _matches(r, statement)]
        order_by = getattr(statement, "_order_by_clause", None)
        if order_by is not None:
            elements = list(order_by)
            # Stable multi-pass sort, last key first; NULLS LAST handled by
            # partitioning Nones to the end regardless of direction.
            for element in reversed(elements):
                # ORDER BY User.id arrives as an AnnotatedColumn, wrapped columns
                # (UnaryExpression) expose .element; plain columns are themselves.
                expr = getattr(element, "element", element)
                while hasattr(expr, "element"):
                    expr = expr.element
                column = getattr(expr, "key", None) or getattr(expr, "name", None)
                if column is None:
                    continue
                estr = str(element).lower()
                descending = "desc" in estr
                # PG defaults: ASC -> NULLS LAST, DESC -> NULLS FIRST; honour
                # explicit nullsfirst()/nullslast() modifiers when present.
                if "nulls first" in estr:
                    nulls_first = True
                elif "nulls last" in estr:
                    nulls_first = False
                else:
                    nulls_first = descending
                nones = [r for r in rows if getattr(r, column, None) is None]
                vals = [r for r in rows if getattr(r, column, None) is not None]
                vals.sort(key=lambda r: getattr(r, column), reverse=descending)
                rows = (nones + vals) if nulls_first else (vals + nones)
        if entity is None:  # count() select
            return FakeResult(one=len(rows))
        offset = _bind_value(getattr(statement, "_offset_clause", None), 0)
        limit = _bind_value(getattr(statement, "_limit_clause", None), None)
        rows = rows[offset:] if limit is None else rows[offset : offset + limit]
        expr = statement.column_descriptions[0]["expr"]
        if expr is not entity:  # single-column select, e.g. select(Document.id)
            column = getattr(expr, "key", None) or getattr(expr, "name", None)
            if column is not None:
                return FakeResult(rows=[getattr(r, column) for r in rows])
        return FakeResult(rows=rows)

    def add(self, instance) -> None:
        self.added.append(instance)
        rows = self._entity_rows(type(instance))
        if instance not in rows:
            rows.append(instance)

    async def delete(self, instance) -> None:
        self.deleted.append(instance)
        rows = self._entity_rows(type(instance))
        if instance in rows:
            rows.remove(instance)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def flush(self) -> None:
        return None

    async def refresh(self, _instance) -> None:
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


async def _clear_cache() -> None:
    from app.core.redis import get_redis

    try:
        client = get_redis()
        keys = await client.keys("cache:*")
        if keys:
            await client.delete(*keys)
    except Exception:
        # Tests without a Redis still must run; cache simply stays empty.
        pass


@pytest_asyncio.fixture(autouse=True)
async def _flush_cache_between_tests():
    # A leftover cache key from one test would silently answer requests in
    # another, because app code reads the real Redis configured by REDIS_URL.
    await _clear_cache()
    yield
    await _clear_cache()
