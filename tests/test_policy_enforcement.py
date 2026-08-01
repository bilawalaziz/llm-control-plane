"""Policy in the request path.

The evaluator's semantics are pinned in ``test_policy.py``. What matters here is
that the gateway actually *obeys* them: that a deny reaches the caller as a 403
with the responsible rule recorded, that a ceiling in a rule reaches admission,
that policy overrides the older per-principal allow-list rather than racing it,
and that a file which cannot be parsed stops the gateway instead of quietly
turning policy off.
"""

from __future__ import annotations

import pytest

from llm_control_plane.config import Settings
from llm_control_plane.policy import PolicyError

from .conftest import TEST_DATABASE_URL, make_gateway, spec_for
from .stub_backend import StubBackend


def _policy(tmp_path, text: str) -> str:
    path = tmp_path / "policy.yaml"
    path.write_text(text)
    return str(path)


def _settings(policy_file: str, **kwargs) -> Settings:
    base = {
        "database_url": TEST_DATABASE_URL,
        "enabled_backends": "cheap",
        "auth_required": False,
        "policy_file": policy_file,
    }
    base.update(kwargs)
    return Settings(**base)


def _body(model: str = "stub-model", **extra) -> dict:
    return {
        "model": model,
        "messages": [{"role": "user", "content": "policy check"}],
        **extra,
    }


# The dev principal used when auth is off is 'auth-disabled' on tenant
# 'auth-disabled'. Rules here are written against it.
ALLOW_ALL = """
rules:
  - id: allow-everything
    effect: allow
    match:
      models: ["*"]
"""


# -- the deny path -----------------------------------------------------------


async def test_a_denied_model_is_refused_with_the_rule_that_denied_it(
    stub: StubBackend, tmp_path, db_reader
):
    policy = _policy(
        tmp_path,
        """
rules:
  - id: allow-everything
    effect: allow
    match:
      models: ["*"]
  - id: no-stub-model
    description: the stub tier is not for anyone
    effect: deny
    match:
      models: ["stub-model"]
""",
    )
    spec = spec_for(stub, "only", model="stub-model")

    async for client, _ in make_gateway(_settings(policy), [spec]):
        response = await client.post("/v1/chat/completions", json=_body())
        trace_id = response.headers["x-trace-id"]

    assert response.status_code == 403
    assert stub.call_count == 0, "a denied request reached the backend"

    rows = await db_reader(trace_id)
    assert rows[0]["decision"] == "deny_policy"
    assert rows[0]["matched_rule"] == "no-stub-model", (
        "the log cannot explain which rule refused this"
    )


async def test_an_empty_policy_denies_everything(stub: StubBackend, tmp_path):
    """A truncated file is a total denial, never a total grant."""
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(_policy(tmp_path, "")), [spec]):
        response = await client.post("/v1/chat/completions", json=_body())
        assert response.status_code == 403
        assert stub.call_count == 0


async def test_policy_overrides_the_per_principal_allow_list(stub: StubBackend, tmp_path):
    """Two sources of truth for one question is how a caller ends up both
    permitted and denied depending on which code path asked.

    With a policy file present the allow-list is ignored, so a principal that
    the legacy store would permit is still refused.
    """
    from llm_control_plane.auth import issue_token
    from llm_control_plane.principals import Principal, PrincipalStore

    principals = PrincipalStore(
        {
            "legacy": Principal(
                subject="legacy",
                tenant_id="acme",
                monthly_usd_quota=100.0,
                allowed_models=("stub-model",),  # the old store says yes
            ),
        }
    )
    policy = _policy(
        tmp_path,
        """
rules:
  - id: nothing-for-acme
    effect: deny
    match:
      tenants: [acme]
""",
    )
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(policy, auth_required=True)

    async for client, _ in make_gateway(settings, [spec], principals=principals):
        token = issue_token(settings, "legacy", tenant_id="acme")
        response = await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"authorization": f"Bearer {token}"},
        )
        assert response.status_code == 403
        assert stub.call_count == 0


# -- the allow path ----------------------------------------------------------


async def test_an_allowed_model_is_served_and_both_rules_are_recorded(
    stub: StubBackend, tmp_path, db_reader
):
    """matched_rule and routing_rule answer different questions.

    "Why was this permitted" and "why this backend". The router's rule used to
    overwrite the policy's, which left the log able to explain the routing and
    not the authorisation.
    """
    spec = spec_for(stub, "only", model="stub-model")
    async for client, _ in make_gateway(_settings(_policy(tmp_path, ALLOW_ALL)), [spec]):
        response = await client.post("/v1/chat/completions", json=_body())
        trace_id = response.headers["x-trace-id"]

    assert response.status_code == 200
    rows = await db_reader(trace_id)
    assert rows[0]["matched_rule"] == "allow-everything"
    assert rows[0]["routing_rule"], "the router's choice was not recorded"
    assert rows[0]["routing_rule"] != rows[0]["matched_rule"]


async def test_a_rule_ceiling_reaches_admission(stub: StubBackend, tmp_path):
    """A constraint that is recorded but not enforced is decoration.

    The rule caps output at 8 tokens; the request asks for 400. What the backend
    is told is the evidence, since that is the only place the cap can actually
    bind.
    """
    policy = _policy(
        tmp_path,
        """
rules:
  - id: tight
    effect: allow
    match:
      models: ["*"]
    constraints:
      max_output_tokens: 8
""",
    )
    spec = spec_for(stub, "only", model="stub-model")

    async for client, _ in make_gateway(_settings(policy), [spec]):
        response = await client.post("/v1/chat/completions", json=_body(max_tokens=400))
        assert response.status_code == 200

    assert stub.calls[0]["body"]["max_tokens"] == 8


async def test_a_rule_can_tighten_a_principal_but_not_widen_one(stub: StubBackend, tmp_path):
    """Attenuation, at the boundary rather than inside the evaluator.

    The principal is capped at 16; the rule asks for 512. The smaller wins, or a
    policy file would be an escalation path.
    """
    from llm_control_plane.auth import issue_token
    from llm_control_plane.principals import Principal, PrincipalStore

    principals = PrincipalStore(
        {
            "small": Principal(
                subject="small",
                tenant_id="acme",
                monthly_usd_quota=100.0,
                allowed_models=("stub-model",),
                max_output_tokens=16,
            ),
        }
    )
    policy = _policy(
        tmp_path,
        """
rules:
  - id: generous
    effect: allow
    match:
      models: ["*"]
    constraints:
      max_output_tokens: 512
""",
    )
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(policy, auth_required=True)

    async for client, _ in make_gateway(settings, [spec], principals=principals):
        token = issue_token(settings, "small", tenant_id="acme")
        response = await client.post(
            "/v1/chat/completions",
            json=_body(max_tokens=400),
            headers={"authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200

    assert stub.calls[0]["body"]["max_tokens"] == 16


# -- failing closed ----------------------------------------------------------


def test_a_malformed_policy_file_stops_the_gateway(tmp_path):
    """Refusing to start beats serving traffic under rules nobody could parse."""
    from llm_control_plane.service import load_policy

    settings = _settings(_policy(tmp_path, "rules: [ unclosed"))
    with pytest.raises(PolicyError):
        load_policy(settings)


def test_an_absent_policy_file_falls_back_rather_than_denying(tmp_path):
    """Absent and malformed are different situations and get different answers.

    Absent is a deployment that has not adopted declarative policy; the
    per-principal allow-list still works. Malformed is a deployment whose rules
    cannot be trusted.
    """
    from llm_control_plane.service import load_policy

    settings = _settings(str(tmp_path / "definitely-not-here.yaml"))
    assert load_policy(settings) is None


def test_an_unset_policy_file_is_absent_rather_than_the_working_directory():
    """``Path("")`` is ``Path(".")``, and the working directory exists.

    So a blank ``LCP_POLICY_FILE`` passed the "does it exist" check, went on to
    read the current directory as a policy document, and killed the gateway at
    startup with ``IsADirectoryError``. The note telling operators to use a
    named-but-absent path was a workaround for this line.
    """
    from llm_control_plane.service import load_policy

    for blank in ("", "   "):
        assert load_policy(_settings(blank)) is None


def test_a_policy_path_that_is_a_directory_stops_the_gateway(tmp_path):
    """Set-but-unusable is a misconfiguration, not a deployment without policy.

    Falling back to the allow-list here would be the silent degradation that
    ``from_file`` refuses for a malformed file, reached by a different route.
    """
    from llm_control_plane.service import load_policy

    with pytest.raises(PolicyError, match="is a directory"):
        load_policy(_settings(str(tmp_path)))


async def test_the_legacy_allow_list_still_works_without_a_policy_file(stub: StubBackend, tmp_path):
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(str(tmp_path / "absent.yaml"))
    async for client, _ in make_gateway(settings, [spec]):
        response = await client.post("/v1/chat/completions", json=_body())
        assert response.status_code == 200


# -- delegation --------------------------------------------------------------


def _delegation_principals():
    from llm_control_plane.principals import Principal, PrincipalStore

    return PrincipalStore(
        {
            "agent": Principal(
                subject="agent",
                tenant_id="acme",
                monthly_usd_quota=100.0,
                allowed_models=("stub-model",),
            ),
            "user": Principal(
                subject="user",
                tenant_id="acme",
                monthly_usd_quota=100.0,
                allowed_models=("stub-model",),
            ),
            "outsider": Principal(
                subject="outsider",
                tenant_id="other-co",
                monthly_usd_quota=100.0,
                allowed_models=("stub-model",),
            ),
        }
    )


async def test_an_agent_acting_for_a_denied_user_is_refused(stub: StubBackend, tmp_path):
    """The agent's own grant is total; the user it acts for has none.

    An agent that can do more on your behalf than you can do yourself is not a
    delegation model.
    """
    from llm_control_plane.auth import issue_token

    policy = _policy(
        tmp_path,
        """
rules:
  - id: agent-can-do-anything
    effect: allow
    match:
      subjects: [agent]
      models: ["*"]
  - id: user-is-revoked
    effect: deny
    match:
      subjects: [user]
""",
    )
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(policy, auth_required=True)

    async for client, _ in make_gateway(settings, [spec], principals=_delegation_principals()):
        token = issue_token(settings, "agent", tenant_id="acme", on_behalf_of="user")
        response = await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"authorization": f"Bearer {token}"},
        )
        assert response.status_code == 403
        assert stub.call_count == 0

        # The same agent, acting for nobody, is allowed — so the refusal above
        # is the delegation and not a broken rule.
        direct = await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"authorization": f"Bearer {issue_token(settings, 'agent', tenant_id='acme')}"},
        )
        assert direct.status_code == 200


async def test_a_delegated_call_takes_the_users_tighter_ceiling(stub: StubBackend, tmp_path):
    from llm_control_plane.auth import issue_token

    policy = _policy(
        tmp_path,
        """
rules:
  - id: agent-generous
    effect: allow
    match:
      subjects: [agent]
      models: ["*"]
    constraints:
      max_output_tokens: 512
  - id: user-tight
    effect: allow
    match:
      subjects: [user]
      models: ["*"]
    constraints:
      max_output_tokens: 12
""",
    )
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(policy, auth_required=True)

    async for client, _ in make_gateway(settings, [spec], principals=_delegation_principals()):
        token = issue_token(settings, "agent", tenant_id="acme", on_behalf_of="user")
        response = await client.post(
            "/v1/chat/completions",
            json=_body(max_tokens=400),
            headers={"authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200

    assert stub.calls[0]["body"]["max_tokens"] == 12


async def test_cross_tenant_delegation_is_refused(stub: StubBackend, tmp_path):
    """Indistinguishable from cross-tenant access, and a poor place to add one."""
    from llm_control_plane.auth import issue_token

    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(_policy(tmp_path, ALLOW_ALL), auth_required=True)

    async for client, _ in make_gateway(settings, [spec], principals=_delegation_principals()):
        token = issue_token(settings, "agent", tenant_id="acme", on_behalf_of="outsider")
        response = await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"authorization": f"Bearer {token}"},
        )
        assert response.status_code == 401
        assert stub.call_count == 0


async def test_delegation_attenuates_without_a_policy_file_too(stub: StubBackend, tmp_path):
    """Turning policy off must not silently widen a delegated agent.

    On the legacy path the delegate's allow-list is intersected with the
    delegator's, so the agent below loses the model the user cannot use.
    """
    from llm_control_plane.auth import issue_token
    from llm_control_plane.principals import Principal, PrincipalStore

    principals = PrincipalStore(
        {
            "agent": Principal(
                subject="agent",
                tenant_id="acme",
                monthly_usd_quota=100.0,
                allowed_models=("stub-model",),
            ),
            "user": Principal(
                subject="user",
                tenant_id="acme",
                monthly_usd_quota=100.0,
                allowed_models=(),  # entitled to nothing
            ),
        }
    )
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(str(tmp_path / "absent.yaml"), auth_required=True)

    async for client, _ in make_gateway(settings, [spec], principals=principals):
        token = issue_token(settings, "agent", tenant_id="acme", on_behalf_of="user")
        response = await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"authorization": f"Bearer {token}"},
        )
        assert response.status_code == 403
        assert stub.call_count == 0
