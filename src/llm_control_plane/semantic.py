"""Nearest-neighbour lookup over stored prompts, on plain Redis.

`redis:7-alpine` has no vector search. RediSearch, Redis Stack and RedisVL all
exist and all mean running a different Redis than the one this project's compose
file starts, so the search is done here instead. That constraint shapes the whole
design, and the shape is worth stating because it is also the design's limit.

**The index is a dot product against every entry in a partition.** Vectors are
unit-normalised by ``embeddings.py``, so cosine similarity *is* the dot product,
and 512 x 768 floats is one small matrix multiply. The cost is linear in the
number of entries, which is why there is a ceiling on it rather than a hope.

**Each process keeps a replica, invalidated by a version counter.** Fetching the
partition on every request would move ~2 MB out of Redis per lookup at the
default ceiling -- a cache layer that costs more bandwidth than the answers it
saves. Instead the authoritative copy lives in Redis, each gateway keeps a local
copy plus the version it was built from, and a lookup is one `GET` of the
version in the steady state. A write bumps the version and every process reloads
once.

**A stale replica can only cause a miss, never a wrong answer.** The replica maps
a vector to a *request hash*; the answer itself is then fetched from the
exact-match cache by that hash. So an entry that expired underneath us produces
no answer and is dropped, and an entry this process has not seen yet is simply
not found. The failure mode is "less cache", which is the only acceptable one
for a layer that can otherwise serve the wrong answer.

**Partitioned by variant, never across.** Similarity is computed only between
requests that agree on model, temperature, max_tokens and the rest -- see
``hashing.variant_hash``. Two prompts meaning the same thing asked of two
different models are two different questions.
"""

from __future__ import annotations

import base64
import logging
import time
from dataclasses import dataclass, field

import numpy as np
from redis.asyncio import Redis

from .metrics import SEMANTIC_EVENTS, SEMANTIC_INDEX_SIZE

log = logging.getLogger(__name__)

VECTOR_DTYPE = np.float32


def encode_vector(vector: list[float]) -> str:
    """float32, base64. Half the bytes of JSON and exactly the precision needed.

    Text rather than raw bytes because the gateway's Redis client is created with
    ``decode_responses=True`` and is shared with the quota, rate-limit and cache
    paths. A second binary connection would save 33% of a transfer that happens
    only on a version change -- not worth another connection to explain.
    """
    return base64.b64encode(np.asarray(vector, dtype=VECTOR_DTYPE).tobytes()).decode()


def decode_vector(raw: str) -> np.ndarray:
    return np.frombuffer(base64.b64decode(raw), dtype=VECTOR_DTYPE)


# Add a vector, stamp its insertion order, bound the partition, and bump the
# version -- in one round trip, because a reader that saw the new version before
# the new vector would rebuild its replica without the entry it was told about
# and then never look again until the next write.
#
# The trim is by insertion order rather than by use: tracking last-hit time would
# mean a write on every read, which is a lot of Redis traffic to protect an
# approximation of value. Oldest-first is the honest cheap policy.
ADD_LUA = """
local vectors = KEYS[1]
local order   = KEYS[2]
local version = KEYS[3]
local hash    = ARGV[1]
local vector  = ARGV[2]
local now     = ARGV[3]
local maximum = tonumber(ARGV[4])
local ttl     = tonumber(ARGV[5])

redis.call('HSET', vectors, hash, vector)
redis.call('ZADD', order, now, hash)

local excess = redis.call('ZCARD', order) - maximum
if excess > 0 then
  local stale = redis.call('ZRANGE', order, 0, excess - 1)
  for _, member in ipairs(stale) do
    redis.call('HDEL', vectors, member)
  end
  redis.call('ZREMRANGEBYRANK', order, 0, excess - 1)
end

-- The whole partition expires as a unit and the clock restarts on every write.
-- Per-field TTLs would let the order set and the vector map disagree about what
-- exists, and the two disagreeing is how a replica ends up pointing at nothing.
redis.call('EXPIRE', vectors, ttl)
redis.call('EXPIRE', order, ttl)
redis.call('EXPIRE', version, ttl)
return redis.call('INCR', version)
"""


@dataclass
class Replica:
    """One partition, as this process last saw it."""

    version: int
    hashes: list[str] = field(default_factory=list)
    # (n, dims) matrix, one unit vector per row. Held as one array rather than a
    # list so the search is a single BLAS call instead of a Python loop; at 512
    # entries the difference is ~0.2 ms against ~25 ms.
    matrix: np.ndarray | None = None

    def nearest(self, vector: np.ndarray) -> tuple[str, float] | None:
        if self.matrix is None or not len(self.hashes):
            return None
        scores = self.matrix @ vector
        best = int(np.argmax(scores))
        return self.hashes[best], float(scores[best])


class SemanticIndex:
    """Prompt vectors for one cache scope, searched in-process."""

    def __init__(
        self, redis: Redis, *, prefix: str = "lcp:semantic", scope: str = "tenant",
        ttl_seconds: int = 3600, max_entries: int = 512,
    ) -> None:
        self.redis = redis
        self.prefix = prefix
        self.scope = scope
        self.ttl = ttl_seconds
        self.max_entries = max_entries
        self._replicas: dict[str, Replica] = {}
        self._add = redis.register_script(ADD_LUA)

    # -- keys -----------------------------------------------------------------

    def partition(self, tenant_id: str, variant: str) -> str:
        """One partition per (scope, variant). See the module docstring.

        Scoping matches ``cache.py`` deliberately: if tenant A's *answers* are
        not visible to tenant B, neither are A's prompts. A shared index would
        leak the shape of one tenant's traffic through another's hit rate even
        if the answer itself were fetched under the right scope.
        """
        if self.scope == "global":
            return f"{self.prefix}:global:{variant}"
        return f"{self.prefix}:t:{tenant_id}:{variant}"

    def _keys(self, tenant_id: str, variant: str) -> tuple[str, str, str]:
        base = self.partition(tenant_id, variant)
        return f"{base}:vec", f"{base}:ord", f"{base}:ver"

    # -- writing --------------------------------------------------------------

    async def add(
        self, tenant_id: str, variant: str, request_hash: str, vector: list[float]
    ) -> None:
        """Record that ``request_hash`` answers a prompt shaped like ``vector``.

        Never raises. An index write that fails leaves the exact-match entry in
        place and costs a future semantic hit, which is the same trade the rest
        of the cache makes.
        """
        vectors, order, version = self._keys(tenant_id, variant)
        try:
            await self._add(
                keys=[vectors, order, version],
                args=[request_hash, encode_vector(vector), time.time(),
                      self.max_entries, self.ttl],
            )
            SEMANTIC_EVENTS.labels(event="store").inc()
        except Exception:
            log.warning("semantic index write failed; continuing", exc_info=True)
            SEMANTIC_EVENTS.labels(event="error").inc()

    # -- reading --------------------------------------------------------------

    async def nearest(
        self, tenant_id: str, variant: str, vector: list[float]
    ) -> tuple[str, float] | None:
        """Closest stored prompt in this partition, as (request_hash, cosine).

        ``None`` means there was nothing to compare against or the lookup could
        not run -- both of which the caller treats as a miss.
        """
        try:
            replica = await self._replica(tenant_id, variant)
        except Exception:
            log.warning("semantic index read failed; treating as a miss", exc_info=True)
            SEMANTIC_EVENTS.labels(event="error").inc()
            return None
        if replica is None:
            return None
        return replica.nearest(np.asarray(vector, dtype=VECTOR_DTYPE))

    async def _replica(self, tenant_id: str, variant: str) -> Replica | None:
        """The local copy, rebuilt only when Redis says it changed.

        One ``GET`` in the steady state. The alternative -- fetching the
        partition every lookup -- moves ~2 MB per request at the default
        ceiling, which would make the cache cost more traffic than it saves.
        """
        vectors, _order, version_key = self._keys(tenant_id, variant)
        raw_version = await self.redis.get(version_key)
        if raw_version is None:
            # No partition at all. Drop any replica we hold: the partition
            # expired, and answering from a copy of something Redis no longer
            # has is how a cache outlives its own TTL.
            self._replicas.pop(vectors, None)
            return None
        version = int(raw_version)

        cached = self._replicas.get(vectors)
        if cached is not None and cached.version == version:
            return cached

        stored = await self.redis.hgetall(vectors)
        SEMANTIC_EVENTS.labels(event="index_reload").inc()
        hashes = list(stored)
        matrix = (
            np.vstack([decode_vector(stored[h]) for h in hashes])
            if hashes else None
        )
        replica = Replica(version=version, hashes=hashes, matrix=matrix)
        self._replicas[vectors] = replica
        SEMANTIC_INDEX_SIZE.labels(scope=self.scope).set(len(hashes))
        return replica

    async def forget(self, tenant_id: str, variant: str, request_hash: str) -> None:
        """Drop one entry whose answer is gone from the exact-match cache.

        Called when a semantic match points at a hash the answer store no longer
        holds -- the answer's TTL expired while the vector's had not. Without
        this the same dead entry is the nearest neighbour on every subsequent
        lookup, and each one pays the full search to find nothing.
        """
        vectors, order, version = self._keys(tenant_id, variant)
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.hdel(vectors, request_hash)
                pipe.zrem(order, request_hash)
                pipe.incr(version)
                await pipe.execute()
            SEMANTIC_EVENTS.labels(event="forgotten").inc()
        except Exception:
            log.warning("semantic index forget failed; continuing", exc_info=True)
            SEMANTIC_EVENTS.labels(event="error").inc()
