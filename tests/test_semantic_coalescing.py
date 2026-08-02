"""Coalescing onto a request that is still generating.

**The window the semantic cache structurally cannot cover.** The index holds
prompts that have been *answered*. While a leader is still generating there is
nothing stored, so a paraphrase arriving during it searches an index that cannot
contain the thing it wants, misses, and starts a second generation of the same
answer. Measured before this existed: two concurrent paraphrases, two
generations. On a serialising GPU that is ~1 s wasted, two orders of magnitude
more than the embedding round trip.

The judgement is the semantic cache's, unchanged — same vectors, same threshold,
same tenant and variant scoping — and the answer is marked `semantic` with its
similarity recorded, because it *is* one. All that differs is that the answer did
not exist yet when the decision was made. So the tests that matter are the ones
bounding the wrongness: it must not fire below the threshold, must not cross a
tenant or a model variant, and must be off unless asked for.
"""

from __future__ import annotations

import asyncio

import pytest
from redis.asyncio import Redis

from llm_control_plane.config import Settings

from .conftest import TEST_DATABASE_URL, make_gateway, spec_for
from .stub_backend import StubBackend

pytestmark = pytest.mark.asyncio

REDIS_URL = "redis://localhost:6380/0"

ASKED = "how do I reverse a list in python"
PARAPHRASE = "what is the way to reverse a python list"
UNRELATED = "what is the capital of france"

NEAR_A = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
NEAR_B = [0.98, 0.199, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]  # cosine 0.98 with NEAR_A
FAR = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]  # cosine 0.00


def _teach(stub: StubBackend, **texts: list[float]) -> None:
    """Keyed on what the client actually sends: render_prompt output, lower cased."""
    for text, vector in texts.items():
        stub.vectors[f"user: {text}".lower()] = vector


def _settings(stub: StubBackend, **kwargs) -> Settings:
    base = {
        "database_url": TEST_DATABASE_URL,
        "enabled_backends": "cheap",
        "auth_required": False,
        "cache_enabled": True,
        "semantic_cache_enabled": True,
        "semantic_coalesce_enabled": True,
        "semantic_threshold": 0.95,
        "redis_url": REDIS_URL,
        "embedding_base_url": stub.base_url,
    }
    base.update(kwargs)
    return Settings(**base)


def _body(content: str, **kwargs) -> dict:
    return {
        "model": "stub-model",
        "messages": [{"role": "user", "content": content}],
        **kwargs,
    }


async def _flush() -> None:
    redis = Redis.from_url(REDIS_URL)
    try:
        await redis.flushdb()
    finally:
        await redis.aclose()


async def _leader_then(client, second: dict, *, after: float = 0.2):
    """Start ASKED, let it get properly under way, then send ``second``."""
    leader = asyncio.create_task(client.post("/v1/chat/completions", json=_body(ASKED)))
    await asyncio.sleep(after)
    response = await client.post("/v1/chat/completions", json=second)
    await leader
    return response


async def test_a_paraphrase_waits_for_the_answer_being_generated(stub: StubBackend, db_reader):
    """One generation instead of two, and the second request says what it got.

    Measured through the gateway with this off: two generations, the paraphrase
    marked `miss`. It cannot hit the index because nothing is in it yet.
    """
    await _flush()
    _teach(stub, **{ASKED: NEAR_A, PARAPHRASE: NEAR_B})
    stub.first_chunk_delay = 0.6  # the leader is still working when B lands

    async for client, _ in make_gateway(
        _settings(stub), [spec_for(stub, "only", model="stub-model")]
    ):
        response = await _leader_then(client, _body(PARAPHRASE))

        assert response.status_code == 200
        assert stub.call_count == 1, (
            f"{stub.call_count} generations for one question asked two ways"
        )
        # Marked as what it is. A coalesced answer was generated for a different
        # prompt, which is the same promise a semantic hit makes.
        assert response.headers["x-lcp-cache"] == "semantic"
        assert float(response.headers["x-lcp-cache-similarity"]) == pytest.approx(0.98)

        row = (await db_reader(response.headers["x-trace-id"]))[0]
        assert row["cache_hit"] is True
        assert row["cache_kind"] == "semantic"
        assert row["coalesced"] is True
        assert row["similarity"] == pytest.approx(0.98)


async def test_it_is_off_unless_asked_for(stub: StubBackend):
    """The default keeps the behaviour that was measured and published.

    Same shape as the semantic cache itself and as shedding: a layer that can
    serve an answer other than the one asked for does not switch itself on.
    """
    await _flush()
    _teach(stub, **{ASKED: NEAR_A, PARAPHRASE: NEAR_B})
    stub.first_chunk_delay = 0.6

    async for client, _ in make_gateway(
        _settings(stub, semantic_coalesce_enabled=False),
        [spec_for(stub, "only", model="stub-model")],
    ):
        response = await _leader_then(client, _body(PARAPHRASE))
        assert stub.call_count == 2, "coalescing happened without being enabled"
        assert response.headers["x-lcp-cache"] == "miss"


async def test_a_prompt_below_the_threshold_generates_its_own_answer(stub: StubBackend):
    """The threshold is the whole safety argument; it has to hold here too.

    An in-flight neighbour is not a weaker reason to serve a wrong answer than a
    stored one — it is the same reason, applied to an answer that does not exist
    yet.
    """
    await _flush()
    _teach(stub, **{ASKED: NEAR_A, UNRELATED: FAR})
    stub.first_chunk_delay = 0.6

    async for client, _ in make_gateway(
        _settings(stub), [spec_for(stub, "only", model="stub-model")]
    ):
        response = await _leader_then(client, _body(UNRELATED))
        assert stub.call_count == 2, "an unrelated question was served a neighbour"
        assert response.headers["x-lcp-cache"] == "miss"


async def test_a_different_model_variant_does_not_coalesce(stub: StubBackend):
    """`max_tokens=16` and `max_tokens=512` are different requests.

    The answer being generated is shaped by parameters the prompt does not carry,
    so the in-flight registry is scoped by variant exactly as the answer index is.
    Without this, a cheap truncated answer could be served to a request that asked
    for a long one.
    """
    await _flush()
    _teach(stub, **{ASKED: NEAR_A, PARAPHRASE: NEAR_B})
    stub.first_chunk_delay = 0.6

    async for client, _ in make_gateway(
        _settings(stub), [spec_for(stub, "only", model="stub-model")]
    ):
        response = await _leader_then(client, _body(PARAPHRASE, max_tokens=16))
        assert stub.call_count == 2, "coalesced across a variant boundary"
        assert response.headers["x-lcp-cache"] == "miss"


async def test_a_leader_that_fails_does_not_strand_the_paraphrase(stub: StubBackend):
    """The waiter must not sit out its budget for an answer nobody is producing.

    `await_value` watches the lock as well as the value, so a leader that fails
    releases its waiters immediately. Here the leader 500s: the paraphrase has to
    go and generate its own answer rather than inherit the failure or the wait.
    """
    await _flush()
    _teach(stub, **{ASKED: NEAR_A, PARAPHRASE: NEAR_B})
    stub.status_code = 500
    stub.first_chunk_delay = 0.2

    async for client, _ in make_gateway(
        _settings(stub), [spec_for(stub, "only", model="stub-model")]
    ):
        leader = asyncio.create_task(client.post("/v1/chat/completions", json=_body(ASKED)))
        # Wait for the leader to *reach* the stub rather than for a fixed
        # interval. The stub decides its status at handler entry, before
        # first_chunk_delay, so flipping this back on a timer raced the leader's
        # embedding round trip: on a busy machine the leader arrived after the
        # flip, succeeded, stored an answer, and the paraphrase below came back
        # 'semantic'. A test whose subject is a *failed* leader must not be able
        # to run with one that succeeded.
        while stub.call_count < 1:
            await asyncio.sleep(0.01)
        stub.status_code = 200  # the paraphrase's own attempt can succeed
        response = await client.post("/v1/chat/completions", json=_body(PARAPHRASE))
        await leader

        assert response.status_code == 200, "the paraphrase inherited a failure"
        assert response.headers["x-lcp-cache"] == "miss"


async def test_an_identical_prompt_still_uses_the_exact_path(stub: StubBackend):
    """Coalescing onto a neighbour must not displace coalescing onto yourself.

    An identical request has the same hash, so single-flight already covers it
    and covers it *exactly* — no threshold involved and nothing to be wrong
    about. That path has to keep winning.
    """
    await _flush()
    _teach(stub, **{ASKED: NEAR_A})
    stub.first_chunk_delay = 0.6

    async for client, _ in make_gateway(
        _settings(stub), [spec_for(stub, "only", model="stub-model")]
    ):
        response = await _leader_then(client, _body(ASKED))
        assert stub.call_count == 1
        # 'hit', not 'semantic': it is the answer to this exact request.
        assert response.headers["x-lcp-cache"] == "hit"
