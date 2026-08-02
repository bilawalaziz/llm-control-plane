"""Turn the coalescing campaign into the one table that answers it.

The question is not "how many requests returned quickly" -- a coalesced follower
and a semantic cache hit both do. It is **how many generations the backend
actually performed**, which is the only thing that changes cost.

So this reads the decision log in Postgres directly rather than the gateway's own
counters. Counters here are a report incremented after the writes they describe;
the log is written on every terminal path and is outside the process under test.
The two are printed side by side so a divergence is visible rather than assumed.

The log distinguishes the three ways a request can avoid generating:

    cache_kind='exact'                    the same wording, answered from cache
    cache_kind='semantic', coalesced=f    a *stored* answer, near enough
    coalesced=t                           waited for one still being generated

Only the last is this feature. Separating them matters because the semantic cache
is on in every coalescing arm -- it has to be, the registry lives inside the same
layer -- so an arm that counted all three would credit coalescing with the
cache's work.

    .venv/bin/python loadtest/summarize_coalesce.py loadtest/results/coalesce
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import sys
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

DB_URL = "postgresql+asyncpg://lcp:lcp@localhost:5433/lcp"


def parse_ts(raw: str) -> dt.datetime:
    """The runner writes `date -u`'s ISO string; asyncpg binds datetimes only.

    Two shapes to absorb: the trailing ``Z`` that ``fromisoformat`` rejects on
    older stamps, and a fractional part of more than six digits -- GNU date can
    emit nanoseconds, and Python's parser stops at microseconds.
    """
    text_ = raw.rstrip("Z")
    if "." in text_:
        head, _, frac = text_.partition(".")
        text_ = f"{head}.{frac[:6]}"
    return dt.datetime.fromisoformat(text_).replace(tzinfo=dt.UTC)


def scrape(path: Path) -> dict[str, float]:
    """Prometheus text format -> flat dict, for the counters worth cross-checking."""
    out: dict[str, float] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        if line.startswith("#") or not line.strip():
            continue
        m = re.match(r"^(\w+)(?:\{(.*)\})?\s+(\S+)$", line)
        if not m:
            continue
        name, labels, raw = m.group(1), m.group(2) or "", m.group(3)
        try:
            value = float(raw)
        except ValueError:
            continue
        event = re.search(r'event="([^"]+)"', labels)
        if name == "lcp_semantic_cache_events_total" and event:
            out[f"semantic_{event.group(1)}"] = value
        elif name == "lcp_cache_events_total" and event:
            out[f"cache_{event.group(1)}"] = value
        elif name == "lcp_decision_log_write_failures_total":
            out["log_write_failures"] = value
    return out


async def from_log(engine, started: dt.datetime, ended: dt.datetime) -> dict[str, int]:
    """Count outcomes for one arm, over the window the runner recorded for it.

    The decision log accumulates across arms -- it is the artefact every
    published number is read from and is never truncated -- and each arm runs
    under the same principal, so the window is what separates them. The runner
    writes the boundaries after the arm's gateway has stopped, so a request still
    draining cannot land in the next arm's count.
    """
    query = text("""
        SELECT
          count(*)                                                  AS requests,
          count(*) FILTER (WHERE NOT cache_hit)                     AS generations,
          count(*) FILTER (WHERE cache_kind = 'exact')              AS exact_hits,
          count(*) FILTER (WHERE cache_kind = 'semantic'
                             AND NOT coalesced)                     AS semantic_hits,
          count(*) FILTER (WHERE coalesced)                         AS coalesced,
          -- Not `decision <> 'allow'`. A request served from either cache is
          -- logged as 'cache_hit', so that predicate called every dedup a
          -- refusal and flagged a clean run as invalid in all four arms -- the
          -- count coming out as exactly coalesced + semantic hits. What this
          -- check exists to catch is an arm that measured the refusal path
          -- instead of the generation path: deny_*, error, upstream_error,
          -- client_disconnect, and rows still 'pending' because nothing closed
          -- them out.
          count(*) FILTER (WHERE decision NOT IN ('allow', 'cache_hit'))
                                                                    AS refusals,
          count(DISTINCT request_hash)                              AS distinct_prompts
        FROM decision_log
        WHERE ts >= :started AND ts <= :ended
    """)
    async with engine.connect() as conn:
        row = (await conn.execute(query, {"started": started, "ended": ended})).mappings().one()
    return dict(row)


def main() -> None:
    out_dir = Path(sys.argv[1] if len(sys.argv) > 1 else "loadtest/results/coalesce")
    manifest = out_dir / "arms.json"
    if not manifest.exists():
        raise SystemExit(f"no {manifest}; run ./loadtest/run_coalesce.sh first")
    arms = json.loads(manifest.read_text())

    engine = create_async_engine(DB_URL)

    async def gather() -> list[dict]:
        rows = []
        for arm in arms:
            log = await from_log(engine, parse_ts(arm["started_at"]), parse_ts(arm["ended_at"]))
            rows.append({**arm, **log, **scrape(out_dir / f"{arm['name']}.metrics.txt")})
        await engine.dispose()
        return rows

    rows = asyncio.run(gather())

    print("\n## Generations performed, by arrival spread\n")
    print("| arm | coalescing | stagger | requests | generations | coalesced | semantic hits |")
    print("|---|---|---|---|---|---|---|")
    for r in rows:
        print(
            f"| {r['name']} | {'on' if r['coalescing'] else 'off'} | {r['stagger_ms']} ms "
            f"| {r['requests']} | **{r['generations']}** | {r['coalesced']} "
            f"| {r['semantic_hits']} |"
        )

    # Paired by stagger, not against a single control. Whether a paraphrase finds
    # a stored answer depends on whether the leader finished before it arrived, so
    # a control run at one spread says nothing about an arm run at another -- the
    # difference would be the spread as much as the feature.
    controls = {r["stagger_ms"]: r for r in rows if not r["coalescing"]}
    treated = [r for r in rows if r["coalescing"]]
    if controls and treated:
        print("\n## Each spread against its own control\n")
        print("| stagger | off | on | avoided | change |")
        print("|---|---|---|---|---|")
        for r in treated:
            control = controls.get(r["stagger_ms"])
            if control is None:
                print(
                    f"| {r['stagger_ms']} ms | — | {r['generations']} | — "
                    f"| no control at this spread |"
                )
                continue
            base = control["generations"]
            delta = f"{(r['generations'] - base) / base:+.1%}" if base else "—"
            print(
                f"| {r['stagger_ms']} ms | {base} | {r['generations']} "
                f"| {base - r['generations']} | {delta} |"
            )

    print("\n## Counters against the log — a divergence here is the story\n")
    print("| arm | log coalesced | counter coalesced | log rows dropped |")
    print("|---|---|---|---|")
    for r in rows:
        print(
            f"| {r['name']} | {r['coalesced']} "
            f"| {int(r.get('semantic_coalesced', 0))} "
            f"| {int(r.get('log_write_failures', 0))} |"
        )

    refused = [r for r in rows if r["refusals"]]
    if refused:
        print("\n**Refusals present**, so these arms are not measuring what they claim:")
        for r in refused:
            print(f"- {r['name']}: {r['refusals']} non-allow decisions")


if __name__ == "__main__":
    main()
