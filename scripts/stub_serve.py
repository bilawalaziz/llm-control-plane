"""Run the gateway against a fake backend, so the demo needs no GPU.

    .venv/bin/python scripts/stub_serve.py     # or: make run-stub

Everything above the backend is real — auth, policy, admission, the limits, the
caches, the decision log, `/ops`, `/metrics`. Only the inference is fake, and it
is the **same fake the test suite runs against** rather than a second one written
for the demo. A second stub would be a second thing to keep in step with the
gateway's expectations, and it would drift in the direction nobody notices: the
demo would keep working after the real path stopped.

What this is *not*: a measurement. Latency here is `asyncio.sleep`, and token
counts are whatever the stub was told to return. Every number the campaigns
publish came from real models on real hardware — see `rules/measurement.md`.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# `tests/` is not a package and is not installed. Importing the stub from there
# is deliberate: see the module docstring on why this is one stub rather than two.
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from stub_backend import StubBackend  # noqa: E402

# Long enough that the latency panels have something to draw and short enough
# that the demo narrative finishes while somebody is still watching. A real
# generation on this host is ~1.2 s; this is deliberately not that, because a
# fake backend that imitated the real latency would invite the numbers to be
# quoted.
FIRST_CHUNK_DELAY_S = 0.15
INTER_CHUNK_DELAY_S = 0.01

ANSWER = [
    "This",
    " answer",
    " came",
    " from",
    " a",
    " stub",
    " backend",
    ",",
    " not",
    " a",
    " model",
    ".",
]


def main() -> int:
    stub = StubBackend(name="demo")
    stub.tokens = ANSWER
    stub.prompt_tokens = 64
    stub.first_chunk_delay = FIRST_CHUNK_DELAY_S
    stub.inter_chunk_delay = INTER_CHUNK_DELAY_S
    stub.start()

    # Both generation and embeddings. One base URL covers every backend spec,
    # and the stub serves `/api/embed` as well, so the semantic cache works here
    # too rather than silently doing nothing.
    os.environ["LCP_OLLAMA_BASE_URL"] = stub.base_url
    # setdefault, not assignment: an operator who exported one of these meant it.
    os.environ.setdefault("LCP_OPS_DASHBOARD_ENABLED", "true")
    os.environ.setdefault("LCP_CACHE_ENABLED", "true")
    # A local demonstration, signed with the same secret `mint_token.py` uses.
    os.environ.setdefault("LCP_ALLOW_DEV_JWT_SECRET", "true")

    # Imported after the environment is set. `get_settings` is `lru_cache`d, so
    # the first read wins and an import at module scope would have already made it.
    from llm_control_plane.config import get_settings  # noqa: PLC0415
    from llm_control_plane.main import run  # noqa: PLC0415

    settings = get_settings()
    print(f"stub backend on {stub.base_url} — answering for every configured model")
    print(f"gateway   http://{settings.host}:{settings.port}")
    print(f"ops       http://{settings.host}:{settings.port}/ops")
    print("this is a demonstration, not a measurement: latency here is a sleep()")
    run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
