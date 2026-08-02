"""The ops surface.

Three things matter more than the panels rendering.

**It is off unless asked for.** The page puts every tenant's spend in one table,
which is the cross-tenant view the rest of the gateway works to prevent, so it
must not appear by accident.

**It never claims a partial sample is a total.** The decision-log writer sheds
rows under load, hardest during exactly the incidents somebody opens this page to
understand. The measured rate is in `docs/ops.md`; a second copy here is a copy
that goes stale, and did.

**It cannot become a way to hurt the gateway.** A window is a query string, and
an unbounded one is a full-table aggregate written in a URL.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin

import pytest

from llm_control_plane.config import Settings

from .conftest import TEST_DATABASE_URL, make_gateway, spec_for
from .stub_backend import StubBackend


def _settings(**kwargs) -> Settings:
    base = {
        "database_url": TEST_DATABASE_URL,
        "enabled_backends": "cheap",
        "auth_required": False,
        "ops_dashboard_enabled": True,
    }
    base.update(kwargs)
    return Settings(**base)


def _body(content: str = "ops") -> dict:
    return {"model": "stub-model", "messages": [{"role": "user", "content": content}]}


# -- it must be opted into ---------------------------------------------------


async def test_the_dashboard_is_absent_unless_enabled(stub: StubBackend):
    """Not merely refused — absent.

    A route that exists and 404s is still a route: it appears in the schema and
    tells an unauthenticated prober what this deployment could be made to
    expose.
    """
    spec = spec_for(stub, "only", model="stub-model")
    async for client, app in make_gateway(_settings(ops_dashboard_enabled=False), [spec]):
        assert (await client.get("/ops")).status_code == 404
        assert (await client.get("/ops/api/snapshot")).status_code == 404

        paths = {route.path for route in app.routes}
        assert "/ops" not in paths, "the route was registered despite being disabled"


async def test_the_dashboard_serves_when_enabled(stub: StubBackend):
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        page = await client.get("/ops")
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        assert "llm-control-plane" in page.text


async def test_the_page_fetches_nothing_from_the_network(stub: StubBackend):
    """An ops page that goes blank when the network is unhappy is backwards.

    The network being unhappy is when you want to look at it, so everything is
    inline and there is no CDN, no external font and no remote script.
    """
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        page = (await client.get("/ops")).text

    for marker in ("http://", "https://", "//cdn", "<script src"):
        assert marker not in page, f"the page reaches out for {marker!r}"


async def test_every_url_the_page_fetches_actually_resolves(stub: StubBackend):
    """Ask for the URL *the page asks for*, resolved the way a browser resolves it.

    The dashboard shipped for weeks unable to load its own data: it fetched
    ``"api/snapshot"`` relative, which from ``/ops`` — no trailing slash, so the
    base is ``/`` — resolves to ``/api/snapshot``, a route that does not exist.
    The page rendered its shell and then said "cannot reach the gateway".

    Every test here was green throughout, because they all requested
    ``/ops/api/snapshot`` directly. An assertion that names the URL itself can
    only ever prove that route works; it cannot notice that the page asks for a
    different one. So this reads the URL out of the served HTML instead.
    """
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        page = (await client.get("/ops")).text
        targets = re.findall(r"""fetch\(\s*["'`]([^"'`]+)["'`]""", page)

        # Without this the test passes on a page that fetches nothing at all,
        # which is the failure it exists to catch.
        assert targets, "no fetch() found in the page; this test would prove nothing"

        for target in targets:
            resolved = urljoin("/ops", target)
            response = await client.get(resolved)
            assert response.status_code == 200, (
                f"the page fetches {target!r}, which a browser at /ops resolves to "
                f"{resolved!r} — and that returns {response.status_code}"
            )


# -- what it reports ---------------------------------------------------------


async def test_the_snapshot_reports_traffic_it_has_seen(stub: StubBackend):
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        for i in range(3):
            await client.post("/v1/chat/completions", json=_body(f"seen-{i}"))
        # The decision log is written by a background worker, so let it drain
        # before reading — the same reason db_reader polls.
        import asyncio

        for _ in range(40):
            snapshot = (await client.get("/ops/api/snapshot")).json()
            if snapshot["decisions"].get("allow", 0) >= 3:
                break
            await asyncio.sleep(0.05)

    assert snapshot["decisions"].get("allow", 0) >= 3
    assert any(m["model"] == "stub-model" for m in snapshot["models"])
    assert snapshot["window_minutes"] > 0


async def test_percentiles_exclude_refused_requests(stub: StubBackend):
    """A refusal's latency is the time to refuse — microseconds.

    Letting those into the same distribution would make a gateway that is
    denying everything look like the fastest one you have ever run.
    """
    from llm_control_plane.ops import MODEL_SQL

    assert "decision IN ('allow', 'cache_hit')" in MODEL_SQL


async def test_a_tenant_without_a_quota_is_not_reported_as_zero_percent_used():
    """None, not 0.0.

    A tenant with no ceiling is not "0% used"; it is one the question does not
    apply to, and an empty bar reads as plenty of headroom.
    """
    from llm_control_plane.ops import TenantRow

    unlimited = TenantRow("t", requests=5, spend_usd=3.0, quota_usd=None, denials=0, cache_hits=0)
    assert unlimited.quota_used_fraction is None

    bounded = TenantRow("t", requests=5, spend_usd=3.0, quota_usd=12.0, denials=0, cache_hits=0)
    assert bounded.quota_used_fraction == pytest.approx(0.25)


async def test_breaker_state_comes_from_the_live_breaker(stub: StubBackend):
    """A row records what was true when it was written.

    For a state light that is the difference between an alarm and a souvenir, so
    the breakers are read from the objects making the decisions.
    """
    spec = spec_for(stub, "only", model="stub-model")
    async for client, app in make_gateway(_settings(), [spec]):
        before = (await client.get("/ops/api/snapshot")).json()
        assert [b["state"] for b in before["breakers"]] == ["closed"]

        # Trip it directly; no traffic, so nothing could have reached the log.
        breaker = app.state.service.breakers["only"]
        for _ in range(10):
            breaker.record_failure()

        after = (await client.get("/ops/api/snapshot")).json()
        assert after["breakers"][0]["state"] == "open"
        assert after["breakers"][0]["failures"] >= 5


async def test_shedding_shows_as_live_state_not_only_as_history(stub: StubBackend):
    """A backend can be quiet for two reasons and they are not the same alarm.

    The shed panel is a window aggregate, so it can only say that requests were
    downgraded some minutes ago. Whether traffic is being diverted *now* is a
    latch in the running controller, and that is the thing an operator looking at
    an idle backend needs.
    """
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        snapshot = (await client.get("/ops/api/snapshot")).json()

    # This gateway has no shedder at all, so the latch is false whatever the
    # window contains. The window is not asserted empty: the decision log is
    # shared with every other test in this suite, and asserting on rows another
    # test wrote would make this pass or fail on ordering.
    assert snapshot["breakers"][0]["shedding"] is False
    assert isinstance(snapshot["shed"], list)


async def test_the_counterfactual_column_is_not_presented_as_a_saving(
    stub: StubBackend,
):
    """The expensive model would not have produced the same token counts.

    Pricing the shed traffic's tokens at the original rate indicates scale, and
    calling it money saved would be a claim the data cannot support. The page has
    to say so next to the number, not in a commit message.
    """
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        page = (await client.get("/ops")).text

    assert "counterfactual" in page
    assert "rather than a saving anybody banked" in page


# -- honesty about the sample ------------------------------------------------


async def test_a_clean_run_is_not_flagged_partial(stub: StubBackend):
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        snapshot = (await client.get("/ops/api/snapshot")).json()

    assert snapshot["partial"] is False
    assert snapshot["dropped_rows"] == 0


async def test_dropped_rows_mark_the_snapshot_partial(stub: StubBackend):
    """The writer sheds hardest during the incidents this page exists for.

    Rendering a floor as a total would produce confident wrong conclusions,
    which is worse than an obvious gap.
    """
    from llm_control_plane.metrics import DECISION_LOG_WRITE_FAILURES

    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        DECISION_LOG_WRITE_FAILURES.inc(7)
        snapshot = (await client.get("/ops/api/snapshot")).json()

    assert snapshot["partial"] is True
    assert snapshot["dropped_rows"] >= 7


# -- it cannot be turned on the gateway --------------------------------------


async def test_the_window_is_clamped(stub: StubBackend):
    """An unbounded window is a full-table aggregate written in a URL."""
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        huge = (await client.get("/ops/api/snapshot?window=999999")).json()
        assert huge["window_minutes"] == 24 * 60

        negative = (await client.get("/ops/api/snapshot?window=-5")).json()
        assert negative["window_minutes"] == 1


async def test_a_broken_query_yields_an_empty_panel_not_a_500(stub: StubBackend):
    """The dashboard is observability, not the service.

    If it cannot read, the honest answer is an empty panel; propagating would
    turn a reporting problem into a 500 that reads as the gateway being sick.
    """
    from llm_control_plane.db import Database
    from llm_control_plane.ops import OpsReader

    reader = OpsReader(Database("postgresql+asyncpg://nobody@127.0.0.1:1/nothing"))
    snapshot = await reader.snapshot()

    assert snapshot.tenants == []
    assert snapshot.models == []
