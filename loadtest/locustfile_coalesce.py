"""Semantic coalescing: paraphrases arriving *while* a near-enough one is generating.

Every other campaign here varies volume or repeat rate. This one varies
**arrival timing**, because that is the only thing coalescing responds to. The
semantic cache cannot cover this window at all: nothing is stored until the
leader finishes, so a paraphrase that arrives mid-generation misses the index and
starts a second generation. Coalescing is the layer that closes it.

The workload fires in **waves**. All users wake on the same wall-clock boundary,
each takes a different wording of the same family, and the wave ends before the
next begins. One family per wave, used once per arm: a family asked twice would
be answered by the semantic *cache* on its second outing, which is a different
feature and would inflate this one's result.

**Stagger is the independent variable, and the reason this campaign exists.**
The in-flight registry is announced by the leader after it starts generating, so
paraphrases arriving genuinely simultaneously all find it empty and all generate
-- the best-effort limit the docs claim. A campaign run at one arrival spread
would confirm whichever half of that the spread happened to hit, so the arms
sweep it: 0 ms (worst case), then two spreads that give a leader time to
announce.

    LOADTEST_STAGGER_MS=250 locust -f loadtest/locustfile_coalesce.py ...

Driven by run_coalesce.sh, which owns the arms.
"""

from __future__ import annotations

import itertools
import os
import time

from chat_user import StreamingChatUser
from common import (
    DIRECT_MODEL,
    GATEWAY_BASE,
    OLLAMA_BASE,
    PARAPHRASE_FAMILIES,
    warm_models,
)
from locust import constant, events
from locust.exception import StopUser

EMBEDDING_MODEL = os.environ.get("LCP_EMBEDDING_MODEL", "nomic-embed-text")

# Seconds per wave. Must exceed one generation comfortably: if the next wave
# starts while the previous leader is still streaming, two families are in
# flight at once and the arm stops measuring one thing.
WAVE_SECONDS = float(os.environ.get("LOADTEST_WAVE_SECONDS", "12"))

# Spread between users within a wave. 0 makes every arrival simultaneous, which
# is the case coalescing is documented not to catch.
STAGGER_MS = float(os.environ.get("LOADTEST_STAGGER_MS", "250"))

_next_index = itertools.count()


@events.test_start.add_listener
def _warm(environment, **_kwargs) -> None:
    families = len(PARAPHRASE_FAMILIES)
    print(
        f"[workload] {families} families, one per wave, {WAVE_SECONDS}s waves, "
        f"stagger {STAGGER_MS}ms between users",
        flush=True,
    )
    warm_models(OLLAMA_BASE, [DIRECT_MODEL])
    _warm_embedder()


def _warm_embedder() -> None:
    """Cold, the embedder costs seconds; every one would land in the semantic stage."""
    import requests

    started = time.perf_counter()
    try:
        response = requests.post(
            f"{OLLAMA_BASE}/api/embed",
            json={"model": EMBEDDING_MODEL, "input": "warmup"},
            timeout=120,
        )
        response.raise_for_status()
    except Exception as exc:  # noqa: BLE001 - a warm-up failure is worth seeing
        print(f"[warmup] embedding model {EMBEDDING_MODEL} failed: {exc!r}", flush=True)
        return
    print(f"[warmup] {EMBEDDING_MODEL}: cold={time.perf_counter() - started:.2f}s", flush=True)


class CoalesceUser(StreamingChatUser):
    base_url = GATEWAY_BASE
    model = DIRECT_MODEL
    label = os.environ.get("LOADTEST_LABEL", "coalesce")
    wait_time = constant(0)

    def on_start(self) -> None:
        super().on_start()
        # A stable index per user: it selects both the wording this user asks and
        # its position in the stagger, so user 0 is always the leader.
        self.index = next(_next_index)
        self._started_at = time.time()

    def auth_headers(self) -> dict:
        token = os.environ.get("LOADTEST_TOKEN")
        return {"Authorization": f"Bearer {token}"} if token else {}

    def pick_prompt(self) -> str:
        """Block until this user's slot in the next wave, then take its wording.

        The hook, deliberately, rather than an override of the task itself:
        locust resolves tasks to function objects and accumulates them across
        base classes, so a task override is registered wrongly or twice and the
        wave logic silently never runs. See ``StreamingChatUser.pick_prompt``.

        Blocking here is what makes a wave a wave. Each call returns exactly one
        prompt, so each user issues exactly one request per wave.
        """
        elapsed = time.time() - self._started_at
        wave = int(elapsed // WAVE_SECONDS) + 1
        if wave >= len(PARAPHRASE_FAMILIES):
            # Out of unused families. Retire rather than wrap: a repeated family
            # is answered by the semantic *cache*, which is a different feature.
            raise StopUser()

        boundary = self._started_at + wave * WAVE_SECONDS + self.index * STAGGER_MS / 1000.0
        delay = boundary - time.time()
        if delay > 0:
            time.sleep(delay)

        family = PARAPHRASE_FAMILIES[wave]
        # Distinct wording per user. More users than wordings would put two on
        # the same string, which the *exact* cache would answer -- a different
        # feature, and one that would read as a coalescing win.
        return family[self.index % len(family)]
