"""The embedding client.

Three things are worth pinning here and none of them is "it returns a vector".

**Every failure is a miss, never an exception.** This call crosses a GPU, so it
is the most likely thing in the semantic path to be slow or absent, and a
semantic cache that takes the gateway down when its embedding model is not
pulled would be worse than no cache at all.

**The prefix.** ``nomic-embed-text`` is prefix-trained, and a mismatched prefix
between the two sides of a comparison degrades every similarity in the index
without failing anything -- the cache would simply stop hitting, and it would
look like a threshold problem.

**The case fold, and the canary that guards it.** Measured on this host: the
model's GGUF tokeniser collapses every capitalised token to one id, which made
two different questions embed to byte-identical vectors. That is the only
failure in this module that produces confident wrong answers instead of no
answers, which is why it gets an active probe rather than a counter.
"""

from __future__ import annotations

import asyncio
import math

import pytest

from llm_control_plane.embeddings import EmbeddingClient, normalise, render_prompt

from .stub_backend import StubBackend


def _client(stub: StubBackend, **kwargs) -> EmbeddingClient:
    defaults = {"model": "stub-embed", "timeout_s": 5.0}
    defaults.update(kwargs)
    return EmbeddingClient(stub.base_url, **defaults)


# -- what gets embedded ------------------------------------------------------


def test_render_prompt_keeps_roles():
    """ "Be terse" and "be verbose" ask for different answers to the same question.

    A cache that embedded only the user turn would serve one for the other.
    """
    terse = render_prompt(
        [
            {"role": "system", "content": "Be terse."},
            {"role": "user", "content": "Explain TCP."},
        ]
    )
    verbose = render_prompt(
        [
            {"role": "system", "content": "Be verbose."},
            {"role": "user", "content": "Explain TCP."},
        ]
    )
    assert terse != verbose
    assert "system:" in terse and "user:" in terse


def test_render_prompt_reads_openai_content_parts():
    """Content may be a list of typed parts rather than a string."""
    rendered = render_prompt(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what is in this"},
                    {"type": "image_url", "image_url": {"url": "http://example/x.png"}},
                ],
            }
        ]
    )
    assert "what is in this" in rendered
    # The image is not embedded and must not be silently rendered as its URL:
    # two different images with the same question would otherwise compare as
    # different prompts for a reason the model never saw.
    assert "example" not in rendered


def test_render_prompt_survives_junk():
    assert render_prompt([]) == ""
    assert render_prompt([{"role": "user"}]) == "user: "


# -- normalisation -----------------------------------------------------------


def test_normalise_returns_unit_length():
    unit = normalise([3.0, 4.0])
    assert unit is not None
    assert math.isclose(math.sqrt(sum(v * v for v in unit)), 1.0, rel_tol=1e-9)


def test_a_zero_vector_is_unusable_rather_than_zero_similarity():
    """A zero vector has no direction.

    Returning it would make it compare at 0.0 against every entry, which reads as
    "nothing is similar" rather than "this vector cannot be used" -- and the two
    call for different behaviour.
    """
    assert normalise([0.0, 0.0, 0.0]) is None


def test_a_non_finite_vector_is_rejected():
    assert normalise([1.0, float("nan")]) is None
    assert normalise([1.0, float("inf")]) is None


# -- the call ----------------------------------------------------------------


async def test_embed_returns_a_unit_vector(stub: StubBackend):
    client = _client(stub)
    try:
        vector = await client.embed("hello")
        assert vector is not None
        assert math.isclose(math.sqrt(sum(v * v for v in vector)), 1.0, rel_tol=1e-6)
    finally:
        await client.aclose()


async def test_the_configured_prefix_reaches_the_backend(stub: StubBackend):
    """The prefix is not decoration; see the module docstring."""
    client = _client(stub, prefix="search_query: ")
    try:
        await client.embed("capital of australia")
        assert stub.embed_inputs == ["search_query: capital of australia"]
    finally:
        await client.aclose()


# -- the tokeniser defect ----------------------------------------------------


async def test_text_is_lower_cased_before_it_is_sent(stub: StubBackend):
    """Measured, not stylistic.

    This model's GGUF tokeniser does not apply the uncased-BERT normalisation,
    so every capitalised token collapses to one id: "Cat", "Dog", "Microsoft"
    and "Zanzibar" all return byte-identical vectors. Two prompts differing only
    in a capitalised entity are the same string by the time the model sees them,
    and no threshold can separate identical vectors.
    """
    client = _client(stub)
    try:
        await client.embed("What is the Capital of AUSTRIA?")
        assert stub.embed_inputs == ["search_query: what is the capital of austria?"]
    finally:
        await client.aclose()


async def test_case_folding_can_be_turned_off_for_a_cased_model(stub: StubBackend):
    """A cased embedding model is trained to use capitalisation.

    Lower-casing for one would destroy signal rather than recover it, so this is
    a property of the model being spoken to and not a fixed rule.
    """
    client = _client(stub, lowercase=False)
    try:
        await client.embed("Vienna")
        assert stub.embed_inputs == ["search_query: Vienna"]
    finally:
        await client.aclose()


async def test_prepare_is_the_only_place_text_is_transformed(stub: StubBackend):
    """Both sides of a comparison must be transformed identically.

    Applying the prefix or the case fold to one side only would not fail -- it
    would quietly stop matching, which presents as a threshold problem.
    """
    client = _client(stub)
    try:
        assert client.prepare("Hello There") == "search_query: hello there"
    finally:
        await client.aclose()


async def test_the_canary_catches_a_backend_that_cannot_tell_prompts_apart(stub: StubBackend):
    """The one failure that produces confident wrong answers rather than none.

    Every other failure in this module degrades to "no semantic lookup". A
    collapsed tokeniser instead makes two different questions identical, and a
    cache on top of it serves one's answer for the other at any threshold, with
    a 200 and nothing in the response to say so.
    """
    # A backend that returns the same vector for everything -- exactly what the
    # real one did for capitalised tokens.
    collapsed = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    stub.vectors[EmbeddingClient.CANARY_A.lower()] = collapsed
    stub.vectors[EmbeddingClient.CANARY_B.lower()] = collapsed

    client = _client(stub)
    try:
        ok, similarity = await client.self_check()
        assert ok is False
        assert similarity == pytest.approx(1.0)
    finally:
        await client.aclose()


async def test_the_canary_passes_when_the_backend_distinguishes_them(stub: StubBackend):
    """The stub's default vectors are per-text, so the two probes differ."""
    client = _client(stub)
    try:
        ok, similarity = await client.self_check()
        assert ok is True
        assert similarity < EmbeddingClient.CANARY_CEILING
    finally:
        await client.aclose()


async def test_the_canary_reports_unavailable_apart_from_failed(stub: StubBackend):
    """ "Could not run" and "ran and failed" call for different responses.

    A gateway whose embedding backend is down should log a missing cache, not a
    corrupted one.
    """
    stub.embed_status_code = 503
    client = _client(stub)
    try:
        ok, similarity = await client.self_check()
        assert ok is False
        assert similarity is None
    finally:
        await client.aclose()


async def test_the_same_text_embeds_the_same_way_twice(stub: StubBackend):
    client = _client(stub)
    try:
        first = await client.embed("stable")
        second = await client.embed("stable")
        assert first == second
    finally:
        await client.aclose()


# -- failing open ------------------------------------------------------------


async def test_a_missing_embedding_model_is_a_miss_not_an_error(stub: StubBackend):
    """404 is what Ollama answers for a model nobody pulled.

    The realistic first-deployment failure, and it must degrade to "no semantic
    lookup" rather than to a 500 for the caller.
    """
    stub.embed_status_code = 404
    client = _client(stub)
    try:
        assert await client.embed("anything") is None
    finally:
        await client.aclose()


async def test_an_unreachable_embedding_backend_is_a_miss():
    client = EmbeddingClient("http://127.0.0.1:1", "stub-embed", timeout_s=0.5)
    try:
        assert await client.embed("anything") is None
    finally:
        await client.aclose()


async def test_a_timeout_is_a_miss_rather_than_a_stalled_request(stub: StubBackend):
    """An embedding call must not be able to outlive the request it serves."""
    stub.embed_delay = 1.0
    client = _client(stub, timeout_s=0.1)
    try:
        assert await client.embed("slow") is None
    finally:
        await client.aclose()


async def test_empty_text_never_reaches_the_backend(stub: StubBackend):
    client = _client(stub)
    try:
        assert await client.embed("") is None
        assert stub.embed_inputs == []
    finally:
        await client.aclose()


async def test_warm_reports_whether_the_model_is_actually_there(stub: StubBackend):
    """Warming is load-bearing: cold was 2.3s on this host against ~25ms warm.

    It returns a bool rather than raising because a gateway whose embedding model
    is missing should still start and serve -- with the semantic layer inert.
    """
    client = _client(stub)
    try:
        assert await client.warm() is True
        stub.embed_status_code = 500
        assert await client.warm() is False
    finally:
        await client.aclose()


# -- one call per prepared text ----------------------------------------------


async def test_concurrent_callers_share_one_round_trip(stub: StubBackend):
    """The gateway embeds *before* it takes the cache's single-flight lock.

    So the lock coalesced the upstream generation and did nothing about the
    embedding. Measured through a live gateway before this existed: 8 concurrent
    identical misses produced one generation and **eight** embedding round trips,
    and the embedding is ~95% of what the semantic layer costs.
    """
    client = _client(stub)
    stub.embed_delay = 0.05  # a real call is ~25 ms; widen the window
    try:
        vectors = await asyncio.gather(*[client.embed("same question") for _ in range(8)])

        assert len(stub.embed_inputs) == 1, (
            f"8 concurrent callers made {len(stub.embed_inputs)} round trips"
        )
        assert all(v == vectors[0] for v in vectors), "waiters got different answers"
        assert vectors[0] is not None
    finally:
        stub.embed_delay = 0.0
        await client.aclose()


async def test_prompts_differing_only_in_case_coalesce(stub: StubBackend):
    """Not an approximation: they are the same string by the time the model sees them.

    Which is the reason ``prepare`` exists in one place, and the reason this
    keys on its output rather than on the caller's raw text.
    """
    client = _client(stub)
    stub.embed_delay = 0.05
    try:
        first, second = await asyncio.gather(
            client.embed("Reverse A List"), client.embed("reverse a list")
        )
        assert stub.embed_inputs == ["search_query: reverse a list"]
        assert first == second
    finally:
        stub.embed_delay = 0.0
        await client.aclose()


async def test_a_second_call_after_the_first_finishes_is_a_fresh_round_trip(stub: StubBackend):
    """Single-flight, not a cache. Nothing here holds a vector after the call ends.

    Caching vectors is a different decision with a different failure mode
    (unbounded memory, and staleness if the model changes under it), and the
    exact-match cache already covers a repeated identical prompt.
    """
    client = _client(stub)
    try:
        await client.embed("asked twice")
        await client.embed("asked twice")
        assert len(stub.embed_inputs) == 2
    finally:
        await client.aclose()


async def test_one_waiter_giving_up_does_not_cancel_the_others(stub: StubBackend):
    """The in-flight call is not the first caller's to abandon.

    A client disconnect cancels the request that happened to start the embedding.
    Without the shield that cancellation would propagate into the shared task and
    every other waiter would get None -- a semantic miss caused by an unrelated
    caller hanging up.
    """
    client = _client(stub)
    stub.embed_delay = 0.2
    try:
        leader = asyncio.create_task(client.embed("shared question"))
        await asyncio.sleep(0.05)  # leader owns the call
        follower = asyncio.create_task(client.embed("shared question"))
        await asyncio.sleep(0.05)  # follower has joined it
        leader.cancel()

        assert await follower is not None, "the follower lost the call it was sharing"
        assert len(stub.embed_inputs) == 1
    finally:
        stub.embed_delay = 0.0
        await client.aclose()
