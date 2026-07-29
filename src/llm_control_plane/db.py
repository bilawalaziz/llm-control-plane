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

decision_log = Table(
    "decision_log",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("trace_id", String(64), nullable=False),
    Column("ts", DateTime(timezone=True), nullable=False),
    Column("principal", String(128), nullable=False),
    Column("tenant_id", String(128), nullable=False),
    Column("model", String(128), nullable=False),
    Column("backend", String(64), nullable=True),
    Column("tokens_in", Integer, nullable=False, default=0),
    Column("tokens_out", Integer, nullable=False, default=0),
    Column("est_tokens_in", Integer, nullable=True),
    Column("usd_cost", Float, nullable=False, default=0.0),
    Column("est_usd_cost", Float, nullable=True),
    Column("latency_ms", Float, nullable=False, default=0.0),
    Column("ttft_ms", Float, nullable=True),
    Column("cache_hit", Boolean, nullable=False, default=False),
    Column("decision", String(32), nullable=False),
    Column("matched_rule", String(128), nullable=True),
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
    backend: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    est_tokens_in: int | None = None
    usd_cost: float = 0.0
    est_usd_cost: float | None = None
    latency_ms: float = 0.0
    ttft_ms: float | None = None
    cache_hit: bool = False
    decision: str = "pending"
    matched_rule: str | None = None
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
    status_code: int = 0
    request_hash: str = ""
    error: str | None = None
    ts: dt.datetime = field(
        default_factory=lambda: dt.datetime.now(dt.UTC)
    )

    def as_row(self) -> dict:
        row = asdict(self)
        # Request-scoped bookkeeping, not audit data.
        row.pop("held_slot", None)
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
        self._engine = create_async_engine(self._url, pool_size=10, max_overflow=10,
                                           pool_pre_ping=True)
        async with self._engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
        self._session = async_sessionmaker(self._engine, expire_on_commit=False)
        self._worker = asyncio.create_task(self._drain(), name="decision-log-writer")

    async def close(self) -> None:
        if self._worker is not None:
            await self._queue.put(None)
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker
        if self._engine is not None:
            await self._engine.dispose()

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
