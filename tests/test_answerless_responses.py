"""A 200 that carries no answer.

A reasoning model emits its preamble in a field the caller never sees and only
then the content. If the output cap is smaller than that preamble the request
completes normally — 200, tokens billed, `finish_reason: "length"` — and
`content` is the empty string. Nothing in the request path is an error. The
caller receives silence and is charged for it.

Measured on this host, `qwen3.5:0.8b` spends 134 output tokens deciding to say
"Paris", and under this project's own default 512-token cap it returns empty
content for roughly half of a set of one-line questions. It is the cheap tier
this project ships as a default, and the gateway serving it had nothing to say
about the condition — it was found by an eval that reported the model at 0.000
accuracy across every task.

The gateway cannot fix it, because the upstream did what it was asked and the
tokens were really spent. What it can do is stop the condition being invisible.
"""

from __future__ import annotations

import uuid

from llm_control_plane.config import BackendSpec, Settings

from .conftest import TEST_DATABASE_URL, make_gateway
from .stub_backend import StubBackend

MODEL = "phi3:mini"  # priced, so the charge in these assertions is a real number


def _settings(**kwargs) -> Settings:
    base = {"database_url": TEST_DATABASE_URL, "auth_required": False}
    base.update(kwargs)
    return Settings(**base)


def _spec(stub: StubBackend) -> BackendSpec:
    return BackendSpec(
        name="only",
        base_url=stub.base_url,
        model=MODEL,
        tier="mid",
        quality=1,
        timeout_s=10.0,
        connect_timeout_s=2.0,
    )


def _reading(model: str = MODEL) -> float:
    from llm_control_plane.metrics import ANSWERLESS_RESPONSES

    return ANSWERLESS_RESPONSES.labels(model=model)._value.get()


def _body(content: str, stream: bool = False) -> dict:
    return {"model": MODEL, "stream": stream, "messages": [{"role": "user", "content": content}]}


async def test_billed_tokens_with_no_content_are_counted_and_logged(
    stub: StubBackend, db_reader, caplog
):
    """The whole budget went to a preamble the caller never sees."""
    stub.tokens = []  # nothing reaches the caller
    stub.billed_completion_tokens = 134  # but 134 tokens are charged for
    stub.finish_reason = "length"

    before = _reading()
    trace = f"answerless-{uuid.uuid4().hex}"
    async for client, _ in make_gateway(_settings(), [_spec(stub)]):
        response = await client.post(
            "/v1/chat/completions",
            json=_body("what is the capital of France"),
            headers={"x-trace-id": trace},
        )

    assert response.status_code == 200, "the upstream did not fail, and neither did we"
    assert _reading() == before + 1

    row = (await db_reader(trace))[0]
    assert row["tokens_out"] == 134
    assert row["decision"] == "allow"
    # Charged, deliberately. The tokens were really spent; refunding them would
    # be inventing a fault the upstream did not have.
    assert row["usd_cost"] > 0


async def test_the_streaming_path_notices_it_too(stub: StubBackend):
    """Both dispatch paths run the same accounting, so both must see it."""
    stub.tokens = []
    stub.billed_completion_tokens = 96
    stub.finish_reason = "length"

    before = _reading()
    async for client, _ in make_gateway(_settings(), [_spec(stub)]):
        response = await client.post(
            "/v1/chat/completions", json=_body("stream me nothing", stream=True)
        )
        assert response.status_code == 200

    assert _reading() == before + 1


async def test_an_ordinary_answer_is_not_flagged(stub: StubBackend):
    before = _reading()
    async for client, _ in make_gateway(_settings(), [_spec(stub)]):
        await client.post("/v1/chat/completions", json=_body("say something"))

    assert _reading() == before


async def test_an_empty_response_that_billed_nothing_is_not_flagged(stub: StubBackend):
    """Zero tokens out and no content is a different thing entirely.

    Nothing was generated and nothing was charged, so there is no cap to
    diagnose. Counting it here would make the metric fire on refusals and on
    upstreams that returned nothing at all, and an alert that fires on three
    unrelated conditions gets muted.
    """
    stub.tokens = []
    stub.billed_completion_tokens = 0

    before = _reading()
    async for client, _ in make_gateway(_settings(), [_spec(stub)]):
        await client.post("/v1/chat/completions", json=_body("nothing at all"))

    assert _reading() == before


async def test_whitespace_only_content_counts_as_no_answer(stub: StubBackend):
    """A newline is not an answer, and it is what a truncated preamble leaves."""
    stub.tokens = ["\n", "  "]
    stub.billed_completion_tokens = 200

    before = _reading()
    async for client, _ in make_gateway(_settings(), [_spec(stub)]):
        await client.post("/v1/chat/completions", json=_body("whitespace please"))

    assert _reading() == before + 1
