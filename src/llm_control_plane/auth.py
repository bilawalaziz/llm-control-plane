"""JWT authentication.

Validated on every request. There is no session, no cache of decoded tokens and
no "trusted" path -- a gateway that skips validation for some callers is a
gateway with an authentication bypass in it.

What the token is allowed to say is deliberately narrow: identity (``sub``) and,
for convenience, the tenant it claims. Everything with a cost attached is looked
up from the principal store. See ``principals.py`` for why.
"""

from __future__ import annotations

import logging

import jwt

from .config import PUBLISHED_JWT_SECRETS, Settings
from .errors import AuthError
from .metrics import AUTH_FAILURES
from .principals import Principal, PrincipalStore

log = logging.getLogger(__name__)


def check_jwt_secret(settings: Settings) -> None:
    """Refuse to start on a signing secret that anybody can know.

    With HS256 whoever holds the secret can mint a token for any subject in the
    principal store, and spend that tenant's quota. The default is published, so
    a deployment that forgot to set one would look healthy while accepting
    forgeries. A blank secret is refused whatever the opt-in says. With auth off
    no token is verified, so there is nothing to protect.
    """
    if not settings.auth_required:
        return
    if not settings.jwt_secret.strip():
        raise RuntimeError("LCP_JWT_SECRET is blank. Set it to a random value of 32 bytes or more.")
    if settings.jwt_secret not in PUBLISHED_JWT_SECRETS:
        return
    if not settings.allow_dev_jwt_secret:
        raise RuntimeError(
            "LCP_JWT_SECRET is the development value published in this repository. "
            "Set it to a random value of 32 bytes or more, or, for a local run only, "
            "set LCP_ALLOW_DEV_JWT_SECRET=true."
        )
    log.warning(
        "using the published development JWT secret (LCP_ALLOW_DEV_JWT_SECRET=true). "
        "Anyone can sign a token this gateway accepts; for local use only."
    )


class Authenticator:
    def __init__(self, settings: Settings, store: PrincipalStore) -> None:
        self.settings = settings
        self.store = store

    def authenticate(self, authorization: str | None) -> Principal:
        if not authorization:
            AUTH_FAILURES.labels(reason="missing").inc()
            raise AuthError("missing Authorization header")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            AUTH_FAILURES.labels(reason="malformed").inc()
            raise AuthError("Authorization header must be 'Bearer <token>'")

        try:
            claims = jwt.decode(
                token,
                self.settings.jwt_secret,
                algorithms=[self.settings.jwt_algorithm],
                audience=self.settings.jwt_audience,
                issuer=self.settings.jwt_issuer,
                options={"require": ["exp", "sub", "aud", "iss"]},
            )
        except jwt.ExpiredSignatureError as exc:
            AUTH_FAILURES.labels(reason="expired").inc()
            raise AuthError("token has expired") from exc
        except jwt.InvalidTokenError as exc:
            # The reason is deliberately not echoed to the caller: telling an
            # attacker which part of their forgery failed is free help.
            AUTH_FAILURES.labels(reason="invalid").inc()
            log.warning("rejected token: %s", exc)
            raise AuthError("invalid token") from exc

        subject = str(claims.get("sub") or "")
        principal = self.store.get(subject)
        if principal is None:
            # A structurally valid token for a subject we do not know about.
            # Fail closed: an unknown principal has no quota and no models.
            AUTH_FAILURES.labels(reason="unknown_principal").inc()
            raise AuthError("unknown principal")

        claimed_tenant = claims.get("tenant_id")
        if claimed_tenant is not None and claimed_tenant != principal.tenant_id:
            # The token asserted a tenant that disagrees with the server-side
            # record. That is either a misconfiguration or an attempt at
            # cross-tenant access, and both deserve a refusal.
            AUTH_FAILURES.labels(reason="tenant_mismatch").inc()
            log.warning(
                "tenant mismatch for %s: token says %s, store says %s",
                subject,
                claimed_tenant,
                principal.tenant_id,
            )
            raise AuthError("invalid token")

        return self._apply_delegation(principal, claims)

    def _apply_delegation(self, principal: Principal, claims: dict) -> Principal:
        """Honour an `act` claim: this call is made on behalf of someone else.

        Shaped after RFC 8693's actor claim, because that is what an agent
        calling a model on a user's behalf actually is. The delegator must be a
        principal this gateway knows and must be **on the same tenant** --
        cross-tenant delegation is indistinguishable from cross-tenant access,
        and a delegation feature is a poor place to introduce one.

        The claim can only ever reduce what the caller may do. It is safe for a
        token to assert it for exactly that reason: there is no value of `act`
        that grants anything, so a forged one is not an escalation. Compare
        `tenant_id`, which the token may also assert and which is checked
        against the store rather than trusted -- that one could widen access.
        """
        actor = claims.get("act")
        subject = actor.get("sub") if isinstance(actor, dict) else actor
        if not subject:
            return principal
        subject = str(subject)

        delegator = self.store.get(subject)
        if delegator is None:
            AUTH_FAILURES.labels(reason="unknown_delegator").inc()
            raise AuthError("unknown principal")
        if delegator.tenant_id != principal.tenant_id:
            AUTH_FAILURES.labels(reason="cross_tenant_delegation").inc()
            log.warning(
                "refusing cross-tenant delegation: %s (%s) acting for %s (%s)",
                principal.subject,
                principal.tenant_id,
                subject,
                delegator.tenant_id,
            )
            raise AuthError("invalid token")

        from dataclasses import replace

        return replace(principal, acting_for=subject)


def issue_token(
    settings: Settings,
    subject: str,
    *,
    tenant_id: str,
    ttl_seconds: int = 3600,
    on_behalf_of: str | None = None,
) -> str:
    """Mint a token. Development and load-test helper, not a production issuer."""
    import datetime as dt

    now = dt.datetime.now(dt.UTC)
    return jwt.encode(
        {
            "sub": subject,
            "tenant_id": tenant_id,
            **({"act": {"sub": on_behalf_of}} if on_behalf_of else {}),
            "aud": settings.jwt_audience,
            "iss": settings.jwt_issuer,
            "iat": now,
            "exp": now + dt.timedelta(seconds=ttl_seconds),
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
