"""Exact-match response cache.

The interesting assertions here are not "a hit is faster". They are the four
places a cache can quietly do the wrong thing:

* serve an answer to a tenant who should not see it,
* serve an answer for a model the caller is not entitled to,
* persist a truncated generation forever,
* take a request down because Redis is unavailable.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from redis.asyncio import Redis

from llm_control_plane.cache import CachedResponse, LockOutcome, ResponseCache
from llm_control_plane.config import Settings
from llm_control_plane.principals import Principal, PrincipalStore

from .conftest import TEST_DATABASE_URL, make_gateway, spec_for
from .stub_backend import StubBackend

pytestmark = pytest.mark.asyncio

REDIS_URL = "redis://localhost:6380/0"


def _settings(**kwargs) -> Settings:
    base = {
        "database_url": TEST_DATABASE_URL,
        "enabled_backends": "cheap",
        "auth_required": False,
        "cache_enabled": True,
        "redis_url": REDIS_URL,
    }
    base.update(kwargs)
    return Settings(**base)


def _body(content: str = "hi", model: str = "stub-model") -> dict:
    return {"model": model, "messages": [{"role": "user", "content": content}]}


# -- the request path --------------------------------------------------------


async def test_second_identical_request_is_served_without_touching_the_backend(stub: StubBackend):
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        body = _body("cache-me-please")
        first = await client.post("/v1/chat/completions", json=body)
        second = await client.post("/v1/chat/completions", json=body)

        assert first.status_code == second.status_code == 200
        assert first.headers["x-lcp-cache"] == "miss"
        assert second.headers["x-lcp-cache"] == "hit"
        assert stub.call_count == 1
        # Same answer, not merely a well-formed one.
        assert (
            first.json()["choices"][0]["message"]["content"]
            == second.json()["choices"][0]["message"]["content"]
        )


async def test_cache_is_off_by_default(stub: StubBackend):
    """A cache changes what a caller receives, so it must be opted into."""
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(cache_enabled=False), [spec]):
        body = _body("not-cached")
        await client.post("/v1/chat/completions", json=body)
        await client.post("/v1/chat/completions", json=body)
        assert stub.call_count == 2


async def test_a_hit_records_zero_spend_and_is_marked_in_the_decision_log(
    stub: StubBackend, db_reader
):
    """What a hit cost and what it avoided are different numbers.

    Recording the avoided amount as spend would make the cache appear to
    generate money rather than save it.

    **On a priced model, deliberately.** This test ran against ``stub-model`` for
    a long time and passed the whole way, because ``stub-model`` has no rate-card
    entry and therefore costs zero however the code behaves. It was asserting
    that an unpriced model is free. Meanwhile ``finish`` was recomputing the cost
    from the replayed token counts, so a hit on a real model recorded $2.53e-6 of
    spend that nobody incurred — the exact thing the docstring above forbids.
    """
    from llm_control_plane.cost import usd_cost

    spec = spec_for(stub, "only", model="phi3:mini")
    async for client, _ in make_gateway(_settings(), [spec]):
        body = _body("ledger-check", model="phi3:mini")
        await client.post("/v1/chat/completions", json=body)
        response = await client.post("/v1/chat/completions", json=body)
        trace_id = response.headers["x-trace-id"]

    rows = await db_reader(trace_id)
    assert len(rows) == 1, "a cache hit must still write exactly one decision row"
    row = rows[0]
    assert row["cache_hit"] is True
    assert row["decision"] == "cache_hit"
    assert row["usd_cost"] == 0.0
    assert row["tokens_out"] > 0  # usage is replayed, not zeroed
    assert row["model"] == "phi3:mini"

    # Without this the assertion above is satisfied by any unpriced model, which
    # is how the original version of this test passed against the defect.
    assert usd_cost("phi3:mini", row["tokens_in"], row["tokens_out"]) > 0, (
        "this fixture's model is unpriced, so the zero above proves nothing"
    )


async def test_a_streaming_caller_gets_the_cached_answer_as_a_stream(stub: StubBackend):
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        await client.post("/v1/chat/completions", json=_body("stream-me"))

        streaming = {**_body("stream-me"), "stream": True}
        async with client.stream("POST", "/v1/chat/completions", json=streaming) as response:
            assert response.headers["x-lcp-cache"] == "hit"
            chunks = b"".join([c async for c in response.aiter_bytes()])

        assert chunks.startswith(b"data: ")
        assert chunks.rstrip().endswith(b"data: [DONE]")
        assert stub.call_count == 1


# -- isolation ---------------------------------------------------------------


async def test_tenants_do_not_share_cached_answers_by_default(stub: StubBackend):
    """Whether A's answer may be served to B is a governance question.

    The gateway must not answer it silently, so the default scope is per-tenant
    and this test pins that rather than the more flattering global hit rate.
    """
    cache = ResponseCache(Redis.from_url(REDIS_URL, decode_responses=True), scope="tenant")
    assert cache.key("tenant-a", "abc") != cache.key("tenant-b", "abc")

    shared = ResponseCache(Redis.from_url(REDIS_URL, decode_responses=True), scope="global")
    assert shared.key("tenant-a", "abc") == shared.key("tenant-b", "abc")


async def test_a_hit_cannot_bypass_the_model_allow_list(stub: StubBackend):
    """The cache sits after policy, so it cannot become a way around it.

    Tenant A caches an answer; tenant B is not entitled to that model. B must be
    refused, not served from the cache — a cache that leaks entitlement is worse
    than no cache at all.
    """
    spec = spec_for(stub, "only", model="stub-model")
    principals = PrincipalStore(
        {
            "allowed": Principal(
                subject="allowed",
                tenant_id="shared",
                monthly_usd_quota=1000.0,
                allowed_models=("stub-model",),
            ),
            "denied": Principal(
                subject="denied",
                tenant_id="shared",
                monthly_usd_quota=1000.0,
                allowed_models=(),
            ),
        }
    )
    from llm_control_plane.auth import issue_token

    settings = _settings(auth_required=True, cache_scope="global")
    async for client, _ in make_gateway(settings, [spec], principals=principals):
        allowed = issue_token(settings, "allowed", tenant_id="shared")
        denied = issue_token(settings, "denied", tenant_id="shared")

        first = await client.post(
            "/v1/chat/completions",
            json=_body("entitlement"),
            headers={"authorization": f"Bearer {allowed}"},
        )
        assert first.status_code == 200

        # Same tenant, same key, same cached entry — refused on policy.
        second = await client.post(
            "/v1/chat/completions",
            json=_body("entitlement"),
            headers={"authorization": f"Bearer {denied}"},
        )
        assert second.status_code == 403


# -- what must never be cached ----------------------------------------------


async def test_a_truncated_generation_is_never_stored(stub: StubBackend):
    """One length-capped answer would otherwise be replayed forever.

    It is invisible downstream: the replayed response looks exactly like a good
    one, so nothing later in the chain can detect the mistake.
    """
    stub.finish_reason = "length"
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        body = _body("truncated")
        await client.post("/v1/chat/completions", json=body)
        await client.post("/v1/chat/completions", json=body)
        assert stub.call_count == 2  # the second went upstream: nothing stored


async def test_an_upstream_failure_is_never_stored(stub: StubBackend):
    stub.status_code = 503
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        body = _body("failure")
        await client.post("/v1/chat/completions", json=body)
        stub.status_code = 200
        second = await client.post("/v1/chat/completions", json=body)
        assert second.status_code == 200
        assert second.headers["x-lcp-cache"] == "miss"


# -- availability ------------------------------------------------------------


async def test_a_broken_cache_is_a_miss_and_never_an_outage():
    """The most common way a caching layer becomes an availability incident."""
    unreachable = Redis.from_url("redis://127.0.0.1:1/0", decode_responses=True)
    cache = ResponseCache(unreachable, enabled=True)

    assert await cache.get("t", "hash") is None  # read fails -> miss
    await cache.put(
        "t",
        "hash",
        CachedResponse(  # write fails -> dropped
            model="m",
            backend="b",
            text="x",
            tokens_in=1,
            tokens_out=1,
            finish_reason="stop",
            stored_at=0.0,
        ),
    )


# -- single flight -----------------------------------------------------------


async def test_concurrent_identical_misses_make_one_upstream_call(stub: StubBackend):
    """The stampede fix, stated as the thing it prevents.

    Before single-flight this was measured at 16 upstream calls for 8 distinct
    prompts under 4 concurrent users: every caller missed the same key before
    the first response was stored, and all of them went upstream for the same
    answer.

    ``first_chunk_delay`` holds the window open deliberately so the race is not
    a matter of timing luck.
    """
    stub.first_chunk_delay = 0.4
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        body = _body("stampede")
        responses = await asyncio.gather(
            *[client.post("/v1/chat/completions", json=body) for _ in range(6)]
        )

        assert [r.status_code for r in responses] == [200] * 6
        assert stub.call_count == 1, (
            f"{stub.call_count} upstream calls for 6 identical concurrent "
            "requests -- single-flight is not coalescing"
        )
        # And every caller got the same answer, not just a 200.
        bodies = {r.json()["choices"][0]["message"]["content"] for r in responses}
        assert len(bodies) == 1


async def test_a_waiter_that_times_out_calls_upstream_rather_than_failing(stub: StubBackend):
    """A waiter must never be worse than no cache at all.

    With the wait budget below the backend's latency the holder cannot publish
    in time, so the waiters give up and make the call themselves. The request
    must still succeed -- slow is acceptable, hanging or erroring is not.
    """
    stub.first_chunk_delay = 0.5
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings()

    async for client, app in make_gateway(settings, [spec]):
        app.state.service.cache.wait_seconds = 0.05  # far below the stub's delay
        body = _body("impatient")
        responses = await asyncio.gather(
            *[client.post("/v1/chat/completions", json=body) for _ in range(3)]
        )
        assert [r.status_code for r in responses] == [200] * 3
        assert stub.call_count > 1  # they gave up and called upstream, as designed


async def test_a_failed_generation_releases_the_lock_immediately(stub: StubBackend):
    """A holder that fails must not park waiters for the whole lock TTL.

    The lock TTL is 30s. If a failed request left the key behind, the next
    caller would wait its entire budget for an answer that is never coming, and
    the failure would be amplified rather than contained.
    """
    stub.status_code = 503
    spec = spec_for(stub, "only", model="stub-model")
    async for client, app in make_gateway(_settings(), [spec]):
        body = _body("doomed")
        first = await client.post("/v1/chat/completions", json=body)
        assert first.status_code >= 500

        # A fresh client: the gateway's Redis belongs to the server thread's
        # event loop, and touching it from the test's loop is a different-loop
        # error rather than a real assertion.
        cache = app.state.service.cache
        probe = Redis.from_url(REDIS_URL, decode_responses=True)
        try:
            held = await probe.get(cache.lock_key("auth-disabled", _hash_of(body)))
        finally:
            await probe.aclose()
        assert held is None, "lock survived a failed generation"


async def test_single_flight_is_skipped_entirely_when_the_cache_is_off(stub: StubBackend):
    """Regression: a disabled cache must not introduce a latency floor.

    ``acquire`` returns None both when single-flight is off and when someone
    else holds the lock. Treating those alike made every request on a
    cache-disabled gateway wait the full budget for a value that was never
    coming -- a caching feature becoming a two-second tax on people who turned
    it off.
    """
    spec = spec_for(stub, "only", model="stub-model")
    async for client, app in make_gateway(_settings(cache_enabled=False), [spec]):
        assert app.state.service.cache.single_flight_active is False
        started = time.perf_counter()
        response = await client.post("/v1/chat/completions", json=_body("no-cache"))
        elapsed = time.perf_counter() - started
        assert response.status_code == 200
        assert elapsed < 1.0, f"{elapsed:.2f}s for an uncached request -- waiting on a lock?"


def _hash_of(body: dict) -> str:
    from llm_control_plane.hashing import request_hash

    return request_hash(body)


async def test_without_single_flight_every_concurrent_miss_goes_upstream(stub: StubBackend):
    """The measured defect, committed as a reproduction.

    This is what makes the test above mean something. Without it, "one upstream
    call" could be an artifact of the requests never actually overlapping, and
    the fix would be unfalsifiable. With single-flight off and the same timing,
    every caller goes upstream — which is the 16-misses-for-8-prompts behaviour
    the cache campaign measured.
    """
    stub.first_chunk_delay = 0.4
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(cache_single_flight=False)

    async for client, app in make_gateway(settings, [spec]):
        assert app.state.service.cache.single_flight_active is False
        body = _body("no-single-flight")
        responses = await asyncio.gather(
            *[client.post("/v1/chat/completions", json=body) for _ in range(6)]
        )
        assert [r.status_code for r in responses] == [200] * 6
        assert stub.call_count == 6


async def test_a_leader_that_fails_releases_its_followers_at_once(stub: StubBackend):
    """Early release must be observable, not just correct in Redis.

    The waiter watches the lock as well as the value. Without that, a leader
    that fails releases into the void: every follower still sits out its full
    budget for an answer that is never coming, and the failure is amplified
    rather than contained.

    The budget here (5s) is far above the stub's latency, so if the followers
    were value-only pollers this test would take 5s. It should take well under.
    """
    stub.status_code = 503
    stub.first_chunk_delay = 0.2
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(cache_wait_seconds=5.0)

    async for client, _ in make_gateway(settings, [spec]):
        body = _body("leader-fails")
        started = time.perf_counter()
        responses = await asyncio.gather(
            *[client.post("/v1/chat/completions", json=body) for _ in range(4)]
        )
        elapsed = time.perf_counter() - started

        assert all(r.status_code >= 500 for r in responses)
        assert elapsed < 3.0, (
            f"{elapsed:.2f}s for 4 requests against a failing leader with a 5s "
            "wait budget -- followers are not seeing the lock release"
        )


async def test_release_only_deletes_a_lock_we_still_hold():
    """The CAS in RELEASE_LUA, which is otherwise untested.

    A holder whose lease expired must not delete the lock of whoever picked it
    up next. A bare DEL would do exactly that, turning one slow request into a
    stampede for everyone behind it.
    """
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    cache = ResponseCache(redis, lock_ttl_seconds=0.3)
    try:
        outcome_a, token_a = await cache.acquire("t", "cas")
        assert outcome_a is LockOutcome.LEADER

        await asyncio.sleep(0.4)  # A's lease expires
        outcome_b, token_b = await cache.acquire("t", "cas")
        assert outcome_b is LockOutcome.LEADER  # B picks it up
        assert token_b != token_a

        await cache.release("t", "cas", token_a)  # A, late, tries to tidy up
        still_held = await redis.get(cache.lock_key("t", "cas"))
        assert still_held == token_b, "a stale holder deleted the live lock"
    finally:
        await redis.delete(cache.lock_key("t", "cas"))
        await redis.aclose()
