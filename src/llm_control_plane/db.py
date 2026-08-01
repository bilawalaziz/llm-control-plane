"""Postgres decision log.

One row per request, always, including rejected ones. A request that was denied
at auth or at quota is exactly the request you most want to be able to explain
three days later, so the log is written on every terminal path and not only on
success.

**Prompt bodies are never stored.** The log keeps a SHA-256 of the canonical
request instead. That hash is enough to answer "was this the same request?"
(it is the cache key) and to correlate a complaint with a row, without turning
the audit table into a store of other people's customer data.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import uuid
from dataclasses import asdict, dataclass, field

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
)
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

log = logging.getLogger(__name__)

metadata = MetaData()


def _literal_default(column) -> str | None:
    """The column's default as SQL, or None if there isn't one that can be.

    Two sources, in order: an explicit ``server_default``, which is already SQL,
    and a Python-side ``default``, which is what every column in this schema
    actually uses. Only a *scalar* Python default can be rendered -- a callable
    one (``default=utcnow``) produces a different value per row and is a fact
    about the writer, not about the table.
    """
    if column.server_default is not None:
        arg = column.server_default.arg
        return str(getattr(arg, "text", arg))
    default = column.default
    if default is None or default.is_callable or not default.is_scalar:
        return None
    value = default.arg
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


decision_log = Table(
    "decision_log",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("trace_id", String(64), nullable=False),
    Column("ts", DateTime(timezone=True), nullable=False),
    Column("principal", String(128), nullable=False),
    Column("tenant_id", String(128), nullable=False),
    # What actually generated the tokens. Set from the backend that answered,
    # not from the request, because every number derived from this row -- cost,
    # quota settlement, per-model percentiles -- is a property of the model that
    # did the work. A request can reach a different model than it named by
    # failing over, by being shed, or by not naming one at all.
    Column("model", String(128), nullable=False),
    # What the caller asked for, or NULL if it asked for nothing and left the
    # choice to the routing policy. Its own column rather than something to be
    # parsed back out of `routing_rule`: that string does carry
    # "explicit-model:phi3:mini", but recovering the name means splitting on a
    # colon the name itself contains.
    Column("requested_model", String(128), nullable=True),
    Column("backend", String(64), nullable=True),
    Column("tokens_in", Integer, nullable=False, default=0),
    Column("tokens_out", Integer, nullable=False, default=0),
    Column("est_tokens_in", Integer, nullable=True),
    Column("usd_cost", Float, nullable=False, default=0.0),
    Column("est_usd_cost", Float, nullable=True),
    Column("latency_ms", Float, nullable=False, default=0.0),
    Column("ttft_ms", Float, nullable=True),
    Column("cache_hit", Boolean, nullable=False, default=False),
    # Which kind of hit, and how close it was. Nullable because a request that
    # missed has neither. These exist because a semantic hit is the only answer
    # this gateway produces that can be *wrong*, and "which requests were served
    # a neighbour's answer, and how similar was it" is the first question anyone
    # will ask when one turns out to be. cache_hit alone cannot answer it.
    Column("cache_kind", String(16), nullable=True),
    Column("similarity", Float, nullable=True),
    Column("decision", String(32), nullable=False),
    # The policy rule that allowed or denied this request. The brief asked for
    # "matched rule" and meant this one: the answer to "why was this permitted".
    Column("matched_rule", String(128), nullable=True),
    # How the router ordered the backends. A different question from the one
    # above and it used to overwrite it, which left the log able to explain the
    # routing and not the authorisation.
    Column("routing_rule", String(128), nullable=True),
    # The model the caller would have been served had the gateway not been under
    # pressure, and why it was not. Null means the request was not shed.
    #
    # A third column rather than more overloading of `model`: after a shed,
    # `model` holds what was actually served, because that is what the cost, the
    # percentiles and the quota all have to be computed from. Without `shed_from`
    # the log would then have no record that a substitution happened at all --
    # the one fact somebody comparing two answers will need.
    Column("shed_from", String(128), nullable=True),
    Column("shed_reason", String(32), nullable=True),
    Column("attempts", Integer, nullable=False, default=1),
    Column("coalesced", Boolean, nullable=False, default=False),
    Column("status_code", Integer, nullable=False, default=0),
    Column("request_hash", String(64), nullable=False),
    Column("error", String(256), nullable=True),
    Index("ix_decision_log_ts", "ts"),
    Index("ix_decision_log_tenant_ts", "tenant_id", "ts"),
    Index("ix_decision_log_trace", "trace_id"),
)


@dataclass
class DecisionRecord:
    """The single row this request will produce. Mutated as the request proceeds."""

    trace_id: str
    principal: str = "anonymous"
    tenant_id: str = "anonymous"
    model: str = ""
    requested_model: str | None = None
    backend: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    est_tokens_in: int | None = None
    usd_cost: float = 0.0
    est_usd_cost: float | None = None
    latency_ms: float = 0.0
    ttft_ms: float | None = None
    cache_hit: bool = False
    cache_kind: str | None = None
    similarity: float | None = None
    decision: str = "pending"
    matched_rule: str | None = None
    routing_rule: str | None = None
    shed_from: str | None = None
    shed_reason: str | None = None
    # How many backends were tried. 1 is the normal case; >1 means failover
    # happened, which is worth being able to query for without reconstructing it
    # from the metrics.
    attempts: int = 1
    # True when this request waited for another caller's in-flight generation
    # instead of making its own. Distinct from cache_hit, which does not say
    # whether the entry already existed or was still being produced.
    coalesced: bool = False
    # Transient: whether this request currently holds an in-flight slot. Not a
    # column -- it exists so the release happens exactly once regardless of which
    # terminal path the request takes.
    held_slot: bool = field(default=False, compare=False, repr=False)
    # Transient: which semantic-index partition this request belongs to. Not a
    # column because it is derived from fields already on the row (model and the
    # generation parameters), and storing a hash of columns next to the columns
    # is a thing to keep in sync for no gain.
    variant: str = field(default="", compare=False, repr=False)
    # Transient: ceilings the policy engine imposed on this request. Not columns
    # because they are properties of the rule that matched, which `matched_rule`
    # already names -- storing the derived values next to the id that produced
    # them is two things to keep in sync.
    policy_max_output_tokens: int | None = field(default=None, compare=False, repr=False)
    policy_max_in_flight: int | None = field(default=None, compare=False, repr=False)
    status_code: int = 0
    request_hash: str = ""
    error: str | None = None
    ts: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.UTC))

    def as_row(self) -> dict:
        row = asdict(self)
        # Request-scoped bookkeeping, not audit data.
        row.pop("held_slot", None)
        row.pop("variant", None)
        row.pop("policy_max_output_tokens", None)
        row.pop("policy_max_in_flight", None)
        # Defensive: an exception message can contain anything, including a
        # fragment of the prompt. Truncate hard and never let it grow the row.
        if row["error"]:
            row["error"] = row["error"][:256]
        return row


class Database:
    """Owns the engine and the one write path into the decision log.

    Rows are handed to a background writer rather than awaited inline, for two
    reasons that were both found the hard way.

    The correctness one: for a streaming response the row is finalised in the
    response generator's ``finally``, which runs *as the request scope is being
    torn down*. An ``await`` there is a cancellation point, and the first
    version of this code lost decision rows to ``CancelledError`` exactly when
    the request had otherwise succeeded. ``enqueue`` performs no awaits at all,
    so there is nothing for cancellation to interrupt.

    The latency one: the decision log is an audit artefact, not part of the
    answer. Making the client wait for a Postgres round trip to learn something
    it already knows is latency spent on nobody's behalf.
    """

    def __init__(self, url: str, queue_size: int = 50_000) -> None:
        self._url = url
        self._engine: AsyncEngine | None = None
        self._session: async_sessionmaker | None = None
        self._queue: asyncio.Queue[DecisionRecord | None] = asyncio.Queue(maxsize=queue_size)
        self._worker: asyncio.Task | None = None

    async def connect(self) -> None:
        self._engine = create_async_engine(
            self._url, pool_size=10, max_overflow=10, pool_pre_ping=True
        )
        async with self._engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            await self._add_missing_columns(conn)
        self._session = async_sessionmaker(self._engine, expire_on_commit=False)
        self._worker = asyncio.create_task(self._drain(), name="decision-log-writer")

    @staticmethod
    async def _add_missing_columns(conn, tables=None) -> None:
        """Add columns this build declares that the live table does not have.

        ``metadata.create_all`` creates a table and then never touches it again,
        so on every existing database a new column simply did not exist and every
        insert failed until somebody ran the ALTER by hand. ``attempts`` cost
        exactly that once already.

        Deliberately the smallest thing that closes the gap and nothing more:

        * **additive only.** It never drops, renames, retypes or reorders. A
          column this build no longer declares is left alone -- an old column is
          harmless, and a migration tool that deletes data because a branch is
          out of date is not.
        * **not a migration tool.** It cannot express a change that is not "there
          is one more column now" -- no renames, no retypes, no data migrations.
          Anything beyond that still needs real tooling, and this is not a reason
          to postpone getting some.

        **The upgraded table has to end up shaped like a fresh one**, and that is
        more than having the same column names. A bare ``ADD COLUMN x INTEGER``
        leaves a *nullable* column with no default where ``create_all`` would have
        written ``NOT NULL``. Both accept today's inserts, because the writer
        supplies every value from Python, so the difference stays silent until a
        column arrives whose non-nullness is doing real work -- and then the
        constraint holds on new deployments and not on the old ones that have all
        the data. Nothing in the suite could see it either: every other test
        builds a fresh database, which has never been through this path.

        A ``NOT NULL`` column cannot be added to a populated table without a
        default, so the declared default is applied as a *server* default for the
        one statement that needs it and then dropped, leaving exactly what
        ``create_all`` produces. Postgres 11+ backfills in that statement and
        without a table rewrite.

        A ``NOT NULL`` column with no usable default is the one case this cannot
        close: there is no value to give the existing rows. It adds the column
        nullable and says so, loudly, rather than failing the startup of a
        gateway whose logging is otherwise fine.

        ``ADD COLUMN IF NOT EXISTS`` makes it safe to run concurrently from
        several workers starting at once.

        ``tables`` exists so this can be tested against a scratch table of the
        test's own, since the drift is invisible on the fresh databases the rest
        of the suite builds.
        """
        from sqlalchemy import text

        for table in metadata.tables.values() if tables is None else tables:
            existing = {
                row[0]
                for row in (
                    await conn.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_name = :table"
                        ),
                        {"table": table.name},
                    )
                ).fetchall()
            }
            for column in table.columns:
                if column.name in existing:
                    continue
                ddl = column.type.compile(conn.dialect)
                backfill = _literal_default(column)
                clauses = [f'ADD COLUMN IF NOT EXISTS "{column.name}" {ddl}']
                if not column.nullable and backfill is None:
                    log.error(
                        "%s is missing column %r, which is declared NOT NULL with no "
                        "default. Adding it nullable: there is no value to give the "
                        "rows already there. A fresh database will constrain this "
                        "column and this one will not.",
                        table.name,
                        column.name,
                    )
                else:
                    if backfill is not None:
                        clauses.append(f"DEFAULT {backfill}")
                    if not column.nullable:
                        clauses.append("NOT NULL")
                    log.warning(
                        "%s is missing column %r; adding it (%s)",
                        table.name,
                        column.name,
                        " ".join(clauses[1:]) or ddl,
                    )
                await conn.execute(text(f"ALTER TABLE {table.name} {' '.join(clauses)}"))
                # `create_all` writes no server default for a Python-side one, so
                # keeping it here would be drift in the other direction.
                if backfill is not None and column.server_default is None:
                    await conn.execute(
                        text(f'ALTER TABLE {table.name} ALTER COLUMN "{column.name}" DROP DEFAULT')
                    )

    async def close(self) -> None:
        if self._worker is not None:
            await self._queue.put(None)
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker
        if self._engine is not None:
            await self._engine.dispose()

    @property
    def engine(self) -> AsyncEngine | None:
        """Read access for the ops aggregations.

        Exposed rather than handing them a session factory: the ops queries are
        read-only aggregates and have no business in the write path's session or
        its transaction, and the connection they take is returned immediately.
        """
        return self._engine

    def enqueue(self, record: DecisionRecord) -> None:
        """Hand a row to the writer. Never blocks, never awaits, never raises."""
        try:
            self._queue.put_nowait(record)
        except asyncio.QueueFull:
            # A full queue means the writer cannot keep up, which in practice
            # means Postgres is unavailable. Dropping is the honest outcome --
            # but it is counted, because a silently lossy audit log is worse
            # than one that admits it lost rows.
            log.error("decision log queue full; dropped row %s", record.trace_id)
            from .metrics import DECISION_LOG_WRITE_FAILURES

            DECISION_LOG_WRITE_FAILURES.inc()

    async def _drain(self) -> None:
        while True:
            record = await self._queue.get()
            if record is None:
                self._queue.task_done()
                return
            await self._write(record)
            self._queue.task_done()

    async def flush(self) -> None:
        """Wait for every queued row to be written. Used by tests and shutdown."""
        await self._queue.join()

    async def _write(self, record: DecisionRecord) -> None:
        if self._session is None:
            log.warning("decision log not connected; dropping row %s", record.trace_id)
            return
        try:
            async with self._session() as session:
                await session.execute(decision_log.insert().values(**record.as_row()))
                await session.commit()
        except Exception:
            log.exception("decision log write failed for trace %s", record.trace_id)
            from .metrics import DECISION_LOG_WRITE_FAILURES

            DECISION_LOG_WRITE_FAILURES.inc()


def new_trace_id() -> str:
    return uuid.uuid4().hex
