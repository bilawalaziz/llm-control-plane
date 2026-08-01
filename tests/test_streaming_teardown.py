"""What survives when the client hangs up mid-stream.

A streaming response is finalised in the generator's ``finally``, which runs as
the request scope is torn down. When the caller disconnects, that scope is
already cancelled, so **the first ``await`` in the teardown raises immediately**
and everything sequenced after it is skipped. This needs no load to provoke: the
cancellation is pending before the block starts.

The same shape as the cache-store defect that ``schedule_store`` exists to
avoid — and it was measured the same way, by looking at the effect from outside
rather than trusting the code to say what it did. ``release_slot`` was the first
await, so the counter's DECR reached Redis and the slot came back looking
healthy, exactly as ``cache.put``'s SET did. What did not run was ``finish``:
the decision row, the latency observation and the quota settlement.

``finish`` performs no awaits *precisely* so it can survive a teardown, and
``schedule_settlement`` says in its own docstring that a settlement lost to
``CancelledError`` would silently overcharge a tenant. Both protections were
real. Both were placed after a cancellation point, so neither ever applied.
"""

from __future__ import annotations

import asyncio

import pytest
from redis.asyncio import Redis

from llm_control_plane.auth import issue_token
from llm_control_plane.config import Settings
from llm_control_plane.cost import usd_cost
from llm_control_plane.principals import Principal, PrincipalStore

from .conftest import TEST_DATABASE_URL, make_gateway, spec_for
from .stub_backend import StubBackend

pytestmark = pytest.mark.asyncio

REDIS_URL = "redis://localhost:6380/0"
TENANT = "hangup"
# Priced on purpose. `stub-model` has no rate-card entry, so every cost and
# every reservation involving it is zero however the code behaves -- which is
# how a cache-hit cost defect once survived a test written to catch it.
MODEL = "llama3.2:1b"


def _settings() -> Settings:
    return Settings(
        database_url=TEST_DATABASE_URL,
        enabled_backends="cheap",
        auth_required=True,
        redis_url=REDIS_URL,
    )


def _principals() -> PrincipalStore:
    return PrincipalStore(
        {
            "t": Principal(
                subject="t",
                tenant_id=TENANT,
                monthly_usd_quota=1000.0,
                allowed_models=(MODEL,),
                max_in_flight=1,
            )
        }
    )


async def _redis():
    return Redis.from_url(REDIS_URL, decode_responses=True)


async def _peek_slots() -> int:
    """Read the counter on the test's own loop, not the server thread's."""
    redis = await _redis()
    try:
        raw = await redis.get(f"lcp:inflight:{TENANT}")
        return int(raw) if raw else 0
    finally:
        await redis.aclose()


async def _peek_quota() -> float:
    from llm_control_plane.quota import window_for

    window, _ = window_for()
    redis = await _redis()
    try:
        raw = await redis.get(f"lcp:quota:{TENANT}:{window}")
        return float(raw) if raw else 0.0
    finally:
        await redis.aclose()


async def _clear() -> None:
    from llm_control_plane.quota import window_for

    window, _ = window_for()
    redis = await _redis()
    try:
        await redis.delete(f"lcp:inflight:{TENANT}", f"lcp:quota:{TENANT}:{window}")
    finally:
        await redis.aclose()


async def _hang_up_mid_stream(client, headers) -> str:
    """Start a stream, read one chunk, drop the connection. Returns the trace id."""
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        json={
            "model": MODEL,
            "messages": [{"role": "user", "content": "hello"}],
            "stream": True,
        },
        headers=headers,
    ) as response:
        assert response.status_code == 200
        trace_id = response.headers["x-trace-id"]
        async for _ in response.aiter_bytes():
            break  # leaving the context here closes the connection
    return trace_id


def _prepare(stub: StubBackend):
    stub.inter_chunk_delay = 0.2  # long enough to hang up mid-stream
    settings = _settings()
    return settings, spec_for(stub, "only", model=MODEL)


async def test_a_client_that_hangs_up_is_still_recorded(stub: StubBackend, db_reader):
    """The disconnect path is written down, or the outcome is unaccounted for.

    This is the test that fails on the broken code. The generator has a branch
    that exists only to name this outcome -- ``client_disconnect``, status 499,
    distinct from success and from an upstream fault -- and it was unreachable in
    practice, because the row carrying it was enqueued after a cancellation
    point. Verified before the fix: zero rows, not a wrong row.
    """
    await _clear()
    settings, spec = _prepare(stub)

    async for client, _app in make_gateway(settings, [spec], principals=_principals()):
        headers = {"authorization": f"Bearer {issue_token(settings, 't', tenant_id=TENANT)}"}
        trace_id = await _hang_up_mid_stream(client, headers)

        rows = await db_reader(trace_id)
        assert rows, "a disconnected request left no decision row at all"
        assert rows[0]["decision"] == "client_disconnect"
        assert rows[0]["status_code"] == 499
    await _clear()


async def test_a_client_that_hangs_up_does_not_keep_its_reservation(stub: StubBackend, db_reader):
    """Admission reserves a ceiling; the teardown owes the difference back.

    A disconnect generates fewer tokens than admission estimated, so the unspent
    reservation has to be returned or the tenant is billed for output it never
    received -- permanently, since nothing else revisits a closed request. The
    assertion is against the cost recorded for the request rather than against
    zero, because a partial stream really did cost something.
    """
    await _clear()
    settings, spec = _prepare(stub)

    async for client, _app in make_gateway(settings, [spec], principals=_principals()):
        headers = {"authorization": f"Bearer {issue_token(settings, 't', tenant_id=TENANT)}"}
        trace_id = await _hang_up_mid_stream(client, headers)

        rows = await db_reader(trace_id)
        assert rows, "no decision row, so there is nothing to reconcile against"
        row = rows[0]

        # The fixture has to be priced or this test asserts nothing at all.
        reserved = await _peek_quota()
        assert usd_cost(MODEL, 100, 100) > 0, f"{MODEL} is not in the rate card"

        for _ in range(100):
            if abs(await _peek_quota() - float(row["usd_cost"])) < 1e-12:
                break
            await asyncio.sleep(0.05)

        assert abs(await _peek_quota() - float(row["usd_cost"])) < 1e-12, (
            f"quota still holds {reserved} against a request that cost "
            f"{row['usd_cost']}: the reservation was never settled"
        )
    await _clear()


async def test_a_client_that_hangs_up_still_gives_its_slot_back(stub: StubBackend):
    """**This test passes on the broken code, and the reason is the finding.**

    ``release_slot`` was the first await in the teardown, so its DECR was written
    to the socket and applied by Redis before the ``CancelledError`` was
    delivered on resumption. Measured directly rather than assumed: the counter
    reads 1 during the stream and 0 after the disconnect, on both the broken and
    the fixed code. Identical to ``cache.put``'s SET landing while ``index.add``
    never ran -- the write survives, the statement after it does not.

    So this pins a property that currently holds by accident of ordering, and it
    is worth pinning because the accident is fragile: a release that had to open
    a connection first would suspend before sending anything, and then the slot
    would be gone for real. It also guards the fix, which now returns the slot
    from a task that no request-scope cancellation can reach.

    The leak would not self-heal. ``concurrency.py`` carries a TTL, but it is
    refreshed on every acquire -- that saves an idle tenant, not one with enough
    traffic for disconnects to happen.
    """
    await _clear()
    settings, spec = _prepare(stub)

    async for client, _app in make_gateway(settings, [spec], principals=_principals()):
        headers = {"authorization": f"Bearer {issue_token(settings, 't', tenant_id=TENANT)}"}

        for attempt in range(3):
            await _hang_up_mid_stream(client, headers)
            for _ in range(100):
                if await _peek_slots() == 0:
                    break
                await asyncio.sleep(0.05)
            assert await _peek_slots() == 0, f"slot never came back after disconnect {attempt + 1}"

        # A tenant capped at one in-flight request is still able to work, which
        # is what a leak would take away.
        response = await client.post(
            "/v1/chat/completions",
            json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
            headers=headers,
        )
        assert response.status_code == 200
    await _clear()
