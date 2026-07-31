"""Semantic-cache campaign: the same questions, asked in different words.

The workload is the variable here, not the volume. Every other campaign in this
repo varies how *often* traffic repeats; this one holds that fixed and varies
whether a repeat is word-for-word. Eight information needs, five wordings each,
so an exact-match cache sees 40 distinct keys and a perfect semantic cache would
see 8.

The gap between 40 and 8 is the entire value of the feature, and the arms in
``run_semantic.sh`` measure how much of it a real embedding model at a measured
threshold actually closes.
"""

from __future__ import annotations

import os

from chat_user import StreamingChatUser
from common import DIRECT_MODEL, GATEWAY_BASE, OLLAMA_BASE, paraphrase_pool, warm_models
from locust import constant, events

EMBEDDING_MODEL = os.environ.get("LCP_EMBEDDING_MODEL", "nomic-embed-text")


@events.test_start.add_listener
def _warm(environment, **_kwargs) -> None:
    pool = paraphrase_pool()
    print(
        f"[workload] {len(pool)} distinct prompts across "
        f"{len(pool) // int(os.environ.get('LOADTEST_PARAPHRASES', '5'))} families",
        flush=True,
    )
    warm_models(OLLAMA_BASE, [DIRECT_MODEL])
    # The embedding model needs warming too, and it is easy to forget because it
    # is not the model under test. Cold it costs 2.3s against ~25ms warm, and
    # every one of those seconds would be attributed to the semantic stage.
    _warm_embedder()


def _warm_embedder() -> None:
    import time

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
    print(
        f"[warmup] {EMBEDDING_MODEL}: cold={time.perf_counter() - started:.2f}s",
        flush=True,
    )


class SemanticUser(StreamingChatUser):
    base_url = GATEWAY_BASE
    model = DIRECT_MODEL
    label = os.environ.get("LOADTEST_LABEL", "semantic")
    wait_time = constant(0)

    def on_start(self) -> None:
        super().on_start()
        # Replace the repeat-rate corpus with the paraphrase one. Done here
        # rather than by changing prompt_pool() so every other campaign keeps
        # drawing from exactly the corpus its published numbers were taken with.
        self._prompts = paraphrase_pool()

    def auth_headers(self) -> dict:
        token = os.environ.get("LOADTEST_TOKEN")
        return {"Authorization": f"Bearer {token}"} if token else {}
