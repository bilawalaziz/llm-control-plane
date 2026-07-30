"""The embedding client.

Two things are worth pinning here and they are not "it returns a vector".

The first is that **every failure is a miss, never an exception**. This call
crosses a GPU, so it is the most likely thing in the semantic path to be slow or
absent, and a semantic cache that takes the gateway down when its embedding model
is not pulled would be worse than no cache at all.

The second is the **prefix**. ``nomic-embed-text`` is prefix-trained, and a
mismatched prefix between the two sides of a comparison degrades every similarity
in the index without failing anything -- the cache would simply stop hitting, and
it would look like a threshold problem.
"""

from __future__ import annotations

import math

from llm_control_plane.embeddings import EmbeddingClient, normalise, render_prompt

from .stub_backend import StubBackend


def _client(stub: StubBackend, **kwargs) -> EmbeddingClient:
    defaults = {"model": "stub-embed", "timeout_s": 5.0}
    defaults.update(kwargs)
    return EmbeddingClient(stub.base_url, **defaults)


# -- what gets embedded ------------------------------------------------------


def test_render_prompt_keeps_roles():
    """"Be terse" and "be verbose" ask for different answers to the same question.

    A cache that embedded only the user turn would serve one for the other.
    """
    terse = render_prompt([
        {"role": "system", "content": "Be terse."},
        {"role": "user", "content": "Explain TCP."},
    ])
    verbose = render_prompt([
        {"role": "system", "content": "Be verbose."},
        {"role": "user", "content": "Explain TCP."},
    ])
    assert terse != verbose
    assert "system:" in terse and "user:" in terse


def test_render_prompt_reads_openai_content_parts():
    """Content may be a list of typed parts rather than a string."""
    rendered = render_prompt([{
        "role": "user",
        "content": [
            {"type": "text", "text": "what is in this"},
            {"type": "image_url", "image_url": {"url": "http://example/x.png"}},
        ],
    }])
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
        await client.embed("capital of Australia")
        assert stub.embed_inputs == ["search_query: capital of Australia"]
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
