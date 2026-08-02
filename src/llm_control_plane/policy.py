"""Declarative policy: who may call what, under what ceiling.

Rules live in YAML and are versioned in git, so a change to who may call what is
a reviewable diff rather than an edit to a JSON blob nobody reads. The evaluator
is hand-rolled and about a hundred lines. **OPA and Casbin were both deliberately
not used**: an off-the-shelf engine turns this into a configuration exercise,
moves the interesting judgment into someone else's semantics, and adds a
dependency whose failure mode -- a policy that evaluates differently than you
expected -- is the one failure this file must not have.

Four decisions define the semantics. They are the whole design.

**Deny beats allow, whatever the order.** A rule that revokes access cannot be
defeated by adding another rule below it. The alternative -- first match wins --
makes the meaning of a file depend on where somebody pasted a line, and makes
"is this principal still denied?" unanswerable without reading every rule in
order.

**No match is a deny.** There is no implicit wildcard. An empty policy denies
everything, which is safe and obvious; the opposite would make a truncated file
into a total-access grant.

**Overlapping allows intersect their constraints, they do not relax them.** If
one rule allows 1024 output tokens and another allows 256, a caller matching both
gets 256. Taking the maximum would mean adding a rule could only ever widen
access, and a permission system where every edit is an escalation is not one.

**Evaluation failure denies.** Not "logs and continues" -- denies. This is the
one place in the gateway that fails closed rather than open, and it is the
opposite of the limiters on purpose: losing a rate limiter costs isolation,
losing the policy engine costs containment.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

log = logging.getLogger(__name__)

WILDCARD = "*"


class PolicyError(Exception):
    """A policy file that cannot be trusted. Fatal at startup, never at runtime."""


class Constraints(BaseModel):
    """Ceilings a rule imposes. Every field optional; absent means "no opinion".

    Intersected across matching rules rather than overridden, so a caller
    matching several allows gets the tightest of each -- see ``tighten``.
    """

    model_config = {"extra": "forbid"}

    max_output_tokens: int | None = None
    # 'cheapest' | 'fastest' | 'quality'. Not validated against the enum here so
    # that policy parsing does not depend on the router's vocabulary; an unknown
    # value falls back to the service default at use, and is logged there.
    routing_policy: str | None = None
    max_in_flight: int | None = None

    # **There is deliberately no requests_per_second here**, and the reason is a
    # property of the request path rather than an oversight. The rate limit is
    # checked immediately after auth and before anything else, because the
    # resource it bounds is the gateway itself -- see GatewayService.check_rate.
    # At that point the model is not known, and every rule in this file is
    # matched on (subject, tenant, model). A per-model rate limit could only be
    # applied after the stage that enforces it had already run, so it would be a
    # setting that reads as enforced and is not. It stays a principal
    # entitlement, where it is looked up before the model matters.

    def tighten(self, other: Constraints) -> Constraints:
        """The stricter of the two, field by field."""
        return Constraints(
            max_output_tokens=_min_or(self.max_output_tokens, other.max_output_tokens),
            # Not a number, so "stricter" is undefined. The first rule to state
            # one wins, and rules are evaluated in file order, which makes this
            # the one place order matters -- called out in the README rather
            # than left to be discovered.
            routing_policy=self.routing_policy or other.routing_policy,
            max_in_flight=_min_or(self.max_in_flight, other.max_in_flight),
        )


def _min_or(left, right):
    if left is None:
        return right
    if right is None:
        return left
    return min(left, right)


class Match(BaseModel):
    """What a rule applies to. An omitted field matches everything.

    Subjects and tenants are separate rather than one "principal" field because
    they answer different questions: a subject is one credential, a tenant is an
    organisation with several. A rule written against a tenant keeps applying
    when somebody issues a new key.
    """

    model_config = {"extra": "forbid"}

    subjects: tuple[str, ...] = ()
    tenants: tuple[str, ...] = ()
    models: tuple[str, ...] = ()

    def matches(self, subject: str, tenant: str, model: str) -> bool:
        return (
            _matches(self.subjects, subject)
            and _matches(self.tenants, tenant)
            and _matches(self.models, model)
        )


def _matches(patterns: tuple[str, ...], value: str) -> bool:
    """Empty matches everything; otherwise exact or an explicit ``*``.

    Deliberately not glob or regex. A policy language whose match expressions
    need their own test suite has moved the risk rather than removed it, and
    every rule this gateway has needed so far is a list of names.
    """
    if not patterns:
        return True
    return value in patterns or WILDCARD in patterns


class Rule(BaseModel):
    model_config = {"extra": "forbid"}

    id: str
    description: str = ""
    effect: str = "allow"
    match: Match = Field(default_factory=Match)
    constraints: Constraints = Field(default_factory=Constraints)

    @field_validator("effect")
    @classmethod
    def _known_effect(cls, value: str) -> str:
        if value not in ("allow", "deny"):
            raise ValueError(f"effect must be 'allow' or 'deny', not {value!r}")
        return value

    @property
    def denies(self) -> bool:
        return self.effect == "deny"


class PolicyDocument(BaseModel):
    model_config = {"extra": "forbid"}

    version: int = 1
    description: str = ""
    rules: tuple[Rule, ...] = ()

    @field_validator("rules")
    @classmethod
    def _unique_ids(cls, rules: tuple[Rule, ...]) -> tuple[Rule, ...]:
        """Rule ids are how a decision is explained three days later.

        Two rules sharing an id makes the decision log ambiguous in exactly the
        case somebody is trying to reconstruct -- and it is always a copy-paste
        rather than an intention.
        """
        seen: set[str] = set()
        for rule in rules:
            if rule.id in seen:
                raise ValueError(f"duplicate rule id {rule.id!r}")
            seen.add(rule.id)
        return rules


@dataclass(frozen=True)
class Decision:
    """The outcome, and the rule that is responsible for it.

    ``rule_id`` is never empty. A denial with no rule to point at is the answer
    nobody can act on, so the default-deny case names itself.
    """

    allowed: bool
    rule_id: str
    constraints: Constraints
    reason: str = ""

    def attenuate(self, delegator: Decision) -> Decision:
        """This decision, reduced to what the delegator is itself allowed.

        Delegation is **only ever subtractive**. An agent acting on behalf of a
        user gets the intersection of the two: allowed only where both are
        allowed, and constrained by the tighter of each ceiling. There is no
        rule anyone can write on the delegate that raises this, because the
        delegator's decision is evaluated independently and then intersected --
        the delegate's rules are an input to one side of an AND, never to both.

        That property is the entire point. A delegation model where the
        delegate's own permissions can exceed the delegator's is not delegation,
        it is privilege escalation with extra steps.
        """
        if not self.allowed or not delegator.allowed:
            refused = self if not self.allowed else delegator
            return Decision(
                allowed=False,
                rule_id=refused.rule_id,
                constraints=Constraints(),
                reason=(
                    refused.reason
                    if not self.allowed
                    else f"delegator is not permitted this: {refused.reason}"
                ),
            )
        return Decision(
            allowed=True,
            # Both ids, because "which rule allowed this" has two answers under
            # delegation and reporting one of them would send a reader to the
            # wrong file.
            rule_id=f"{self.rule_id}|via:{delegator.rule_id}"[:128],
            constraints=self.constraints.tighten(delegator.constraints),
        )


DEFAULT_DENY = "default-deny"


class PolicyEngine:
    """Evaluates a document. Holds no state between calls."""

    def __init__(self, document: PolicyDocument) -> None:
        self.document = document

    @classmethod
    def from_file(cls, path: str | Path) -> PolicyEngine:
        """Parse and validate, or raise. Callers treat a raise as fatal.

        A malformed policy file must never degrade to "no policy". The whole
        point of this layer is that it is the thing standing between a caller and
        a model, and a gateway that starts up having silently ignored its rules
        is worse than one that refuses to start.
        """
        return cls.from_text(Path(path).read_text(), str(path))

    @classmethod
    def from_text(cls, raw: str, source: str = "<text>") -> PolicyEngine:
        """The parser, given the document rather than a path to it.

        Exists so that a document can be checked *before* it is anybody's file --
        the admin surface validates what an operator typed and only then decides
        whether to write it. ``from_file`` is this, with a read in front, so
        there is one parser and one set of refusals rather than two that agree
        until one of them is edited. ``source`` only names the document in the
        error messages.
        """
        try:
            parsed = yaml.safe_load(raw) or {}
        except yaml.YAMLError as exc:
            raise PolicyError(f"policy file {source} is not valid YAML: {exc}") from exc
        if not isinstance(parsed, dict):
            raise PolicyError(
                f"policy file {source} must contain a mapping, got {type(parsed).__name__}"
            )
        try:
            document = PolicyDocument.model_validate(parsed)
        except ValidationError as exc:
            raise PolicyError(f"policy file {source} is invalid: {exc}") from exc
        return cls(document)

    def evaluate(self, subject: str, tenant: str, model: str) -> Decision:
        """Allow or deny one (principal, model) pair, with the reason.

        Every matching rule is examined rather than stopping at the first: a deny
        anywhere in the file wins, so short-circuiting on the first allow would
        make the result depend on rule order.
        """
        allowed_by: list[Rule] = []
        constraints = Constraints()

        for rule in self.document.rules:
            if not rule.match.matches(subject, tenant, model):
                continue
            if rule.denies:
                return Decision(
                    allowed=False,
                    rule_id=rule.id,
                    constraints=Constraints(),
                    reason=rule.description or f"denied by rule {rule.id!r}",
                )
            allowed_by.append(rule)
            constraints = constraints.tighten(rule.constraints)

        if not allowed_by:
            return Decision(
                allowed=False,
                rule_id=DEFAULT_DENY,
                constraints=Constraints(),
                reason=(f"no rule permits subject {subject!r} to use model {model!r}"),
            )
        return Decision(
            allowed=True,
            # The first matching allow names the decision. With several, the
            # constraints are the intersection of all of them, so no single id
            # tells the whole story -- but one that a reader can grep for beats
            # a list they have to reconstruct.
            rule_id=allowed_by[0].id,
            constraints=constraints,
        )

    def evaluate_delegated(
        self, subject: str, tenant: str, model: str, on_behalf_of: str | None
    ) -> Decision:
        """Evaluate a delegated call: the delegate's grant, capped by the delegator's.

        ``on_behalf_of`` of None is an ordinary call and evaluates unchanged, so
        the delegated path is not a separate code path that could drift from the
        direct one -- it is the direct one, intersected.
        """
        own = self.evaluate(subject, tenant, model)
        if not on_behalf_of:
            return own
        return own.attenuate(self.evaluate(on_behalf_of, tenant, model))

    def permitted_models(
        self, subject: str, tenant: str, candidates: tuple[str, ...]
    ) -> tuple[str, ...]:
        """Which of ``candidates`` this principal may use, in the given order.

        The router needs a list, not a verdict: it orders backends by policy and
        needs to know which are even available to this caller before it does.
        """
        return tuple(model for model in candidates if self.evaluate(subject, tenant, model).allowed)
