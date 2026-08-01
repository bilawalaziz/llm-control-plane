"""Report the token-estimate error distribution from the decision log.

    .venv/bin/python scripts/estimate_error.py

"Your pre-flight estimate is wrong by construction -- what is the error
distribution, and do you reconcile?" is the first question this design invites,
so the answer is a script rather than an argument. It reads the estimate and the
upstream's own token count from the same rows and reports the spread.

A negative error means the estimate was **low**, which is the direction that
matters: a low estimate under-reserves and lets a tenant slip past its ceiling.
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from llm_control_plane.config import get_settings  # noqa: E402
from llm_control_plane.db import decision_log  # noqa: E402


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
    return ordered[index]


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=100_000)
    parser.add_argument("--model", default=None, help="restrict to one model")
    args = parser.parse_args()

    engine = create_async_engine(get_settings().database_url)
    query = (
        select(
            decision_log.c.model,
            decision_log.c.est_tokens_in,
            decision_log.c.tokens_in,
            decision_log.c.est_usd_cost,
            decision_log.c.usd_cost,
        )
        .where(decision_log.c.tokens_in > 0)
        .where(decision_log.c.est_tokens_in.isnot(None))
        .order_by(decision_log.c.id.desc())
        .limit(args.limit)
    )
    if args.model:
        query = query.where(decision_log.c.model == args.model)

    async with engine.connect() as conn:
        rows = list(await conn.execute(query))
    await engine.dispose()

    if not rows:
        print("No reconciled rows yet. Run some traffic through the gateway first.")
        return 1

    by_model: dict[str, list[tuple[int, int, float, float]]] = {}
    for model, est, actual, est_usd, usd in rows:
        by_model.setdefault(model, []).append((est, actual, est_usd or 0.0, usd or 0.0))

    print(f"Token-estimate error, {len(rows)} reconciled requests")
    print("error = (estimated prompt tokens - actual) / actual; negative means under-estimated\n")
    print("| model | n | mean | p5 | p50 | p95 | max under | max over | under-est. share |")
    print("|---|---|---|---|---|---|---|---|---|")
    for model, entries in sorted(by_model.items()):
        errors = [(est - actual) / actual for est, actual, _, _ in entries]
        under = sum(1 for e in errors if e < 0) / len(errors)
        print(
            f"| `{model}` | {len(errors)} | {statistics.fmean(errors):+.3f} "
            f"| {percentile(errors, 0.05):+.3f} | {percentile(errors, 0.50):+.3f} "
            f"| {percentile(errors, 0.95):+.3f} | {min(errors):+.3f} | {max(errors):+.3f} "
            f"| {under:.0%} |"
        )

    print("\nReservation accuracy (worst-case reserved vs actual modelled cost):")
    print("| model | n | mean reserved $ | mean actual $ | mean over-reservation |")
    print("|---|---|---|---|---|")
    for model, entries in sorted(by_model.items()):
        priced = [(e_usd, usd) for _, _, e_usd, usd in entries if e_usd > 0]
        if not priced:
            print(f"| `{model}` | 0 | _unpriced model, no rate-card entry_ | | |")
            continue
        reserved = statistics.fmean(r for r, _ in priced)
        actual = statistics.fmean(a for _, a in priced)
        print(
            f"| `{model}` | {len(priced)} | ${reserved:.8f} | ${actual:.8f} "
            f"| {reserved / actual:.2f}x |"
            if actual
            else f"| `{model}` | {len(priced)} | ${reserved:.8f} | $0 | n/a |"
        )
    print("\nCosts above are modelled from a published rate card, never billed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
