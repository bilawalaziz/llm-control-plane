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

from .config import Settings
from .errors import AuthError
from .metrics import AUTH_FAILURES
from .principals import Principal, PrincipalStore

log = logging.getLogger(__name__)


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
                subject, claimed_tenant, principal.tenant_id,
            )
            raise AuthError("invalid token")

        return principal


def issue_token(
    settings: Settings, subject: str, *, tenant_id: str, ttl_seconds: int = 3600
) -> str:
    """Mint a token. Development and load-test helper, not a production issuer."""
    import datetime as dt

    now = dt.datetime.now(dt.UTC)
    return jwt.encode(
        {
            "sub": subject,
            "tenant_id": tenant_id,
            "aud": settings.jwt_audience,
            "iss": settings.jwt_issuer,
            "iat": now,
            "exp": now + dt.timedelta(seconds=ttl_seconds),
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
