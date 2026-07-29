"""Exact-match response cache.

Keyed on the canonical request hash from ``hashing.py``, so key ordering and
irrelevant fields (``user``, ``stream``) do not cause spurious misses.

**Scope defaults to per-tenant.** Sharing a cache across tenants would raise the
hit rate and lower the modelled cost, and it is the wrong default: whether
tenant A's answer may be served to tenant B is a data-governance question, and a
gateway should not answer it silently on their behalf. ``LCP_CACHE_SCOPE=global``
opts into sharing where that is acceptable. The README reports which scope the
measured hit rate was taken under.

**A cache failure never fails a request.** Every Redis call here is wrapped: a
cache that is down is a cache that is missing, not an outage. This is the single
most common way a caching layer turns into an availability incident.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

from redis.asyncio import Redis

from .cost import usd_cost
from .metrics import CACHE_COST_AVOIDED, CACHE_EVENTS

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CachedResponse:
    """A complete previous answer, enough to replay either response shape."""

    model: str
    backend: str
    text: str
    tokens_in: int
    tokens_out: int
    finish_reason: str
    stored_at: float

    @property
    def usd_avoided(self) -> float:
        """Modelled spend this hit avoided. Modelled, never billed."""
        return usd_cost(self.model, self.tokens_in, self.tokens_out)

    def to_json(self) -> str:
        return json.dumps({
            "model": self.model, "backend": self.backend, "text": self.text,
            "tokens_in": self.tokens_in, "tokens_out": self.tokens_out,
            "finish_reason": self.finish_reason, "stored_at": self.stored_at,
        }, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str | bytes) -> CachedResponse:
        data = json.loads(raw)
        return cls(
            model=data["model"], backend=data["backend"], text=data["text"],
            tokens_in=int(data["tokens_in"]), tokens_out=int(data["tokens_out"]),
            finish_reason=data.get("finish_reason") or "stop",
            stored_at=float(data.get("stored_at") or 0.0),
        )

    # -- replay ---------------------------------------------------------------

    def as_completion_body(self, request_id: str = "chatcmpl-cache") -> dict:
        return {
            "id": request_id,
            "object": "chat.completion",
            "created": int(self.stored_at) or int(time.time()),
            "model": self.model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": self.text},
                "finish_reason": self.finish_reason,
            }],
            "usage": {
                "prompt_tokens": self.tokens_in,
                "completion_tokens": self.tokens_out,
                "total_tokens": self.tokens_in + self.tokens_out,
            },
        }

    def as_sse(self, *, include_usage: bool, request_id: str = "chatcmpl-cache"):
        """Replay as a stream.

        Emitted as a single content chunk rather than re-chunked token by token.
        Pretending to generate slowly would make the cache look like it saved
        nothing, and the honest shape of a cache hit is "all of it, at once".
        """
        base = {
            "id": request_id, "object": "chat.completion.chunk",
            "created": int(self.stored_at) or int(time.time()), "model": self.model,
        }
        yield _sse({**base, "choices": [
            {"index": 0, "delta": {"role": "assistant", "content": self.text},
             "finish_reason": None}
        ]})
        yield _sse({**base, "choices": [
            {"index": 0, "delta": {}, "finish_reason": self.finish_reason}
        ]})
        if include_usage:
            yield _sse({**base, "choices": [], "usage": {
                "prompt_tokens": self.tokens_in,
                "completion_tokens": self.tokens_out,
                "total_tokens": self.tokens_in + self.tokens_out,
            }})
        yield b"data: [DONE]\n\n"


def _sse(payload: dict) -> bytes:
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()


class ResponseCache:
    def __init__(
        self, redis: Redis, *, ttl_seconds: int = 3600, scope: str = "tenant",
        prefix: str = "lcp:cache", enabled: bool = True,
    ) -> None:
        self.redis = redis
        self.ttl = ttl_seconds
        self.scope = scope
        self.prefix = prefix
        self.enabled = enabled

    def key(self, tenant_id: str, request_hash: str) -> str:
        if self.scope == "global":
            return f"{self.prefix}:global:{request_hash}"
        return f"{self.prefix}:t:{tenant_id}:{request_hash}"

    async def get(self, tenant_id: str, request_hash: str) -> CachedResponse | None:
        if not self.enabled:
            return None
        try:
            raw = await self.redis.get(self.key(tenant_id, request_hash))
        except Exception:
            log.warning("cache read failed; treating as a miss", exc_info=True)
            CACHE_EVENTS.labels(event="error").inc()
            return None
        if raw is None:
            CACHE_EVENTS.labels(event="miss").inc()
            return None
        try:
            hit = CachedResponse.from_json(raw)
        except (ValueError, KeyError):
            log.warning("cache entry was unreadable; treating as a miss")
            CACHE_EVENTS.labels(event="error").inc()
            return None
        CACHE_EVENTS.labels(event="hit").inc()
        CACHE_COST_AVOIDED.inc(hit.usd_avoided)
        return hit

    async def put(self, tenant_id: str, request_hash: str, value: CachedResponse) -> None:
        """Store a response. Failure here is logged and dropped, never raised."""
        if not self.enabled:
            return
        try:
            await self.redis.set(
                self.key(tenant_id, request_hash), value.to_json(), ex=self.ttl
            )
            CACHE_EVENTS.labels(event="store").inc()
        except Exception:
            # The client already has its answer. Failing the request now, to
            # report that we could not write a copy of it to Redis, would be
            # absurd.
            log.warning("cache write failed; continuing", exc_info=True)
            CACHE_EVENTS.labels(event="error").inc()
