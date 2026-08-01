"""Mint a tenant JWT for local development and load tests.

    .venv/bin/python scripts/mint_token.py acme-prod

Reads the same settings the gateway does, so a token minted here verifies
there. This is a development issuer, not a production one -- a real deployment
would have tokens issued by whatever already owns customer identity, and this
gateway would only ever verify them.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_control_plane.auth import issue_token  # noqa: E402
from llm_control_plane.config import get_settings  # noqa: E402
from llm_control_plane.service import load_principals  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("subject", help="principal subject, e.g. acme-prod")
    parser.add_argument("--ttl", type=int, default=86400, help="seconds until expiry")
    args = parser.parse_args()

    settings = get_settings()
    store = load_principals(settings)
    principal = store.get(args.subject)
    if principal is None:
        known = ", ".join(sorted(store.principals)) or "(none)"
        print(f"unknown subject {args.subject!r}. known subjects: {known}", file=sys.stderr)
        return 1

    print(
        issue_token(
            settings, principal.subject, tenant_id=principal.tenant_id, ttl_seconds=args.ttl
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
