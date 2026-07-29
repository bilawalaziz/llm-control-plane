"""Pre-flight token estimation.

This estimate is **wrong by construction** and the project says so rather than
pretending otherwise. ``tiktoken``'s ``cl100k_base`` is OpenAI's tokeniser;
llama, phi and mistral use their own vocabularies and will not agree with it.
The estimate exists to answer "roughly how much could this cost?" before
committing to the call -- not to be exact.

Two things follow, and both are implemented:

* Reserve the **worst case** (estimated prompt + the capped maximum output), so
  an estimate that is low on the prompt still cannot admit a request that blows
  the ceiling by much.
* **Measure the error.** Every request records the estimate alongside the real
  count from the upstream usage chunk, so the error distribution is a number in
  the README rather than a hand-wave. See ``scripts/estimate_error.py``.
"""

from __future__ import annotations

import functools
import logging

import tiktoken

log = logging.getLogger(__name__)

# Per-message framing overhead in the OpenAI chat format: role, separators and
# the priming tokens for the reply. Close enough for a reservation, and its
# inaccuracy is part of what the error distribution measures.
TOKENS_PER_MESSAGE = 4
TOKENS_PER_REPLY_PRIMER = 3


@functools.lru_cache(maxsize=8)
def _encoding(name: str):
    return tiktoken.get_encoding(name)


def estimate_prompt_tokens(messages: list[dict], encoding_name: str = "cl100k_base") -> int:
    """Estimated prompt tokens for an OpenAI-format message list."""
    encoding = _encoding(encoding_name)
    total = TOKENS_PER_REPLY_PRIMER
    for message in messages:
        total += TOKENS_PER_MESSAGE
        for key, value in message.items():
            if key == "role":
                total += len(encoding.encode(str(value)))
            elif key == "content":
                total += _encode_content(encoding, value)
            elif key == "name":
                total += len(encoding.encode(str(value))) + 1
    return total


def _encode_content(encoding, content) -> int:
    if content is None:
        return 0
    if isinstance(content, str):
        return len(encoding.encode(content))
    if isinstance(content, list):
        # Multimodal content parts. Only the text parts are countable here; an
        # image part's token cost depends on the model, so it is not guessed.
        return sum(
            len(encoding.encode(part.get("text", "")))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return len(encoding.encode(str(content)))


def effective_max_tokens(requested: int | None, *caps: int | None) -> int:
    """The smallest of what was asked for and every cap that applies.

    A request that omits ``max_tokens`` is not unbounded -- it takes the cap.
    Leaving it unbounded is how one request eats a month of budget.
    """
    limits = [c for c in caps if c is not None and c > 0]
    if requested is not None and requested > 0:
        limits.append(int(requested))
    if not limits:
        raise ValueError("no max_tokens cap configured")
    return min(limits)
