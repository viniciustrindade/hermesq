"""Distribution by area: which role a piece of work belongs to and which agent takes it.

A *role* (``dev``, ``qa``, ``security``...) is a pool of Hermes profiles. Work is placed in
two steps, both pure functions over the parsed config and a ``{profile: load}`` snapshot of
the Kanban (cards ``running`` + ``ready`` per assignee):

1. :meth:`Distribution.role_for` — the first *area* rule that matches the work's labels, the
   files it touches or a keyword in its text picks the role; ``default_role`` otherwise
   (none configured: the card goes to triage for the native ``decompose``/``specify``).
2. :meth:`Distribution.pick` — the pool's least-loaded profile below ``max_per_profile``. A
   full pool returns ``None``: the work waits for that role, it never falls to another one.

Big work (label ``swarm`` or an estimate at or above ``min_estimate``) becomes a native
``kanban swarm``: workers from the role's pool, a verifier from the ``qa`` role and a
synthesizer from the ``tech-lead`` role. A pull request is always reviewed by another role
(``review.roles``, default ``qa``), plus the ``sensitive`` role when it touches auth,
secrets or infra; the author's own roles never review it.

Configuration (``distribution:`` in ``hermesq.yaml``; no agent is named in code)::

    distribution:
      max_per_profile: 2            # cards running+ready per profile, default 2
      roles:                        # role -> pool of profiles
        dev: [dev-1, dev-2, dev-3]
        qa: [qa-1]
        tech-lead: [lead-1]
      areas:                        # first match wins
        - {role: infra, paths: ["deploy/", "Dockerfile"]}
        - {role: security, labels: [security], keywords: [CVE]}
      default_role: dev
      swarm: {label: swarm, min_estimate: L, workers: 3, verifier: qa, synthesizer: tech-lead}
      review:
        roles: [qa]
        sensitive: {role: security, paths: ["auth/", "secrets/"], keywords: [password]}

Keywords match the *untrusted* text of a thread: they can steer work between pools (and add
a review), never remove one — reviewers come from the roles above whatever the text says.
Standard library only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

SIZES = ("XS", "S", "M", "L", "XL", "XXL")
AUTO_ROLE = "auto"  # reserved: ``role:auto`` in ``profiles`` means "classify by area"
DEFAULT_MAX_PER_PROFILE = 2

_TOP_KEYS = {"max_per_profile", "roles", "areas", "default_role", "swarm", "review"}
_RULE_KEYS = {"role", "labels", "paths", "keywords"}
_SWARM_KEYS = {"label", "min_estimate", "workers", "verifier", "synthesizer"}
_REVIEW_KEYS = {"roles", "sensitive"}


def _path_matches(pattern: str, path: str) -> bool:
    """``dir/`` matches the directory at any depth, a bare name matches that file at any depth."""
    pattern, path = pattern.removeprefix("./").lower(), path.removeprefix("./").lower()
    if pattern.endswith("/"):
        return path.startswith(pattern) or f"/{pattern}" in f"/{path}"
    return path == pattern or path.endswith(f"/{pattern}")


@dataclass(frozen=True)
class Rule:
    role: str
    labels: tuple = ()
    paths: tuple = ()
    keywords: tuple = ()

    def matches(self, labels: Sequence[str], paths: Sequence[str], text: str) -> bool:
        have = {label.lower() for label in labels}
        return (
            any(label.lower() in have for label in self.labels)
            or any(_path_matches(p, path) for p in self.paths for path in paths)
            or any(re.search(rf"\b{re.escape(word)}\b", text, re.IGNORECASE) for word in self.keywords)
        )


@dataclass(frozen=True)
class SwarmPolicy:
    label: str = "swarm"
    min_estimate: str = "L"
    workers: int = 3
    verifier: str = "qa"
    synthesizer: str = "tech-lead"


@dataclass(frozen=True)
class Distribution:
    roles: Mapping[str, tuple]
    max_per_profile: int = DEFAULT_MAX_PER_PROFILE
    rules: tuple = ()
    default_role: str = ""
    swarm: SwarmPolicy = field(default_factory=SwarmPolicy)
    review: tuple = ("qa",)
    sensitive: Optional[Rule] = None

    # -- placement -------------------------------------------------------------------------------

    def role_for(self, labels: Sequence[str], paths: Sequence[str], text: str) -> Optional[str]:
        for rule in self.rules:
            if rule.matches(labels, paths, text):
                return rule.role
        return self.default_role or None

    def pick(self, role: str, load: Mapping[str, int], *, exclude: Sequence[str] = (),
             respect_max: bool = True) -> Optional[str]:
        """The pool's least-loaded profile (earlier in the pool wins ties); None when none is free."""
        free = [p for p in self.roles[role] if p not in exclude
                and (not respect_max or load.get(p, 0) < self.max_per_profile)]
        return min(free, key=lambda p: load.get(p, 0), default=None)

    def pick_many(self, role: str, load: Mapping[str, int], count: int) -> list:
        """Up to ``count`` distinct free profiles of the pool, least loaded first."""
        picked: list = []
        while len(picked) < count:
            profile = self.pick(role, load, exclude=picked)
            if profile is None:
                break
            picked.append(profile)
        return picked

    def is_swarm(self, labels: Sequence[str], estimate: str) -> bool:
        size = estimate.strip().upper()
        return self.swarm.label.lower() in {label.lower() for label in labels} or (
            size in SIZES and SIZES.index(size) >= SIZES.index(self.swarm.min_estimate))

    # -- review ----------------------------------------------------------------------------------

    def roles_of(self, profile: str) -> tuple:
        return tuple(role for role, pool in self.roles.items() if profile in pool)

    def review_roles(self, labels: Sequence[str], paths: Sequence[str], text: str,
                     author_roles: Sequence[str]) -> list:
        """The roles that review the work: configured ones, plus the sensitive one on a match,
        minus every role the author belongs to. A pull request whose files are unknown (the source
        did not fill ``paths``) counts as sensitive: it fails closed, never open."""
        roles = list(self.review)
        if self.sensitive and (not paths or self.sensitive.matches(labels, paths, text)) \
                and self.sensitive.role not in roles:
            roles.append(self.sensitive.role)
        return [role for role in roles if role not in author_roles]

    @classmethod
    def from_mapping(cls, raw: Mapping) -> "Distribution":
        data = _mapping(raw, "distribution", _TOP_KEYS)
        roles: dict = {}
        raw_roles = data.get("roles")
        if not isinstance(raw_roles, Mapping) or not raw_roles:
            raise ValueError("distribution.roles must map at least one role to its profiles")
        for role, pool in raw_roles.items():
            if not isinstance(role, str) or not role.strip() or role == AUTO_ROLE:
                raise ValueError(f"distribution.roles key {role!r} must be a name other than {AUTO_ROLE!r}")
            roles[role] = _strings(pool, f"distribution.roles.{role}", required=True)

        def known(role: object, where: str) -> str:
            if role not in roles:
                raise ValueError(f"{where} names the role {role!r}, which is not in distribution.roles")
            return role  # type: ignore[return-value]

        rules = []
        for index, spec in enumerate(data.get("areas") or ()):
            where = f"distribution.areas[{index}]"
            rules.append(_rule(spec, where, known))
        default_role = data.get("default_role", "") or ""
        if default_role:
            known(default_role, "distribution.default_role")

        swarm_raw = _mapping(data.get("swarm") or {}, "distribution.swarm", _SWARM_KEYS)
        swarm = SwarmPolicy(
            label=_text(swarm_raw.get("label", "swarm"), "distribution.swarm.label"),
            min_estimate=_text(swarm_raw.get("min_estimate", "L"), "distribution.swarm.min_estimate").upper(),
            workers=_count(swarm_raw.get("workers", 3), "distribution.swarm.workers"),
            verifier=known(swarm_raw.get("verifier", "qa"), "distribution.swarm.verifier"),
            synthesizer=known(swarm_raw.get("synthesizer", "tech-lead"), "distribution.swarm.synthesizer"),
        )
        if swarm.min_estimate not in SIZES:
            raise ValueError(f"distribution.swarm.min_estimate must be one of {SIZES}")

        review_raw = _mapping(data.get("review") or {}, "distribution.review", _REVIEW_KEYS)
        review = tuple(known(role, "distribution.review.roles")
                       for role in _strings(review_raw.get("roles", ["qa"]), "distribution.review.roles"))
        sensitive = review_raw.get("sensitive")
        return cls(
            roles=roles,
            max_per_profile=_count(data.get("max_per_profile", DEFAULT_MAX_PER_PROFILE),
                                   "distribution.max_per_profile"),
            rules=tuple(rules), default_role=default_role, swarm=swarm, review=review,
            sensitive=_rule(sensitive, "distribution.review.sensitive", known) if sensitive else None,
        )


def parse(data: Optional[Mapping]) -> Optional[Distribution]:
    """The ``distribution:`` section of a loaded ``hermesq.yaml``; None when it has none."""
    section = (data or {}).get("distribution")
    return Distribution.from_mapping(section) if section is not None else None


def _mapping(value: Any, where: str, allowed: set) -> Mapping:
    if not isinstance(value, Mapping):
        raise ValueError(f"{where} must be a mapping")
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise ValueError(f"unknown key {', '.join(unknown)} in {where} (allowed: {', '.join(sorted(allowed))})")
    return value


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where} must be a non-blank string")
    return value.strip()


def _strings(value: Any, where: str, *, required: bool = False) -> tuple:
    if value is None:
        value = ()
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{where} must be a list of strings")
    items = tuple(_text(item, where) for item in value)
    if required and not items:
        raise ValueError(f"{where} must list at least one profile")
    return items


def _count(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{where} must be an integer of at least 1")
    return value


def _rule(spec: Any, where: str, known) -> Rule:
    spec = _mapping(spec, where, _RULE_KEYS)
    rule = Rule(
        role=known(spec.get("role"), f"{where}.role"),
        labels=_strings(spec.get("labels"), f"{where}.labels"),
        paths=_strings(spec.get("paths"), f"{where}.paths"),
        keywords=_strings(spec.get("keywords"), f"{where}.keywords"),
    )
    if not (rule.labels or rule.paths or rule.keywords):
        raise ValueError(f"{where} needs at least one of labels, paths or keywords")
    return rule
