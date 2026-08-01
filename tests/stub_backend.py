"""A controllable OpenAI-compatible backend for integration tests.

Real HTTP on a real port, not an in-process transport. The gateway's whole job
is what it does to a socket, and the tests that matter here -- does it buffer,
does it fail over, does it stop calling upstream when a principal is denied --
are only meaningful against something that behaves like a server.

The knobs are set per-instance so a test can make the backend slow, broken, or
rate-limited without touching the gateway.

**``reset()`` is authoritative**: it returns every knob to its constructed
default, and the autouse fixture in ``conftest.py`` calls nothing else. The
fixture used to re-list the knobs itself, which meant a knob added here and not
added there leaked between tests -- and because the stub is session-scoped, the
symptom is a test that fails only when run after a particular sibling, or worse,
one that passes because the state it needed happened to be left behind.
``test_stub_backend.py`` enforces the property rather than trusting it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import socket
import struct
import threading
import time

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route


class StubBackend:
    """One fake inference backend. Start it, point a BackendSpec at ``base_url``."""

    def __init__(self, name: str = "stub") -> None:
        self.name = name
        self.reset()
        self._port = _free_port()
        self._app = Starlette(
            routes=[
                Route("/v1/chat/completions", self._handle, methods=["POST"]),
                Route("/api/tags", self._tags, methods=["GET"]),
                Route("/api/embed", self._embed, methods=["POST"]),
            ]
        )
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle ------------------------------------------------------------

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    def start(self) -> None:
        config = uvicorn.Config(
            self._app, host="127.0.0.1", port=self._port, log_level="error", access_log=False
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.time() + 10
        while time.time() < deadline:
            if getattr(self._server, "started", False):
                return
            time.sleep(0.02)
        raise RuntimeError("stub backend did not start")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)

    def reset(self) -> None:
        """Return every knob and counter to its constructed default.

        The single place that defines what a fresh stub looks like -- ``__init__``
        calls it too, so a new knob cannot be added in one place and forgotten in
        the other. Add new state here, never only in ``__init__``.
        """
        # behaviour knobs
        self.status_code = 200
        self.first_chunk_delay = 0.0
        self.inter_chunk_delay = 0.0
        self.tokens = ["Hello", " from", " the", " stub", " backend", "."]
        self.prompt_tokens = 11
        self.retry_after: str | None = None
        # Lets a test produce a truncated generation, which must never be cached.
        self.finish_reason = "stop"
        # Bills output tokens the content does not account for. A reasoning model
        # emits its preamble in a separate field and charges for it, so `tokens`
        # (what the caller sees) and `completion_tokens` (what is billed) come
        # apart -- and when the cap lands inside the preamble, the caller sees
        # nothing at all. None means "as many as there are tokens", the ordinary
        # case.
        self.billed_completion_tokens: int | None = None
        self.fail_with: Exception | None = None
        # embedding knobs, for the semantic cache. Served from the same stub
        # rather than a second one because the real deployment shares one Ollama
        # between generation and embeddings, and that sharing is what makes the
        # embedding call compete with the generation it exists to avoid.
        self.embed_status_code = 200
        self.embed_delay = 0.0
        self.embed_prefix = "search_query: "
        # text -> vector, for tests that need a controlled similarity. Anything
        # absent gets a deterministic pseudo-random unit vector, so two unrelated
        # prompts are near-orthogonal rather than accidentally identical.
        self.vectors: dict[str, list[float]] = {}
        self.embed_dims = 8
        # observability for assertions
        self.calls: list[dict] = []
        self.call_count = 0
        self.embed_inputs: list[str] = []

    # -- handlers -------------------------------------------------------------

    async def _tags(self, request: Request) -> JSONResponse:
        return JSONResponse({"models": [{"name": "stub-model"}]})

    async def _embed(self, request: Request):
        """Ollama's ``/api/embed``, with the shape the real one returns."""
        body = await request.json()
        raw = body.get("input") or ""
        self.embed_inputs.append(raw)
        if self.embed_delay:
            await asyncio.sleep(self.embed_delay)
        if self.embed_status_code >= 400:
            return JSONResponse(
                {"error": "stub embedding failure"}, status_code=self.embed_status_code
            )
        text = raw[len(self.embed_prefix) :] if raw.startswith(self.embed_prefix) else raw
        return JSONResponse(
            {
                "model": body.get("model") or "stub-embed",
                "embeddings": [self.vectors.get(text) or _pseudo_vector(text, self.embed_dims)],
            }
        )

    async def _handle(self, request: Request):
        body = await request.json()
        self.call_count += 1
        self.calls.append({"body": body, "headers": dict(request.headers)})

        if self.fail_with is not None:
            raise self.fail_with

        if self.status_code >= 400:
            headers = {"retry-after": self.retry_after} if self.retry_after else {}
            return JSONResponse(
                {"error": {"message": f"stub failing with {self.status_code}"}},
                status_code=self.status_code,
                headers=headers,
            )

        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
        if not body.get("stream"):
            # The delay applies here too. It used to be inside _stream only, so
            # a non-streaming test that set it got no delay at all and any race
            # it was trying to open stayed shut -- a test passing because the
            # window it needed never existed.
            if self.first_chunk_delay:
                await asyncio.sleep(self.first_chunk_delay)
            return JSONResponse(self._blocking_body())
        return StreamingResponse(self._stream(include_usage), media_type="text/event-stream")

    def _billed(self) -> int:
        """Output tokens charged for, which is not always the number returned."""
        if self.billed_completion_tokens is None:
            return len(self.tokens)
        return self.billed_completion_tokens

    def _blocking_body(self) -> dict:
        text = "".join(self.tokens)
        return {
            "id": "chatcmpl-stub",
            "object": "chat.completion",
            "model": "stub-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": self.finish_reason,
                }
            ],
            "usage": {
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self._billed(),
                "total_tokens": self.prompt_tokens + self._billed(),
            },
        }

    async def _stream(self, include_usage: bool):
        if self.first_chunk_delay:
            await asyncio.sleep(self.first_chunk_delay)
        for index, token in enumerate(self.tokens):
            if index and self.inter_chunk_delay:
                await asyncio.sleep(self.inter_chunk_delay)
            chunk = {
                "id": "chatcmpl-stub",
                "object": "chat.completion.chunk",
                "model": "stub-model",
                "choices": [{"index": 0, "delta": {"content": token}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(chunk)}\n\n".encode()
        yield (
            "data: "
            + json.dumps(
                {
                    "id": "chatcmpl-stub",
                    "object": "chat.completion.chunk",
                    "model": "stub-model",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": self.finish_reason}],
                }
            )
            + "\n\n"
        ).encode()
        if include_usage:
            yield (
                "data: "
                + json.dumps(
                    {
                        "id": "chatcmpl-stub",
                        "object": "chat.completion.chunk",
                        "model": "stub-model",
                        "choices": [],
                        "usage": {
                            "prompt_tokens": self.prompt_tokens,
                            "completion_tokens": self._billed(),
                            "total_tokens": self.prompt_tokens + self._billed(),
                        },
                    }
                )
                + "\n\n"
            ).encode()
        yield b"data: [DONE]\n\n"


def _pseudo_vector(text: str, dims: int) -> list[float]:
    """A deterministic unit vector for ``text``.

    Derived from the digest rather than randomly so a test can rely on the same
    prompt embedding the same way twice -- otherwise a cache test would be
    measuring the stub's entropy. Distinct texts land in near-orthogonal
    directions, which is the property the index tests need.
    """
    digest = hashlib.sha256(text.encode()).digest()
    raw: list[float] = []
    while len(raw) < dims:
        for value in struct.unpack("8i", digest[:32]):
            raw.append(value / 2**31)
            if len(raw) == dims:
                break
        digest = hashlib.sha256(digest).digest()
    norm = math.sqrt(sum(v * v for v in raw)) or 1.0
    return [v / norm for v in raw]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
