"""Linear source: asks the Linear API what changed and turns it into router events.

It implements ``events.Source`` with the agent's own OAuth app (``client_credentials``, scope ``read``): no
webhook, no Worker, no extra credential. Each ``poll(cursor)`` reads, per configured team, the comments created
and the issue history entries (assignment, delegation, state change) since that team's cursor and returns
``(events, cursor)``, oldest first.

``thread_key`` is ``linear:<ISSUE-ID>``; ``kind`` is ``comment``, ``mention``, ``assigned`` or ``closed``;
``Event.id`` is the Linear comment or history entry id. For ``assigned`` the new assignee (or delegate) is the single
entry of ``mentions``. ``actor`` and ``mentions`` are lower-case Linear handles (display names), the namespace the
router maps to profiles; a change made by automation has the actor ``linear``.

The cursor is an opaque JSON string: per team a start ``floor``, a ``cursor`` time and the ids already returned inside
the overlap window. A ``poll`` that raises leaves the saved cursor untouched. The calls are blocking, so the router
runs ``poll`` in a worker thread. Nothing here logs or raises a credential.

``Event.trusted`` is set from who wrote the item: only an active, non-guest workspace user is trusted. A comment with no
``user`` (an integration or an outside user) and an automated history change are not, and the router ignores them.

Env (the profile's own Linear app): LINEAR_CLIENT_ID, LINEAR_CLIENT_SECRET, LINEAR_TEAM_KEYS (comma separated).
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Optional

from .events import Event

logger = logging.getLogger(__name__)

SOURCE = "linear"
TOKEN_URL = "https://api.linear.app/oauth/token"
GRAPHQL_URL = "https://api.linear.app/graphql"
PAGE_SIZE = 50
MAX_PAGES = 10  # per query and cycle; a flood beyond this is cut (with a warning), not followed forever
HISTORY_SIZE = 25  # newest first; more than this many changes to one issue inside one window are not all seen
OVERLAP = timedelta(minutes=2)  # re-read this much before the cursor; events already returned are skipped by id
TOKEN_MARGIN = timedelta(seconds=60)
HTTP_TIMEOUT = 30
EXCERPT_MAX = 500
TEAM_KEY = re.compile(r"[A-Za-z][A-Za-z0-9]*")
AUTH_CODES = ("AUTHENTICATION_ERROR", "FORBIDDEN")
CLOSED_STATES = ("completed", "canceled")
HANDLE = re.compile(r"(?<![\w@/.:-])@([A-Za-z0-9_][A-Za-z0-9_.-]*)")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
PROFILE_LINK = re.compile(r"https?://linear\.app/[^/\s]+/profiles/([A-Za-z0-9_.-]+)")

USER = "displayName name guest active app"
COMMENTS_QUERY = f"""query($filter: CommentFilter, $first: Int, $after: String) {{
  comments(filter: $filter, first: $first, after: $after, orderBy: createdAt) {{
    nodes {{ id body url createdAt issue {{ identifier team {{ key }} }} user {{ {USER} }} externalUser {{ name }} botActor {{ name }} }}
    pageInfo {{ hasNextPage endCursor }} }} }}"""
ISSUES_QUERY = f"""query($filter: IssueFilter, $first: Int, $after: String) {{
  issues(filter: $filter, first: $first, after: $after, orderBy: updatedAt) {{
    nodes {{ identifier url updatedAt team {{ key }}
      history(first: {HISTORY_SIZE}) {{ nodes {{ id createdAt actor {{ {USER} }} toAssignee {{ {USER} }} toDelegate {{ {USER} }} toState {{ type }} }} }} }}
    pageInfo {{ hasNextPage endCursor }} }} }}"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would resend the ``Authorization`` header to the redirect target; a 3xx is an error here instead."""

    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


class SourceError(Exception):
    """A failure that retrying later may fix (rate limit, 5xx, network, odd reply)."""

    def __init__(self, message: str, retry_after: int = 0):
        super().__init__(message)
        self.retry_after = retry_after


class LinearAuthError(Exception):
    """Linear refused the app credentials; retrying cannot help."""


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def format_time(moment: datetime) -> str:
    moment = moment.astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _error_codes(raw: Any) -> list:
    try:
        errors = json.loads(raw).get("errors") or []
        return [str((e.get("extensions") or {}).get("code")) for e in errors if isinstance(e, dict)]
    except (ValueError, AttributeError):
        return []


class LinearClient:
    """Blocking client for the two Linear endpoints. Never puts a credential in an error message."""

    def __init__(self, client_id: str, client_secret: str, opener: Callable[..., Any], now: Callable[[], datetime]):
        self._id, self._secret, self._open, self._now = client_id, client_secret, opener, now
        self._token: Optional[str] = None
        self._expires = datetime.min.replace(tzinfo=UTC)

    def _send(self, url: str, data: bytes, headers: dict, auth_statuses: tuple) -> bytes:
        req = urllib.request.Request(url, data=data, headers={"user-agent": "hermesq/0.1", **headers}, method="POST")
        try:
            with self._open(req, timeout=HTTP_TIMEOUT) as resp:
                return resp.read()
        except urllib.error.HTTPError as err:
            codes = _error_codes(err.read())
            err.close()
            if err.code in auth_statuses or any(c in AUTH_CODES for c in codes):
                raise LinearAuthError(f"Linear rejected the app credentials (HTTP {err.code})") from None
            try:
                retry_after = int(err.headers.get("retry-after", "0")) if err.headers else 0
            except ValueError:
                retry_after = 0
            raise SourceError(f"Linear answered HTTP {err.code} {','.join(codes)}".strip(), retry_after) from None
        except (OSError, ValueError) as err:  # URLError, timeouts, DNS
            raise SourceError(f"Linear is unreachable ({type(err).__name__})") from None

    def token(self) -> str:
        if self._token and self._now() < self._expires:
            return self._token
        form = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": self._id, "client_secret": self._secret, "scope": "read"})
        raw = self._send(TOKEN_URL, form.encode(), {"content-type": "application/x-www-form-urlencoded"}, (400, 401, 403))
        try:
            reply = json.loads(raw)
            self._token = str(reply["access_token"])
            self._expires = self._now() + timedelta(seconds=int(reply.get("expires_in", 3600))) - TOKEN_MARGIN
        except (ValueError, KeyError, TypeError, AttributeError):
            raise SourceError("Linear sent an unreadable token reply") from None
        return self._token

    def query(self, query: str, variables: dict) -> dict:
        """The GraphQL ``data``. A 401 renews the token once; a second 401 is an auth error."""
        for attempt in (0, 1):
            headers = {"content-type": "application/json", "authorization": f"Bearer {self.token()}"}
            try:
                raw = self._send(GRAPHQL_URL, json.dumps({"query": query, "variables": variables}).encode(), headers, (401,))
            except LinearAuthError:
                self._token = None
                if attempt:
                    raise
                continue
            try:
                reply = json.loads(raw)
                if reply.get("errors") or not isinstance(reply.get("data"), dict):
                    raise SourceError(f"Linear answered errors {','.join(_error_codes(raw))}".strip())
                return reply["data"]
            except (ValueError, AttributeError):
                raise SourceError("Linear sent an unreadable reply") from None
        raise AssertionError("unreachable")


def handle_of(user: Optional[dict]) -> str:
    """The lower-case display name on one line: a name with a line break must not forge lines in a card head."""
    user = user or {}
    return " ".join(CONTROL.sub(" ", str(user.get("displayName") or user.get("name") or "")).split()).lower()


def is_member(user: Optional[dict]) -> bool:
    """An active, non-guest workspace user. Anything Linear did not state explicitly (or no user at all) is not."""
    return isinstance(user, dict) and user.get("guest") is False and user.get("active") is True


def mentions_in(body: str, handles: frozenset) -> list:
    """Configured handles named in ``body`` (``@handle`` or a Linear profile link), in order, once each."""
    found = [(m.start(), m.group(1).rstrip(".-").lower()) for m in HANDLE.finditer(body)]
    found += [(m.start(), m.group(1).rstrip(".-").lower()) for m in PROFILE_LINK.finditer(body)]
    ordered: list = []
    for _, handle in sorted(found):
        if handle in handles and handle not in ordered:
            ordered.append(handle)
    return ordered


def _event(id_: str, issue: str, kind: str, user: Optional[dict], mentions: list, url: Optional[str], excerpt: str = "") -> Event:
    return Event(source=SOURCE, id=id_, thread_key=f"linear:{issue}", kind=kind, actor=handle_of(user) or SOURCE, mentions=tuple(mentions),
                 url=url or "", excerpt=excerpt[:EXCERPT_MAX], trusted=is_member(user))


class LinearSource:
    """Polls the configured teams; implements ``events.Source``."""

    name = SOURCE

    def __init__(self, team_keys: tuple, client_id: str, client_secret: str, handles: tuple, *,
                 opener: Optional[Callable[..., Any]] = None, now: Optional[Callable[[], datetime]] = None):
        self.team_keys = tuple(team_keys)
        self._handles = frozenset(h.lower() for h in handles)
        self._now = now or (lambda: datetime.now(UTC))
        self._client = LinearClient(client_id, client_secret, opener or OPENER.open, self._now)

    def poll(self, cursor: Optional[str]) -> tuple:
        start = self._now()
        saved = self._read(cursor)
        teams: dict = {}
        found: list = []
        errors: list = []
        for team in self.team_keys:
            if team not in saved:  # first run, or a team added later: start at "now", do not dump the history
                teams[team] = {"floor": format_time(start), "cursor": format_time(start), "seen": {}}
                continue
            try:
                events, teams[team] = self._poll_team(team, saved[team], start)
                found += events
            except SourceError as err:  # the other teams still deliver; this one is retried next cycle from the same cursor
                errors.append(err)
                teams[team] = saved[team]
        if errors and not found:
            raise errors[0]
        for err in errors:
            logger.warning("[hermesq] Linear poll of one team failed (%s); retrying next cycle", err)
        return [event for _, event in sorted(found, key=lambda pair: pair[0])], json.dumps({"teams": teams})

    @staticmethod
    def _read(cursor: Optional[str]) -> dict:
        if cursor is None:
            return {}
        try:
            teams = json.loads(cursor)["teams"]
            for team in teams.values():  # reject a shape this module did not write
                parse_time(team["floor"]), parse_time(team["cursor"]), dict(team["seen"])
            return teams
        except (ValueError, KeyError, TypeError, AttributeError):
            logger.warning("[hermesq] Linear cursor is unreadable; starting from now")
            return {}

    def _poll_team(self, team: str, saved: dict, start: datetime) -> tuple:
        floor, cursor, seen = parse_time(saved["floor"]), parse_time(saved["cursor"]), saved["seen"]
        lower = max(cursor - OVERLAP, floor)
        found = [(ts, ev) for ts, ev in self._comments(team, lower) + self._changes(team, lower) if ev.id not in seen]
        cursor = max(cursor, start)
        keep = max(cursor - OVERLAP, floor)
        remembered = {k: v for k, v in seen.items() if parse_time(v) >= keep}
        remembered.update({ev.id: format_time(ts) for ts, ev in found if ts >= keep})
        return found, {"floor": saved["floor"], "cursor": format_time(cursor), "seen": remembered}

    def _fetch(self, query: str, field: str, flt: dict) -> list:
        nodes: list = []
        after, pages = None, set()
        for _ in range(MAX_PAGES):
            page = self._client.query(query, {"filter": flt, "first": PAGE_SIZE, "after": after})[field]
            nodes += page["nodes"]
            after = page["pageInfo"].get("endCursor")
            if not page["pageInfo"].get("hasNextPage") or not after or after in pages:
                return nodes
            pages.add(after)
        logger.warning("[hermesq] Linear: stopped after %d pages of %s", MAX_PAGES, field)
        return nodes

    def _comments(self, team: str, lower: datetime) -> list:
        flt = {"createdAt": {"gte": format_time(lower)}, "issue": {"team": {"key": {"eq": team}}}}
        out = []
        for node in self._fetch(COMMENTS_QUERY, "comments", flt):
            body = node.get("body") or ""
            mentions = mentions_in(body, self._handles)
            out += self._safely(node.get("createdAt"), lambda: _event(
                node["id"], node["issue"]["identifier"], "mention" if mentions else "comment", node.get("user"), mentions, node.get("url"), body))
        return out

    def _changes(self, team: str, lower: datetime) -> list:
        flt = {"updatedAt": {"gte": format_time(lower)}, "team": {"key": {"eq": team}}}
        out = []
        for issue in self._fetch(ISSUES_QUERY, "issues", flt):
            for entry in (issue.get("history") or {}).get("nodes") or []:
                at = parse_time(entry["createdAt"])
                if at < lower:
                    continue
                assignee = handle_of(entry.get("toAssignee") or entry.get("toDelegate"))
                closed = ((entry.get("toState") or {}).get("type")) in CLOSED_STATES
                kind = "assigned" if assignee else "closed" if closed else None
                if kind:
                    out += self._safely(entry["createdAt"], lambda: _event(
                        entry["id"], issue["identifier"], kind, entry.get("actor"), [assignee] if assignee else [], issue.get("url")))
        return out

    @staticmethod
    def _safely(stamp: Any, build: Callable[[], Event]) -> list:
        """``[(time, event)]``, or ``[]`` with a warning when this one item is not a valid event (the others still go)."""
        try:
            return [(parse_time(stamp), build())]
        except (ValueError, KeyError, TypeError, AttributeError) as err:
            logger.warning("[hermesq] Linear item skipped: %s", err)
            return []


def from_env(get: Callable[[str], Optional[str]], handles: tuple) -> Optional[LinearSource]:
    """The Linear source, or None (one log line) when the profile has no Linear app or no team configured."""
    values = {name: (get(name) or "").strip() for name in ("LINEAR_CLIENT_ID", "LINEAR_CLIENT_SECRET", "LINEAR_TEAM_KEYS")}
    missing = [name for name, value in values.items() if not value]
    if missing:
        logger.info("[hermesq] Linear source is off: %s not set", ", ".join(missing))
        return None
    raw = [part.strip() for part in values["LINEAR_TEAM_KEYS"].split(",") if part.strip()]
    keys = tuple(key.upper() for key in raw if TEAM_KEY.fullmatch(key))
    if len(keys) != len(raw):
        logger.warning("[hermesq] LINEAR_TEAM_KEYS: ignored %d entries that are not team keys", len(raw) - len(keys))
    if not keys:
        logger.info("[hermesq] Linear source is off: LINEAR_TEAM_KEYS has no valid team key")
        return None
    return LinearSource(keys, values["LINEAR_CLIENT_ID"], values["LINEAR_CLIENT_SECRET"], handles)


def from_config(get: Callable[[str], Optional[str]], handles: tuple, raw: dict) -> Optional[LinearSource]:
    """The router's entry point: the teams of ``linear.teams`` in the validated ``hermesq.yaml`` win over
    ``LINEAR_TEAM_KEYS``; the app credentials always come from the environment."""
    teams = ((raw or {}).get("linear") or {}).get("teams")
    if not teams:
        return from_env(get, handles)
    listed = ",".join(str(team) for team in teams)
    return from_env(lambda name: listed if name == "LINEAR_TEAM_KEYS" else get(name), handles)
