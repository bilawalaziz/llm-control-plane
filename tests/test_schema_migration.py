"""Does an upgraded database end up shaped like a fresh one?

``metadata.create_all`` builds a table once and never touches it again, so
``Database._add_missing_columns`` exists to add columns a later build declares.
It is the only thing standing between a new column and every insert failing on
a database that already has rows.

**Nothing here can be caught by the rest of the suite**, and that is the point of
the file. Every other test builds a fresh database, and a fresh database has
never been through the migration path — so the two schemas can differ in any way
at all and the suite stays green. Both tables are therefore built here, side by
side, and compared column for column.

These tests own the tables they create: `_fresh` and `_migrated` are
purpose-built scratch tables, never `decision_log`.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import Boolean, Column, Integer, MetaData, String, Table, text
from sqlalchemy.ext.asyncio import create_async_engine

from llm_control_plane.db import Database

from .conftest import TEST_DATABASE_URL

pytestmark = pytest.mark.asyncio


def _probe_table(name: str, metadata: MetaData, *, with_late_columns: bool) -> Table:
    """The shape a build declares. ``decision_log`` in miniature.

    Declared exactly the way ``decision_log`` declares its own: ``nullable=False``
    with a **Python-side** default and no ``server_default``, which is what
    ``attempts``, ``tokens_in``, ``usd_cost`` and ``cache_hit`` all look like. So
    a fresh table gets ``NOT NULL`` and *no* database default, and a migrated one
    has to arrive at the same place -- which needs a default for long enough to
    fill the rows that are already there, and not a moment longer.
    """
    columns = [
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("trace_id", String(64), nullable=False),
    ]
    if with_late_columns:
        columns += [
            Column("attempts", Integer, nullable=False, default=1),
            Column("cache_hit", Boolean, nullable=False, default=False),
            Column("note", String(32), nullable=True),
        ]
    return Table(name, metadata, *columns)


async def _describe(conn, table: str) -> dict[str, tuple]:
    """``{column: (is_nullable, default)}``, with the table's own name masked.

    A ``serial`` primary key's default names the sequence, which names the table,
    so two tables that are identical in every way that matters still differ
    there. The two probes must have different names to coexist, so the name is
    masked rather than the column skipped -- skipping it would stop the
    comparison seeing a real change to the key.
    """
    result = await conn.execute(
        text(
            "SELECT column_name, is_nullable, column_default "
            "FROM information_schema.columns WHERE table_name = :t"
        ),
        {"t": table},
    )
    return {
        row[0]: (row[1], row[2].replace(table, "<table>") if row[2] else row[2])
        for row in result.fetchall()
    }


@pytest_asyncio.fixture
async def two_databases():
    """Build one table the fresh way and one the migrated way, then compare.

    Returns ``(describe_fresh, describe_migrated)``.
    """
    suffix = uuid.uuid4().hex[:8]
    fresh_name, migrated_name = f"probe_fresh_{suffix}", f"probe_migrated_{suffix}"
    engine = create_async_engine(TEST_DATABASE_URL)
    try:
        # The fresh path: one build, one create_all, every column present.
        fresh_meta = MetaData()
        _probe_table(fresh_name, fresh_meta, with_late_columns=True)

        # The migrated path: an older build created the table, so it is missing
        # the columns a later build declares, and it already has rows.
        old_meta = MetaData()
        _probe_table(migrated_name, old_meta, with_late_columns=False)
        new_meta = MetaData()
        migrated = _probe_table(migrated_name, new_meta, with_late_columns=True)

        async with engine.begin() as conn:
            await conn.run_sync(fresh_meta.create_all)
            await conn.run_sync(old_meta.create_all)
            await conn.execute(
                text(f"INSERT INTO {migrated_name} (trace_id) VALUES ('pre-existing')")
            )
            await Database._add_missing_columns(conn, [migrated])

            yield (
                await _describe(conn, fresh_name),
                await _describe(conn, migrated_name),
                migrated_name,
                conn,
            )
    finally:
        # Only the scratch tables this fixture created.
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP TABLE IF EXISTS {fresh_name}"))
            await conn.execute(text(f"DROP TABLE IF EXISTS {migrated_name}"))
        await engine.dispose()


async def test_a_migrated_table_has_every_column_a_fresh_one_has(two_databases):
    """The gap this method was written to close, pinned for the first time."""
    fresh, migrated, _, _ = two_databases
    assert set(fresh) == set(migrated), (
        f"missing after migration: {sorted(set(fresh) - set(migrated))}"
    )


async def test_a_migrated_table_is_shaped_like_a_fresh_one(two_databases):
    """Same columns is not the same schema.

    A bare ``ADD COLUMN x INTEGER`` produces a *nullable* column with no default
    where the fresh build has ``NOT NULL DEFAULT 1``. Both accept today's inserts,
    because the writer supplies every value from Python, so the difference is
    silent until a column arrives whose non-nullness is doing real work — and
    then it is enforced on new deployments and not on the old ones that have the
    data.
    """
    fresh, migrated, _, _ = two_databases
    differences = {
        name: (spec, migrated[name]) for name, spec in fresh.items() if migrated.get(name) != spec
    }
    assert not differences, (
        "a migrated database is shaped differently from a fresh one "
        f"(column: fresh vs migrated): {differences}"
    )


async def test_the_rows_that_were_already_there_are_backfilled(two_databases):
    """A NOT NULL column cannot be added to a populated table without a default.

    Postgres 11+ applies the default to existing rows in the same statement and
    without a table rewrite, so the row inserted before the migration has to come
    out holding the declared default rather than NULL.
    """
    _, _, table, conn = two_databases
    result = await conn.execute(
        text(f"SELECT attempts, cache_hit FROM {table} WHERE trace_id = 'pre-existing'")
    )
    assert result.fetchone() == (1, False)


async def test_running_it_twice_changes_nothing(two_databases):
    """Several workers start at once, and a restart is not a migration."""
    fresh, migrated, table, conn = two_databases
    new_meta = MetaData()
    again = _probe_table(table, new_meta, with_late_columns=True)
    await Database._add_missing_columns(conn, [again])
    assert await _describe(conn, table) == migrated
