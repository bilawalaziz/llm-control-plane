"""Measure the semantic cache's similarity threshold before building the cache.

A semantic cache is the first thing in this gateway that can return a **wrong**
answer. Everything else either serves what was asked for or refuses; this layer
serves somebody else's answer on the grounds that a number said the two prompts
were close enough. So the number is measured against labelled data before it is
chosen, and the cost of choosing it is published.

The two populations that matter:

* **paraphrases** -- same information need, different words. A hit is correct,
  and the fraction served is the most this cache can ever do for you.
* **near misses** -- lexically close, semantically different. A hit is a wrong
  answer, returned with a 200 and nothing in the response to say so. The
  fraction served is the risk you are accepting.

They pull in opposite directions, and there is no threshold that maximises both.
The output below is that trade-off, not a score.

Run with the same rendering the gateway uses -- ``render_prompt`` and the
configured prefix -- because a threshold measured on raw strings would not
transfer to a gateway that embeds ``"user: ..."``.

    .venv/bin/python -m evals.threshold_sweep
    .venv/bin/python -m evals.threshold_sweep --model nomic-embed-text --write

Nothing here starts a gateway or touches Redis. It needs Ollama on 11434 and it
warms the model first: a cold call measured 2.3 s on this host, and a sweep that
counted it would say nothing useful about anything.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import statistics
from dataclasses import dataclass
from pathlib import Path

from llm_control_plane.embeddings import EmbeddingClient, render_prompt

HERE = Path(__file__).parent
PAIRS_FILE = HERE / "prompt_pairs.json"
RESULTS_DIR = HERE / "results" / "threshold-sweep"

# Where the interesting decisions happen. Nothing sensible lives below 0.80 --
# see the unrelated-pair floor the run prints.
THRESHOLDS = [0.80 + 0.005 * i for i in range(41)]


@dataclass(frozen=True)
class Scored:
    label: str
    a: str
    b: str
    similarity: float
    why: str = ""


def cosine(u: list[float], v: list[float]) -> float:
    """Both vectors are unit-normalised by the client, so this is a dot product."""
    return sum(x * y for x, y in zip(u, v, strict=True))


async def embed_all(client: EmbeddingClient, texts: list[str]) -> dict[str, list[float]]:
    """One embedding per distinct prompt, sequentially.

    Sequential on purpose: the point of this script is the numbers, not its own
    runtime, and firing 160 concurrent embeddings at a single-GPU Ollama would
    measure queueing rather than embedding.
    """
    out: dict[str, list[float]] = {}
    for index, text in enumerate(texts, 1):
        vector = await client.embed(render_prompt([{"role": "user", "content": text}]))
        if vector is None:
            raise SystemExit(
                f"embedding failed for prompt {index}/{len(texts)}: {text!r}\n"
                "Is Ollama up on 11434, and has the model been pulled?"
            )
        out[text] = vector
        if index % 20 == 0:
            print(f"  embedded {index}/{len(texts)}")
    return out


def unrelated_floor(vectors: dict[str, list[float]], pairs: list[dict]) -> list[float]:
    """Similarity between prompts that were never labelled as related.

    The floor a threshold has to clear. Without it, "0.95 rejects the near
    misses" says nothing -- it might also reject everything else, or it might sit
    below where unrelated prompts already land, in which case the cache would
    serve arbitrary answers.

    Two exclusions, both of which the first version got wrong and which put a
    1.0 at the top of this population: a prompt compared against **itself**, and
    the two halves of a labelled pair. Several pairs share the same ``a`` -- the
    same question appears in a paraphrase pair and in a near-miss pair -- so
    iterating over pair fields rather than over distinct prompts silently
    compared identical strings and called the result "unrelated".
    """
    labelled = {frozenset((pair["a"], pair["b"])) for pair in pairs}
    texts = sorted(vectors)
    scores = []
    for i, left in enumerate(texts):
        for right in texts[i + 1 :]:
            if left == right or frozenset((left, right)) in labelled:
                continue
            scores.append((cosine(vectors[left], vectors[right]), left, right))
    return scores


def sweep(scored: list[Scored]) -> list[dict]:
    paraphrases = [s for s in scored if s.label == "paraphrase"]
    near_misses = [s for s in scored if s.label == "near_miss"]
    rows = []
    for threshold in THRESHOLDS:
        served = sum(1 for s in paraphrases if s.similarity >= threshold)
        wrong = sum(1 for s in near_misses if s.similarity >= threshold)
        rows.append(
            {
                "threshold": round(threshold, 3),
                "paraphrases_served": served,
                "paraphrases_total": len(paraphrases),
                "true_hit_rate": served / len(paraphrases) if paraphrases else 0.0,
                "near_misses_served": wrong,
                "near_misses_total": len(near_misses),
                "false_hit_rate": wrong / len(near_misses) if near_misses else 0.0,
            }
        )
    return rows


def describe(name: str, values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        "population": name,
        "n": len(ordered),
        "min": round(ordered[0], 4),
        "p05": round(ordered[max(0, int(0.05 * len(ordered)) - 1)], 4),
        "median": round(statistics.median(ordered), 4),
        "p95": round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))], 4),
        "max": round(ordered[-1], 4),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="nomic-embed-text")
    parser.add_argument("--base-url", default="http://localhost:11434")
    parser.add_argument("--prefix", default="search_query: ")
    parser.add_argument(
        "--no-lowercase",
        action="store_true",
        help="send prompts as written. Reproduces the [UNK] defect: "
        "this model's tokeniser maps every capitalised token to "
        "the same id, so entity flips become invisible.",
    )
    parser.add_argument(
        "--label", default=None, help="filename stem for --write (default: the model name)"
    )
    parser.add_argument(
        "--write", action="store_true", help="write the raw result JSON into evals/results/"
    )
    args = parser.parse_args()

    data = json.loads(PAIRS_FILE.read_text())
    pairs = data["pairs"]
    texts = sorted({t for pair in pairs for t in (pair["a"], pair["b"])})
    print(f"{len(pairs)} pairs, {len(texts)} distinct prompts, model={args.model}")

    async def run() -> tuple[dict[str, list[float]], float, float | None]:
        client = EmbeddingClient(
            args.base_url, args.model, prefix=args.prefix, lowercase=not args.no_lowercase
        )
        try:
            import time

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
            return await embed_all(client, texts), cold, canary
        finally:
            await client.aclose()

    vectors, cold_s, canary = asyncio.run(run())
    print(f"  first (cold) call took {cold_s:.2f}s -- excluded from everything below")
    print(f"  lowercase={not args.no_lowercase}, canary similarity={canary}")

    scored = [
        Scored(
            label=pair["label"],
            a=pair["a"],
            b=pair["b"],
            similarity=cosine(vectors[pair["a"]], vectors[pair["b"]]),
            why=pair.get("why", ""),
        )
        for pair in pairs
    ]
    rows = sweep(scored)
    floor = unrelated_floor(vectors, pairs)

    populations = [
        describe("paraphrase", [s.similarity for s in scored if s.label == "paraphrase"]),
        describe("near_miss", [s.similarity for s in scored if s.label == "near_miss"]),
        describe("unrelated", [score for score, _, _ in floor]),
    ]

    print("\n## Similarity by population\n")
    print("| population | n | min | p05 | median | p95 | max |")
    print("|---|---|---|---|---|---|---|")
    for pop in populations:
        print(
            f"| {pop['population']} | {pop['n']} | {pop['min']} | {pop['p05']} "
            f"| {pop['median']} | {pop['p95']} | {pop['max']} |"
        )

    print("\n## Threshold sweep\n")
    print(
        "| threshold | paraphrases served | true-hit rate | near misses served | false-hit rate |"
    )
    print("|---|---|---|---|---|")
    for row in rows:
        print(
            f"| {row['threshold']:.3f} | {row['paraphrases_served']}/"
            f"{row['paraphrases_total']} | {row['true_hit_rate']:.1%} | "
            f"{row['near_misses_served']}/{row['near_misses_total']} | "
            f"{row['false_hit_rate']:.1%} |"
        )

    safest = [r for r in rows if r["near_misses_served"] == 0]
    if safest:
        best = min(safest, key=lambda r: r["threshold"])
        print(
            f"\nLowest threshold with zero false hits: **{best['threshold']:.3f}**, "
            f"serving {best['true_hit_rate']:.1%} of paraphrases "
            f"({best['paraphrases_served']}/{best['paraphrases_total']})."
        )
    else:
        print(
            "\n**No threshold in the swept range separates the two populations.** "
            "The highest near-miss similarity is above the highest paraphrase "
            "similarity, so on this set there is no safe operating point at all."
        )

    print("\n## The near misses that came closest to being served\n")
    print("| similarity | why | a | b |")
    print("|---|---|---|---|")
    worst = sorted((s for s in scored if s.label == "near_miss"), key=lambda s: -s.similarity)[:10]
    for s in worst:
        print(f"| {s.similarity:.4f} | {s.why} | {s.a} | {s.b} |")

    print("\n## The closest 'unrelated' pairs — i.e. what the labelling missed\n")
    print("| similarity | a | b |")
    print("|---|---|---|")
    for score, left, right in sorted(floor, key=lambda item: -item[0])[:8]:
        print(f"| {score:.4f} | {left} | {right} |")

    print("\n## The paraphrases a high threshold gives up\n")
    print("| similarity | a | b |")
    print("|---|---|---|")
    missed = sorted((s for s in scored if s.label == "paraphrase"), key=lambda s: s.similarity)[:10]
    for s in missed:
        print(f"| {s.similarity:.4f} | {s.a} | {s.b} |")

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
            "populations": populations,
            "sweep": rows,
            "pairs": [
                {
                    "label": s.label,
                    "a": s.a,
                    "b": s.b,
                    "similarity": round(s.similarity, 6),
                    "why": s.why,
                }
                for s in scored
            ],
        }
        stem = args.label or args.model.replace(":", "-")
        out = RESULTS_DIR / f"{stem}.json"
        out.write_text(json.dumps(payload, indent=2) + "\n")
        print(f"\nwrote {out}")


if __name__ == "__main__":
    main()
