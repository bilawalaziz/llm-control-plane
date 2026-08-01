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

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from enum import StrEnum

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
        return json.dumps(
            {
                "model": self.model,
                "backend": self.backend,
                "text": self.text,
                "tokens_in": self.tokens_in,
                "tokens_out": self.tokens_out,
                "finish_reason": self.finish_reason,
                "stored_at": self.stored_at,
            },
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, raw: str | bytes) -> CachedResponse:
        data = json.loads(raw)
        return cls(
            model=data["model"],
            backend=data["backend"],
            text=data["text"],
            tokens_in=int(data["tokens_in"]),
            tokens_out=int(data["tokens_out"]),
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
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": self.text},
                    "finish_reason": self.finish_reason,
                }
            ],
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
            "id": request_id,
            "object": "chat.completion.chunk",
            "created": int(self.stored_at) or int(time.time()),
            "model": self.model,
        }
        yield _sse(
            {
                **base,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": self.text},
                        "finish_reason": None,
                    }
                ],
            }
        )
        yield _sse(
            {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": self.finish_reason}]}
        )
        if include_usage:
            yield _sse(
                {
                    **base,
                    "choices": [],
                    "usage": {
                        "prompt_tokens": self.tokens_in,
                        "completion_tokens": self.tokens_out,
                        "total_tokens": self.tokens_in + self.tokens_out,
                    },
                }
            )
        yield b"data: [DONE]\n\n"


def _sse(payload: dict) -> bytes:
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()


# Release only if we still hold it. A bare DEL would let a caller whose lock had
# already expired delete the lock of whoever picked it up next, which turns one
# slow request into a stampede for everyone behind it.
RELEASE_LUA = """
local key   = KEYS[1]
local token = ARGV[1]
if redis.call('GET', key) == token then
  return redis.call('DEL', key)
end
return 0
"""


# Value and lock checked in one round trip, deliberately. Two calls (GET then
# EXISTS) race: the leader can publish between them, and the waiter would
# conclude "abandoned" for an answer that exists and is sitting right there.
# Same argument quota.py makes for check-and-reserve.
POLL_LUA = """
local value = redis.call('GET', KEYS[1])
if value then return {1, value} end
if redis.call('EXISTS', KEYS[2]) == 1 then return {0, ''} end
return {-1, ''}
"""


class LockOutcome(StrEnum):
    """Why a caller does or does not hold the single-flight lock.

    Three states, not two, because "nobody gave me the lock" has two opposite
    meanings. FOLLOWER means someone else is producing the answer, so wait.
    UNAVAILABLE means there is no lock mechanism right now -- switched off, or
    Redis is unreachable -- so go immediately.

    Collapsing them made a *broken cache* into a two-second latency tax on every
    request, which is precisely the failure this module's docstring promises not
    to cause: a cache that is down is a cache that is missing, not an outage.
    """

    LEADER = "leader"
    FOLLOWER = "follower"
    UNAVAILABLE = "unavailable"


class ResponseCache:
    def __init__(
        self,
        redis: Redis,
        *,
        ttl_seconds: int = 3600,
        scope: str = "tenant",
        prefix: str = "lcp:cache",
        enabled: bool = True,
        single_flight: bool = True,
        lock_ttl_seconds: float = 30.0,
        wait_seconds: float = 2.0,
        poll_seconds: float = 0.02,
    ) -> None:
        self.redis = redis
        self.ttl = ttl_seconds
        self.scope = scope
        self.prefix = prefix
        self.enabled = enabled
        self.single_flight = single_flight
        # The lock's only job is to bound how long a crashed holder can block
        # everyone else, so it must expire well before the upstream timeout
        # (120s by default) rather than after it.
        self.lock_ttl = lock_ttl_seconds
        # How long a waiter will wait before giving up and calling upstream
        # itself. A waiter that blocks longer than the call it is avoiding has
        # made the request slower, not faster, so this is deliberately short
        # relative to observed upstream latency (~1.2s mean on this host).
        self.wait_seconds = wait_seconds
        self.poll_seconds = poll_seconds
        self._release = redis.register_script(RELEASE_LUA)
        self._poll = redis.register_script(POLL_LUA)

    def key(self, tenant_id: str, request_hash: str) -> str:
        if self.scope == "global":
            return f"{self.prefix}:global:{request_hash}"
        return f"{self.prefix}:t:{tenant_id}:{request_hash}"

    @property
    def single_flight_active(self) -> bool:
        """Both switches on. Callers must check this before waiting on a lock.

        ``acquire`` returns None both when single-flight is off and when another
        caller holds the lock, and those mean opposite things: the first means
        "go now", the second means "wait". Treating them alike made every
        request on a cache-disabled gateway sit out the full wait budget, which
        is how a caching feature turns into a two-second latency floor for
        people who switched it off.
        """
        return self.enabled and self.single_flight

    def lock_key(self, tenant_id: str, request_hash: str) -> str:
        return f"{self.key(tenant_id, request_hash)}:lock"

    # -- single flight --------------------------------------------------------

    async def acquire(self, tenant_id: str, request_hash: str) -> tuple[LockOutcome, str | None]:
        """Try to become the one caller that goes upstream.

        Returns the outcome and, for a LEADER, the token to release with. The
        caller waits only on FOLLOWER; UNAVAILABLE means proceed at once.
        """
        if not self.single_flight_active:
            return LockOutcome.UNAVAILABLE, None
        token = uuid.uuid4().hex
        try:
            acquired = await self.redis.set(
                self.lock_key(tenant_id, request_hash),
                token,
                nx=True,
                px=int(self.lock_ttl * 1000),
            )
        except Exception:
            # The lock backend is gone. Waiting for a lock that cannot exist
            # would turn a missing cache into added latency.
            log.warning("cache lock unavailable; proceeding without it", exc_info=True)
            CACHE_EVENTS.labels(event="error").inc()
            return LockOutcome.UNAVAILABLE, None
        if not acquired:
            return LockOutcome.FOLLOWER, None
        CACHE_EVENTS.labels(event="lock_acquired").inc()
        return LockOutcome.LEADER, token

    async def release(self, tenant_id: str, request_hash: str, token: str | None) -> None:
        """Hand the lock back. Never raises; the TTL is the backstop."""
        if not token:
            return
        try:
            await self._release(keys=[self.lock_key(tenant_id, request_hash)], args=[token])
        except Exception:
            # It will expire on its own. Failing the request to report that we
            # could not tidy up would be absurd.
            log.warning("cache lock release failed; it will expire", exc_info=True)

    async def await_value(self, tenant_id: str, request_hash: str) -> CachedResponse | None:
        """Wait briefly for the leader to publish, or for it to give up.

        Watches the **lock as well as the value**. A leader that fails, is
        denied by quota, or is truncated releases its lock without publishing;
        without watching for that, every waiter behind it sits out the full
        budget for an answer that is never coming, and the early release the
        rest of this module performs would achieve nothing observable.

        Polling rather than pub/sub: a subscribed connection cannot serve normal
        commands, so every waiter would need its own -- resource amplification
        under exactly the burst this exists to contain. A poll loop is also
        self-healing if a leader dies between writing and publishing.
        """
        if not self.single_flight_active:
            return None
        deadline = time.monotonic() + self.wait_seconds
        # Poll first, then sleep: the leader may have published during the
        # get -> acquire window, and sleeping first would charge every coalesced
        # request a poll interval it did not need.
        delay = self.poll_seconds
        while True:
            try:
                state, raw = await self._poll(
                    keys=[
                        self.key(tenant_id, request_hash),
                        self.lock_key(tenant_id, request_hash),
                    ],
                )
            except Exception:
                log.warning("cache poll failed; proceeding upstream", exc_info=True)
                CACHE_EVENTS.labels(event="error").inc()
                return None

            state = int(state)
            if state == 1:
                try:
                    hit = CachedResponse.from_json(raw)
                except (ValueError, KeyError):
                    CACHE_EVENTS.labels(event="error").inc()
                    return None
                CACHE_EVENTS.labels(event="coalesced").inc()
                CACHE_COST_AVOIDED.inc(hit.usd_avoided)
                return hit
            if state == -1:
                # Lock gone, nothing published: the leader failed or was refused.
                CACHE_EVENTS.labels(event="leader_abandoned").inc()
                return None
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(min(delay, max(0.0, deadline - time.monotonic())))
            # Backoff: a flat 20ms poll costs ~100 round trips per waiter, and
            # 50 waiters would put 5000 GETs on the Redis that also serves quota.
            delay = min(delay * 1.5, 0.2)

        # Leader is slower than the budget. Make the call; a duplicate is
        # cheaper than an unbounded stall.
        CACHE_EVENTS.labels(event="wait_expired").inc()
        return None

    async def get(
        self, tenant_id: str, request_hash: str, *, count: bool = True
    ) -> CachedResponse | None:
        """``count=False`` suppresses hit/miss accounting.

        The waiter polls this in a loop; counting every empty poll as a miss
        would inflate the miss total by the poll rate and make the hit rate a
        measure of how fast the loop spins.
        """
        if not self.enabled:
            return None
        try:
            raw = await self.redis.get(self.key(tenant_id, request_hash))
        except Exception:
            log.warning("cache read failed; treating as a miss", exc_info=True)
            CACHE_EVENTS.labels(event="error").inc()
            return None
        if raw is None:
            if count:
                CACHE_EVENTS.labels(event="miss").inc()
            return None
        try:
            hit = CachedResponse.from_json(raw)
        except (ValueError, KeyError):
            log.warning("cache entry was unreadable; treating as a miss")
            CACHE_EVENTS.labels(event="error").inc()
            return None
        if count:
            CACHE_EVENTS.labels(event="hit").inc()
            CACHE_COST_AVOIDED.inc(hit.usd_avoided)
        return hit

    async def put(self, tenant_id: str, request_hash: str, value: CachedResponse) -> None:
        """Store a response. Failure here is logged and dropped, never raised."""
        if not self.enabled:
            return
        try:
            await self.redis.set(self.key(tenant_id, request_hash), value.to_json(), ex=self.ttl)
            CACHE_EVENTS.labels(event="store").inc()
        except Exception:
            # The client already has its answer. Failing the request now, to
            # report that we could not write a copy of it to Redis, would be
            # absurd.
            log.warning("cache write failed; continuing", exc_info=True)
            CACHE_EVENTS.labels(event="error").inc()
