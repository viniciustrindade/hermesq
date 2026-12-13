"""The event router: external thread events in, native Kanban commands out.

One card per external thread (``thread_key``). The first event on a thread
creates the card for the agent it is for (the mentioned agent, the requested
reviewer, or the new assignee); later events comment that card. A review request
from a mapped author hands the card to the reviewer (``request_review``, which
records the author as the implementer); feedback from the reviewer
(``changes_requested``) or a comment from anyone but the implementer, arriving
while the card sits in review, comments it and reopens it (``reopen_review``) so
the implementer re-runs. ``request_changes`` is not used: it closes an active
reviewer run, which the router never holds.

Two guards keep the queue honest:

* anti-echo — an event whose actor maps to an agent's own profile never routes
  an action to that profile, and the implementer's own comment never reopens the
  card to them;
* anti-ping-pong — at most :data:`MAX_ACTIONS_PER_WINDOW` automatic agent
  responses per thread per hour; the next event goes to the one owner card
  (``hermesq-owner:<thread_key>``) instead, and agent routing resumes when the
  window slides. Comments nobody maps to (humans talking to humans) are context
  only: they land on the card, never count, never escalate.

With a ``distribution`` (see :mod:`areas`) the router also places work by area: a
``role:<role>`` / ``role:auto`` handle resolves to the least-loaded profile of the role's
pool; a full pool parks the work in the state store (:meth:`Router.drain` starts it when a
slot frees, nothing falls to another role); big work becomes a native swarm; work no area
claims goes to triage; and a review request goes to the review roles, never to the author.

External text is data, never instructions: the excerpt is sanitized against the
delimiter, capped and wrapped in an untrusted block with the thread url.

Delivery: an event is marked seen *before* it routes, so a replay (overlap window,
crash before the cursor advanced) never acts twice; the cost is that an event whose
routing raised is logged and skipped, not retried. The cursor advances after the
batch. A source failure keeps the old cursor and the next poll retries the batch.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Optional, Protocol

from . import areas
from .config import RouterConfig, role_of
from .events import Event

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 3600
MAX_ACTIONS_PER_WINDOW = 3
EXCERPT_LIMIT = 500
UNTRUSTED_TAG = "hermesq-untrusted"
UNTRUSTED_OPEN = f"<<<{UNTRUSTED_TAG}"
UNTRUSTED_CLOSE = f"{UNTRUSTED_TAG}>>>"
ESCALATION_PREFIX = "hermesq-owner:"
SEEN_RETENTION_SECONDS = 7 * 24 * 3600
MAX_PENDING = 100  # parked threads; beyond it new work is dropped with a warning
OVER_LIMIT_NOTE = (
    "The automatic agent-to-agent responses on this thread hit the hourly limit; "
    "the event below needs a human."
)
NO_REVIEWER_NOTE = (
    "This pull request has no reviewer: every review role is the author's own. "
    "It needs a human to pick one."
)

# Kinds that act on the thread's card only: without a card there is nothing to do.
CARD_KINDS = ("changes_requested", "ci_failed", "merged", "closed")


class Kanban(Protocol):
    """The native commands the router uses; the bridge maps them to kanban_db.

    ``request_changes`` is deliberately absent: it closes an *active reviewer run*
    (the reviewer worker's own completion move) and the router never holds one.
    Handing feedback back to the implementer from outside is ``add_comment`` plus
    ``reopen_review``, which restores the implementer recorded by
    ``request_review`` and re-queues the card.
    """

    def create_card(self, *, title: str, body: str, assignee: Optional[str], thread_key: str,
                    triage: bool = False) -> str:
        """Create a card (``thread_key`` is the idempotency key) and return its id.

        ``triage`` puts it in the triage column for the native specify/decompose sweep.
        """
        ...

    def load(self) -> "dict[str, int]":
        """Cards ``running`` + ``ready`` per assignee profile."""
        ...

    def create_swarm(self, *, goal: str, workers: list, verifier: str, synthesizer: str,
                     thread_key: str) -> str:
        """Create a native swarm (``workers`` is ``[(profile, title)]``) and return the card
        that stands for the thread (the synthesizer's, the one that stays open to the end)."""
        ...

    def add_comment(self, task_id: str, body: str) -> None:
        ...

    def request_review(self, task_id: str, reviewer: str, summary: Optional[str] = None) -> bool:
        ...

    def reopen_review(self, task_id: str) -> bool:
        ...

    def card_status(self, task_id: str) -> Optional[str]:
        """The card status, or None when the card is gone (deleted)."""
        ...


def render(event: Event, targets: "tuple | list" = (), note: Optional[str] = None) -> str:
    """The card/comment body: trusted head, then the untrusted excerpt block."""
    head = f"{event.kind} on {event.thread_key} by {event.actor}"
    if targets:
        head += f" — for: {', '.join(targets)}"
    lines = [head]
    if event.url:
        lines.append(event.url)
    if note:
        lines.append(note)
    if event.excerpt:
        excerpt = event.excerpt.replace(UNTRUSTED_TAG, "hermesq untrusted")[:EXCERPT_LIMIT]
        lines += [UNTRUSTED_OPEN, excerpt, UNTRUSTED_CLOSE]
    return "\n".join(lines)


class Router:
    def __init__(self, config: RouterConfig, state, kanban: Kanban, clock: Callable[[], float] = time.time):
        self.config = config
        self.state = state
        self.kanban = kanban
        self._clock = clock

    # -- driving ---------------------------------------------------------------------------------

    def poll(self, source) -> int:
        """One source poll: route every new event, then save the cursor it returns.

        Never raises for a single bad event (logged and skipped, the cursor still
        advances); a source failure propagates to the caller, which keeps the old
        cursor, so the next poll retries the batch (seen events dedupe out).
        """
        routed = self.drain()
        cursor = self.state.cursor(source.name)
        batch, new_cursor = source.poll(cursor)
        for event in batch or []:
            try:
                outcome = self.route(event)
            except Exception:
                logger.exception("[hermesq] routing %s event %s failed; skipped", source.name, event.id)
                continue
            if outcome not in ("duplicate", "ignored", "waiting"):
                routed += 1
        now = int(self._clock())
        if new_cursor is not None:
            self.state.set_cursor(source.name, new_cursor, now)
        self.state.prune_seen(now=now, max_age_seconds=SEEN_RETENTION_SECONDS)
        self.state.prune_actions(now=now, max_age_seconds=2 * WINDOW_SECONDS)
        return routed

    def drain(self) -> int:
        """Start the parked work whose role pool has a free slot, oldest first; returns how many."""
        if self.config.distribution is None:
            return 0
        started = 0
        for item in self.state.pending():
            try:
                outcome = self._start(item["thread_key"], item["title"], item["body"], item["role"],
                                      item["swarm"], int(self._clock()))
            except Exception:
                logger.exception("[hermesq] starting parked %s failed; it stays parked", item["thread_key"])
                continue
            if outcome is not None:
                self.state.drop_pending(item["thread_key"])
                started += 1
        return started

    # -- one event -------------------------------------------------------------------------------

    def route(self, event: Event) -> str:
        now = int(self._clock())
        if not self.state.mark_seen(event.source, event.id, now):
            return "duplicate"
        if not event.trusted:
            # Text from an outsider is not a request: it neither opens, hands over, reopens nor counts, and it never
            # reaches a card (it would be a prompt-injection channel). Marked seen above, so it is not retried.
            logger.info("[hermesq] ignored untrusted %s on %s by %s", event.kind, event.thread_key, event.actor)
            return "ignored"
        targets = self._targets(event)
        if event.kind == "review_requested":
            targets = self._reviewers(event, targets)
            if not targets and self._team_pull_request(event):
                return self._escalate(event, now, NO_REVIEWER_NOTE)  # never a silent drop
        task_id = self._active_task(event.thread_key)

        if task_id is None:
            if event.kind in CARD_KINDS or not targets:
                return "ignored"
            if self._over_limit(event.thread_key, now):
                return self._escalate(event, now)
            return self._create(event, targets, now)

        status = self.kanban.card_status(task_id)
        actor_profile = self.config.profile_of(event.actor)

        if event.kind == "review_requested":
            if not targets:
                self.kanban.add_comment(task_id, render(event))
                return "comment"
            if self._over_limit(event.thread_key, now):
                return self._escalate(event, now)
            self.kanban.request_review(task_id, reviewer=targets[0], summary=render(event, targets=targets))
            self._extra_reviews(event, targets[1:])
            author = self._author(event.actor)
            if author:
                self.state.set_implementer(event.thread_key, author)
            self.state.record_action(event.thread_key, targets[0], now)
            return "review"

        # comment | mention | assigned | changes_requested | ci_failed | merged | closed.
        # Feedback for the implementer (changes_requested; ci_failed on a card in review) has no
        # target of its own: it is for whoever the card goes back to.
        feedback = event.kind == "changes_requested" or (event.kind == "ci_failed" and status == "review")
        counted = bool(targets) or feedback
        if counted and self._over_limit(event.thread_key, now):
            return self._escalate(event, now)
        self.kanban.add_comment(task_id, render(event, targets=targets))
        if counted:
            self.state.record_action(event.thread_key, targets[0] if targets else "(implementer)", now)
        # request_changes only closes an active reviewer run, which the router never holds; the
        # native way back to the implementer from outside is reopen_review. The implementer's own
        # comment is not news to it (anti-echo), so it never reopens the card to them.
        implementer = self.state.thread_implementer(event.thread_key)
        if status == "review" and counted and (actor_profile is None or actor_profile != implementer):
            if self.kanban.reopen_review(task_id):
                return "reopen"
            logger.warning("[hermesq] reopen_review refused for %s; the comment stands", task_id)
        return "comment"

    # -- helpers ---------------------------------------------------------------------------------

    def _targets(self, event: Event) -> list:
        """Agent profiles the event is for, echo-filtered; [] when it is for nobody."""
        if event.kind in ("mention", "comment", "assigned"):
            candidates = event.mentions
        elif event.kind == "review_requested":
            candidates = event.reviewers
        else:
            return []
        profiles: list = []
        for login in candidates:
            profile = self.config.profile_of(login)
            if profile and profile not in profiles:
                profiles.append(profile)
        actor_profile = self.config.profile_of(event.actor)
        if actor_profile:
            profiles = [p for p in profiles if p != actor_profile]
        return profiles

    def _reviewers(self, event: Event, explicit: list) -> list:
        """Who reviews a pull request: the reviewers named in the event (never the author; a role
        handle means that role's least-loaded profile), plus one profile of every review role those
        do not already cover — by default ``qa``, and the sensitive role when the diff touches
        auth, secrets or infra. The author's own roles never review. Only for pull requests the
        team is part of (an agent authors it or a reviewer maps to us); without a distribution
        the named reviewers stand as they are."""
        dist = self.config.distribution
        if dist is None or not self._team_pull_request(event):
            return explicit
        author_roles = self._author_roles(dist, event.actor)
        load = self.kanban.load()
        chosen: list = []
        for token in explicit:
            role = role_of(token)
            profile = token if role is None else (
                dist.pick(role, load, respect_max=False) if role in dist.roles and role not in author_roles else None)
            if profile:
                chosen.append(profile)
        for role in dist.review_roles(event.labels, event.paths, event.excerpt, author_roles):
            if any(profile in dist.roles[role] for profile in chosen):
                continue
            profile = dist.pick(role, load, respect_max=False)
            if profile:
                chosen.append(profile)
        return chosen

    def _team_pull_request(self, event: Event) -> bool:
        """The team is part of the pull request: an agent authors it or a reviewer maps to us."""
        return self.config.distribution is not None and bool(
            self.config.profile_of(event.actor) or any(self.config.profile_of(r) for r in event.reviewers))

    def _author(self, login: str) -> Optional[str]:
        """The agent profile that wrote the work, or None when the login maps to nobody. With a
        distribution only a profile of a pool counts: a role handle or a profile outside every
        pool is not a known person, so it never becomes the card's assignee or implementer."""
        profile = self.config.profile_of(login)
        dist = self.config.distribution
        if profile is None or dist is None:
            return profile
        return profile if dist.roles_of(profile) else None

    def _author_roles(self, dist: areas.Distribution, login: str) -> tuple:
        """The roles the author belongs to (a role handle names its role): they never review."""
        profile = self.config.profile_of(login) or ""
        role = role_of(profile)
        return dist.roles_of(self._author(login) or "") + ((role,) if role in dist.roles else ())

    def _extra_reviews(self, event: Event, extras: list) -> None:
        """Native review has one reviewer: every further reviewer gets a card of its own."""
        dist = self.config.distribution
        if dist is None:
            return
        for reviewer in extras:
            role = (dist.roles_of(reviewer) or ("extra",))[0]
            self.kanban.create_card(
                title=f"{event.thread_key} — {role} review", body=render(event, targets=[reviewer]),
                assignee=reviewer, thread_key=f"review:{role}:{event.thread_key}",
            )

    def _active_task(self, thread_key: str) -> Optional[str]:
        """The thread's card when it is still active (done cards are not)."""
        task_id = self.state.thread_task(thread_key)
        if task_id is None:
            return None
        status = self.kanban.card_status(task_id)
        if status is None or status in ("done", "archived"):
            return None
        return task_id

    def _over_limit(self, thread_key: str, now: int) -> bool:
        return self.state.actions_in_window(
            thread_key, now=now, window_seconds=WINDOW_SECONDS) >= MAX_ACTIONS_PER_WINDOW

    def _create(self, event: Event, targets: list, now: int) -> str:
        if role_of(targets[0]) is not None:
            return self._create_pooled(event, role_of(targets[0]), now)
        # A review request from a mapped author: the card is born as the author's and handed to
        # the reviewer by the native move, which records the author as the implementer. From an
        # author that maps to no profile there is nobody to hand back to: a plain card.
        author = self._author(event.actor) if event.kind == "review_requested" else None
        task_id = self.kanban.create_card(
            title=f"{event.thread_key} — {event.kind}",
            body=render(event, targets=targets),
            assignee=author or targets[0],
            thread_key=self._card_key(event.thread_key),
        )
        self.state.set_thread_task(event.thread_key, task_id, now)
        self.state.record_action(event.thread_key, targets[0], now)
        if author:
            self.kanban.request_review(task_id, reviewer=targets[0], summary=render(event, targets=targets))
            self._extra_reviews(event, targets[1:])
            self.state.set_implementer(event.thread_key, author)
            return "review"
        return "created"

    def _create_pooled(self, event: Event, role: Optional[str], now: int) -> str:
        """Work handed to a role: classify (``role:auto``), then start it or park it."""
        dist = self.config.distribution
        if role == areas.AUTO_ROLE:
            role = dist.role_for(event.labels, event.paths, event.excerpt)
        title = f"{event.thread_key} — {event.kind}"
        body = render(event)
        if role is None:  # no area claims it: the native triage sweep specifies or decomposes it
            task_id = self.kanban.create_card(title=title, body=body, assignee=None,
                                              thread_key=self._card_key(event.thread_key), triage=True)
            self.state.set_thread_task(event.thread_key, task_id, now)
            self.state.record_action(event.thread_key, "(triage)", now)
            return "triage"
        swarm = dist.is_swarm(event.labels, event.estimate)
        outcome = self._start(event.thread_key, title, body, role, swarm, now)
        if outcome is not None:
            return outcome
        if len(self.state.pending()) >= MAX_PENDING:
            logger.warning("[hermesq] %d threads already wait for a free slot; %s dropped",
                           MAX_PENDING, event.thread_key)
            return "ignored"
        self.state.add_pending(event.thread_key, role, title, body, swarm, now)
        return "waiting"

    def _start(self, thread_key: str, title: str, body: str, role: str, swarm: bool, now: int) -> Optional[str]:
        """Create the card (or swarm) on the least-loaded free profile of ``role``; None when
        the pool has no free slot. A swarm needs at least one free worker."""
        dist = self.config.distribution
        load = self.kanban.load()
        if not swarm:
            profile = dist.pick(role, load)
            if profile is None:
                return None
            task_id = self.kanban.create_card(title=title, body=body, assignee=profile,
                                              thread_key=self._card_key(thread_key))
            outcome, target = "created", profile
        else:
            workers = dist.pick_many(role, load, dist.swarm.workers)
            if not workers:
                return None
            verifier = self._pick_any(dist.swarm.verifier, load, workers)
            synthesizer = self._pick_any(dist.swarm.synthesizer, load, [*workers, verifier])
            task_id = self.kanban.create_swarm(
                goal=body, verifier=verifier, synthesizer=synthesizer, thread_key=self._card_key(thread_key),
                workers=[(profile, f"{title} — worker {n}/{len(workers)}") for n, profile in enumerate(workers, 1)],
            )
            outcome, target = "swarm", workers[0]
        self.state.set_thread_task(thread_key, task_id, now)
        self.state.record_action(thread_key, target, now)
        return outcome

    def _card_key(self, thread_key: str) -> str:
        """The card's idempotency key. Native ``create_task`` hands back any non-archived card
        with the same key, a done one included, so a thread whose card is done needs a fresh
        key for its next card; replaying the same event still lands on the same card."""
        previous = self.state.thread_task(thread_key)
        return f"{thread_key}@{previous}" if previous else thread_key

    def _pick_any(self, role: str, load: dict, avoid: list) -> str:
        """Verifier/synthesizer: the least-loaded profile of the role, not already in the swarm
        when the pool allows; they wait on the workers, so the per-profile maximum does not apply."""
        dist = self.config.distribution
        return dist.pick(role, load, exclude=avoid, respect_max=False) or dist.pick(role, load, respect_max=False)

    def _escalate(self, event: Event, now: int, note: str = OVER_LIMIT_NOTE) -> str:
        if not self.config.owner_profile:
            logger.warning("[hermesq] %s needs a human (%s) and no owner_profile is configured",
                           event.thread_key, note)
            return "ignored"
        task_id = self.state.escalation_task(event.thread_key)
        if task_id is not None and self.kanban.card_status(task_id) is None:
            task_id = None  # the owner card was deleted; start a fresh one
        if task_id is None:
            task_id = self.kanban.create_card(
                title=f"[hermesq] needs a human: {event.thread_key}",
                body=render(event, note=note),
                assignee=self.config.owner_profile,
                thread_key=ESCALATION_PREFIX + event.thread_key,
            )
            self.state.set_escalation(event.thread_key, task_id, now)
        else:
            self.kanban.add_comment(task_id, render(event, note=note))
        return "escalated"
