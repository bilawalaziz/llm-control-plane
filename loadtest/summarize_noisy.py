"""Per-tenant percentiles for the noisy-neighbour arms, from the decision log.

**Not from Prometheus and not from locust.** ``metrics.py`` has exactly one
tenant-labelled metric (``USD_SPEND``); latency histograms are labelled by
backend and outcome, so per-tenant latency cannot be read from them at all. The
decision log has ``tenant_id``, ``latency_ms``, ``ttft_ms``, ``decision`` and
``ts`` per request, and an index on ``(tenant_id, ts)``.

Reading it there also gives exact percentiles instead of bucket interpolation,
and sidesteps locust counting two events per request.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import re
import sys
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from llm_control_plane.db import decision_log  # noqa: E402

DB_URL = os.environ.get(
    "LCP_DATABASE_URL", "postgresql+asyncpg://lcp:lcp@localhost:5433/lcp"
)


def pct(values: list[float], q: float) -> float | None:
    """Exact percentile, nearest-rank. None below a sample floor.

    The victim is deliberately low-rate, so a p99 over a two-minute arm can rest
    on a handful of samples. Printing it anyway would invite a reader to compare
    two numbers that are each one unlucky request wide.
    """
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))
    return ordered[index]


def parse_ts(raw: str) -> dt.datetime:
    """`date -u +%...%6NZ` can emit 9-digit fractions; fromisoformat wants 6.

    Passing the string straight to the query is what failed the first time --
    Postgres will not compare timestamptz to varchar, and the error arrives only
    after the campaign has finished.
    """
    cleaned = re.sub(r"(\.\d{6})\d*Z?$", r"\1+00:00", raw.strip())
    return dt.datetime.fromisoformat(cleaned)


async def rows_for(engine, start: dt.datetime, end: dt.datetime) -> list[dict]:
    async with engine.connect() as conn:
        result = await conn.execute(
            select(decision_log).where(
                decision_log.c.ts >= start, decision_log.c.ts <= end
            )
        )
        return [dict(r._mapping) for r in result]


def summarise(rows: list[dict], tenant: str) -> dict:
    mine = [r for r in rows if r["tenant_id"] == tenant]
    ok = [r for r in mine if r["decision"] == "allow"]
    lat = [r["latency_ms"] for r in ok]
    ttft = [r["ttft_ms"] for r in ok if r["ttft_ms"] is not None]
    return {
        "requests": len(mine),
        "allowed": len(ok),
        "denied_quota": sum(1 for r in mine if r["decision"] == "deny_quota"),
        "p50": pct(lat, 0.50), "p95": pct(lat, 0.95), "p99": pct(lat, 0.99),
        "ttft_p50": pct(ttft, 0.50), "ttft_p95": pct(ttft, 0.95),
    }


def fmt(value: float | None, samples: int, floor: int = 20) -> str:
    if value is None:
        return "—"
    if samples < floor:
        return f"{value:.0f}*"
    return f"{value:.0f}"


async def main(root: Path) -> int:
    windows_file = root / "windows.tsv"
    if not windows_file.exists():
        print("no windows.tsv; run run_noisy.sh first")
        return 1

    engine = create_async_engine(DB_URL)
    arms: list[tuple[str, dict, dict]] = []
    try:
        for line in windows_file.read_text().splitlines():
            if not line.strip():
                continue
            name, start, end = line.split("\t")
            rows = await rows_for(engine, parse_ts(start), parse_ts(end))
            arms.append((name, summarise(rows, "victim"), summarise(rows, "noisy")))
    finally:
        await engine.dispose()

    print("### Per-tenant latency by arm (decision log, exact percentiles)\n")
    print("| arm | tenant | requests | allowed | quota-denied | p50 | p95 | p99 | TTFT p95 |")
    print("|---|---|---|---|---|---|---|---|---|")
    for name, victim, noisy in arms:
        for label, s in (("victim", victim), ("noisy", noisy)):
            print(
                f"| {name} | {label} | {s['requests']} | {s['allowed']} "
                f"| {s['denied_quota']} | {fmt(s['p50'], s['allowed'])} "
                f"| {fmt(s['p95'], s['allowed'])} | {fmt(s['p99'], s['allowed'])} "
                f"| {fmt(s['ttft_p95'], s['allowed'])} |"
            )
    print("\n`*` = fewer than 20 samples behind the percentile; indicative only.")

    # The decision log is written by a bounded, non-blocking queue that drops
    # rather than stalling the request path. Under a rejection storm -- which is
    # exactly what a working concurrency cap produces -- it can drop most of the
    # arm. Reporting percentiles from that silently would be worse than not
    # reporting them, so the drop counter is checked against every arm.
    for name, _v, _n in arms:
        metrics = root / f"{name}.metrics.txt"
        if not metrics.exists():
            continue
        text = metrics.read_text()
        dropped = re.search(r"^lcp_decision_log_write_failures_total\s+(\S+)", text, re.M)
        seen = re.search(r'^lcp_stage_duration_seconds_count\{stage="auth"\}\s+(\S+)', text, re.M)
        if not (dropped and seen):
            continue
        lost, total = float(dropped.group(1)), float(seen.group(1))
        if lost > 0:
            print(
                f"\n⚠  {name}: the decision log dropped {lost:,.0f} rows of "
                f"{total:,.0f} requests ({lost / total * 100:.0f}%). Percentiles for "
                "this arm are from a partial sample -- prefer locust's "
                "client-side view, which sees every request it sent."
            )

    # A quota-capped arm contains two regimes: before the noisy tenant exhausts
    # its budget it is competing for the backend, and after it is only competing
    # for the gateway. A single p95 over the whole arm averages them into a
    # number that looks like partial isolation and is an artefact of where the
    # boundary happened to fall.
    engine2 = create_async_engine(DB_URL)
    try:
        for line in windows_file.read_text().splitlines():
            if not line.strip() or "quota-capped" not in line:
                continue
            name, start, end = line.split("\t")
            rows = await rows_for(engine2, parse_ts(start), parse_ts(end))
            denials = sorted(
                r["ts"] for r in rows
                if r["tenant_id"] == "noisy" and r["decision"] == "deny_quota"
            )
            if not denials:
                continue
            cut = denials[0]
            before = [r for r in rows if r["ts"] < cut]
            after = [r for r in rows if r["ts"] >= cut]
            print(f"\n### {name}, split at the noisy tenant's first quota denial\n")
            print("| period | victim requests | victim p50 | victim p95 | noisy admitted |")
            print("|---|---|---|---|---|")
            for label, subset in (("before exhaustion", before), ("after", after)):
                v = summarise(subset, "victim")
                n = summarise(subset, "noisy")
                print(
                    f"| {label} | {v['requests']} | {fmt(v['p50'], v['allowed'])} "
                    f"| {fmt(v['p95'], v['allowed'])} | {n['allowed']} |"
                )
    finally:
        await engine2.dispose()

    if arms:
        baseline = arms[0][1]
        print("\n### The isolation question\n")
        print("| arm | victim p95 (ms) | Δ vs baseline | victim requests | noisy admitted |")
        print("|---|---|---|---|---|")
        for name, victim, noisy in arms:
            if victim["p95"] is None or baseline["p95"] is None:
                delta = "—"
            else:
                delta = f"{victim['p95'] - baseline['p95']:+.0f}"
            print(
                f"| {name} | {fmt(victim['p95'], victim['allowed'])} | {delta} "
                f"| {victim['requests']} | {noisy['allowed']} |"
            )
        print()
        print("The victim is open-loop, so its request count should hold roughly")
        print("constant across arms. If it falls when the noisy tenant is running,")
        print("the victim could not keep its offered rate at the degraded latency")
        print("and the measured damage understates the real damage.")
    return 0


if __name__ == "__main__":
    raise SystemExit(
        asyncio.run(main(Path(sys.argv[1] if len(sys.argv) > 1 else "loadtest/results/noisy")))
    )
