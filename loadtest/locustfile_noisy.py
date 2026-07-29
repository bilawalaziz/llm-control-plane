"""Two tenants, one backend: does one tenant's burst degrade the other's p95?

The two user classes differ in exactly one way that matters and one that is
bookkeeping.

**The one that matters is the loop shape.** The victim is *open-loop*: it issues
requests at a fixed rate regardless of how slow they get. The noisy tenant is
*closed-loop*: it sends as fast as it can. If the victim were also closed-loop,
a slowed victim would issue fewer requests — its offered load would fall exactly
when it was being harmed — and the measured damage would be smaller than the
real damage. That feedback loop is the single easiest way to accidentally make
this gateway look better than it is.

**The bookkeeping one** is the prompt prefix, which keeps the two tenants on
disjoint cache keys. It costs nothing when the cache is off (which it is for the
arms that matter) and stops one tenant warming the other's entries when it is on.

Percentiles here are locust's, split by ``label``. The authoritative per-tenant
numbers come from the decision log — see ``summarize_noisy.py`` — because locust
counts two events per request and its totals are exactly double.
"""

from __future__ import annotations

import os

from chat_user import StreamingChatUser
from common import DIRECT_MODEL, GATEWAY_BASE, OLLAMA_BASE, warm_models
from locust import constant, constant_pacing, events


@events.test_start.add_listener
def _warm(environment, **_):
    print(f"[warmup] noisy-neighbour against {GATEWAY_BASE}, model={DIRECT_MODEL}", flush=True)
    warm_models(OLLAMA_BASE, [DIRECT_MODEL])


class VictimUser(StreamingChatUser):
    """Steady, low-rate, open-loop. The tenant whose p95 is the measurement."""

    base_url = GATEWAY_BASE
    model = DIRECT_MODEL
    label = "victim"
    prompt_prefix = "victim"
    weight = 1
    # Open-loop. If latency exceeds this interval a user cannot keep up, so
    # provision enough victim users that the target rate is reachable at the
    # *degraded* latency, and check the achieved rate in the summary rather
    # than assuming it held.
    wait_time = constant_pacing(2.0)

    def auth_headers(self) -> dict:
        token = os.environ.get("LOADTEST_TOKEN_VICTIM")
        return {"Authorization": f"Bearer {token}"} if token else {}


class NoisyUser(StreamingChatUser):
    """Closed-loop, as fast as the backend will take it. The neighbour."""

    base_url = GATEWAY_BASE
    model = DIRECT_MODEL
    label = "noisy"
    prompt_prefix = "noisy"
    weight = 9
    wait_time = constant(0)

    def auth_headers(self) -> dict:
        token = os.environ.get("LOADTEST_TOKEN_NOISY")
        return {"Authorization": f"Bearer {token}"} if token else {}
