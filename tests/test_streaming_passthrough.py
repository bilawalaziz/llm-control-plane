"""Does the gateway stream, or does it buffer and pretend?

This is asserted by *measuring* time-to-first-token, not by reading the code. A
proxy that accumulates the upstream response and then writes it out passes every
functional test and silently destroys the number this project is built around,
so the test has to be a timing test.
"""

from __future__ import annotations

import json
import time

import pytest


async def _read_stream(client, payload, headers=None):
    """Return (ttft_seconds, total_seconds, list_of_chunks)."""
    started = time.perf_counter()
    ttft = None
    chunks = []
    async with client.stream(
        "POST", "/v1/chat/completions", json=payload, headers=headers or {}
    ) as response:
        assert response.status_code == 200, await response.aread()
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            chunk = json.loads(data)
            if any((c.get("delta") or {}).get("content") for c in chunk.get("choices", [])):
                if ttft is None:
                    ttft = time.perf_counter() - started
            chunks.append(chunk)
        trace_id = response.headers["x-trace-id"]
    return ttft, time.perf_counter() - started, chunks, trace_id


@pytest.mark.asyncio
async def test_stream_is_not_buffered(gateway, stub):
    """First token must arrive long before the last one.

    The stub emits its first token immediately then pauses 0.25 s between the
    rest. A buffering proxy would deliver everything at once at the end, making
    TTFT equal total latency.
    """
    client, _app = gateway
    stub.inter_chunk_delay = 0.25  # 6 tokens -> ~1.25 s of deliberate slowness

    ttft, total, chunks, _ = await _read_stream(
        client,
        {
            "model": "stub-model",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": True,
        },
    )

    assert ttft is not None
    assert total > 1.0, "stub should have taken over a second to finish"
    assert ttft < total / 2, (
        f"first token at {ttft:.3f}s of a {total:.3f}s response -- "
        "this looks like the proxy buffered"
    )
    assert chunks, "no chunks forwarded"


@pytest.mark.asyncio
async def test_usage_chunk_suppressed_unless_client_asked(gateway, stub):
    """The gateway needs usage; the client only gets it if it asked for it."""
    client, _app = gateway
    payload = {
        "model": "stub-model",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }

    _, _, chunks, _ = await _read_stream(client, payload)
    assert not any(c.get("usage") for c in chunks), "usage leaked to a client that did not ask"
    # ...but the gateway still asked upstream for it.
    assert stub.calls[-1]["body"]["stream_options"]["include_usage"] is True

    payload["stream_options"] = {"include_usage": True}
    _, _, chunks, _ = await _read_stream(client, payload)
    assert any(c.get("usage") for c in chunks), "client asked for usage and did not get it"


@pytest.mark.asyncio
async def test_writes_exactly_one_decision_row_with_no_prompt_body(gateway, stub, db_reader):
    client, _app = gateway
    ttft, _total, _chunks, trace_id = await _read_stream(
        client,
        {
            "model": "stub-model",
            "messages": [{"role": "user", "content": "a very secret customer prompt"}],
            "stream": True,
        },
    )

    rows = await db_reader(trace_id)
    assert len(rows) == 1, f"expected exactly one decision row, got {len(rows)}"
    row = rows[0]
    assert row["decision"] == "allow"
    assert row["backend"] == "stub"
    assert row["tokens_in"] == stub.prompt_tokens
    assert row["tokens_out"] == len(stub.tokens)
    assert row["ttft_ms"] is not None and row["ttft_ms"] > 0
    assert row["latency_ms"] >= row["ttft_ms"]

    # The prompt itself must not be anywhere in the row.
    serialised = json.dumps({k: str(v) for k, v in row.items()})
    assert "secret customer prompt" not in serialised
    assert len(row["request_hash"]) == 64


@pytest.mark.asyncio
async def test_trace_id_is_propagated_upstream_and_returned(gateway, stub):
    client, _app = gateway
    _, _, _, trace_id = await _read_stream(
        client,
        {"model": "stub-model", "messages": [{"role": "user", "content": "hi"}], "stream": True},
        headers={"x-trace-id": "trace-under-test"},
    )
    assert trace_id == "trace-under-test"
    assert stub.calls[-1]["headers"]["x-trace-id"] == "trace-under-test"


@pytest.mark.asyncio
async def test_non_streaming_path_also_logs(gateway, stub, db_reader):
    client, _app = gateway
    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": "stub-model",
            "messages": [{"role": "user", "content": "hello"}],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["choices"][0]["message"]["content"]
    rows = await db_reader(response.headers["x-trace-id"])
    assert len(rows) == 1
    assert rows[0]["tokens_out"] == len(stub.tokens)


@pytest.mark.asyncio
async def test_upstream_error_is_logged_and_surfaced(gateway, stub, db_reader):
    client, _app = gateway
    stub.status_code = 500
    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": "stub-model",
            "messages": [{"role": "user", "content": "hello"}],
        },
    )
    assert response.status_code == 502
    rows = await db_reader(response.headers["x-trace-id"])
    assert len(rows) == 1
    assert rows[0]["decision"] == "upstream_error"
