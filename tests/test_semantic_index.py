"""The vector index, against real Redis.

The interesting assertions are not "it finds the nearest vector". They are the
properties that keep a *wrong* answer off the wire:

* similarity is never computed across models or generation parameters,
* tenants do not search each other's prompts,
* a replica that has gone stale produces a miss and not an answer,
* the partition stays bounded, so the search cost stays bounded with it.
"""

from __future__ import annotations

import math

import pytest
from redis.asyncio import Redis

from llm_control_plane.hashing import variant_hash
from llm_control_plane.semantic import SemanticIndex, decode_vector, encode_vector

REDIS_URL = "redis://localhost:6380/0"
PREFIX = "lcp:semtest"


@pytest.fixture
async def index():
    """A fresh index on a prefix the suite owns, cleaned either side.

    The response-cache fixture in conftest only sweeps ``lcp:cache:*``; these
    keys would otherwise survive the process and make the second run of the
    suite disagree with the first.
    """
    redis = Redis.from_url(REDIS_URL, decode_responses=True)

    async def sweep() -> None:
        keys = [key async for key in redis.scan_iter(match=f"{PREFIX}:*")]
        if keys:
            await redis.delete(*keys)

    await sweep()
    try:
        yield SemanticIndex(redis, prefix=PREFIX, ttl_seconds=60, max_entries=4)
    finally:
        await sweep()
        await redis.aclose()


def unit(*values: float) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values)) or 1.0
    return [v / norm for v in values]


NORTH = unit(1.0, 0.0, 0.0)
NEAR_NORTH = unit(0.98, 0.2, 0.0)
EAST = unit(0.0, 1.0, 0.0)


# -- round trip --------------------------------------------------------------


def test_a_vector_survives_encoding():
    original = unit(0.3, -0.5, 0.81)
    restored = decode_vector(encode_vector(original))
    assert restored.tolist() == pytest.approx(original, abs=1e-6)


async def test_the_nearest_entry_is_returned_with_its_similarity(index):
    await index.add("acme", "v1", "hash-north", NORTH)
    await index.add("acme", "v1", "hash-east", EAST)

    found = await index.nearest("acme", "v1", NEAR_NORTH)

    assert found is not None
    request_hash, similarity = found
    assert request_hash == "hash-north"
    assert similarity == pytest.approx(0.98, abs=0.01)


async def test_an_empty_partition_is_a_miss(index):
    assert await index.nearest("acme", "v1", NORTH) is None


# -- what must never be compared ---------------------------------------------


async def test_similarity_is_never_computed_across_variants(index):
    """A phi3 answer is not a qwen answer, and 64 tokens is not 512.

    The prompts here are *identical*; only the variant differs. If the partition
    key were not part of the lookup this would return a hit, and the caller would
    receive an answer generated under parameters it did not ask for.
    """
    await index.add("acme", variant_hash({"model": "qwen"}), "hash-qwen", NORTH)

    found = await index.nearest("acme", variant_hash({"model": "phi3"}), NORTH)

    assert found is None


async def test_tenants_do_not_search_each_other_by_default(index):
    """If A's answers are not visible to B, neither are A's prompts.

    A shared index leaks the shape of one tenant's traffic through another's hit
    rate even when the answer itself is fetched under the right scope.
    """
    await index.add("tenant-a", "v1", "hash-a", NORTH)

    assert await index.nearest("tenant-b", "v1", NORTH) is None
    assert index.partition("tenant-a", "v1") != index.partition("tenant-b", "v1")


async def test_global_scope_shares_one_partition():
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    shared = SemanticIndex(redis, prefix=PREFIX, scope="global")
    try:
        assert shared.partition("tenant-a", "v1") == shared.partition("tenant-b", "v1")
    finally:
        await redis.aclose()


# -- the replica -------------------------------------------------------------


async def test_a_write_is_visible_to_a_reader_that_already_has_a_replica(index):
    """The version counter's whole job.

    The reader here has a warm replica from the first lookup. Without the bump,
    it would keep answering from that copy and never see anything added
    afterwards -- a cache that stops learning the moment it is first used.
    """
    await index.add("acme", "v1", "hash-east", EAST)
    assert (await index.nearest("acme", "v1", NORTH))[0] == "hash-east"

    await index.add("acme", "v1", "hash-north", NORTH)

    found = await index.nearest("acme", "v1", NORTH)
    assert found[0] == "hash-north"


async def test_the_replica_is_not_rebuilt_when_nothing_changed(index):
    """One GET in the steady state, not a partition transfer per request.

    Fetching every vector on every lookup would move megabytes out of Redis per
    request at the default ceiling, which would cost more traffic than the
    answers it saves.
    """
    await index.add("acme", "v1", "hash-north", NORTH)
    await index.nearest("acme", "v1", NORTH)

    before = index._replicas[index._keys("acme", "v1")[0]]
    await index.nearest("acme", "v1", NEAR_NORTH)
    after = index._replicas[index._keys("acme", "v1")[0]]

    assert before is after, "the replica was rebuilt without a version change"


async def test_an_expired_partition_drops_the_replica_rather_than_answering(index):
    """A cache must not outlive its own TTL.

    Redis losing the partition -- expiry, eviction, a flush -- must mean the next
    lookup finds nothing, not that this process keeps serving from a copy of
    something that no longer exists.
    """
    await index.add("acme", "v1", "hash-north", NORTH)
    await index.nearest("acme", "v1", NORTH)

    vectors, order, version = index._keys("acme", "v1")
    await index.redis.delete(vectors, order, version)

    assert await index.nearest("acme", "v1", NORTH) is None


# -- bounds ------------------------------------------------------------------


async def test_the_partition_stays_within_its_ceiling(index):
    """The search is linear in entry count, so the count is bounded, not hoped at.

    ``max_entries`` is 4 in this fixture. Ten writes must leave four.
    """
    for i in range(10):
        await index.add("acme", "v1", f"hash-{i}", unit(1.0, i / 10, 0.0))

    vectors, order, _ = index._keys("acme", "v1")
    assert await index.redis.hlen(vectors) == 4
    assert await index.redis.zcard(order) == 4


async def test_the_oldest_entries_are_the_ones_dropped(index):
    for i in range(6):
        await index.add("acme", "v1", f"hash-{i}", unit(1.0, i / 10, 0.0))

    vectors, _, _ = index._keys("acme", "v1")
    remaining = set(await index.redis.hkeys(vectors))
    assert remaining == {"hash-2", "hash-3", "hash-4", "hash-5"}


async def test_forget_removes_an_entry_and_invalidates_every_replica(index):
    """Called when a match points at an answer the exact cache no longer holds.

    Without it the same dead entry is the nearest neighbour on every subsequent
    lookup, and each one pays the full search to find nothing.
    """
    await index.add("acme", "v1", "hash-north", NORTH)
    await index.nearest("acme", "v1", NORTH)

    await index.forget("acme", "v1", "hash-north")

    assert await index.nearest("acme", "v1", NORTH) is None


# -- availability ------------------------------------------------------------


async def test_a_broken_index_is_a_miss_and_never_an_outage():
    """Same contract as the exact-match cache: down means missing, not failing."""
    unreachable = Redis.from_url("redis://127.0.0.1:1/0", decode_responses=True)
    index = SemanticIndex(unreachable, prefix=PREFIX)

    assert await index.nearest("acme", "v1", NORTH) is None
    await index.add("acme", "v1", "hash-north", NORTH)      # must not raise
    await index.forget("acme", "v1", "hash-north")          # must not raise
