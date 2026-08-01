"""Can the paraphrase workload produce a semantic hit at all?

The semantic campaign drives `loadtest.common.PARAPHRASE_FAMILIES`: eight
information needs, five wordings each. If those wordings do not actually land
near each other under the configured embedding model, a campaign reporting zero
semantic hits would be indistinguishable from a working cache measured with a
workload that could never hit it. That is the failure `rules/measurement.md`
exists to catch, and this script is the pre-flight check for it.

**It answers one question:** what fraction of same-family pairs clear a candidate
threshold, and where do *different*-family pairs land? The second half is not
optional. "74% of pairs clear 0.90" says nothing on its own — if unrelated
questions also clear 0.90, the cache would serve arbitrary answers and the
workload proves the opposite of what it looks like.

This check was quoted in the rules for weeks with **no committed script behind
it**, which made its numbers unverifiable and therefore unusable. Their absence
is why this file exists; the lesson is in `rules/measurement.md`.

Nothing here starts a gateway or touches Redis. It needs Ollama on 11434 and
warms the model first. Similarity is deterministic, so contention on the card
changes the runtime and not the numbers — but the run records what else was
resident anyway.

    .venv/bin/python -m evals.family_similarity
    .venv/bin/python -m evals.family_similarity --write
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import statistics
import time
from itertools import combinations
from pathlib import Path

from evals.threshold_sweep import cosine, describe, embed_all
from llm_control_plane.embeddings import EmbeddingClient
from loadtest.common import PARAPHRASE_FAMILIES

# embed_all is reused rather than reimplemented so this check renders prompts
# exactly as the gateway does -- render_prompt plus the configured prefix. A
# similarity measured on raw strings would not transfer to a gateway that embeds
# "user: ...", which is the whole point of running the check at all.

HERE = Path(__file__).parent
RESULTS_DIR = HERE / "results" / "family-similarity"

# The thresholds worth reporting: the semantic cache's configured default and the
# two candidates below it that the sweep in evals/threshold_sweep.py considered.
# A finer sweep would suggest a precision this corpus does not have -- 80 pairs
# means one pair is 1.25 percentage points.
REPORTED = [0.90, 0.93, 0.95]


def family_of(text: str, families: list[list[str]]) -> int:
    for index, family in enumerate(families):
        if text in family:
            return index
    raise KeyError(text)


def score_pairs(
    vectors: dict[str, list[float]], families: list[list[str]]
) -> tuple[list[tuple[float, str, str]], list[tuple[float, str, str]]]:
    """Split every distinct pair into same-family and cross-family.

    Every pair is scored exactly once (``combinations`` over the flattened pool),
    so a prompt is never compared against itself and no pair is counted twice.
    The first version of the threshold sweep got that wrong by iterating over
    pair fields, and put a 1.0 at the top of its 'unrelated' population.
    """
    pool = [text for family in families for text in family]
    same: list[tuple[float, str, str]] = []
    cross: list[tuple[float, str, str]] = []
    for left, right in combinations(pool, 2):
        score = cosine(vectors[left], vectors[right])
        bucket = same if family_of(left, families) == family_of(right, families) else cross
        bucket.append((score, left, right))
    return same, cross


def clearing(scores: list[float], threshold: float) -> tuple[int, float]:
    cleared = sum(1 for s in scores if s >= threshold)
    return cleared, cleared / len(scores) if scores else 0.0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="nomic-embed-text")
    parser.add_argument("--base-url", default="http://localhost:11434")
    parser.add_argument("--prefix", default="search_query: ")
    parser.add_argument(
        "--no-lowercase",
        action="store_true",
        help="send prompts as written. This model's tokeniser maps every "
        "capitalised token to the same id, so the default lowercases.",
    )
    parser.add_argument(
        "--write", action="store_true", help="write the raw result JSON into evals/results/"
    )
    args = parser.parse_args()

    families = PARAPHRASE_FAMILIES
    pool = [text for family in families for text in family]
    same_n = sum(len(f) * (len(f) - 1) // 2 for f in families)
    print(
        f"{len(families)} families, {len(pool)} prompts, "
        f"{same_n} same-family pairs, {len(pool) * (len(pool) - 1) // 2 - same_n} cross-family, "
        f"model={args.model}"
    )

    async def run() -> tuple[dict[str, list[float]], float, float | None]:
        client = EmbeddingClient(
            args.base_url, args.model, prefix=args.prefix, lowercase=not args.no_lowercase
        )
        try:
            cold_started = time.perf_counter()
            if not await client.warm():
                raise SystemExit(f"cannot embed with {args.model!r}: is it pulled?")
            cold = time.perf_counter() - cold_started
            ok, canary = await client.self_check()
            if not ok:
                print(
                    f"  !! canary FAILED at similarity {canary}: this backend does "
                    "not distinguish two prompts differing by one capitalised word"
                )
            return await embed_all(client, pool), cold, canary
        finally:
            await client.aclose()

    vectors, cold_s, canary = asyncio.run(run())
    print(f"  first (cold) call took {cold_s:.2f}s -- excluded from everything below")
    print(f"  lowercase={not args.no_lowercase}, canary similarity={canary}")

    same, cross = score_pairs(vectors, families)
    same_scores = [s for s, _, _ in same]
    cross_scores = [s for s, _, _ in cross]

    populations = [
        describe("same_family", same_scores),
        describe("cross_family", cross_scores),
    ]

    print("\n## Similarity by population\n")
    print("| population | n | min | p05 | median | p95 | max |")
    print("|---|---|---|---|---|---|---|")
    for pop in populations:
        print(
            f"| {pop['population']} | {pop['n']} | {pop['min']} | {pop['p05']} "
            f"| {pop['median']} | {pop['p95']} | {pop['max']} |"
        )

    print("\n## Pairs clearing each threshold\n")
    print("| threshold | same-family cleared | cross-family cleared |")
    print("|---|---|---|")
    rows = []
    for threshold in REPORTED:
        hit, hit_rate = clearing(same_scores, threshold)
        false_hit, false_rate = clearing(cross_scores, threshold)
        rows.append(
            {
                "threshold": threshold,
                "same_family_cleared": hit,
                "same_family_total": len(same_scores),
                "same_family_rate": round(hit_rate, 4),
                "cross_family_cleared": false_hit,
                "cross_family_total": len(cross_scores),
                "cross_family_rate": round(false_rate, 4),
            }
        )
        print(
            f"| {threshold:.2f} | {hit}/{len(same_scores)} ({hit_rate:.1%}) "
            f"| {false_hit}/{len(cross_scores)} ({false_rate:.1%}) |"
        )

    # Per family, because an aggregate hides the case that actually matters: one
    # family whose wordings do not converge drags the mean down while every other
    # family is fine, and the campaign would then under-report the feature for a
    # reason that has nothing to do with the cache.
    print("\n## Per family, at the configured threshold\n")
    print("| family | median | min | pairs clearing 0.95 | first wording |")
    print("|---|---|---|---|---|")
    per_family = []
    for index, family in enumerate(families):
        scores = [cosine(vectors[a], vectors[b]) for a, b in combinations(family, 2)]
        cleared, rate = clearing(scores, 0.95)
        per_family.append(
            {
                "family": index,
                "prompt": family[0],
                "n": len(scores),
                "median": round(statistics.median(scores), 4),
                "min": round(min(scores), 4),
                "cleared_095": cleared,
                "rate_095": round(rate, 4),
            }
        )
        print(
            f"| {index} | {statistics.median(scores):.4f} | {min(scores):.4f} "
            f"| {cleared}/{len(scores)} | {family[0][:44]} |"
        )

    print("\n## The cross-family pairs that came closest — what a threshold must reject\n")
    print("| similarity | a | b |")
    print("|---|---|---|")
    for score, left, right in sorted(cross, key=lambda item: -item[0])[:8]:
        print(f"| {score:.4f} | {left} | {right} |")

    print("\n## The same-family pairs a high threshold gives up\n")
    print("| similarity | a | b |")
    print("|---|---|---|")
    for score, left, right in sorted(same, key=lambda item: item[0])[:8]:
        print(f"| {score:.4f} | {left} | {right} |")

    separated = min(same_scores) > max(cross_scores)
    print(
        f"\nLowest same-family pair {min(same_scores):.4f}; "
        f"highest cross-family pair {max(cross_scores):.4f}. "
        + (
            "The two populations are fully separated on this corpus."
            if separated
            else "**The populations overlap**, so no threshold serves every "
            "paraphrase without also serving something from another family."
        )
    )

    if args.write:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "run_at": dt.datetime.now(dt.UTC).isoformat(),
            "model": args.model,
            "base_url": args.base_url,
            "prefix": args.prefix,
            "lowercase": not args.no_lowercase,
            "canary_similarity": canary,
            "dims": len(next(iter(vectors.values()))),
            "cold_call_seconds": round(cold_s, 3),
            "families": len(families),
            "prompts": len(pool),
            "populations": populations,
            "thresholds": rows,
            "per_family": per_family,
            "separated": separated,
        }
        out = RESULTS_DIR / f"{args.model.replace(':', '-')}.json"
        out.write_text(json.dumps(payload, indent=2) + "\n")
        print(f"\nwrote {out}")


if __name__ == "__main__":
    main()
