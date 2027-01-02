"""Rules about the repository, enforced instead of written down.

Every check here replaces a paragraph that used to live in ``rules/*.md`` and be
re-read into a context window at the start of every session. A rule stated in
prose is paid for on every session and enforced on none of them; the same rule
as an assertion is free until it fires. Where a rule is mechanically decidable,
this is where it belongs — and the story of the defect it prevents belongs here
too, next to the check, rather than in a file that always loads.

These are pure file reads. They need no Postgres, no Redis and no network, so
they add roughly nothing to the gate's ~120s.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from llm_control_plane.cost import RATE_CARD

REPO = Path(__file__).resolve().parents[1]


def _shell_lines(path: Path) -> list[tuple[int, str]]:
    return [
        (n, line.strip())
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if line.strip() and not line.strip().startswith("#")
    ]


# --------------------------------------------------------------------------
# Agent configuration that does nothing
# --------------------------------------------------------------------------


def _registered_hook_commands() -> list[str]:
    settings = json.loads((REPO / ".claude" / "settings.json").read_text(encoding="utf-8"))
    return [
        hook["command"]
        for event in settings.get("hooks", {}).values()
        for matcher in event
        for hook in matcher.get("hooks", [])
        if hook.get("type") == "command"
    ]


def test_every_registered_hook_exists_and_is_executable():
    """A hook whose path is wrong fails open: the tool call it should have
    blocked simply proceeds. `guard-forbidden-commands.sh` is the only thing
    standing between an agent and `docker compose down -v`, which destroys the
    Postgres volume every published number was read from."""
    for command in _registered_hook_commands():
        path = Path(command.replace("$CLAUDE_PROJECT_DIR", str(REPO)))
        assert path.is_file(), f"{command} is registered but does not exist"
        assert os.access(path, os.X_OK), f"{path.name} is registered but not executable"


def test_every_hook_file_is_registered():
    """The inverse, and the one that actually happened: a hook file was written,
    reviewed and committed while doing nothing at all, because nothing in
    `.claude/settings.json` referenced it. Anything declarative — hooks, agents,
    skills — needs one check that it fires."""
    registered = " ".join(_registered_hook_commands())
    for hook in sorted((REPO / ".claude" / "hooks").glob("*.sh")):
        assert hook.name in registered, (
            f"{hook.name} exists but no event in .claude/settings.json runs it"
        )


# --------------------------------------------------------------------------
# Measurements that record nothing
# --------------------------------------------------------------------------

_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _capture_env_calls() -> list[tuple[Path, int, str]]:
    calls = []
    for script in sorted((REPO / "loadtest").glob("run_*.sh")):
        for number, line in _shell_lines(script):
            if _ASSIGNMENT.match(line):
                continue
            if "$CAPTURE" in line or "capture_env.sh" in line:
                calls.append((script, number, line))
    return calls


def test_capture_env_is_called_with_both_of_its_arguments():
    """`capture_env.sh` takes `<label> <output-file>`. Two runners called it with
    one argument and none, and the six committed captures for the noisy-neighbour
    campaign hold its usage message instead of GPU residency. That campaign is
    where the README's headline victim p95 comes from, so its numbers have no
    machine state beside them and cannot get any without a re-run."""
    calls = _capture_env_calls()
    assert calls, "no runner captures the environment any more — that is the defect"
    for script, number, line in calls:
        tokens = shlex.split(line)
        if tokens and tokens[0] == "bash":
            tokens = tokens[1:]
        assert len(tokens) == 3, (
            f"{script.name}:{number} calls capture_env.sh with {len(tokens) - 1} "
            f"argument(s); it takes <label> <output-file>: {line}"
        )


def test_no_capture_env_call_swallows_its_own_failure():
    """Both wrong calls were written `... || true`, so the failure was invisible
    and every arm still reported clean. A capture that cannot fail is a capture
    that need not have run."""
    for script, number, line in _capture_env_calls():
        assert "||" not in line, (
            f"{script.name}:{number} suppresses capture_env.sh's exit status; "
            f"that is exactly how six empty captures were committed: {line}"
        )


# The noisy-neighbour captures, recorded in NEXT.md as a documented gap rather
# than a pending fix: the campaign would have to be re-run to replace them, and
# it needs a shed target this 8 GB card cannot supply. Listed by name so that a
# re-run makes the list wrong and the test below says so.
_EMPTY_CAPTURES = frozenset(
    {
        "noisy/a1-victim-alone.env.txt",
        "noisy/a2-victim-plus-noisy.env.txt",
        "noisy/a3-noisy-quota-capped.env.txt",
        "noisy/a4-noisy-inflight-capped.env.txt",
        "noisy/a5-noisy-rate-capped.env.txt",
        "noisy/a6-noisy-both-caps.env.txt",
    }
)


def _is_a_real_capture(text: str) -> bool:
    return text.lstrip().startswith("---") and "gpu:" in text


def test_no_committed_environment_capture_is_a_usage_error():
    """A capture file that holds a bash error looks, to `ls` and to git, exactly
    like one that holds the machine state. The only difference is inside it."""
    results = REPO / "loadtest" / "results"
    broken = {
        path.relative_to(results).as_posix()
        for path in sorted(results.rglob("*.env.txt"))
        if not _is_a_real_capture(path.read_text(encoding="utf-8"))
    }
    assert broken <= _EMPTY_CAPTURES, (
        f"environment captures hold no machine state: {sorted(broken - _EMPTY_CAPTURES)}"
    )
    assert broken == _EMPTY_CAPTURES, (
        "these captures are listed as unrecoverable but now hold real data: "
        f"{sorted(_EMPTY_CAPTURES - broken)} — drop them from the list and from NEXT.md"
    )


_MACHINE_IDENTITY = re.compile(
    r"^host: (?!loadtest-host$).+"
    r"|^\[[0-9-]+ [0-9:,]+\] (?!loadtest-host/)[^/ ]+/"
    r"|/(?:home|Users)/(?!user\b)[\w.-]+",
    re.MULTILINE,
)


def test_no_committed_result_names_the_machine_or_its_user():
    """Results are public; `loadtest/redact.sh` is what keeps these out."""
    named = [
        str(path.relative_to(REPO))
        for root in (REPO / "loadtest" / "results", REPO / "evals" / "results")
        for path in sorted(root.rglob("*"))
        if path.is_file()
        and path.suffix not in {".log", ".html"}
        and _MACHINE_IDENTITY.search(path.read_text(encoding="utf-8", errors="replace"))
    ]
    assert not named, f"results name the machine or its user: {named}"


# --------------------------------------------------------------------------
# Published numbers pointing at output that is no longer in the tree
# --------------------------------------------------------------------------

_RESULTS_PATH = re.compile(r"loadtest/results/[A-Za-z0-9_./-]+")


def test_every_results_path_a_document_cites_still_exists():
    """A later campaign reused `loadtest/results/cache/` under new arm names and
    git recorded the earlier campaign's raw files as deleted. Two published
    tables then cited output that was not in the tree, and nobody noticed for a
    week. A new campaign gets a new directory; this is the check that a reader
    following a citation lands somewhere."""
    missing = []
    for doc in [REPO / "README.md", *sorted((REPO / "docs").glob("*.md"))]:
        for match in _RESULTS_PATH.findall(doc.read_text(encoding="utf-8")):
            cited = match.rstrip("./`)")
            if not (REPO / cited).exists():
                missing.append(f"{doc.name} cites {cited}")
    assert not missing, "documents cite results that are not in the tree:\n" + "\n".join(missing)


# --------------------------------------------------------------------------
# Costs that are zero for an unrelated reason
# --------------------------------------------------------------------------


def test_the_rate_card_prices_every_model_the_load_tests_warm():
    """`usd_cost` returns 0.0 for a model with no `RATE_CARD` entry, so an
    unpriced model does not fail — it reports free. `make warm` names the models
    every committed campaign runs against, and every modelled cost figure in the
    README comes from one of them."""
    makefile = (REPO / "Makefile").read_text(encoding="utf-8")
    declared = re.search(r"^WARM_MODELS\s*:?=\s*(.+)$", makefile, re.MULTILINE)
    assert declared, "WARM_MODELS is gone from the Makefile; this check is now blind"

    models = declared.group(1).split()
    assert models, "WARM_MODELS is empty"
    for model in models:
        assert model in RATE_CARD, (
            f"{model} is load-tested but absent from cost.RATE_CARD, so every "
            f"cost it produces is 0.0 whatever the code does"
        )


def _tracked(pattern: str) -> list[str]:
    """Repo-relative paths git tracks, matching ``pattern``.

    Asking git is the difference between "the project's files" and "the files in
    this directory". A working copy also holds `*.local.md` and
    `.claude/prompts/`, both gitignored and both somebody's scratch, and a check
    that read them would fail on one machine and pass on another.
    """
    listed = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-z", pattern],
        capture_output=True,
        text=True,
        check=False,
    )
    if listed.returncode != 0:
        pytest.skip("not a git checkout, so there is no list of tracked files to read")
    return [name for name in listed.stdout.split("\0") if name]


_A_SUITE_COUNT = re.compile(r"\b\d+ tests\b")


def test_no_document_states_the_suite_size_as_a_number():
    """`README.md` opened with "281 tests" while the suite was at 347.

    `rules/gate.md` carried the same figure and was corrected to say how to
    derive it instead; the sweep that did it missed the README, which is the
    most-read file in the repo. That is the failure mode of a hand-maintained
    count exactly: it gets fixed in one place and left in the other, and the one
    left behind is the one strangers read first. The number is whatever
    `make test` prints, and no file should hold a second copy of it.

    Only tracked documents are checked, and git is asked which those are rather
    than a list of the machine-local conventions being kept here — `*.local.md`
    and `.claude/prompts/` are both scratch belonging to a working copy, and a
    hand-maintained exclusion list would be the same defect this check is about.
    `NEXT.md` is exempt on its own terms: it is the defect log, and the entry
    recording this one has to be able to quote the figure that was wrong."""
    offenders = []
    for name in _tracked("*.md"):
        if name == "NEXT.md":
            continue
        for found in _A_SUITE_COUNT.findall((REPO / name).read_text(encoding="utf-8")):
            offenders.append(f"{name} says {found!r}")
    assert not offenders, (
        "a suite size written down is a number with no owner and no test:\n" + "\n".join(offenders)
    )


def _blocks(text: str) -> list[str]:
    """Split markdown into bullets and paragraphs. Prose here wraps at 80
    columns, so the line a figure lands on is an accident of reflow; the bullet
    is the unit a reader actually reads."""
    blocks: list[list[str]] = [[]]
    for line in text.splitlines():
        if not line.strip() or line.startswith(("- ", "#", "|")):
            blocks.append([])
        blocks[-1].append(line)
    return ["\n".join(block) for block in blocks if block]


_CITES_A_FILE = re.compile(r"`[^`]+\.(?:md|py|sh|csv|txt|yaml|json)`|\]\(\.\./docs/")


@pytest.mark.parametrize("rule", sorted((REPO / "rules").glob("*.md")), ids=lambda p: p.name)
def test_no_rule_file_quotes_a_measurement_without_naming_its_source(rule: Path):
    """`campaign-auditor` carried a decision-log drop rate that a re-run had
    superseded, and the number that replaced it was baked in the same way, in the
    same edit. A figure inside a definition is a hand-maintained count with no
    owner and no test — it gets corrected in one place and left in three. Rules
    say how to derive a number and which file holds it, so a percentage here has
    to sit next to a filename."""
    for block in _blocks(rule.read_text(encoding="utf-8")):
        found = re.findall(r"\b\d+(?:\.\d+)?%", block)
        if found and not _CITES_A_FILE.search(block):
            pytest.fail(
                f"{rule.name} quotes {', '.join(found)} without naming the file "
                f"it came from:\n{block.strip()}"
            )
