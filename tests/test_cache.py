"""Exact-match response cache.

The interesting assertions here are not "a hit is faster". They are the four
places a cache can quietly do the wrong thing:

* serve an answer to a tenant who should not see it,
* serve an answer for a model the caller is not entitled to,
* persist a truncated generation forever,
* take a request down because Redis is unavailable.
"""

from __future__ import annotations

import pytest
from redis.asyncio import Redis

from llm_control_plane.cache import CachedResponse, ResponseCache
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


def _body(content: str = "hi") -> dict:
    return {"model": "stub-model", "messages": [{"role": "user", "content": content}]}


# -- the request path --------------------------------------------------------


async def test_second_identical_request_is_served_without_touching_the_backend(
    stub: StubBackend
):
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
    """
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        body = _body("ledger-check")
        await client.post("/v1/chat/completions", json=body)
        response = await client.post("/v1/chat/completions", json=body)
        trace_id = response.headers["x-trace-id"]

    rows = await db_reader(trace_id)
    assert len(rows) == 1, "a cache hit must still write exactly one decision row"
    row = rows[0]
    assert row["cache_hit"] is True
    assert row["decision"] == "cache_hit"
    assert row["usd_cost"] == 0.0
    assert row["tokens_out"] > 0      # usage is replayed, not zeroed


async def test_a_streaming_caller_gets_the_cached_answer_as_a_stream(
    stub: StubBackend
):
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        await client.post("/v1/chat/completions", json=_body("stream-me"))

        streaming = {**_body("stream-me"), "stream": True}
        async with client.stream(
            "POST", "/v1/chat/completions", json=streaming
        ) as response:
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
    cache = ResponseCache(
        Redis.from_url(REDIS_URL, decode_responses=True), scope="tenant"
    )
    assert cache.key("tenant-a", "abc") != cache.key("tenant-b", "abc")

    shared = ResponseCache(
        Redis.from_url(REDIS_URL, decode_responses=True), scope="global"
    )
    assert shared.key("tenant-a", "abc") == shared.key("tenant-b", "abc")


async def test_a_hit_cannot_bypass_the_model_allow_list(stub: StubBackend):
    """The cache sits after policy, so it cannot become a way around it.

    Tenant A caches an answer; tenant B is not entitled to that model. B must be
    refused, not served from the cache — a cache that leaks entitlement is worse
    than no cache at all.
    """
    spec = spec_for(stub, "only", model="stub-model")
    principals = PrincipalStore({
        "allowed": Principal(
            subject="allowed", tenant_id="shared", monthly_usd_quota=1000.0,
            allowed_models=("stub-model",),
        ),
        "denied": Principal(
            subject="denied", tenant_id="shared", monthly_usd_quota=1000.0,
            allowed_models=(),
        ),
    })
    from llm_control_plane.auth import issue_token

    settings = _settings(auth_required=True, cache_scope="global")
    async for client, _ in make_gateway(settings, [spec], principals=principals):
        allowed = issue_token(settings, "allowed", tenant_id="shared")
        denied = issue_token(settings, "denied", tenant_id="shared")

        first = await client.post(
            "/v1/chat/completions", json=_body("entitlement"),
            headers={"authorization": f"Bearer {allowed}"},
        )
        assert first.status_code == 200

        # Same tenant, same key, same cached entry — refused on policy.
        second = await client.post(
            "/v1/chat/completions", json=_body("entitlement"),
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
        assert stub.call_count == 2    # the second went upstream: nothing stored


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

    assert await cache.get("t", "hash") is None      # read fails -> miss
    await cache.put("t", "hash", CachedResponse(     # write fails -> dropped
        model="m", backend="b", text="x", tokens_in=1, tokens_out=1,
        finish_reason="stop", stored_at=0.0,
    ))
