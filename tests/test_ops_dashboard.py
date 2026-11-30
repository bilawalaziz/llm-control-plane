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

import json
import re
from pathlib import Path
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


# -- the per-tenant drill-down -----------------------------------------------


async def test_the_drill_down_reports_only_its_own_tenant(stub: StubBackend):
    """The whole point of a per-tenant view is that it is per tenant.

    Every query behind it filters on `tenant_id` as well as `ts`, which is also
    what keeps it on `ix_decision_log_tenant_ts` instead of scanning the window.
    A drill-down is opened while an incident is happening, on the tenant with
    the most rows in it.
    """
    from llm_control_plane.ops import (
        TENANT_CACHE_SQL,
        TENANT_DECISION_SQL,
        TENANT_MODEL_SQL,
        TENANT_SERIES_SQL,
        TENANT_TOTALS_SQL,
    )

    for sql in (
        TENANT_TOTALS_SQL,
        TENANT_DECISION_SQL,
        TENANT_MODEL_SQL,
        TENANT_CACHE_SQL,
        TENANT_SERIES_SQL,
    ):
        assert "tenant_id = :tenant" in sql, f"unfiltered tenant query:\n{sql}"


async def test_an_unknown_tenant_is_marked_unknown_rather_than_404(stub: StubBackend):
    """A tenant that sent nothing and a tenant that does not exist look the same.

    Every panel is empty either way, so the difference has to be carried in the
    payload — a status code cannot say it, and the operator reading the page is
    the one who needs to know which of the two they are looking at.
    """
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        response = await client.get("/ops/api/tenant/no-such-tenant")
        assert response.status_code == 200

        detail = response.json()
        assert detail["known"] is False
        assert detail["subjects"] == []
        assert detail["requests"] == 0


async def test_the_drill_down_reports_the_limits_that_are_enforced(
    stub: StubBackend, tmp_path: Path
):
    """Not the ones written in the principal file.

    A ceiling can come from the entitlement, from a policy rule or from the
    service default. `victim` sets none of its own, so the default is what is
    actually applied — a page reading the principal's field would show "no
    limit" while the gateway enforced one.

    The store is written here rather than read from `config/principals.json`.
    That file is gitignored, so a test relying on it passes only on a working
    copy that happens to name the same subject, and fails on a fresh clone.
    """
    principals = tmp_path / "principals.json"
    principals.write_text(
        json.dumps([{"subject": "victim", "tenant_id": "victim", "monthly_usd_quota": 1.0}])
    )
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(
        default_max_in_flight=4,
        default_requests_per_second=7.0,
        principals_file=str(principals),
    )
    async for client, _ in make_gateway(settings, [spec]):
        detail = (await client.get("/ops/api/tenant/victim")).json()

    assert detail["known"] is True
    subjects = {row["subject"]: row for row in detail["subjects"]}
    assert "victim" in subjects, "a configured principal is missing from its own tenant"
    assert subjects["victim"]["max_in_flight"] == 4, "showed the entitlement, not the default"
    assert subjects["victim"]["requests_per_second"] == 7.0


async def test_the_drill_down_sees_that_tenant_s_traffic(stub: StubBackend):
    """With auth off every request is attributed to the `auth-disabled` tenant.

    Named rather than assumed: the first version of this test asked for
    `anonymous`, got that tenant's refusals from elsewhere in the run, and failed
    with `{'deny_auth': 12}` — which is the tenant filter working, not breaking.
    """
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        for i in range(3):
            await client.post("/v1/chat/completions", json=_body(f"drill-{i}"))

        import asyncio

        for _ in range(40):
            detail = (await client.get("/ops/api/tenant/auth-disabled")).json()
            if detail["decisions"].get("allow", 0) >= 3:
                break
            await asyncio.sleep(0.05)

    assert detail["requests"] >= 3
    assert detail["decisions"].get("allow", 0) >= 3
    assert any(m["model"] == "stub-model" for m in detail["models"])
    assert detail["buckets"], "no series to draw a sparkline from"


async def test_the_drill_down_window_is_clamped_too(stub: StubBackend):
    """The overview clamps its window; an unbounded one here would be the same
    full-table aggregate written in a different URL."""
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        huge = (await client.get("/ops/api/tenant/acme?window=999999")).json()
        assert huge["window_minutes"] == 24 * 60


async def test_both_pages_share_one_stylesheet(stub: StubBackend):
    """Two copies of 60 lines of CSS is one copy that goes stale."""
    from llm_control_plane.ops_page import PAGE, TENANT_PAGE

    for page in (PAGE, TENANT_PAGE):
        assert "__STYLE__" not in page, "the style placeholder was never substituted"
        assert "--bg:" in page, "the page lost its stylesheet"


async def test_the_tenant_page_fetches_nothing_from_the_network(stub: StubBackend):
    """Same rule as the overview, and it has to be asserted separately: a second
    page is a second chance to reach for a CDN."""
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(), [spec]):
        page = (await client.get("/ops/t/acme")).text

    for marker in ("http://", "https://", "//cdn", "<script src"):
        assert marker not in page, f"the tenant page reaches out for {marker!r}"
