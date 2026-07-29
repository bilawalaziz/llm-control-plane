"""The quota ledger, and why it is a Lua script.

The headline test is ``test_concurrent_reservations_never_exceed_the_limit``,
which fires far more concurrent reservations than the budget allows and asserts
that exactly the affordable number are admitted. Its companion,
``test_naive_read_then_write_would_overshoot``, implements the obvious wrong
version against the same Redis and shows it over-admitting. Without the second
test the first one only proves the code works; with it, it proves the design
decision was necessary.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from llm_control_plane.quota import QuotaLedger, window_for

REDIS_URL = "redis://localhost:6380/0"


@pytest_asyncio.fixture
async def redis():
    client = Redis.from_url(REDIS_URL, decode_responses=True)
    await client.ping()
    try:
        yield client
    finally:
        await client.aclose()


@pytest_asyncio.fixture
async def ledger(redis):
    return QuotaLedger(redis, key_prefix=f"lcp:test:{uuid.uuid4().hex}")


@pytest.mark.asyncio
async def test_reserve_admits_until_the_limit_then_refuses(ledger):
    tenant = "t1"
    for _ in range(4):
        decision = await ledger.reserve(tenant, limit_usd=1.0, amount_usd=0.25)
        assert decision.allowed
    decision = await ledger.reserve(tenant, limit_usd=1.0, amount_usd=0.25)
    assert not decision.allowed
    assert decision.used_usd == pytest.approx(1.0)
    assert decision.remaining_usd == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_a_refused_reservation_does_not_consume_budget(ledger):
    tenant = "t2"
    assert (await ledger.reserve(tenant, 1.0, 0.9)).allowed
    assert not (await ledger.reserve(tenant, 1.0, 0.5)).allowed
    # The refused 0.5 must not have been debited on the way past.
    assert await ledger.peek(tenant) == pytest.approx(0.9)
    assert (await ledger.reserve(tenant, 1.0, 0.1)).allowed


@pytest.mark.asyncio
async def test_concurrent_reservations_never_exceed_the_limit(ledger):
    """50 workers race for a budget that affords 10. Exactly 10 must win."""
    tenant = "race"
    limit, amount = 1.0, 0.1

    results = await asyncio.gather(
        *(ledger.reserve(tenant, limit, amount) for _ in range(50))
    )
    admitted = sum(1 for r in results if r.allowed)

    assert admitted == 10, f"admitted {admitted} requests against a budget for 10"
    assert await ledger.peek(tenant) == pytest.approx(limit)


@pytest.mark.asyncio
async def test_naive_read_then_write_would_overshoot(redis):
    """The bug the Lua script exists to prevent, demonstrated against real Redis.

    This is what check-then-debit looks like when the two halves are separate
    round trips. It is not a test of our code -- it is the control group.
    """
    key = f"lcp:test:naive:{uuid.uuid4().hex}"
    limit, amount = 1.0, 0.1

    async def naive_reserve() -> bool:
        current = float(await redis.get(key) or 0.0)
        await asyncio.sleep(0)  # yield: another worker interleaves right here
        if current + amount > limit:
            return False
        await redis.incrbyfloat(key, amount)
        return True

    admitted = sum(await asyncio.gather(*(naive_reserve() for _ in range(50))))
    used = float(await redis.get(key) or 0.0)
    await redis.delete(key)

    assert admitted > 10, (
        "the naive version was expected to over-admit; if this fails the test "
        "no longer demonstrates anything and the race window has moved"
    )
    assert used > limit


@pytest.mark.asyncio
async def test_settlement_refunds_the_difference(ledger):
    tenant = "settle"
    decision = await ledger.reserve(tenant, 10.0, 0.5)
    assert decision.allowed
    # The request actually cost 0.02, so 0.48 comes back.
    await ledger.settle(tenant, 0.02 - 0.5)
    assert await ledger.peek(tenant) == pytest.approx(0.02)


@pytest.mark.asyncio
async def test_settlement_clamps_at_zero(ledger):
    """Bookkeeping drift must not become free budget."""
    tenant = "drift"
    await ledger.reserve(tenant, 10.0, 0.1)
    await ledger.settle(tenant, -5.0)
    assert await ledger.peek(tenant) == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_counter_is_scoped_per_tenant_and_per_window(ledger):
    await ledger.reserve("tenant-a", 1.0, 0.6)
    await ledger.reserve("tenant-b", 1.0, 0.6)
    assert await ledger.peek("tenant-a") == pytest.approx(0.6)
    assert await ledger.peek("tenant-b") == pytest.approx(0.6)

    window, resets_at = window_for()
    assert ledger.key("tenant-a", window).endswith(f"tenant-a:{window}")
    assert resets_at.day == 1, "the window must reset on a month boundary"


@pytest.mark.asyncio
async def test_key_carries_a_ttl_so_old_windows_expire(ledger, redis):
    await ledger.reserve("ttl-tenant", 1.0, 0.1)
    window, _ = window_for()
    ttl = await redis.ttl(ledger.key("ttl-tenant", window))
    assert ttl > 0, "quota keys must expire or Redis grows without bound"
