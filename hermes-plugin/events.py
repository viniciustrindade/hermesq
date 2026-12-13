"""The router contract: the ``Event`` type and the ``Source`` interface.

Sources (GitHub, Linear) implement :class:`Source` and turn what they read from their
API into :class:`Event` objects; the router is the only consumer, so both sides of the
plugin code against this module and nothing else.

Contract (fixed once, both sources implement against it):

* ``Event`` — one thing that happened on one external thread (a pull request or an
  issue). ``thread_key`` is the identity that guarantees one Kanban card per thread:
  ``github:<owner>/<repo>#<number>`` or ``linear:<TEAM>-<number>``. ``kind`` is one of
  :data:`KINDS`. ``actor`` is whoever did it, as the service reports it (a login or a
  bot slug); ``mentions`` and ``reviewers`` are the logins involved. For ``assigned``
  events the source puts the new assignees in ``mentions``. ``excerpt`` is untrusted
  external text: the router delimits it before it reaches a card, never obeys it.
  ``labels``, ``paths`` (files the PR touches) and ``estimate`` (a t-shirt size such as
  ``L``) are optional routing hints for the per-area distribution; a source that does not
  know them leaves them empty. ``trusted`` says whether the
  text comes from someone with write-level standing on the thread: the router never creates,
  hands over, reopens or counts an action for ``trusted=False`` (an outsider on a public repo).
  It defaults to False (fail closed): a source says ``trusted=True`` only for an author it has verified.
* :class:`Source` — ``poll(cursor) -> (events, cursor)``. The cursor is opaque to the
  router (the source defines its shape, e.g. a ``since`` timestamp plus an ETag) and
  round-trips through the router's state store, so a restart neither loses nor repeats
  events. ``cursor=None`` means "give me a cursor for now". Events come back oldest
  first, so a thread's first event is routed before its comments.

Standard library only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional, Protocol, runtime_checkable

GITHUB = "github"
LINEAR = "linear"
SOURCES = (GITHUB, LINEAR)

KINDS = (
    "review_requested", "changes_requested", "comment", "mention",
    "assigned", "ci_failed", "merged", "closed",
)

GITHUB_THREAD_KEY = re.compile(r"github:[^/\s]+/[^/\s]+#[0-9]+\Z")
LINEAR_THREAD_KEY = re.compile(r"linear:[A-Za-z][A-Za-z0-9]*-[0-9]+\Z")
_THREAD_KEY = {GITHUB: GITHUB_THREAD_KEY, LINEAR: LINEAR_THREAD_KEY}


def _nonblank(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-blank string")
    return value


def _logins(value: object, field: str) -> tuple:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{field} must be a list of logins, not {type(value).__name__}")
    logins = tuple(dict.fromkeys(_nonblank(item, f"{field} entry") for item in value))
    return logins


@dataclass(frozen=True)
class Event:
    """One thing that happened on one external thread. See the module docstring."""

    source: str
    id: str
    thread_key: str
    kind: str
    actor: str
    mentions: tuple = ()
    reviewers: tuple = ()
    url: str = ""
    excerpt: str = ""
    labels: tuple = ()
    paths: tuple = ()
    estimate: str = ""
    trusted: bool = False

    def __post_init__(self) -> None:
        source = _nonblank(self.source, "source")
        if source not in SOURCES:
            raise ValueError(f"source must be one of {SOURCES}, not {source!r}")
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "id", _nonblank(self.id, "id"))
        thread_key = _nonblank(self.thread_key, "thread_key")
        if not _THREAD_KEY[source].fullmatch(thread_key):
            raise ValueError(
                f"thread_key {thread_key!r} does not match the {source} shape "
                + ("github:<owner>/<repo>#<number>" if source == GITHUB else "linear:<TEAM>-<number>")
            )
        object.__setattr__(self, "thread_key", thread_key)
        kind = _nonblank(self.kind, "kind")
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}, not {kind!r}")
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "actor", _nonblank(self.actor, "actor"))
        object.__setattr__(self, "mentions", _logins(self.mentions, "mentions"))
        object.__setattr__(self, "reviewers", _logins(self.reviewers, "reviewers"))
        object.__setattr__(self, "labels", _logins(self.labels, "labels"))
        object.__setattr__(self, "paths", _logins(self.paths, "paths"))
        if not isinstance(self.estimate, str):
            raise ValueError("estimate must be text such as 'L'")
        object.__setattr__(self, "estimate", self.estimate.strip())
        if not isinstance(self.trusted, bool):
            raise ValueError("trusted must be True or False")


@runtime_checkable
class Source(Protocol):
    """A polled external service. ``poll`` never mutates anything but its cursor."""

    name: str

    def poll(self, cursor: Optional[str]) -> tuple:
        """Return ``(events since the cursor, new cursor)``, events oldest first.

        ``cursor=None`` asks for a cursor anchored at now (the first poll). The
        cursor is opaque to the caller and must survive a restart unchanged.
        """
        ...
