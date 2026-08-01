"""The semantic layer in the request path.

This is the only layer in the gateway that can return a **wrong** answer, so the
tests that matter are the ones that bound that: it must not fire below the
threshold, must not cross tenants or model variants, must mark itself on the
response so a caller can tell, and must refuse to come up at all against a
backend that cannot tell two prompts apart.
"""

from __future__ import annotations

import pytest

from llm_control_plane.config import Settings
from llm_control_plane.embeddings import EmbeddingClient

from .conftest import TEST_DATABASE_URL, make_gateway, spec_for
from .stub_backend import StubBackend

pytestmark = pytest.mark.asyncio

REDIS_URL = "redis://localhost:6380/0"

# Two prompts a stub is told are 0.98 apart, and one that is far away. The stub
# serves both generation and embeddings, exactly as the real deployment shares
# one Ollama between them.
ASKED = "how do I reverse a list in python"
PARAPHRASE = "what is the way to reverse a python list"
UNRELATED = "what is the capital of france"

NEAR_A = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
NEAR_B = [0.98, 0.199, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]  # cosine ~0.98 with NEAR_A
FAR = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]


def _settings(stub: StubBackend, **kwargs) -> Settings:
    """Embeddings come from the stub, not from the host Ollama.

    Explicit rather than inherited: without it these tests would quietly embed
    against the real model on the GPU, which makes them slow, non-deterministic,
    and dependent on whether something else is measuring on the card.
    """
    base = {
        "database_url": TEST_DATABASE_URL,
        "enabled_backends": "cheap",
        "auth_required": False,
        "cache_enabled": True,
        "semantic_cache_enabled": True,
        "semantic_threshold": 0.95,
        "redis_url": REDIS_URL,
        "embedding_base_url": stub.base_url,
    }
    base.update(kwargs)
    return Settings(**base)


def _body(content: str) -> dict:
    return {"model": "stub-model", "messages": [{"role": "user", "content": content}]}


def _teach(stub: StubBackend, **texts: list[float]) -> None:
    """Give the stub embedding backend a fixed vector per prompt.

    Keyed on what the client actually sends -- ``render_prompt`` output, lower
    cased -- so the test exercises the same rendering the gateway uses rather
    than a convenient parallel one.
    """
    for text, vector in texts.items():
        stub.vectors[f"user: {text}".lower()] = vector


async def _await_indexed_vectors(timeout: float = 5.0) -> int:
    """Vectors visible in Redis, polled until they appear or time runs out.

    The store is scheduled rather than awaited, so "not there yet" is a normal
    transient state -- the same reason ``db_reader`` polls for decision rows.
    """
    import asyncio
    import time

    from redis.asyncio import Redis

    probe = Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        deadline = time.monotonic() + timeout
        while True:
            total = 0
            async for key in probe.scan_iter(match="lcp:semantic:*:vec"):
                total += await probe.hlen(key)
            if total or time.monotonic() > deadline:
                return total
            await asyncio.sleep(0.05)
    finally:
        await probe.aclose()


@pytest.fixture(autouse=True)
def _clear_semantic_index():
    """The index outlives the process, like the response cache does.

    Without this the suite passes on a clean Redis and fails on its second run,
    which is the same defect the response-cache fixture exists to prevent.
    """
    import subprocess

    def flush() -> None:
        subprocess.run(
            [
                "docker",
                "exec",
                "lcp-redis",
                "sh",
                "-c",
                "redis-cli --scan --pattern 'lcp:semantic:*' | xargs -r redis-cli del",
            ],
            capture_output=True,
            check=False,
        )

    flush()
    yield
    flush()


# -- the hit -----------------------------------------------------------------


async def test_a_paraphrase_is_served_without_touching_the_backend(stub: StubBackend):
    _teach(stub, **{ASKED: NEAR_A, PARAPHRASE: NEAR_B})
    spec = spec_for(stub, "only", model="stub-model")

    async for client, _ in make_gateway(_settings(stub), [spec]):
        first = await client.post("/v1/chat/completions", json=_body(ASKED))
        second = await client.post("/v1/chat/completions", json=_body(PARAPHRASE))

        assert first.headers["x-lcp-cache"] == "miss"
        assert second.status_code == 200
        assert second.headers["x-lcp-cache"] == "semantic"
        assert stub.call_count == 1, "the paraphrase reached the backend"
        assert (
            first.json()["choices"][0]["message"]["content"]
            == second.json()["choices"][0]["message"]["content"]
        )


async def test_a_semantic_hit_says_so_and_reports_its_similarity(stub: StubBackend):
    """A caller must be able to tell the two kinds of hit apart.

    An exact hit is the same answer sooner. A semantic hit is the answer to a
    question something judged equivalent, and at the measured threshold roughly
    one in twenty of those judgements is wrong on an adversarial set. A caller
    that cannot see the difference cannot decide when to distrust one.
    """
    _teach(stub, **{ASKED: NEAR_A, PARAPHRASE: NEAR_B})
    spec = spec_for(stub, "only", model="stub-model")

    async for client, _ in make_gateway(_settings(stub), [spec]):
        await client.post("/v1/chat/completions", json=_body(ASKED))
        response = await client.post("/v1/chat/completions", json=_body(PARAPHRASE))

        assert response.headers["x-lcp-cache"] == "semantic"
        assert float(response.headers["x-lcp-cache-similarity"]) == pytest.approx(0.98, abs=0.01)


async def test_the_decision_log_records_which_kind_of_hit_it_was(stub: StubBackend, db_reader):
    """ "Which requests were served a neighbour's answer, and how close was it?"

    The first question anyone asks when a wrong answer turns up, and cache_hit
    alone cannot answer it.
    """
    _teach(stub, **{ASKED: NEAR_A, PARAPHRASE: NEAR_B})
    spec = spec_for(stub, "only", model="stub-model")

    async for client, _ in make_gateway(_settings(stub), [spec]):
        await client.post("/v1/chat/completions", json=_body(ASKED))
        response = await client.post("/v1/chat/completions", json=_body(PARAPHRASE))
        trace_id = response.headers["x-trace-id"]

    rows = await db_reader(trace_id)
    assert len(rows) == 1
    row = rows[0]
    assert row["cache_hit"] is True
    assert row["cache_kind"] == "semantic"
    assert row["similarity"] == pytest.approx(0.98, abs=0.01)
    assert row["usd_cost"] == 0.0


async def test_an_exact_hit_is_still_labelled_exact(stub: StubBackend, db_reader):
    _teach(stub, **{ASKED: NEAR_A})
    spec = spec_for(stub, "only", model="stub-model")

    async for client, _ in make_gateway(_settings(stub), [spec]):
        await client.post("/v1/chat/completions", json=_body(ASKED))
        response = await client.post("/v1/chat/completions", json=_body(ASKED))
        trace_id = response.headers["x-trace-id"]

    assert response.headers["x-lcp-cache"] == "hit"
    rows = await db_reader(trace_id)
    assert rows[0]["cache_kind"] == "exact"
    assert rows[0]["similarity"] is None


async def test_a_streaming_answer_reaches_the_index(stub: StubBackend):
    """A streamed answer must end up in the index, not only in the answer store.

    **This test does not reproduce the failure it guards against, and saying so
    is the point.** Under load, awaiting the store in the streaming generator's
    ``finally`` meant ``cache.put`` issued its Redis SET and then went no
    further: the exact cache filled up and looked perfectly healthy while
    ``index.add``, the next statement, ran once in roughly 450 opportunities.
    Two full campaigns measured zero semantic hits because of it.

    Run here, with one request and a client that reads the stream to completion,
    the teardown is never interrupted and the old code passes too -- verified by
    restoring it. So this pins the *property* (a streamed answer is indexed) and
    the campaign's key counts are the evidence for the fix. A test that passes
    on the broken code is worth having only if it is honest about that.
    """
    _teach(stub, **{ASKED: NEAR_A, PARAPHRASE: NEAR_B})
    spec = spec_for(stub, "only", model="stub-model")

    async for client, _app in make_gateway(_settings(stub), [spec]):
        async with client.stream(
            "POST", "/v1/chat/completions", json={**_body(ASKED), "stream": True}
        ) as response:
            assert response.headers["x-lcp-cache"] == "miss"
            async for _ in response.aiter_bytes():
                pass

        # Read Redis on the test's own connection rather than the service's.
        # The gateway's client belongs to the server thread's event loop, and
        # the store is now a task on that loop -- so this polls for the effect
        # instead of awaiting the task, which is also exactly how the campaign
        # caught the bug: by counting keys from outside the process.
        indexed = await _await_indexed_vectors(timeout=5.0)
        assert indexed > 0, (
            "a streamed answer was cached but never indexed -- the store was "
            "cancelled with the request scope"
        )

        # And the paraphrase is served from it, which is the behaviour the
        # index existing is supposed to buy.
        second = await client.post("/v1/chat/completions", json=_body(PARAPHRASE))
        assert second.headers["x-lcp-cache"] == "semantic"
        assert stub.call_count == 1


# -- what must not be served -------------------------------------------------


async def test_a_distant_prompt_is_a_miss(stub: StubBackend):
    _teach(stub, **{ASKED: NEAR_A, UNRELATED: FAR})
    spec = spec_for(stub, "only", model="stub-model")

    async for client, _ in make_gateway(_settings(stub), [spec]):
        await client.post("/v1/chat/completions", json=_body(ASKED))
        response = await client.post("/v1/chat/completions", json=_body(UNRELATED))

        assert response.headers["x-lcp-cache"] == "miss"
        assert stub.call_count == 2


async def test_the_threshold_is_enforced_rather_than_advisory(stub: StubBackend):
    """The same pair, above and below the line.

    Without both arms, "a paraphrase hits" could be a cache that hits on
    anything, and the threshold would be unfalsifiable.
    """
    _teach(stub, **{ASKED: NEAR_A, PARAPHRASE: NEAR_B})
    spec = spec_for(stub, "only", model="stub-model")

    async for client, _ in make_gateway(_settings(stub, semantic_threshold=0.99), [spec]):
        await client.post("/v1/chat/completions", json=_body(ASKED))
        response = await client.post("/v1/chat/completions", json=_body(PARAPHRASE))

        assert response.headers["x-lcp-cache"] == "miss", "0.98 was served at a 0.99 threshold"
        assert stub.call_count == 2


async def test_a_paraphrase_does_not_cross_model_variants(stub: StubBackend):
    """A phi3 answer is not a qwen answer.

    Same prompts, same vectors, different model: the index is partitioned by
    everything that affects the answer except the prompt, so this must miss.
    """
    _teach(stub, **{ASKED: NEAR_A, PARAPHRASE: NEAR_B})
    first_spec = spec_for(stub, "only", model="stub-model")
    second_spec = spec_for(stub, "other", model="other-model")

    async for client, _ in make_gateway(_settings(stub), [first_spec, second_spec]):
        await client.post("/v1/chat/completions", json=_body(ASKED))
        crossed = await client.post(
            "/v1/chat/completions",
            json={**_body(PARAPHRASE), "model": "other-model"},
        )
        assert crossed.headers["x-lcp-cache"] == "miss"


async def test_a_paraphrase_does_not_cross_generation_parameters(stub: StubBackend):
    """64 tokens is not 512 tokens, however similar the prompts are."""
    _teach(stub, **{ASKED: NEAR_A, PARAPHRASE: NEAR_B})
    spec = spec_for(stub, "only", model="stub-model")

    async for client, _ in make_gateway(_settings(stub), [spec]):
        await client.post("/v1/chat/completions", json={**_body(ASKED), "max_tokens": 64})
        crossed = await client.post(
            "/v1/chat/completions", json={**_body(PARAPHRASE), "max_tokens": 512}
        )
        assert crossed.headers["x-lcp-cache"] == "miss"


# -- coming up, or refusing to -----------------------------------------------


async def test_the_layer_refuses_to_start_against_a_collapsed_embedder(stub: StubBackend):
    """Fail closed, the way policy evaluation does.

    Every other dependency here fails towards less service. This one fails
    towards *wrong answers*: an embedder that cannot distinguish two prompts
    makes them one key. So the canary runs at startup and the layer stays off if
    it does not pass -- and the gateway keeps serving without it.
    """
    collapsed = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    # The stub strips the prefix before looking a vector up, so these are keyed
    # on the bare text.
    stub.vectors[EmbeddingClient.CANARY_A.lower()] = collapsed
    stub.vectors[EmbeddingClient.CANARY_B.lower()] = collapsed

    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(stub)

    async for client, app in make_gateway(settings, [spec]):
        assert app.state.service.index is None, "semantic layer came up on a bad canary"
        # And the gateway still works.
        response = await client.post("/v1/chat/completions", json=_body(ASKED))
        assert response.status_code == 200


async def test_the_layer_stays_off_when_the_exact_cache_is_off(stub: StubBackend):
    """It resolves matches through the exact-match store, so alone it cannot hit.

    Coming up in that state would burn an embedding round trip per request to
    look in a table nothing ever writes to.
    """
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(stub, cache_enabled=False)

    async for client, app in make_gateway(settings, [spec]):
        assert app.state.service.index is None
        response = await client.post("/v1/chat/completions", json=_body(ASKED))
        assert response.status_code == 200


async def test_an_unreachable_embedder_is_a_miss_not_an_outage(stub: StubBackend):
    """The embedding call crosses a GPU; it is the likeliest thing to be absent."""
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(stub, embedding_base_url="http://127.0.0.1:1")

    async for client, app in make_gateway(settings, [spec]):
        # warm() fails, so the layer never comes up -- and nothing is broken.
        assert app.state.service.index is None
        response = await client.post("/v1/chat/completions", json=_body(ASKED))
        assert response.status_code == 200
        assert response.headers["x-lcp-cache"] == "miss"


async def test_a_dangling_vector_is_dropped_rather_than_matched_forever(stub: StubBackend):
    """A vector can outlive the answer it points at.

    The answer's TTL expires while the index entry's has not. Left alone, that
    entry is the nearest neighbour for every later lookup and each one pays the
    full search to resolve nothing.
    """
    _teach(stub, **{ASKED: NEAR_A, PARAPHRASE: NEAR_B})
    spec = spec_for(stub, "only", model="stub-model")

    async for client, app in make_gateway(_settings(stub), [spec]):
        await client.post("/v1/chat/completions", json=_body(ASKED))

        # Drop the stored answer, leaving the vector pointing at nothing.
        from redis.asyncio import Redis

        probe = Redis.from_url(REDIS_URL, decode_responses=True)
        try:
            keys = [key async for key in probe.scan_iter(match="lcp:cache:*")]
            if keys:
                await probe.delete(*keys)
        finally:
            await probe.aclose()

        response = await client.post("/v1/chat/completions", json=_body(PARAPHRASE))
        assert response.headers["x-lcp-cache"] == "miss"

        service = app.state.service
        found = await service.index.nearest(
            "auth-disabled", service.begin("t", _body(ASKED)).variant, NEAR_A
        )
        assert found is None, "the dangling entry survived the lookup that found it"
