"""Shared helpers for the load tests.

Two things in here matter more than they look:

1. ``warm_models`` — a first call to a model on this host loads it from disk into
   VRAM and takes tens of seconds. Measuring that as "latency" would be a lie.
   Every locustfile calls this on ``test_start`` before a single sample is taken.
2. ``PROMPTS`` — a fixed corpus with ``temperature=0`` so runs are comparable.
   The corpus rotates so that we are not accidentally measuring a prompt-cache
   hit on the backend for the whole run.
"""

from __future__ import annotations

import json
import os
import time

import requests

OLLAMA_BASE = os.environ.get("LOADTEST_OLLAMA_BASE", "http://localhost:11434")
GATEWAY_BASE = os.environ.get("LOADTEST_GATEWAY_BASE", "http://localhost:8080")

# The single hardcoded backend for the step-1 direct baseline.
DIRECT_MODEL = os.environ.get("LOADTEST_MODEL", "llama3.2:1b")

# Capped low and identical across every run so that output length is not a
# confounder between the direct and the through-gateway measurement.
MAX_TOKENS = int(os.environ.get("LOADTEST_MAX_TOKENS", "64"))

PROMPTS: list[str] = [
    "In one sentence, what is a load balancer?",
    "In one sentence, what is a circuit breaker in distributed systems?",
    "In one sentence, what does a reverse proxy do?",
    "In one sentence, what is exponential backoff?",
    "In one sentence, what is a token bucket rate limiter?",
    "In one sentence, what is a read replica?",
    "In one sentence, what is idempotency?",
    "In one sentence, what is a bloom filter?",
]


# How many DISTINCT prompts the workload draws from. The corpus above has 8, so
# a campaign of a few hundred requests is almost entirely repeats -- which makes
# any cache hit rate measured against it a property of this list, not of the
# cache. Set LOADTEST_UNIQUE_PROMPTS to vary the repeat rate deliberately and
# report the hit rate as a function of it.
UNIQUE_PROMPTS = int(os.environ.get("LOADTEST_UNIQUE_PROMPTS", "0"))


# Paraphrase families, for the semantic-cache campaign. Each entry is one
# information need written five ways, so an exact-match cache sees five distinct
# keys and a semantic cache should see one.
#
# This is the only workload in the repo where the *wording* is the variable
# rather than the volume, and it has to be built rather than generated: the
# "(variant N)" suffix that widens the pool above produces strings that are
# ~0.99 similar to each other, so a semantic cache would collapse them all and
# report a hit rate that measured the suffix rather than the feature.
PARAPHRASE_FAMILIES: list[list[str]] = [
    [
        "In one sentence, what is a load balancer?",
        "In one sentence, what does a load balancer do?",
        "Briefly, what is a load balancer?",
        "In one sentence, explain what load balancers are for.",
        "What is a load balancer? Answer in one sentence.",
    ],
    [
        "In one sentence, what is a circuit breaker in distributed systems?",
        "In one sentence, what does a circuit breaker do in a distributed system?",
        "Briefly, what is a distributed-systems circuit breaker?",
        "In one sentence, explain the circuit breaker pattern.",
        "What is a circuit breaker in distributed systems? One sentence please.",
    ],
    [
        "In one sentence, what does a reverse proxy do?",
        "In one sentence, what is a reverse proxy?",
        "Briefly, what is the job of a reverse proxy?",
        "In one sentence, explain what a reverse proxy is for.",
        "What does a reverse proxy do? Answer in a single sentence.",
    ],
    [
        "In one sentence, what is exponential backoff?",
        "In one sentence, what does exponential backoff mean?",
        "Briefly, what is exponential backoff?",
        "In one sentence, explain the exponential backoff strategy.",
        "What is exponential backoff? One sentence.",
    ],
    [
        "In one sentence, what is a token bucket rate limiter?",
        "In one sentence, how does a token bucket rate limiter work?",
        "Briefly, what is a token bucket rate limiter?",
        "In one sentence, explain token bucket rate limiting.",
        "What is a token bucket rate limiter? Answer in one sentence.",
    ],
    [
        "In one sentence, what is a read replica?",
        "In one sentence, what does a read replica do?",
        "Briefly, what is a read replica?",
        "In one sentence, explain what read replicas are for.",
        "What is a read replica? One sentence please.",
    ],
    [
        "In one sentence, what is idempotency?",
        "In one sentence, what does idempotent mean?",
        "Briefly, what is idempotency?",
        "In one sentence, explain the idea of idempotency.",
        "What is idempotency? Answer in a single sentence.",
    ],
    [
        "In one sentence, what is a bloom filter?",
        "In one sentence, what does a bloom filter do?",
        "Briefly, what is a bloom filter?",
        "In one sentence, explain what bloom filters are for.",
        "What is a bloom filter? One sentence.",
    ],
]

# How many families the workload draws from, and how many wordings of each. The
# product is the number of distinct cache keys; the first number alone is the
# number of distinct *questions*, and the gap between them is exactly what the
# semantic layer is being asked to close.
PARAPHRASE_FAMILY_COUNT = int(os.environ.get("LOADTEST_FAMILIES", "8"))
PARAPHRASE_PER_FAMILY = int(os.environ.get("LOADTEST_PARAPHRASES", "5"))


def paraphrase_pool() -> list[str]:
    families = PARAPHRASE_FAMILIES[:PARAPHRASE_FAMILY_COUNT]
    return [wording for family in families for wording in family[:PARAPHRASE_PER_FAMILY]]


def prompt_pool() -> list[str]:
    """The corpus, widened to UNIQUE_PROMPTS distinct entries if asked.

    Widened by suffixing an index rather than by writing more questions: the
    point is to control how often a request repeats, and a suffix changes the
    cache key without changing the shape or cost of the work.
    """
    if UNIQUE_PROMPTS <= 0:
        return list(PROMPTS)
    return [f"{PROMPTS[i % len(PROMPTS)]} (variant {i})" for i in range(UNIQUE_PROMPTS)]


def chat_payload(model: str, prompt: str, *, stream: bool) -> dict:
    return {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": MAX_TOKENS,
        "temperature": 0.0,
        "stream": stream,
    }


def warm_models(
    base_url: str,
    models: list[str],
    *,
    headers: dict | None = None,
    rounds: int = 3,
    timeout: float = 300.0,
) -> dict[str, list[float]]:
    """Call every model until it is resident, printing cold vs warm timings.

    Returns {model: [latency_per_round]} so the caller can log the evidence that
    warming actually happened. The first entry is the cold-start cost.
    """
    out: dict[str, list[float]] = {}
    for model in models:
        timings: list[float] = []
        for _ in range(rounds):
            started = time.perf_counter()
            resp = requests.post(
                f"{base_url}/v1/chat/completions",
                json=chat_payload(model, "warmup: reply with the single word ok", stream=False),
                headers=headers or {},
                timeout=timeout,
            )
            elapsed = time.perf_counter() - started
            resp.raise_for_status()
            timings.append(elapsed)
        out[model] = timings
        print(
            f"[warmup] {model}: cold={timings[0]:.2f}s "
            f"warm={min(timings[1:]):.2f}s..{max(timings[1:]):.2f}s",
            flush=True,
        )
    return out


def iter_sse_content(resp: requests.Response, answered_by: set[str] | None = None):
    """Yield content deltas, adding each chunk's `model` to ``answered_by`` if given."""
    for raw in resp.iter_lines():
        if not raw:
            continue
        line = raw.decode() if isinstance(raw, bytes) else raw
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            return
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue
        if answered_by is not None and chunk.get("model"):
            answered_by.add(chunk["model"])
        for choice in chunk.get("choices", []):
            delta = choice.get("delta") or {}
            piece = delta.get("content")
            if piece:
                yield piece
