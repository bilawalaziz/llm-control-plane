"""Prompt embeddings, for semantic cache keys.

The exact-match cache asks "has anyone sent this request before?". A semantic
cache asks "has anyone sent a request that *means* this before?", and the only
way to ask that is to turn the prompt into a vector. That is the whole reason
this module exists, and it brings one cost with it that the README states next
to the hit rate: **every request that misses the exact cache pays an embedding
round trip before it can even look for a semantic hit.** On this host that is
~25 ms against a gateway whose entire measured stage budget is 4.25 ms.

Three decisions worth stating.

**It fails open, and a failure is a miss.** An embedding backend that is down,
slow, or answering nonsense must not fail the request; it must mean "no semantic
lookup this time". Same argument as ``cache.py``: a cache that is missing is not
an outage. The difference here is that the failure is *more* likely than a Redis
failure, because this call crosses a GPU.

**The same prefix goes on both sides.** ``nomic-embed-text`` is trained with task
prefixes, and both sides of a cache comparison are queries -- the new prompt and
a stored prompt. Embedding one side as a query and the other as a document would
degrade every comparison in the index silently, so the prefix is one setting
applied everywhere rather than a per-call argument.

**Vectors are unit-normalised here, once.** Cosine similarity then reduces to a
dot product, which is what makes an in-process search over the index affordable.
Ollama already normalises, but relying on that would make the search silently
wrong against any other embedding endpoint.

**Text is lower-cased before it is sent, and that is not cosmetic.** Measured on
this host against ``nomic-embed-text`` (nomic-bert, F16, Ollama 0.23.2): the
GGUF tokeniser does not apply the uncased-BERT lowercasing normalisation, so
**every capitalised token collapses to the same id**. ``"Cat"``, ``"Dog"``,
``"Microsoft"`` and ``"Zanzibar"`` all return *byte-identical* vectors. Two
prompts differing only in a capitalised entity are therefore the same string by
the time the model sees them:

    "What is the capital of Austria?"  vs  "What is the capital of Australia?"
        as written   -> cosine 1.000000   (identical vectors)
        lower-cased  -> cosine 0.779

A semantic cache built on the raw text would serve the answer for Australia to a
question about Austria **at any threshold**, because no threshold can separate
two identical vectors. ``self_check`` exists so that this cannot come back
silently: it is the one failure in this module that produces confident, wrong
answers rather than no answers.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time

import httpx

from .metrics import EMBEDDING_COALESCED, EMBEDDING_FAILURES, EMBEDDING_LATENCY

log = logging.getLogger(__name__)


def render_prompt(messages: list[dict]) -> str:
    """Flatten a chat request into the text whose meaning is being compared.

    Roles are included. "You are a terse assistant" and "You are a verbose
    assistant" ask for different answers to the same question, and a cache that
    embedded only the user turn would serve one for the other.
    """
    lines: list[str] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "")
        lines.append(f"{role}: {_content_text(message.get('content'))}")
    return "\n".join(lines)


def _content_text(content) -> str:
    """Text of a content field, which may be a string or OpenAI content parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        return " ".join(p for p in parts if p)
    if content is None:
        return ""
    return str(content)


def normalise(vector: list[float]) -> list[float] | None:
    """Scale to unit length. ``None`` for a zero or non-finite vector.

    A zero vector has no direction, so its cosine similarity to everything is
    either undefined or -- if computed anyway -- zero against every entry, which
    reads as "nothing is similar" rather than "this vector is unusable".
    """
    total = 0.0
    for value in vector:
        if not math.isfinite(value):
            return None
        total += value * value
    if total <= 0.0:
        return None
    scale = 1.0 / math.sqrt(total)
    return [value * scale for value in vector]


class EmbeddingClient:
    """One embedding endpoint, spoken to over Ollama's ``/api/embed``.

    Ollama rather than an OpenAI-compatible ``/v1/embeddings`` because the
    backends this gateway fronts are already Ollama, and pointing the cache at a
    hosted embedding API would put real spend behind a project whose costs are
    modelled throughout. ``base_url`` is configurable for the day that changes.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        timeout_s: float = 5.0,
        prefix: str = "search_query: ",
        lowercase: bool = True,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.prefix = prefix
        # Required for this model; see the module docstring. Configurable because
        # it is wrong for a *cased* embedding model, where capitalisation carries
        # meaning the model was trained to use.
        self.lowercase = lowercase
        self.timeout_s = timeout_s
        # One in-flight call per prepared text. See embed().
        self._in_flight: dict[str, asyncio.Task] = {}
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(connect=2.0, read=timeout_s, write=timeout_s, pool=timeout_s),
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def prepare(self, text: str) -> str:
        """The exact string the model will see.

        One place, so the prefix and the case normalisation cannot be applied to
        one side of a comparison and not the other -- which would not fail, it
        would just quietly stop matching.
        """
        return self.prefix + (text.lower() if self.lowercase else text)

    async def embed(self, text: str) -> list[float] | None:
        """Unit-normalised embedding of ``text``, or ``None`` if unavailable.

        Never raises. Every failure path returns None, is counted, and leaves the
        caller to treat the request as a semantic miss.

        **One call per prepared text at a time.** The gateway embeds before it
        takes the cache's single-flight lock, so the lock coalesced the upstream
        generation and did nothing about the embedding: measured at 8 concurrent
        identical misses, one generation and *eight* embedding round trips. On
        the semantic campaign the embedding is ~95% of what the layer costs, so
        the duplicates are most of the bill for the requests least likely to
        benefit -- and they arrive together precisely when the backend is busiest.

        Keyed on the **prepared** text rather than the raw one, so two prompts
        that differ only in case coalesce when ``lowercase`` is on. That is not
        an approximation: they are the same string by the time the model sees
        them, which is the whole reason ``prepare`` exists in one place.

        In-process, like the router's latency window and unlike ``quota.py``.
        Coalescing through Redis would need a round trip to save a round trip.
        Several workers therefore each embed once, which is a real limit and the
        right one to accept here.
        """
        if not text:
            return None
        prepared = self.prepare(text)
        existing = self._in_flight.get(prepared)
        if existing is not None:
            EMBEDDING_COALESCED.inc()
            # Shielded: this waiter being cancelled must not cancel the call the
            # other waiters are also on. The task is not ours to abandon.
            return await asyncio.shield(existing)

        task = asyncio.create_task(
            self._embed_prepared(prepared), name=f"embed-{hash(prepared) & 0xFFFF:04x}"
        )
        self._in_flight[prepared] = task
        task.add_done_callback(lambda _t: self._in_flight.pop(prepared, None))
        return await asyncio.shield(task)

    async def _embed_prepared(self, prepared: str) -> list[float] | None:
        """The round trip itself. ``prepared`` has already been through prepare()."""
        started = time.perf_counter()
        try:
            response = await self._client.post(
                "/api/embed", json={"model": self.model, "input": prepared}
            )
            if response.status_code >= 400:
                # A 404 here almost always means the model was never pulled, and
                # that is worth saying out loud rather than degrading quietly to
                # a cache that never hits.
                log.warning(
                    "embedding backend returned %d for model %r: %s",
                    response.status_code,
                    self.model,
                    response.text[:200],
                )
                EMBEDDING_FAILURES.labels(reason=f"http_{response.status_code}").inc()
                return None
            payload = response.json()
        except httpx.HTTPError as exc:
            log.warning("embedding call failed: %r", exc)
            EMBEDDING_FAILURES.labels(reason="transport").inc()
            return None
        except ValueError:
            EMBEDDING_FAILURES.labels(reason="decode").inc()
            return None
        finally:
            EMBEDDING_LATENCY.observe(time.perf_counter() - started)

        vectors = payload.get("embeddings")
        if not isinstance(vectors, list) or not vectors:
            EMBEDDING_FAILURES.labels(reason="empty").inc()
            return None
        raw = vectors[0]
        if not isinstance(raw, list) or not raw:
            EMBEDDING_FAILURES.labels(reason="empty").inc()
            return None
        unit = normalise([float(v) for v in raw])
        if unit is None:
            EMBEDDING_FAILURES.labels(reason="degenerate").inc()
        return unit

    async def warm(self) -> bool:
        """Load the model before it is in a request's path.

        A first call to a cold embedding model measured **2.3 s** on this host
        against ~25 ms warm. Without this, the first request after startup
        carries a two-second embedding call and any measurement taken over a
        short arm reports the model load as the semantic cache's cost.
        """
        return await self.embed("warm") is not None

    # Two prompts a working embedding model must tell apart. Deliberately the
    # shape the tokeniser defect destroys: identical but for one capitalised
    # entity, which is also the shape a cache confuses most expensively.
    CANARY_A = "What is the capital of Austria?"
    CANARY_B = "What is the capital of Australia?"
    # Comfortably above the 0.779 the working configuration measures for this
    # pair, and far below the 1.000000 the broken one returns. It is a
    # smoke test for a collapsed tokeniser, not a quality bar.
    CANARY_CEILING = 0.99

    async def self_check(self) -> tuple[bool, float | None]:
        """Does this backend actually distinguish two near-identical prompts?

        Returns (ok, similarity). ``None`` similarity means the check could not
        run at all, which is a different thing from failing it.

        This exists because the failure it detects is **silent and confident**.
        On this host the tokeniser maps every capitalised token to one id, so
        "capital of Austria" and "capital of Australia" embed identically -- and
        a cache would then serve one answer for the other at *any* threshold,
        with a 200 and nothing in the response to say so. Every other failure in
        this module degrades to "no semantic lookup"; only this one produces
        wrong answers, so only this one needs a probe rather than a metric.
        """
        first = await self.embed(self.CANARY_A)
        second = await self.embed(self.CANARY_B)
        if first is None or second is None:
            return False, None
        similarity = sum(x * y for x, y in zip(first, second, strict=True))
        return similarity < self.CANARY_CEILING, similarity
