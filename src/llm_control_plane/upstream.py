"""Streaming passthrough to an upstream backend.

The one rule this module exists to enforce: **nothing is accumulated before it
is forwarded.** Each SSE line is parsed, forwarded, and only then folded into
the accounting totals. Buffering the response to count tokens first would
destroy time-to-first-token, which is one of the numbers this project claims to
care about, so the accounting rides along with the stream instead of gating it.

Two subtleties worth stating, because both are easy to get wrong:

* The gateway always asks the upstream for ``stream_options.include_usage`` so
  it gets ground-truth token counts to reconcile the pre-flight estimate
  against. If the *client* did not ask for usage, that final chunk is dropped on
  the way out — the client gets the response it asked for, and the gateway still
  gets its numbers.
* A read timeout is applied *between* chunks, not just to the whole call. A
  backend that accepted the connection and then stalled is indistinguishable
  from a healthy one until you notice that no bytes have arrived.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx

from .config import BackendSpec
from .errors import UpstreamFailure

SSE_DONE = b"data: [DONE]\n\n"


@dataclass
class StreamOutcome:
    """Accounting collected while the stream was already on its way to the client."""

    ttft_s: float | None = None
    total_s: float = 0.0
    finished: bool = False
    text_parts: list[str] = field(default_factory=list)
    usage: dict | None = None
    finish_reason: str | None = None
    status_code: int = 0
    chunks: list[dict] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "".join(self.text_parts)

    @property
    def tokens_in(self) -> int:
        return int((self.usage or {}).get("prompt_tokens") or 0)

    @property
    def tokens_out(self) -> int:
        return int((self.usage or {}).get("completion_tokens") or 0)


def build_client(spec: BackendSpec) -> httpx.AsyncClient:
    timeout = httpx.Timeout(
        connect=spec.connect_timeout_s,
        read=spec.timeout_s,
        write=spec.timeout_s,
        pool=spec.timeout_s,
    )
    return httpx.AsyncClient(
        base_url=spec.base_url,
        timeout=timeout,
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
    )


def _classify(exc: Exception) -> str:
    if isinstance(exc, httpx.ConnectTimeout | httpx.ReadTimeout | httpx.WriteTimeout):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return "connect"
    if isinstance(exc, httpx.RemoteProtocolError):
        return "protocol"
    return "error"


async def stream_chat(
    client: httpx.AsyncClient,
    spec: BackendSpec,
    payload: dict,
    *,
    forward_usage: bool,
    outcome: StreamOutcome,
    headers: dict[str, str] | None = None,
) -> AsyncIterator[bytes]:
    """Yield SSE bytes to the client as they arrive, filling ``outcome`` as a side effect."""
    upstream_payload = dict(payload)
    # Failover and shedding change the model, and an unnamed request has none.
    upstream_payload["model"] = spec.model
    upstream_payload["stream"] = True
    opts = dict(upstream_payload.get("stream_options") or {})
    opts["include_usage"] = True
    upstream_payload["stream_options"] = opts

    started = time.perf_counter()
    try:
        async with client.stream(
            "POST", "/v1/chat/completions", json=upstream_payload, headers=headers or {}
        ) as response:
            outcome.status_code = response.status_code
            if response.status_code >= 400:
                body = (await response.aread()).decode(errors="replace")[:400]
                raise UpstreamFailure(
                    f"backend {spec.name} returned {response.status_code}: {body}",
                    backend=spec.name,
                    kind=f"http_{response.status_code}",
                    retry_after=_retry_after(response.headers),
                )

            async for line in response.aiter_lines():
                if not line:
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break

                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    # Forward anything we cannot parse rather than dropping it;
                    # the client's SDK is the authority on its own protocol.
                    yield f"data: {data}\n\n".encode()
                    continue

                usage = chunk.get("usage")
                is_usage_only = usage is not None and not chunk.get("choices")

                # Forward first, account second. This ordering is the whole point.
                if not (is_usage_only and not forward_usage):
                    yield f"data: {json.dumps(chunk, separators=(',', ':'))}\n\n".encode()

                if usage:
                    outcome.usage = usage
                for choice in chunk.get("choices", []):
                    piece = (choice.get("delta") or {}).get("content")
                    if piece:
                        if outcome.ttft_s is None:
                            outcome.ttft_s = time.perf_counter() - started
                        outcome.text_parts.append(piece)
                    if choice.get("finish_reason"):
                        outcome.finish_reason = choice["finish_reason"]
                if chunk.get("choices"):
                    outcome.chunks.append(chunk)

            outcome.finished = True
            outcome.total_s = time.perf_counter() - started
            yield SSE_DONE
    except UpstreamFailure:
        outcome.total_s = time.perf_counter() - started
        raise
    except httpx.HTTPError as exc:
        outcome.total_s = time.perf_counter() - started
        raise UpstreamFailure(
            f"backend {spec.name} failed: {exc!r}", backend=spec.name, kind=_classify(exc)
        ) from exc
    finally:
        if outcome.total_s == 0.0:
            outcome.total_s = time.perf_counter() - started


async def complete_chat(
    client: httpx.AsyncClient,
    spec: BackendSpec,
    payload: dict,
    *,
    outcome: StreamOutcome,
    headers: dict[str, str] | None = None,
) -> dict:
    """Non-streaming path. Same accounting, no TTFT to speak of."""
    upstream_payload = dict(payload)
    upstream_payload["model"] = spec.model
    upstream_payload["stream"] = False
    upstream_payload.pop("stream_options", None)
    started = time.perf_counter()
    try:
        response = await client.post(
            "/v1/chat/completions", json=upstream_payload, headers=headers or {}
        )
        outcome.status_code = response.status_code
        if response.status_code >= 400:
            raise UpstreamFailure(
                f"backend {spec.name} returned {response.status_code}: {response.text[:400]}",
                backend=spec.name,
                kind=f"http_{response.status_code}",
                retry_after=_retry_after(response.headers),
            )
        body = response.json()
    except UpstreamFailure:
        outcome.total_s = time.perf_counter() - started
        raise
    except httpx.HTTPError as exc:
        outcome.total_s = time.perf_counter() - started
        raise UpstreamFailure(
            f"backend {spec.name} failed: {exc!r}", backend=spec.name, kind=_classify(exc)
        ) from exc

    outcome.total_s = time.perf_counter() - started
    outcome.finished = True
    outcome.usage = body.get("usage")
    choices = body.get("choices") or []
    if choices:
        outcome.text_parts.append((choices[0].get("message") or {}).get("content") or "")
        outcome.finish_reason = choices[0].get("finish_reason")
    return body


def _retry_after(headers) -> float | None:
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None
