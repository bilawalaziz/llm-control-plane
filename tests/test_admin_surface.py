"""The admin surface over HTTP, against a live gateway.

``test_admin_config.py`` pins what a proposal *says*. What matters here is that
applying one changes the thing it described: the file on disk, and then the
decision the very next request gets. A reload that updated an object nobody
consults would pass every assertion about its own return value.

The gateway runs in a real uvicorn on a real port, as everywhere else in this
suite, and the configuration files live in ``tmp_path`` so a test can read back
what the process wrote.
"""

from __future__ import annotations

import json
import re
from urllib.parse import urljoin

import pytest

from llm_control_plane.auth import issue_token
from llm_control_plane.config import Settings

from .conftest import TEST_DATABASE_URL, make_gateway, spec_for
from .stub_backend import StubBackend

TOKEN = "operator-token-for-tests"

# Written against 'auth-disabled', the dev principal used when auth is off.
ALLOW_ALL = """\
# This comment is load-bearing: it proves the document is not re-serialised.
version: 1
rules:
  - id: allow-everything
    effect: allow
    match:
      models: ["*"]
    constraints:
      max_output_tokens: 256
"""

DENY_STUB = """\
version: 1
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
"""

PRINCIPALS = [
    {
        "subject": "acme-prod",
        "tenant_id": "acme",
        "monthly_usd_quota": 10.0,
        "allowed_models": ["stub-model"],
    }
]

BODY = {"model": "stub-model", "messages": [{"role": "user", "content": "hi"}]}


def _files(tmp_path, policy: str | None = ALLOW_ALL, principals=PRINCIPALS) -> dict:
    if policy is not None:
        (tmp_path / "policy.yaml").write_text(policy)
    (tmp_path / "principals.json").write_text(json.dumps(principals, indent=2))
    return {
        "policy_file": str(tmp_path / "policy.yaml"),
        "principals_file": str(tmp_path / "principals.json"),
    }


def _settings(tmp_path, **kwargs) -> Settings:
    base = {
        "database_url": TEST_DATABASE_URL,
        "enabled_backends": "cheap",
        "auth_required": False,
        "admin_enabled": True,
        "admin_token": TOKEN,
        **_files(tmp_path, kwargs.pop("policy", ALLOW_ALL), kwargs.pop("principals", PRINCIPALS)),
    }
    base.update(kwargs)
    return Settings(**base)


@pytest.fixture
async def admin_gateway(tmp_path, stub: StubBackend):
    settings = _settings(tmp_path)
    async for item in make_gateway(settings, [spec_for(stub, "stub", model="stub-model")]):
        yield item


AUTH = {"Authorization": f"Bearer {TOKEN}"}


# -- the surface is off unless it is turned on -------------------------------


async def test_the_routes_do_not_exist_when_the_surface_is_disabled(tmp_path, stub: StubBackend):
    """Not registered, rather than registered and refusing.

    A route that 404s is still a route: it appears in the schema and tells an
    unauthenticated prober what this deployment could be made to expose. The
    argument ``_register_ops`` makes is stronger here, because these routes
    rewrite who may call what.
    """
    settings = _settings(tmp_path, admin_enabled=False)
    async for client, _ in make_gateway(settings, [spec_for(stub, "stub", model="stub-model")]):
        assert (await client.get("/admin")).status_code == 404
        assert (await client.get("/admin/api/config")).status_code == 404
        assert (await client.post("/admin/api/apply", json={})).status_code == 404
        schema = (await client.get("/openapi.json")).json()
        assert not [path for path in schema["paths"] if path.startswith("/admin")]


# -- the panel ---------------------------------------------------------------


async def test_every_url_the_panel_fetches_is_a_route_this_app_serves(admin_gateway):
    """The defect the ops page shipped with, checked for here before it ships.

    ``ops_page.py`` fetched ``"api/snapshot"`` relative, which a browser at
    ``/ops`` resolves to ``/api/snapshot`` -- not a route -- and thirteen green
    tests never noticed because every one of them requested the URL it wanted
    rather than the URL the page asked for. Reading the targets out of the served
    HTML is the only form of this check that cannot pass for an unrelated reason.
    """
    client, app = admin_gateway
    page = (await client.get("/admin")).text

    targets = re.findall(r"""fetch\(\s*["'`]([^"'`]+)["'`]""", page)
    assert targets, "no fetch() found in the panel; this test would prove nothing"

    served = {getattr(route, "path", None) for route in app.routes}
    for target in targets:
        assert target.startswith("/"), (
            f"the panel fetches {target!r} relative; from /admin a browser resolves "
            f"that to {urljoin('/admin', target)!r}"
        )
        assert target in served, f"the panel fetches {target!r}, which is not a route"


async def test_the_panel_never_stores_the_operator_token(admin_gateway):
    """It is held in a field and sent as a header, and that is all.

    A panel that remembered an operator credential in local storage would be a
    credential store nobody audited, sitting on the one interface that can
    rewrite every tenant's entitlements.
    """
    client, _ = admin_gateway
    page = (await client.get("/admin")).text

    for persistence in ("localStorage", "sessionStorage", "document.cookie"):
        assert persistence not in page


async def test_the_config_read_reports_both_documents_and_whether_writes_are_possible(
    admin_gateway,
):
    client, _ = admin_gateway
    payload = (await client.get("/admin/api/config")).json()

    assert payload["files"]["policy"]["exists"]
    assert payload["files"]["policy"]["text"] == ALLOW_ALL
    assert payload["files"]["principals"]["exists"]
    assert payload["writable"] is True
    assert payload["policy_active"] is True
    assert payload["models"] == ["stub-model"]


async def test_a_deployment_with_no_operator_token_says_so_before_it_is_asked(
    tmp_path, stub: StubBackend
):
    """``writable: false`` on the read, not a 503 discovered on the write.

    A panel that renders an Apply button on a gateway that cannot accept one has
    invited an operator to find out the hard way, halfway through an edit.
    """
    settings = _settings(tmp_path, admin_token="")
    async for client, _ in make_gateway(settings, [spec_for(stub, "stub", model="stub-model")]):
        assert (await client.get("/admin/api/config")).json()["writable"] is False


# -- what is running, and what it would decide -------------------------------


async def test_the_state_read_reports_what_is_running_not_what_is_on_disk(admin_gateway, tmp_path):
    """`/admin/api/config` is the files; this is what is deciding traffic.

    A reader that parsed the files itself would be answering "what does the tree
    say" while believing it had asked "what is being enforced", and those differ
    exactly in the case worth being told about — an edit nobody applied.
    """
    client, _ = admin_gateway
    (tmp_path / "policy.yaml").write_text("version: 1\nrules: []\n")

    state = (await client.get("/admin/api/state")).json()

    assert state["policy_active"] is True
    assert [rule["id"] for rule in state["rules"]] == ["allow-everything"]
    assert [p["subject"] for p in state["principals"]] == ["acme-prod"]
    assert state["models"] == ["stub-model"]


async def test_simulate_answers_without_touching_the_backend(admin_gateway, stub: StubBackend):
    client, _ = admin_gateway
    before = stub.call_count

    answer = (
        await client.post(
            "/admin/api/simulate", json={"subject": "acme-prod", "model": "stub-model"}
        )
    ).json()

    assert answer["allowed"] is True
    assert answer["stage"] == "allowed"
    assert answer["tenant_id"] == "acme"
    assert stub.call_count == before


async def test_simulate_insists_on_a_subject_and_a_model(admin_gateway):
    """A missing field is a caller that got the protocol wrong, and guessing a
    default for either would answer a question nobody asked."""
    client, _ = admin_gateway
    for body in ({}, {"subject": "acme-prod"}, {"model": "stub-model"}, {"subject": 1}):
        response = await client.post("/admin/api/simulate", json=body)
        assert response.status_code == 400, body


async def test_simulate_needs_no_operator_token(admin_gateway):
    """It discloses strictly less than `/admin/api/state` already does, and it is
    the question somebody has *before* they have a reason to hold a credential
    that can change anything."""
    response = await admin_gateway[0].post(
        "/admin/api/simulate", json={"subject": "nobody", "model": "stub-model"}
    )
    assert response.status_code == 200
    assert response.json()["stage"] == "auth"


# -- validate ----------------------------------------------------------------


async def test_validate_reports_the_impact_and_writes_nothing(admin_gateway, tmp_path):
    client, _ = admin_gateway
    before = (tmp_path / "policy.yaml").read_text()

    payload = (await client.post("/admin/api/validate", json={"policy": DENY_STUB})).json()

    assert payload["valid"]
    assert payload["diffs"]["policy"]
    assert [(c["subject"], c["model"]) for c in payload["decisions"]] == [
        ("acme-prod", "stub-model")
    ]
    (change,) = payload["decisions"]
    assert change["before"]["allowed"] is True
    assert change["after"]["allowed"] is False
    assert change["after"]["rule_id"] == "no-stub-model"
    assert (tmp_path / "policy.yaml").read_text() == before


async def test_validate_needs_no_operator_token(admin_gateway):
    """It discloses nothing the config read does not, and an operator who cannot
    see the blast radius until they have assembled the credential to apply it is
    an operator who assembles the credential first and looks second."""
    client, _ = admin_gateway
    response = await client.post("/admin/api/validate", json={"policy": DENY_STUB})
    assert response.status_code == 200


async def test_an_unparseable_document_is_a_verdict_not_an_error(admin_gateway):
    """200 with ``valid: false``. This endpoint is called on every keystroke, and
    a half-typed document is the normal state of one, not a failed request."""
    client, _ = admin_gateway
    response = await client.post("/admin/api/validate", json={"policy": "rules: [ unclosed"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["valid"] is False
    assert payload["errors"]
    assert payload["decisions"] == []


async def test_a_malformed_request_body_is_a_400(admin_gateway):
    """Distinct from a malformed *document*: this is a caller that got the
    protocol wrong, not an operator mid-edit."""
    client, _ = admin_gateway
    assert (await client.post("/admin/api/validate", json={"policy": 17})).status_code == 400
    assert (await client.post("/admin/api/validate", json=["nope"])).status_code == 400


# -- the operator credential -------------------------------------------------


async def test_a_write_without_the_token_is_refused(admin_gateway, tmp_path):
    client, _ = admin_gateway
    before = (tmp_path / "policy.yaml").read_text()

    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}):
        response = await client.post(
            "/admin/api/apply", json={"policy": DENY_STUB}, headers=headers
        )
        assert response.status_code == 401, headers

    assert (tmp_path / "policy.yaml").read_text() == before


async def test_a_gateway_with_no_token_configured_refuses_writes_with_503(
    tmp_path, stub: StubBackend
):
    """503 rather than 401, and the message names the variable.

    No token is not an open surface, it is a deployment that has not finished
    being configured. Answering 401 would send an operator looking for a
    credential that does not exist anywhere.
    """
    settings = _settings(tmp_path, admin_token="")
    async for client, _ in make_gateway(settings, [spec_for(stub, "stub", model="stub-model")]):
        response = await client.post("/admin/api/apply", json={"policy": DENY_STUB}, headers=AUTH)
        assert response.status_code == 503
        assert "LCP_ADMIN_TOKEN" in response.json()["error"]
        assert (tmp_path / "policy.yaml").read_text() == ALLOW_ALL


# -- apply -------------------------------------------------------------------


async def test_applying_writes_the_file_and_the_next_request_obeys_it(
    admin_gateway, tmp_path, stub: StubBackend
):
    """The assertion that makes the rest of this file worth anything.

    A reload that rebound an object nobody consults would satisfy every check on
    its own return value. This one asks the gateway, and the request is refused
    by a rule that did not exist when the process started.
    """
    client, _ = admin_gateway
    assert (await client.post("/v1/chat/completions", json=BODY)).status_code == 200
    served = stub.call_count

    response = await client.post("/admin/api/apply", json={"policy": DENY_STUB}, headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.json()["reloaded"] is True

    assert (tmp_path / "policy.yaml").read_text() == DENY_STUB

    refused = await client.post("/v1/chat/completions", json=BODY)
    assert refused.status_code == 403
    # Refused *before* the backend was called. A gateway that forwards and then
    # hides the answer has not refused anything.
    assert stub.call_count == served


async def test_the_previous_document_is_kept_beside_the_new_one(admin_gateway, tmp_path):
    client, _ = admin_gateway

    response = await client.post("/admin/api/apply", json={"policy": DENY_STUB}, headers=AUTH)

    (applied,) = response.json()["applied"]
    assert applied["kind"] == "policy"
    backup = tmp_path / applied["backup"].rsplit("/", 1)[-1]
    assert backup.read_text() == ALLOW_ALL


async def test_a_document_is_written_back_with_its_comments_intact(admin_gateway, tmp_path):
    """Applying an unchanged principal store alongside a policy edit must not
    reformat it. The panel sends text and the gateway writes that text."""
    client, _ = admin_gateway
    commented = ALLOW_ALL.replace("max_output_tokens: 256", "max_output_tokens: 128")

    await client.post("/admin/api/apply", json={"policy": commented}, headers=AUTH)

    written = (tmp_path / "policy.yaml").read_text()
    assert written == commented
    assert "# This comment is load-bearing" in written


async def test_an_unchanged_document_is_not_rewritten(admin_gateway, tmp_path):
    """No backup for a file that did not change.

    Backups are how an operator reconstructs what happened; one per page load of
    a file nobody edited buries the one that matters.
    """
    client, _ = admin_gateway

    response = await client.post(
        "/admin/api/apply",
        json={"policy": ALLOW_ALL, "principals": json.dumps(PRINCIPALS, indent=2)},
        headers=AUTH,
    )

    assert response.status_code == 200
    assert response.json()["applied"] == []
    assert list(tmp_path.glob("*.bak")) == []


async def test_an_invalid_document_leaves_the_file_and_the_engine_alone(admin_gateway, tmp_path):
    """Both documents are checked before either is opened for writing.

    A valid policy and a broken principal store in one request must not be able
    to leave the policy applied -- the gateway would then be running half of a
    change nobody proposed.
    """
    client, _ = admin_gateway

    response = await client.post(
        "/admin/api/apply",
        json={"policy": DENY_STUB, "principals": "{not json"},
        headers=AUTH,
    )

    assert response.status_code == 400
    assert (tmp_path / "policy.yaml").read_text() == ALLOW_ALL
    assert (await client.post("/v1/chat/completions", json=BODY)).status_code == 200


async def test_turning_the_policy_file_on_switches_which_source_decides(
    tmp_path, stub: StubBackend
):
    """From no policy file to one, at runtime.

    The mode change the impact table calls out: ``allowed_models`` stops being
    consulted the moment a policy document exists. Worth exercising end to end
    because it is the one apply that changes *which code path* decides, not just
    what that path concludes.
    """
    settings = _settings(tmp_path, policy=None)
    (tmp_path / "policy.yaml").unlink(missing_ok=True)

    async for client, _ in make_gateway(settings, [spec_for(stub, "stub", model="stub-model")]):
        assert (await client.get("/admin/api/config")).json()["policy_active"] is False
        # The dev principal used when auth is off is allowed every configured
        # model, so the legacy path permits this.
        assert (await client.post("/v1/chat/completions", json=BODY)).status_code == 200

        response = await client.post("/admin/api/apply", json={"policy": DENY_STUB}, headers=AUTH)
        assert response.status_code == 200
        assert (await client.get("/admin/api/config")).json()["policy_active"] is True
        assert (await client.post("/v1/chat/completions", json=BODY)).status_code == 403


# -- the reload has to reach everything that holds the store -----------------


async def test_a_credential_added_by_a_reload_can_authenticate(tmp_path, stub: StubBackend):
    """The aliasing trap, as an assertion.

    ``Authenticator`` keeps its own reference to the ``PrincipalStore`` it was
    constructed with. Assigning ``service.principals`` a new object would leave
    authentication deciding from the old file while ``entitlements()`` and the
    ops page read the new one -- and this exact request, with a credential the
    gateway had just been told about, would come back 401 'unknown principal'.

    Nothing else in the suite can catch it: every other check reads the store
    through ``service.principals``, which is the half that would be correct.
    """
    settings = _settings(
        tmp_path,
        auth_required=True,
        jwt_secret="test-secret",
        policy=None,
    )
    (tmp_path / "policy.yaml").unlink(missing_ok=True)

    newcomer = [
        *PRINCIPALS,
        {
            "subject": "newcomer",
            "tenant_id": "acme",
            "monthly_usd_quota": 5.0,
            "allowed_models": ["stub-model"],
        },
    ]

    async for client, _ in make_gateway(settings, [spec_for(stub, "stub", model="stub-model")]):
        token = issue_token(settings, "newcomer", tenant_id="acme")
        unknown = await client.post(
            "/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {token}"}
        )
        assert unknown.status_code == 401

        response = await client.post(
            "/admin/api/apply",
            json={"principals": json.dumps(newcomer, indent=2)},
            headers=AUTH,
        )
        assert response.status_code == 200, response.text

        accepted = await client.post(
            "/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {token}"}
        )
        assert accepted.status_code == 200, accepted.text
