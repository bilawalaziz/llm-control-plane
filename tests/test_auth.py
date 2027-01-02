"""Authentication and the entitlement split.

The load-bearing assertion in this file is ``stub.call_count == 0`` on a denied
request. A gateway that refuses a caller *after* forwarding to the backend has
not refused anything -- it has paid for the request and then hidden the answer.
"""

from __future__ import annotations

import datetime as dt
import logging

import jwt
import pytest

from llm_control_plane.auth import check_jwt_secret, issue_token
from llm_control_plane.config import PUBLISHED_JWT_SECRET, PUBLISHED_JWT_SECRETS, Settings
from llm_control_plane.principals import PrincipalStore
from llm_control_plane.service import GatewayService

from .conftest import TEST_DATABASE_URL, make_gateway, spec_for

PRINCIPALS = [
    {
        "subject": "allowed",
        "tenant_id": "tenant-a",
        "monthly_usd_quota": 10.0,
        "allowed_models": ["stub-model"],
    },
    {
        "subject": "wrong-model",
        "tenant_id": "tenant-b",
        "monthly_usd_quota": 10.0,
        "allowed_models": ["some-other-model"],
    },
    {
        "subject": "no-models",
        "tenant_id": "tenant-c",
        "monthly_usd_quota": 10.0,
        "allowed_models": [],
    },
]


@pytest.fixture
def auth_settings() -> Settings:
    return Settings(
        database_url=TEST_DATABASE_URL,
        enabled_backends="cheap",
        auth_required=True,
        jwt_secret="test-secret",
    )


@pytest.fixture
def store() -> PrincipalStore:
    return PrincipalStore.from_dicts(PRINCIPALS)


@pytest.fixture
async def auth_gateway(auth_settings, stub_spec, store):
    async for item in make_gateway(auth_settings, [stub_spec], principals=store):
        yield item


def bearer(settings: Settings, subject: str, tenant_id: str) -> dict:
    return {"Authorization": f"Bearer {issue_token(settings, subject, tenant_id=tenant_id)}"}


BODY = {"model": "stub-model", "messages": [{"role": "user", "content": "hi"}]}


@pytest.mark.asyncio
async def test_valid_token_is_accepted_and_attributed(auth_gateway, auth_settings, db_reader):
    client, _ = auth_gateway
    response = await client.post(
        "/v1/chat/completions",
        json=BODY,
        headers=bearer(auth_settings, "allowed", "tenant-a"),
    )
    assert response.status_code == 200
    rows = await db_reader(response.headers["x-trace-id"])
    assert rows[0]["principal"] == "allowed"
    assert rows[0]["tenant_id"] == "tenant-a"


@pytest.mark.asyncio
async def test_missing_token_is_401_and_never_reaches_the_backend(auth_gateway, stub, db_reader):
    client, _ = auth_gateway
    response = await client.post("/v1/chat/completions", json=BODY)
    assert response.status_code == 401
    assert stub.call_count == 0, "unauthenticated request reached the upstream"
    rows = await db_reader(response.headers["x-trace-id"])
    assert rows[0]["decision"] == "deny_auth"


@pytest.mark.asyncio
async def test_token_signed_with_the_wrong_key_is_rejected(auth_gateway, auth_settings, stub):
    client, _ = auth_gateway
    forged = Settings(
        database_url=TEST_DATABASE_URL,
        jwt_secret="not-the-real-secret",
        jwt_audience=auth_settings.jwt_audience,
        jwt_issuer=auth_settings.jwt_issuer,
    )
    response = await client.post(
        "/v1/chat/completions",
        json=BODY,
        headers=bearer(forged, "allowed", "tenant-a"),
    )
    assert response.status_code == 401
    assert stub.call_count == 0


@pytest.mark.asyncio
async def test_expired_token_is_rejected(auth_gateway, auth_settings, stub):
    client, _ = auth_gateway
    now = dt.datetime.now(dt.UTC)
    expired = jwt.encode(
        {
            "sub": "allowed",
            "tenant_id": "tenant-a",
            "aud": auth_settings.jwt_audience,
            "iss": auth_settings.jwt_issuer,
            "iat": now - dt.timedelta(hours=2),
            "exp": now - dt.timedelta(hours=1),
        },
        auth_settings.jwt_secret,
        algorithm="HS256",
    )
    response = await client.post(
        "/v1/chat/completions", json=BODY, headers={"Authorization": f"Bearer {expired}"}
    )
    assert response.status_code == 401
    assert stub.call_count == 0


@pytest.mark.asyncio
async def test_unknown_subject_is_rejected_even_with_a_valid_signature(
    auth_gateway, auth_settings, stub
):
    """A correctly signed token for a principal we have no record of gets nothing."""
    client, _ = auth_gateway
    response = await client.post(
        "/v1/chat/completions",
        json=BODY,
        headers=bearer(auth_settings, "ghost", "tenant-z"),
    )
    assert response.status_code == 401
    assert stub.call_count == 0


@pytest.mark.asyncio
async def test_token_cannot_assert_a_different_tenant(auth_gateway, auth_settings, stub):
    """The token claims tenant-a's model access while the store says tenant-b."""
    client, _ = auth_gateway
    response = await client.post(
        "/v1/chat/completions",
        json=BODY,
        headers=bearer(auth_settings, "wrong-model", "tenant-a"),  # store says tenant-b
    )
    assert response.status_code == 401
    assert stub.call_count == 0


@pytest.mark.asyncio
async def test_disallowed_model_is_403_with_no_upstream_call(
    auth_gateway, auth_settings, stub, db_reader
):
    client, _ = auth_gateway
    response = await client.post(
        "/v1/chat/completions",
        json=BODY,
        headers=bearer(auth_settings, "wrong-model", "tenant-b"),
    )
    assert response.status_code == 403
    assert stub.call_count == 0, "denied principal still cost us an upstream call"
    rows = await db_reader(response.headers["x-trace-id"])
    assert rows[0]["decision"] == "deny_policy"
    assert rows[0]["tenant_id"] == "tenant-b"


@pytest.mark.asyncio
async def test_empty_allow_list_denies_rather_than_wildcards(auth_gateway, auth_settings, stub):
    """The fail-closed case: no configured models means no models, not all models."""
    client, _ = auth_gateway
    response = await client.post(
        "/v1/chat/completions",
        json=BODY,
        headers=bearer(auth_settings, "no-models", "tenant-c"),
    )
    assert response.status_code == 403
    assert stub.call_count == 0


@pytest.mark.asyncio
async def test_a_grant_for_a_model_nothing_serves_is_named_at_startup(stub, auth_settings, caplog):
    """A stale entitlement is invisible until a tenant asks for it and gets a 404.

    ``config/principals.example.json`` granted ``mistral:latest`` for however
    long that stopped being a backend, and nothing anywhere said so. It is a
    warning rather than a refusal: which tiers are enabled is a deployment
    choice, so a file written for several deployments will legitimately name a
    model this process is not running.
    """
    from llm_control_plane.principals import Principal, PrincipalStore

    principals = PrincipalStore(
        {
            "stale": Principal(
                subject="stale",
                tenant_id="t",
                monthly_usd_quota=1.0,
                allowed_models=("stub-model", "mistral:latest"),
            )
        }
    )
    spec = spec_for(stub, "only", model="stub-model")

    with caplog.at_level(logging.WARNING, logger="llm_control_plane.service"):
        async for _client, _app in make_gateway(auth_settings, [spec], principals=principals):
            pass

    warned = [r.getMessage() for r in caplog.records if "no enabled backend" in r.getMessage()]
    assert warned, "a grant for an absent model started up silently"
    assert "mistral:latest" in warned[0]
    assert "stub-model" not in warned[0].split("is granted")[1].split(",")[0]


def test_the_shipped_example_only_grants_models_this_repo_declares():
    """The example is the first thing anyone copies, so it has to be current."""
    from llm_control_plane.config import Settings
    from llm_control_plane.principals import PrincipalStore

    store = PrincipalStore.from_file("config/principals.example.json")
    declared = {spec.model for spec in Settings(database_url="x").backends}
    granted = {m for p in store.principals.values() for m in p.allowed_models}

    assert granted <= declared, f"example grants models nothing declares: {granted - declared}"


# -- the signing secret ------------------------------------------------------


def _signing(secret: str, **kwargs) -> Settings:
    # Both fields are passed so that neither the suite's environment nor a
    # developer's `.env` can decide what these tests see.
    base = {"jwt_secret": secret, "auth_required": True, "allow_dev_jwt_secret": False}
    base.update(kwargs)
    return Settings(**base)


@pytest.mark.parametrize("secret", sorted(PUBLISHED_JWT_SECRETS))
def test_the_gateway_will_not_start_on_a_published_secret(store, secret):
    """Asserted through the service, because a check nothing calls protects
    nothing. Without it a deployment that forgot `LCP_JWT_SECRET` accepts a
    token signed with a value anybody can read."""
    with pytest.raises(RuntimeError, match="LCP_JWT_SECRET"):
        GatewayService(_signing(secret), None, principals=store)


def test_leaving_the_secret_unset_is_refused(monkeypatch):
    """The case that actually happens: nobody configured anything."""
    monkeypatch.delenv("LCP_JWT_SECRET", raising=False)
    monkeypatch.delenv("LCP_ALLOW_DEV_JWT_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="published"):
        check_jwt_secret(Settings(_env_file=None, auth_required=True))


@pytest.mark.parametrize("secret", ["", "   "])
def test_a_blank_secret_is_refused_even_with_the_opt_in(secret):
    with pytest.raises(RuntimeError, match="blank"):
        check_jwt_secret(_signing(secret, allow_dev_jwt_secret=True))


def test_the_opt_in_allows_the_published_secret_and_says_so(caplog):
    with caplog.at_level(logging.WARNING, logger="llm_control_plane.auth"):
        check_jwt_secret(_signing(PUBLISHED_JWT_SECRET, allow_dev_jwt_secret=True))
    assert "local use only" in caplog.text


def test_a_secret_of_its_own_needs_no_opt_in():
    check_jwt_secret(_signing("a-value-nobody-else-has-0123456789abcdef"))


def test_the_secret_is_not_checked_when_auth_is_off():
    """No token is verified, so refusing would only break a baseline run."""
    check_jwt_secret(_signing(PUBLISHED_JWT_SECRET, auth_required=False))
