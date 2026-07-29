"""Canonical request hashing.

Used for two things that happen to want the same value: the decision log's
redacted stand-in for the prompt, and (later) the exact-match cache key.

Canonicalisation matters. ``{"model": x, "messages": y}`` and
``{"messages": y, "model": x}`` are the same request, and a cache that misses on
key order is a cache that does nothing. Only the fields that change the model's
output are included -- ``user`` and ``stream`` do not, so two callers asking the
same question share a cache entry.
"""

from __future__ import annotations

import hashlib
import json

# Fields that affect the generated tokens. Anything not listed here is excluded
# from the hash on purpose; add to this list rather than passing the whole body.
SEMANTIC_FIELDS = (
    "model",
    "messages",
    "temperature",
    "top_p",
    "max_tokens",
    "stop",
    "presence_penalty",
    "frequency_penalty",
    "seed",
    "response_format",
    "tools",
    "tool_choice",
)


def canonical_request(payload: dict) -> dict:
    return {k: payload[k] for k in SEMANTIC_FIELDS if k in payload and payload[k] is not None}


def request_hash(payload: dict) -> str:
    """SHA-256 over the canonicalised request. Never reversible to the prompt."""
    canonical = json.dumps(canonical_request(payload), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()
