"""The admin surface: change the rules at runtime, without leaving git out of it.

``policy.py`` argues that rules belong in YAML versioned in git, so a change to
who may call what is a reviewable diff rather than an edit to a JSON blob nobody
reads. A panel that edited live objects would contradict that outright. This one
does not: **every write lands in the file**, and the running engine is then
rebuilt from that file. The panel can do nothing a ``git diff`` cannot show. What
it adds is telling you what the diff *means* before you commit to it.

Five decisions define it.

**Text goes in and the same text comes out.** A document is parsed to check it
and then written verbatim, never re-serialised from the parsed form. Round-trip
through a YAML loader and dumper discards every comment and reorders every key,
and ``config/policy.example.yaml`` is more comment than rule -- the comments are
where the semantics are explained. A panel whose first edit produces a
two-hundred-line reformatting diff is a panel nobody is allowed to use twice.

**The impact table is the product.** A diff says three lines changed. The impact
table says ``acme-batch`` loses ``phi3:mini`` and ``smallco``'s output ceiling
halves, which is the question the person about to click Apply actually has. It is
computed by building the candidate in memory and evaluating both it and the
running configuration over every (subject, model) pair **this process serves**,
reporting only the cells that differ.

**The diff is against the file; the impact is against what is running.** Usually
the same thing, and when they are not that is the most important fact on the
page: someone edited the file and never applied it, so the change being previewed
sits on top of an edit nobody loaded. Reported as ``drift`` rather than silently
picking one of the two.

**Everything is validated before anything is written.** Two documents means two
writes, and the common failure -- a document that does not parse -- must not be
able to leave one of them applied. The residual case is a crash between the two
writes, which the timestamped backups exist for.

**The reload re-reads from disk.** The candidate objects built during validation
are thrown away and the configuration is loaded again, through the same
``load_policy`` and ``load_principals`` that startup uses, from the files just
written. What is live is then provably what an operator would find in the tree,
and there is no second loading path to drift from the first. If that load fails
the previous objects stay bound, which is ``PolicyEngine.from_file``'s "a
malformed policy must never degrade to no policy" extended from startup to
runtime.

A reload governs requests that **start** after it. A request already past the
policy stage keeps the decision it was given; nothing reaches into a request in
flight, and the panel says so rather than implying an atomicity it does not have.
"""

from __future__ import annotations

import datetime as dt
import difflib
import json
import logging
import os
import secrets
import shutil
from dataclasses import dataclass
from pathlib import Path

from .config import Settings
from .estimation import effective_max_tokens
from .policy import Constraints, PolicyEngine, PolicyError
from .principals import Principal, PrincipalStore
from .service import GatewayService, load_policy, load_principals

log = logging.getLogger(__name__)

POLICY = "policy"
PRINCIPALS = "principals"
KINDS = (POLICY, PRINCIPALS)

# Every field of an entitlement that an operator can change. Listed rather than
# derived from the dataclass because ``acting_for`` is deliberately not one: it
# is set per call from the token's `act` claim and is not in the store at all.
ENTITLEMENT_FIELDS = (
    "tenant_id",
    "monthly_usd_quota",
    "allowed_models",
    "max_output_tokens",
    "routing_policy",
    "max_in_flight",
    "requests_per_second",
    "rate_burst",
)


class AdminError(Exception):
    """A document the operator sent that cannot be accepted. Nothing is written."""


class AdminDenied(Exception):
    """A write attempted without the operator token."""


class AdminUnavailable(Exception):
    """A write attempted on a deployment that has not been given a token."""


class AdminReloadFailed(Exception):
    """The files were written and the process could not load them back.

    Its own type because it is the one failure here that cannot be undone by
    refusing. The previous objects are still bound and still deciding traffic, so
    the process is *running* fine -- and the tree no longer describes it. Saying
    "500" and nothing else would leave an operator believing the change did not
    land, when it landed everywhere except in memory.
    """

    def __init__(self, applied: list[Applied], cause: Exception) -> None:
        super().__init__(str(cause))
        self.applied = applied
        self.cause = cause


# -- reading what is there ---------------------------------------------------


@dataclass(frozen=True)
class ConfigFile:
    """One configuration document as it is on disk right now."""

    kind: str
    path: str
    exists: bool
    text: str

    def to_dict(self) -> dict:
        return {"kind": self.kind, "path": self.path, "exists": self.exists, "text": self.text}


def read_current(settings: Settings) -> dict[str, ConfigFile]:
    """Both documents, as text.

    A missing policy file is not an error and not an empty policy: it is the
    legacy path, where the per-principal ``allowed_models`` decides. The
    difference matters enough that ``exists`` is reported separately from the
    text being empty -- writing an empty policy document denies everything, and
    having no policy document denies nothing on its own.
    """
    return {
        POLICY: _read(POLICY, (settings.policy_file or "").strip()),
        PRINCIPALS: _read(PRINCIPALS, (settings.principals_file or "").strip()),
    }


def _read(kind: str, configured: str) -> ConfigFile:
    if not configured:
        return ConfigFile(kind=kind, path="", exists=False, text="")
    path = Path(configured)
    if not path.is_file():
        return ConfigFile(kind=kind, path=str(path), exists=False, text="")
    return ConfigFile(kind=kind, path=str(path), exists=True, text=path.read_text())


# -- building a candidate ----------------------------------------------------


def build_policy(text: str, source: str) -> PolicyEngine | None:
    """Parse a proposed policy document. Blank means the legacy allow-list path.

    Blank and absent are the same thing here on purpose. An operator who clears
    the box is asking to go back to ``allowed_models``, not asking for a policy
    that permits nothing -- and the impact table will show them which of those
    they have asked for either way.
    """
    if not text.strip():
        return None
    try:
        return PolicyEngine.from_text(text, source)
    except PolicyError as exc:
        raise AdminError(str(exc)) from exc


def build_principals(text: str, source: str) -> PrincipalStore:
    """Parse a proposed principal store, or say why it cannot be parsed."""
    if not text.strip():
        raise AdminError(f"{source} is empty; an empty store refuses every caller")
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AdminError(f"{source} is not valid JSON: {exc}") from exc
    if not isinstance(raw, list):
        raise AdminError(f"{source} must be a JSON array of principals, got {type(raw).__name__}")
    try:
        store = PrincipalStore.from_dicts(raw)
    except KeyError as exc:
        raise AdminError(f"{source} is invalid: a principal is missing {exc}") from exc
    except (TypeError, ValueError) as exc:
        raise AdminError(f"{source} is invalid: {exc}") from exc
    if not store.principals:
        raise AdminError(f"{source} declares no principals; every caller would be refused")
    return store


# -- what a candidate would decide -------------------------------------------


@dataclass(frozen=True)
class Verdict:
    """What the request path would decide for one (subject, model) pair.

    Composed from the primitives the request path itself uses -- ``may_use`` on
    the legacy path, ``PolicyEngine.evaluate`` otherwise -- rather than
    reimplementing them, so the preview cannot drift from the enforcement. What
    is restated here is only *which* of the two applies and how the service-wide
    ceilings fold in, and each of those names the line it mirrors.
    """

    allowed: bool
    rule_id: str
    reason: str
    max_output_tokens: int | None
    routing_policy: str | None
    max_in_flight: int | None

    def to_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "rule_id": self.rule_id,
            "reason": self.reason,
            "max_output_tokens": self.max_output_tokens,
            "routing_policy": self.routing_policy,
            "max_in_flight": self.max_in_flight,
        }


def verdict(
    settings: Settings,
    policy: PolicyEngine | None,
    principal: Principal,
    model: str,
    delegator: Principal | None = None,
) -> Verdict:
    """Evaluate one pair the way the gateway would, ceilings included.

    ``delegator`` is the principal named by an ``act`` claim -- the party this
    call would be made on behalf of. Omitted for the impact table, which is about
    what a *principal* may do rather than what one particular call may do; a
    delegated call can only ever get less, so those rows are an upper bound.

    Both delegated forms are here rather than in a second function, because there
    is one place in the gateway that answers this (``GatewayService.entitlements``)
    and a preview split across two functions is two things to keep in step with it.
    """
    own = Constraints(
        max_output_tokens=principal.max_output_tokens,
        routing_policy=principal.routing_policy,
        max_in_flight=principal.max_in_flight,
    )
    if policy is None:
        # service.py:442, the legacy branch: delegation intersects the two
        # allow-lists and tightens by the delegator's own ceilings. Applying it
        # here too matters -- doing it only under the policy engine would mean
        # turning policy off silently widened a delegated agent.
        allowed = principal.may_use(model)
        rule_id = "legacy-allow-list"
        reason = "" if allowed else f"{model!r} is not in this principal's allowed_models"
        if allowed and delegator is not None:
            allowed = delegator.may_use(model)
            rule_id = f"legacy-allow-list|via:{delegator.subject}"
            if not allowed:
                reason = f"the delegator {delegator.subject!r} is not permitted {model!r}"
        ceiling = own
        if delegator is not None:
            ceiling = ceiling.tighten(
                Constraints(
                    max_output_tokens=delegator.max_output_tokens,
                    max_in_flight=delegator.max_in_flight,
                )
            )
    else:
        # evaluate_delegated *is* the attenuation: the delegate's grant
        # intersected with the delegator's, evaluated independently and then
        # combined, so no rule on the delegate can raise it.
        decision = policy.evaluate_delegated(
            principal.subject,
            principal.tenant_id,
            model,
            delegator.subject if delegator is not None else None,
        )
        allowed, rule_id, reason = decision.allowed, decision.rule_id, decision.reason
        # Policy first, because ``tighten`` resolves routing_policy as "the first
        # one stated" and service.py:545 gives the rule precedence over the
        # entitlement. The numeric fields intersect, so their order is immaterial.
        ceiling = decision.constraints.tighten(own)

    if not allowed:
        # A refused pair has no ceilings. Showing the defaults that would have
        # applied reads as a limit somebody is enforcing on traffic that never
        # runs.
        return Verdict(False, rule_id, reason, None, None, None)

    in_flight = ceiling.max_in_flight
    if in_flight is None:
        # service.py:938, effective_in_flight_limit: the entitlement and the rule
        # are the tightest of the two, and the service default only fills in when
        # neither states one. 0 configured means unlimited.
        configured = settings.default_max_in_flight
        in_flight = configured if configured and configured > 0 else None

    return Verdict(
        allowed=True,
        rule_id=rule_id,
        reason=reason,
        # service.py:1171: the service-wide cap applies to every request whatever
        # the rules say, so a ceiling shown without it is not the enforced one.
        max_output_tokens=effective_max_tokens(
            None, settings.max_output_tokens_cap, ceiling.max_output_tokens
        ),
        routing_policy=ceiling.routing_policy or settings.routing_policy,
        max_in_flight=in_flight,
    )


# -- would this call be permitted --------------------------------------------


@dataclass(frozen=True)
class Simulation:
    """Whether one hypothetical call would be permitted, and what would stop it.

    The question an agent holding these tools actually has, and the one it cannot
    otherwise answer without *making* the call. Every refusal the request path can
    produce before a token is generated is reachable here, and each is reported as
    the stage that would produce it -- "the model is not served" and "no rule
    permits it" are both refusals and they are fixed in different files.
    """

    subject: str
    model: str
    on_behalf_of: str | None
    tenant_id: str | None
    known: bool
    served: bool
    allowed: bool
    stage: str
    reason: str
    verdict: Verdict | None

    def to_dict(self) -> dict:
        return {
            "subject": self.subject,
            "model": self.model,
            "on_behalf_of": self.on_behalf_of,
            "tenant_id": self.tenant_id,
            "known": self.known,
            "served": self.served,
            "allowed": self.allowed,
            "stage": self.stage,
            "reason": self.reason,
            "verdict": self.verdict.to_dict() if self.verdict is not None else None,
        }


def simulate(
    settings: Settings,
    policy: PolicyEngine | None,
    store: PrincipalStore,
    served: tuple[str, ...],
    subject: str,
    model: str,
    on_behalf_of: str | None = None,
) -> Simulation:
    """Answer "would this call be permitted" without making it.

    Checked in the order the request path checks them, because the first refusal
    is the one the caller would see and reporting a later one would send somebody
    to the wrong file.

    **Quota, rate and concurrency are deliberately not simulated.** They depend on
    what the tenant has already spent and is already running, so the answer is
    true for a moment rather than a property of the configuration -- and an agent
    told "permitted" that then gets a 429 has been told something worse than
    nothing. What this answers is the part that is a property of the rules.
    """
    principal = store.get(subject)
    if principal is None:
        return Simulation(
            subject=subject,
            model=model,
            on_behalf_of=on_behalf_of,
            tenant_id=None,
            known=False,
            served=model in served,
            allowed=False,
            stage="auth",
            reason=(
                f"{subject!r} is not a principal in the running configuration, so a "
                f"structurally valid token for it is refused as an unknown principal"
            ),
            verdict=None,
        )

    delegator: Principal | None = None
    if on_behalf_of:
        delegator = store.get(on_behalf_of)
        if delegator is None:
            return Simulation(
                subject=subject,
                model=model,
                on_behalf_of=on_behalf_of,
                tenant_id=principal.tenant_id,
                known=True,
                served=model in served,
                allowed=False,
                stage="auth",
                reason=f"the delegator {on_behalf_of!r} is not a known principal",
                verdict=None,
            )
        if delegator.tenant_id != principal.tenant_id:
            # auth.py:108. Cross-tenant delegation is indistinguishable from
            # cross-tenant access, and a delegation feature is a poor place to
            # introduce one.
            return Simulation(
                subject=subject,
                model=model,
                on_behalf_of=on_behalf_of,
                tenant_id=principal.tenant_id,
                known=True,
                served=model in served,
                allowed=False,
                stage="auth",
                reason=(
                    f"cross-tenant delegation is refused: {subject!r} is on "
                    f"{principal.tenant_id!r} and {on_behalf_of!r} is on "
                    f"{delegator.tenant_id!r}"
                ),
                verdict=None,
            )

    decided = verdict(settings, policy, principal, model, delegator)
    if not decided.allowed:
        return Simulation(
            subject=subject,
            model=model,
            on_behalf_of=on_behalf_of,
            tenant_id=principal.tenant_id,
            known=True,
            served=model in served,
            allowed=False,
            stage="policy",
            reason=decided.reason or f"refused by {decided.rule_id!r}",
            verdict=decided,
        )

    if model not in served:
        # Permitted and unrunnable. The router answers 404 for a model no enabled
        # backend serves, so reporting this as "allowed" would be true of the
        # policy and false of the call -- which is the answer that wastes the
        # most time, because the rules look right.
        return Simulation(
            subject=subject,
            model=model,
            on_behalf_of=on_behalf_of,
            tenant_id=principal.tenant_id,
            known=True,
            served=False,
            allowed=False,
            stage="routing",
            reason=(
                f"the rules permit {model!r} but no enabled backend serves it "
                f"(serving: {', '.join(served) or 'nothing'})"
            ),
            verdict=decided,
        )

    return Simulation(
        subject=subject,
        model=model,
        on_behalf_of=on_behalf_of,
        tenant_id=principal.tenant_id,
        known=True,
        served=True,
        allowed=True,
        stage="allowed",
        reason="",
        verdict=decided,
    )


def running_state(
    policy: PolicyEngine | None, store: PrincipalStore, served: tuple[str, ...]
) -> dict:
    """The configuration in force, structured.

    Distinct from ``read_current``, which reports the *files*. A reader that
    parsed those files itself would be answering "what does the tree say" while
    believing it had asked "what is being enforced" -- and those differ exactly
    when it matters, which is the ``drift`` case. Anything asking what the rules
    are should be told what is deciding traffic.
    """
    return {
        "policy_active": policy is not None,
        "models": list(served),
        "rules": (
            [rule.model_dump(mode="json") for rule in policy.document.rules]
            if policy is not None
            else []
        ),
        "principals": [
            {
                "subject": principal.subject,
                "tenant_id": principal.tenant_id,
                "monthly_usd_quota": _jsonable(principal.monthly_usd_quota),
                "allowed_models": list(principal.allowed_models),
                "max_output_tokens": principal.max_output_tokens,
                "routing_policy": principal.routing_policy,
                "max_in_flight": principal.max_in_flight,
                "requests_per_second": principal.requests_per_second,
                "rate_burst": principal.rate_burst,
            }
            for principal in sorted(store.principals.values(), key=lambda p: p.subject)
        ],
    }


# -- the impact table --------------------------------------------------------


@dataclass(frozen=True)
class DecisionChange:
    """One cell of the cross product that the proposal would change."""

    subject: str
    tenant_id: str
    model: str
    before: Verdict | None
    after: Verdict

    def to_dict(self) -> dict:
        return {
            "subject": self.subject,
            "tenant_id": self.tenant_id,
            "model": self.model,
            "before": self.before.to_dict() if self.before is not None else None,
            "after": self.after.to_dict(),
        }


@dataclass(frozen=True)
class EntitlementChange:
    """One field of one principal that the proposal would change."""

    subject: str
    field: str
    before: object
    after: object

    def to_dict(self) -> dict:
        return {
            "subject": self.subject,
            "field": self.field,
            "before": _jsonable(self.before),
            "after": _jsonable(self.after),
        }


def _jsonable(value: object) -> object:
    """Tuples become lists, and infinity becomes null.

    ``json.dumps`` renders ``float('inf')`` as the bare token ``Infinity``, which
    no JSON parser is obliged to accept -- including the browser's. An unlimited
    quota is carried as null and rendered as "none", the same way the ops page
    carries it.
    """
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, float) and value == float("inf"):
        return None
    return value


def decision_changes(
    settings: Settings,
    before_policy: PolicyEngine | None,
    before_store: PrincipalStore,
    after_policy: PolicyEngine | None,
    after_store: PrincipalStore,
    models: tuple[str, ...],
) -> list[DecisionChange]:
    """Every (subject, model) pair whose verdict the proposal would change.

    Subjects come from the *candidate* store: a subject being removed is a change
    to the entitlements, and reporting per-model verdicts for a credential that
    would no longer authenticate at all describes a situation that cannot arise.

    Models come from what this process serves, not from what the rules mention. A
    rule about a model no enabled backend runs cannot change any decision here,
    and putting it in the table would promise an effect that will not happen.
    """
    changes: list[DecisionChange] = []
    for subject in sorted(after_store.principals):
        after_principal = after_store.principals[subject]
        before_principal = before_store.get(subject)
        for model in models:
            after = verdict(settings, after_policy, after_principal, model)
            before = (
                verdict(settings, before_policy, before_principal, model)
                if before_principal is not None
                else None
            )
            if before == after:
                continue
            changes.append(
                DecisionChange(
                    subject=subject,
                    tenant_id=after_principal.tenant_id,
                    model=model,
                    before=before,
                    after=after,
                )
            )
    return changes


def entitlement_changes(
    before_store: PrincipalStore, after_store: PrincipalStore
) -> list[EntitlementChange]:
    """Every principal field the proposal would change, plus additions and removals."""
    changes: list[EntitlementChange] = []
    for subject in sorted(set(before_store.principals) | set(after_store.principals)):
        before = before_store.get(subject)
        after = after_store.get(subject)
        if before is None:
            changes.append(EntitlementChange(subject, "exists", False, True))
            continue
        if after is None:
            changes.append(EntitlementChange(subject, "exists", True, False))
            continue
        for name in ENTITLEMENT_FIELDS:
            was, now = getattr(before, name), getattr(after, name)
            if was != now:
                changes.append(EntitlementChange(subject, name, was, now))
    return changes


# -- the proposal ------------------------------------------------------------


@dataclass(frozen=True)
class Proposal:
    """A validated candidate and everything it would change."""

    valid: bool
    errors: list[str]
    diffs: dict[str, str]
    changed: tuple[str, ...]
    drift: tuple[str, ...]
    decisions: list[DecisionChange]
    entitlements: list[EntitlementChange]
    models: tuple[str, ...]
    subjects: int
    mode_change: str

    def to_dict(self) -> dict:
        return {
            "valid": self.valid,
            "errors": self.errors,
            "diffs": self.diffs,
            "changed": list(self.changed),
            "drift": list(self.drift),
            "decisions": [c.to_dict() for c in self.decisions],
            "entitlements": [c.to_dict() for c in self.entitlements],
            "models": list(self.models),
            "subjects": self.subjects,
            "mode_change": self.mode_change,
        }


def unified(before: str, after: str, path: str) -> str:
    """A unified diff, or an empty string when the text is identical."""
    lines = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        n=3,
    )
    return "".join(lines)


def propose(
    settings: Settings,
    running_policy: PolicyEngine | None,
    running_store: PrincipalStore,
    models: tuple[str, ...],
    *,
    policy_text: str | None,
    principals_text: str | None,
) -> Proposal:
    """Validate a proposed configuration and work out what it would change.

    ``None`` for either document means "leave that file alone", and the text on
    disk is used in its place -- so a caller changing only the policy does not
    have to echo back a principal store it never looked at.

    Takes the running policy, store and model list rather than the service that
    holds them: this is the half of the surface with no side effects at all, and
    a function that needs a live gateway to answer a question about two strings
    can only be tested through one.

    Nothing here writes, opens a connection, or touches the running objects. It
    is cheap enough to call on every keystroke: ``docs/policy.md`` measures the
    policy stage at about 0.03-0.06 ms for up to 100 rules, and this is that
    order of cost times a handful of subjects times the models one process
    serves.
    """
    current = read_current(settings)
    texts = {
        POLICY: current[POLICY].text if policy_text is None else policy_text,
        PRINCIPALS: current[PRINCIPALS].text if principals_text is None else principals_text,
    }

    errors: list[str] = []
    candidate_policy: PolicyEngine | None = None
    candidate_store: PrincipalStore | None = None
    for kind, build in (
        (POLICY, lambda: build_policy(texts[POLICY], current[POLICY].path or "policy")),
        (
            PRINCIPALS,
            lambda: build_principals(texts[PRINCIPALS], current[PRINCIPALS].path or "principals"),
        ),
    ):
        try:
            built = build()
        except AdminError as exc:
            errors.append(str(exc))
            continue
        if kind == POLICY:
            candidate_policy = built
        else:
            candidate_store = built

    diffs = {kind: unified(current[kind].text, texts[kind], current[kind].path) for kind in KINDS}
    changed = tuple(kind for kind in KINDS if diffs[kind])
    # Computed before the proposal is judged, and reported either way. A file on
    # disk that does not parse *is* drift -- whatever is running cannot have come
    # from it -- and that is the case where an operator most needs to be told,
    # because the panel is about to show them a document the gateway never read.
    drift = _drift(running_policy, running_store, current)

    if errors or candidate_store is None:
        return Proposal(
            valid=False,
            errors=errors,
            diffs=diffs,
            changed=changed,
            drift=drift,
            decisions=[],
            entitlements=[],
            models=(),
            subjects=0,
            mode_change="",
        )

    return Proposal(
        valid=True,
        errors=[],
        diffs=diffs,
        changed=changed,
        drift=drift,
        decisions=decision_changes(
            settings,
            running_policy,
            running_store,
            candidate_policy,
            candidate_store,
            models,
        ),
        entitlements=entitlement_changes(running_store, candidate_store),
        models=models,
        subjects=len(candidate_store.principals),
        mode_change=_mode_change(running_policy, candidate_policy),
    )


def _mode_change(before: PolicyEngine | None, after: PolicyEngine | None) -> str:
    """Whether this proposal switches which source of truth decides access.

    Called out on its own because it is the largest change this surface can make
    and the least visible in a diff: adding a policy file makes every
    ``allowed_models`` list in the principal store stop being consulted, and
    removing one makes them start again. The per-pair table shows the
    consequences, but not the cause.
    """
    if before is None and after is not None:
        return "the allow-list stops being consulted; the rules decide"
    if before is not None and after is None:
        return "the rules stop being consulted; the per-principal allow-list decides"
    return ""


def _drift(
    running_policy: PolicyEngine | None,
    running_store: PrincipalStore,
    current: dict[str, ConfigFile],
) -> tuple[str, ...]:
    """Documents on disk that no longer match what this process is running.

    Somebody edited the file and never applied it, or a previous apply wrote the
    file and could not reload. Either way the diff shown is against a document
    that is not the one deciding traffic, and that has to be said rather than
    resolved silently in favour of one of them.
    """
    drifted: list[str] = []
    try:
        on_disk = build_policy(current[POLICY].text, current[POLICY].path or "policy")
    except AdminError:
        drifted.append(POLICY)
    else:
        running = running_policy.document if running_policy is not None else None
        proposed = on_disk.document if on_disk is not None else None
        if running != proposed:
            drifted.append(POLICY)

    try:
        store = build_principals(current[PRINCIPALS].text, current[PRINCIPALS].path or "principals")
    except AdminError:
        drifted.append(PRINCIPALS)
    else:
        if store.principals != running_store.principals:
            drifted.append(PRINCIPALS)
    return tuple(drifted)


# -- writing -----------------------------------------------------------------


def served_models(service: GatewayService) -> tuple[str, ...]:
    """The models this process actually runs, in configured order, deduplicated.

    The same expression ``entitlements`` iterates over, because the impact table
    is only meaningful for the pairs the request path would evaluate.
    """
    return tuple(dict.fromkeys(spec.model for spec in service.backends))


@dataclass(frozen=True)
class Applied:
    kind: str
    path: str
    backup: str | None

    def to_dict(self) -> dict:
        return {"kind": self.kind, "path": self.path, "backup": self.backup}


def _stamp() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%S%fZ")


def write_atomic(path: Path, text: str) -> str | None:
    """Replace ``path`` with ``text``, keeping what was there. Returns the backup path.

    The backup is taken **first**: a backup that fails has to stop the write
    rather than follow it. ``os.replace`` onto a temporary file in the same
    directory is atomic on POSIX, so a concurrent reader sees either the whole
    old file or the whole new one and never a half-written policy -- which is the
    one state ``PolicyEngine.from_file`` would treat as fatal.

    Backups accumulate and are never pruned here. Deleting an operator's record
    of what the rules used to be is not a decision this code gets to make on its
    own, and they are small. ``config/*.bak`` is gitignored: a backup of the
    principal store holds entitlements, and it would not be covered by the
    ignore rule on the file it came from.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: str | None = None
    if path.exists():
        target = path.with_name(f"{path.name}.{_stamp()}.bak")
        shutil.copy2(path, target)
        backup = str(target)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
    return backup


def apply(
    settings: Settings,
    service: GatewayService,
    policy_text: str | None,
    principals_text: str | None,
) -> tuple[Proposal, list[Applied]]:
    """Validate, write the files that changed, then reload from what was written.

    Returns the proposal that was applied and the files it touched. Raises
    ``AdminError`` with nothing written when the proposal does not validate --
    the check runs against both documents before either is opened for writing,
    because a bad principal store must not be able to leave a new policy applied.

    A document identical to the file on disk is not rewritten. Writing it would
    produce a backup of a file that did not change, which is noise in the one
    directory an operator goes to reconstruct what happened.
    """
    proposal = propose(
        settings,
        service.policy,
        service.principals,
        served_models(service),
        policy_text=policy_text,
        principals_text=principals_text,
    )
    if not proposal.valid:
        raise AdminError("; ".join(proposal.errors) or "the proposed configuration is invalid")

    current = read_current(settings)
    texts = {
        POLICY: current[POLICY].text if policy_text is None else policy_text,
        PRINCIPALS: current[PRINCIPALS].text if principals_text is None else principals_text,
    }

    for kind in proposal.changed:
        if not current[kind].path:
            raise AdminError(
                f"there is nowhere to write the {kind} document: no path is configured. "
                f"Set LCP_{kind.upper()}_FILE."
            )

    applied: list[Applied] = []
    for kind in proposal.changed:
        path = Path(current[kind].path)
        backup = write_atomic(path, texts[kind])
        applied.append(Applied(kind=kind, path=str(path), backup=backup))
        log.info("admin: wrote %s (backup: %s)", path, backup or "none, the file was new")

    try:
        reload_from_disk(settings, service)
    except Exception as exc:
        # The files are already written. Refusing cannot un-write them, so the
        # only honest move is to say exactly that: the tree changed, the process
        # did not, and the two now disagree until somebody restarts it or fixes
        # the file. The old objects are still bound and still deciding traffic.
        log.exception("admin: wrote %s but could not load it back", [a.path for a in applied])
        raise AdminReloadFailed(applied, exc) from exc
    return proposal, applied


def reload_from_disk(settings: Settings, service: GatewayService) -> None:
    """Rebuild the running policy and entitlements from the files on disk.

    Both objects are constructed before either is bound, so a policy file that
    parses and a principal store that does not cannot leave the process running
    half of a change.

    **The store is swapped in place rather than replaced.** ``Authenticator``
    keeps its own reference to the ``PrincipalStore`` it was constructed with
    (service.py:162), so assigning ``service.principals`` a new object would
    leave authentication deciding from the old file while ``entitlements()`` and
    the ops page read the new one -- a credential this reload had just been told
    about would be refused as an unknown principal. Rebinding the dict inside the
    one shared object is a single assignment, so every holder of that reference
    sees the whole new set or the whole old one.

    The engine has no such alias: ``service.policy`` is the only reference to it.
    """
    policy = load_policy(settings)
    store = load_principals(settings)
    service.policy = policy
    service.principals.principals = store.principals
    log.info(
        "admin: reloaded %d principals and %s",
        len(store.principals),
        f"{len(policy.document.rules)} policy rules" if policy else "no policy file",
    )


# -- the operator credential -------------------------------------------------


def authorise(settings: Settings, authorization: str | None) -> None:
    """Refuse unless the caller presented the operator token.

    Reads on this surface are unauthenticated, like ``/ops``, and writes are not.
    The reasoning ``_register_ops`` gives is extended rather than contradicted:
    the JWTs this gateway understands identify callers, not operators, so an
    operator credential is a shared secret configured out of band, and the whole
    surface still belongs on an interface callers cannot reach.

    **No token configured is 503, not 401**, and the message names the variable.
    An admin surface with no token is not an open one, it is a deployment that
    has not finished being configured, and answering 401 sends an operator
    looking for a credential that does not exist anywhere.
    """
    if not settings.admin_token:
        raise AdminUnavailable(
            "no operator token is configured, so this gateway accepts no configuration "
            "writes. Set LCP_ADMIN_TOKEN to enable them."
        )
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise AdminDenied("this endpoint requires an 'Authorization: Bearer <token>' header")
    if not secrets.compare_digest(token, settings.admin_token):
        raise AdminDenied("invalid operator token")
