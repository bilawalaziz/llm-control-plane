"""Modelled cost. Read this before quoting any dollar figure from this project.

The backends here are local Ollama models. Real spend is **zero**. Every USD
number this project produces is a model: "what would this traffic have cost had
it run on the nearest equivalent hosted model at that provider's published list
price". Nothing was billed and nothing was measured in dollars.

Rates are recorded with the source and the date they were retrieved, because a
price list is a moving target and a stale rate quoted as current is the same
category of error as a fabricated one.

Where an exact hosted equivalent no longer appears in the source catalogue, the
nearest same-vendor, same-parameter-class model is used and the substitution is
recorded in ``note``. That is a judgement call, and it is written down here
rather than buried.
"""

from __future__ import annotations

from dataclasses import dataclass

RATE_SOURCE = "OpenRouter public model catalogue, https://openrouter.ai/api/v1/models"
RATE_RETRIEVED = "2026-07-29"


@dataclass(frozen=True)
class ModelRate:
    """Modelled price for one local model, in USD per 1,000 tokens."""

    local_model: str
    hosted_equivalent: str
    usd_per_1k_input: float
    usd_per_1k_output: float
    exact_match: bool
    note: str = ""


# Prices below are the source's per-token figures multiplied by 1,000.
RATE_CARD: dict[str, ModelRate] = {
    "qwen3.5:0.8b": ModelRate(
        local_model="qwen3.5:0.8b",
        hosted_equivalent="qwen/qwen-2.5-0.5b-instruct",
        usd_per_1k_input=0.000020,
        usd_per_1k_output=0.000040,
        exact_match=False,
        note=(
            "No hosted listing for this model at this parameter count. Priced as the "
            "nearest listed sub-1B model of the same family (0.5B vs 0.8B). This is a "
            "substitution, not a quote — and the smallest tier is where a modelled "
            "rate is least trustworthy, because hosted providers rarely serve models "
            "this small at all."
        ),
    ),
    "llama3.2:1b": ModelRate(
        local_model="llama3.2:1b",
        hosted_equivalent="meta-llama/llama-3.2-1b-instruct",
        usd_per_1k_input=0.000027,
        usd_per_1k_output=0.000201,
        exact_match=True,
    ),
    "llama3.2:3b": ModelRate(
        local_model="llama3.2:3b",
        hosted_equivalent="meta-llama/llama-3.2-3b-instruct",
        usd_per_1k_input=0.000050,
        usd_per_1k_output=0.000330,
        exact_match=True,
        note=(
            "Same hosted listing that phi3:mini is *substituted* onto, so the two "
            "carry identical modelled prices for different reasons — this one is "
            "the model, that one is the nearest listing to it. A pair of them is "
            "therefore not a cost tier, and shedding between them would model a "
            "saving of exactly zero."
        ),
    ),
    "phi3:mini": ModelRate(
        local_model="phi3:mini",
        hosted_equivalent="meta-llama/llama-3.2-3b-instruct",
        usd_per_1k_input=0.000050,
        usd_per_1k_output=0.000330,
        exact_match=False,
        note=(
            "phi-3-mini is no longer listed in the source catalogue. Priced as the "
            "nearest listed model of the same parameter class (3B vs 3.8B). This is "
            "a substitution, not a quote for phi-3-mini."
        ),
    ),
    "mistral:latest": ModelRate(
        local_model="mistral:latest",
        hosted_equivalent="mistralai/ministral-8b-2512",
        usd_per_1k_input=0.000150,
        usd_per_1k_output=0.000150,
        exact_match=False,
        note=(
            "mistral-7b-instruct is no longer listed in the source catalogue. Priced "
            "as the same vendor's nearest current small model (8B vs 7.2B). This is a "
            "substitution, not a quote for mistral-7b."
        ),
    ),
}

# Applied when a request names a model with no rate-card entry. Zero, not a
# guess: an unknown model contributing invented spend to a quota would be worse
# than one contributing none, and the decision log records the model name so the
# gap is visible rather than silent.
_UNKNOWN = ModelRate(
    local_model="<unknown>",
    hosted_equivalent="<none>",
    usd_per_1k_input=0.0,
    usd_per_1k_output=0.0,
    exact_match=False,
    note="No rate-card entry; cost modelled as zero and flagged in the decision log.",
)


def rate_for(model: str) -> ModelRate:
    return RATE_CARD.get(model, _UNKNOWN)


def usd_cost(model: str, tokens_in: int, tokens_out: int) -> float:
    """Modelled USD for one request. Never a billed amount."""
    rate = rate_for(model)
    return (tokens_in / 1000.0) * rate.usd_per_1k_input + (
        tokens_out / 1000.0
    ) * rate.usd_per_1k_output


def rate_card_markdown() -> str:
    """The rate table for the README, generated so it cannot drift from the code."""
    header = (
        "| local model | modelled as | $/1k input | $/1k output | exact equivalent? |\n"
        "|---|---|---|---|---|\n"
    )
    rows = "".join(
        f"| `{r.local_model}` | `{r.hosted_equivalent}` | ${r.usd_per_1k_input:.6f} "
        f"| ${r.usd_per_1k_output:.6f} | {'yes' if r.exact_match else 'no — substituted'} |\n"
        for r in RATE_CARD.values()
    )
    return header + rows
