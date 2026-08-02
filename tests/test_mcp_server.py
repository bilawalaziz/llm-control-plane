"""The MCP tools, against a live gateway.

Called as ordinary coroutines rather than through stdio. An MCP server exercised
only through its transport is a test of the transport: it would pass with every
tool returning the wrong thing, as long as it returned it in the right envelope.
What matters is that `simulate_decision` agrees with what the gateway would
actually do, and that is checked by asking the gateway to do it.

`build_server` is the one function here the suite cannot run, because `mcp` is an
optional extra. It is deliberately thin — it registers the bound methods named in
`TOOL_NAMES` and nothing else — and the two tests at the top hold that list and
the class in step, which is the drift this arrangement can actually suffer.
"""

from __future__ import annotations

import inspect
import json

import pytest

from llm_control_plane.config import Settings
from llm_control_plane.mcp_server import (
    TOOL_NAMES,
    WRITE_TOOLS,
    AdminTools,
    Gateway,
    GatewayRefused,
    GatewayUnreachable,
    TokenMissing,
)

from .conftest import TEST_DATABASE_URL, make_gateway, spec_for
from .stub_backend import StubBackend

TOKEN = "operator-token-for-tests"

POLICY = """\
version: 1
rules:
  - id: acme-everything
    effect: allow
    match:
      tenants: [acme]
      models: ["*"]
    constraints:
      max_output_tokens: 400
  - id: batch-cheap-only
    effect: allow
    match:
      subjects: [acme-batch]
      models: ["stub-model"]
    constraints:
      max_output_tokens: 128
  - id: smallco-nothing-here
    effect: allow
    match:
      tenants: [smallco]
      models: ["some-other-model"]
  - id: measurement-principal
    description: >
      With auth off every request is attributed to 'auth-disabled', not to any
      subject named above. Without this rule the live requests below are refused
      by policy and the simulations still pass, which would make the one check
      that compares the two vacuous.
    effect: allow
    match:
      tenants: [auth-disabled]
      models: ["stub-model"]
"""

PRINCIPALS = [
    {
        "subject": "acme-prod",
        "tenant_id": "acme",
        "monthly_usd_quota": 100.0,
        "allowed_models": ["stub-model"],
    },
    {
        "subject": "acme-batch",
        "tenant_id": "acme",
        "monthly_usd_quota": 10.0,
        "allowed_models": ["stub-model"],
    },
    {
        "subject": "smallco",
        "tenant_id": "smallco",
        "monthly_usd_quota": 5.0,
        "allowed_models": [],
    },
]

BODY = {"model": "stub-model", "messages": [{"role": "user", "content": "hi"}]}


def _settings(tmp_path, **kwargs) -> Settings:
    policy = kwargs.pop("policy", POLICY)
    if policy is not None:
        (tmp_path / "policy.yaml").write_text(policy)
    (tmp_path / "principals.json").write_text(json.dumps(PRINCIPALS, indent=2))
    base = {
        "database_url": TEST_DATABASE_URL,
        "enabled_backends": "cheap",
        "auth_required": False,
        "admin_enabled": True,
        "admin_token": TOKEN,
        "ops_dashboard_enabled": True,
        "policy_file": str(tmp_path / "policy.yaml") if policy is not None else "",
        "principals_file": str(tmp_path / "principals.json"),
    }
    base.update(kwargs)
    return Settings(**base)


async def _tools_against(settings, stub: StubBackend, *, token: str = TOKEN):
    async for client, _ in make_gateway(settings, [spec_for(stub, "stub", model="stub-model")]):
        yield AdminTools(Gateway(base_url=str(client.base_url), token=token)), client


@pytest.fixture
async def tools(tmp_path, stub: StubBackend):
    async for item in _tools_against(_settings(tmp_path), stub):
        yield item


# -- the list and the class must not drift -----------------------------------


def _published_methods() -> dict:
    return {
        name: value
        for name, value in vars(AdminTools).items()
        if not name.startswith("_") and inspect.iscoroutinefunction(value)
    }


def test_every_published_tool_exists_and_every_tool_that_exists_is_published():
    """Both directions, because only one of them is the interesting failure.

    A name in `TOOL_NAMES` with no method fails loudly at startup. A *method*
    with no name in `TOOL_NAMES` fails silently: the tool is written, tested,
    documented and never registered, so an agent simply never sees it — the same
    shape as the hook file that was committed while nothing referenced it.
    """
    methods = _published_methods()
    assert set(TOOL_NAMES) == set(methods), (
        f"published but missing: {sorted(set(TOOL_NAMES) - set(methods))}; "
        f"implemented but unpublished: {sorted(set(methods) - set(TOOL_NAMES))}"
    )
    assert WRITE_TOOLS <= set(TOOL_NAMES)


async def test_the_server_really_registers_them_when_the_extra_is_installed():
    """Skipped without the optional extra, and the reason it is worth having.

    `build_server` was written against `mcp.server.fastmcp.FastMCP`, which is the
    **1.x** name and does not exist anywhere in 2.0 — it raised
    `ModuleNotFoundError` the first time it was actually constructed, having
    looked perfectly correct until then. An import inside a rarely-run function
    is the undeclared-name failure class this repo keeps meeting: it hides until
    something runs it.

    Also checks the schemas, because they are derived from the method signatures
    rather than written down: a tool whose parameters stopped being introspectable
    would still register, and would be uncallable.
    """
    pytest.importorskip("mcp", reason="the MCP server is an optional extra")
    from llm_control_plane.mcp_server import build_server

    registered = await build_server(Gateway()).list_tools()

    assert {tool.name for tool in registered} == set(TOOL_NAMES)
    by_name = {tool.name: tool for tool in registered}
    assert set(by_name["simulate_decision"].input_schema["properties"]) == {
        "subject",
        "model",
        "on_behalf_of",
    }
    for tool in registered:
        assert tool.description, f"{tool.name} reached the wire with no description"


def test_every_tool_carries_the_description_an_agent_will_read():
    """FastMCP takes each tool's description from its docstring, so an undocumented
    tool is one an agent has to guess the purpose of from its name alone."""
    for name, method in _published_methods().items():
        assert method.__doc__ and len(method.__doc__.strip()) > 40, (
            f"{name} has no usable docstring, which is its MCP description"
        )


# -- reads report what is enforced -------------------------------------------


async def test_list_principals_reports_what_is_running_not_what_the_file_says(tools, tmp_path):
    """The distinction the whole surface is built around.

    Editing the file without applying it leaves the tree and the process
    disagreeing. A tool that read the file would answer "what does the tree say"
    while an agent believed it had asked "what is being enforced" — and it would
    be wrong precisely in the case somebody needs to be told about.
    """
    admin_tools, _ = tools
    (tmp_path / "principals.json").write_text(json.dumps([PRINCIPALS[0]], indent=2))

    listed = await admin_tools.list_principals()

    assert [p["subject"] for p in listed["principals"]] == [
        "acme-batch",
        "acme-prod",
        "smallco",
    ]
    assert listed["models_served"] == ["stub-model"]


async def test_an_unknown_subject_is_answered_with_the_ones_that_exist(tools):
    admin_tools, _ = tools
    answer = await admin_tools.get_principal("nobody")

    assert answer["found"] is False
    assert "acme-prod" in answer["known_subjects"]


async def test_the_rules_come_back_in_the_order_they_are_evaluated(tools):
    admin_tools, _ = tools
    listed = await admin_tools.list_policy_rules()

    assert listed["policy_active"] is True
    assert [r["id"] for r in listed["rules"]] == [
        "acme-everything",
        "batch-cheap-only",
        "smallco-nothing-here",
        "measurement-principal",
    ]
    assert listed["source"] == "config/policy.yaml"


async def test_no_policy_file_is_reported_as_a_different_source_not_as_no_rules(
    tmp_path, stub: StubBackend
):
    """An empty rule list with `policy_active` false does not mean "everything is
    permitted" — it means the per-principal allow-list is deciding instead. A
    caller reading the list alone would have it exactly backwards."""
    settings = _settings(tmp_path, policy=None)
    async for admin_tools, _ in _tools_against(settings, stub):
        listed = await admin_tools.list_policy_rules()
        assert listed["policy_active"] is False
        assert listed["rules"] == []
        assert "principals.json" in listed["source"]


async def test_an_unknown_rule_id_is_answered_with_the_ids_that_exist(tools):
    admin_tools, _ = tools
    answer = await admin_tools.get_policy_rule("no-such-rule")

    assert answer["found"] is False
    assert "acme-everything" in answer["known_rule_ids"]


# -- simulate_decision -------------------------------------------------------


async def test_simulating_a_call_does_not_make_it(tools, stub: StubBackend):
    """The whole reason this tool exists. Asking by trying spends quota, occupies
    a slot and writes a refusal somebody has to interpret later."""
    admin_tools, _ = tools
    before = stub.call_count

    answer = await admin_tools.simulate_decision("acme-prod", "stub-model")

    assert answer["allowed"] is True
    assert stub.call_count == before


async def test_the_simulated_ceiling_is_the_one_that_would_be_enforced(tools):
    """`acme-batch` matches both acme rules, and overlapping allows intersect:
    128, not 400. Reporting the looser of the two would describe a ceiling the
    gateway does not apply."""
    admin_tools, _ = tools
    answer = await admin_tools.simulate_decision("acme-batch", "stub-model")

    assert answer["allowed"] is True
    assert answer["verdict"]["max_output_tokens"] == 128


async def test_each_refusal_names_the_stage_that_would_produce_it(tools):
    """`auth`, `policy` and `routing` are fixed in three different files, and a
    refusal reported at the wrong stage sends somebody to the wrong one."""
    admin_tools, _ = tools

    unknown = await admin_tools.simulate_decision("nobody", "stub-model")
    assert (unknown["allowed"], unknown["stage"], unknown["known"]) == (False, "auth", False)

    denied = await admin_tools.simulate_decision("smallco", "stub-model")
    assert (denied["allowed"], denied["stage"]) == (False, "policy")

    # Permitted by a wildcard rule, and no enabled backend serves it.
    unserved = await admin_tools.simulate_decision("acme-prod", "some-other-model")
    assert (unserved["allowed"], unserved["stage"], unserved["served"]) == (False, "routing", False)
    assert unserved["verdict"]["allowed"] is True


async def test_a_simulated_allow_agrees_with_the_gateway(tools):
    """The check that makes the rest of these worth anything.

    A preview composed from the same primitives as the request path can still be
    composed *wrongly*. Both a permitted and a refused pair are put to the real
    endpoint and the answers have to match.
    """
    admin_tools, client = tools

    allowed = await admin_tools.simulate_decision("acme-prod", "stub-model")
    assert allowed["allowed"] is True
    # Auth is off, so the live request runs as 'auth-disabled' rather than as
    # acme-prod — `measurement-principal` is the rule that lets it through. What
    # is compared is the shape of the answer: a served, permitted model gets a
    # 200 and a model nothing serves does not, on both sides.
    assert (await client.post("/v1/chat/completions", json=BODY)).status_code == 200

    unserved = await admin_tools.simulate_decision("acme-prod", "some-other-model")
    assert unserved["allowed"] is False
    refused = await client.post(
        "/v1/chat/completions",
        json={**BODY, "model": "some-other-model"},
    )
    assert refused.status_code in (403, 404), refused.text


async def test_delegation_only_ever_subtracts(tools):
    """`acme-batch` may use `stub-model`; acting for `smallco` it may not.

    Delegation is evaluated as the intersection of two independent decisions, so
    there is no rule anybody can write on the delegate that raises it. The tool
    has to show that, or an agent will assume `act` is free.
    """
    admin_tools, _ = tools

    direct = await admin_tools.simulate_decision("acme-batch", "stub-model")
    assert direct["allowed"] is True

    # Cross-tenant delegation is refused before policy is even consulted.
    delegated = await admin_tools.simulate_decision(
        "acme-batch", "stub-model", on_behalf_of="smallco"
    )
    assert delegated["allowed"] is False
    assert delegated["stage"] == "auth"
    assert "cross-tenant" in delegated["reason"]


async def test_an_unknown_delegator_is_refused_by_name(tools):
    admin_tools, _ = tools
    answer = await admin_tools.simulate_decision("acme-prod", "stub-model", on_behalf_of="ghost")
    assert answer["allowed"] is False
    assert "ghost" in answer["reason"]


# -- validate and apply ------------------------------------------------------


async def test_validate_reports_the_impact_and_needs_no_token(tmp_path, stub: StubBackend):
    settings = _settings(tmp_path)
    async for admin_tools, _ in _tools_against(settings, stub, token=""):
        narrowed = POLICY.replace('models: ["*"]', 'models: ["nothing-at-all"]')
        answer = await admin_tools.validate_config(policy=narrowed)

        assert answer["valid"] is True
        assert ("acme-prod", "stub-model") in {
            (c["subject"], c["model"]) for c in answer["decisions"]
        }
        assert (tmp_path / "policy.yaml").read_text() == POLICY


async def test_a_write_with_no_token_is_refused_before_anything_is_sent(
    tmp_path, stub: StubBackend
):
    """Refused locally, and the message names the variable.

    Sending the documents to a gateway that will answer 503 gets an agent a
    message about a variable it cannot see. This is the same rule stated
    better — not a second rule.
    """
    settings = _settings(tmp_path)
    async for admin_tools, _ in _tools_against(settings, stub, token=""):
        with pytest.raises(TokenMissing) as excinfo:
            await admin_tools.apply_config(policy="version: 1\nrules: []\n")
        assert "LCP_ADMIN_TOKEN" in str(excinfo.value)
        assert (tmp_path / "policy.yaml").read_text() == POLICY


async def test_applying_writes_the_file_and_the_next_request_obeys_it(tools, tmp_path):
    admin_tools, client = tools
    assert (await client.post("/v1/chat/completions", json=BODY)).status_code == 200

    denied = (
        POLICY
        + """\
  - id: no-stub-model
    effect: deny
    match:
      models: ["stub-model"]
"""
    )
    result = await admin_tools.apply_config(policy=denied)

    assert result["reloaded"] is True
    assert (tmp_path / "policy.yaml").read_text() == denied
    assert (await client.post("/v1/chat/completions", json=BODY)).status_code == 403
    # And the tool's own view of the rules moved with it.
    assert "no-stub-model" in {r["id"] for r in (await admin_tools.list_policy_rules())["rules"]}


async def test_a_rejected_document_comes_back_as_the_gateway_stated_it(tools, tmp_path):
    admin_tools, _ = tools
    with pytest.raises(GatewayRefused) as excinfo:
        await admin_tools.apply_config(principals="{not json")

    assert "400" in str(excinfo.value)
    assert (tmp_path / "principals.json").read_text() == json.dumps(PRINCIPALS, indent=2)


# -- the tenant view ---------------------------------------------------------


async def test_tenant_snapshot_reads_the_ops_surface(tools):
    admin_tools, client = tools
    await client.post("/v1/chat/completions", json=BODY)

    snapshot = await admin_tools.tenant_snapshot("auth-disabled", window_minutes=60)

    assert snapshot["tenant_id"] == "auth-disabled"
    assert snapshot["window_minutes"] == 60


# -- what the tools say when the gateway will not answer ---------------------


async def test_a_surface_that_is_switched_off_names_the_switch(tmp_path, stub: StubBackend):
    """A bare 404 sends somebody looking for a typo in a URL they did not write.

    Both surfaces are off by default and that is deliberate, so "not found" is
    the expected state of a fresh deployment rather than a fault.
    """
    settings = _settings(tmp_path, admin_enabled=False, ops_dashboard_enabled=False)
    async for admin_tools, _ in _tools_against(settings, stub):
        with pytest.raises(GatewayRefused) as excinfo:
            await admin_tools.list_principals()
        assert "LCP_ADMIN_ENABLED" in str(excinfo.value)

        with pytest.raises(GatewayRefused) as excinfo:
            await admin_tools.tenant_snapshot("acme")
        assert "LCP_OPS_DASHBOARD_ENABLED" in str(excinfo.value)


async def test_an_unreachable_gateway_says_where_it_looked():
    """This server is useless without one, and "connection refused" on its own
    does not say which address was tried or which variable sets it."""
    tools = AdminTools(Gateway(base_url="http://127.0.0.1:1", timeout=1.0))

    with pytest.raises(GatewayUnreachable) as excinfo:
        await tools.list_principals()

    assert "127.0.0.1:1" in str(excinfo.value)
    assert "LCP_MCP_GATEWAY_URL" in str(excinfo.value)
