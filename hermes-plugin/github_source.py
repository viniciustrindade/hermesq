"""GitHub source: turns the GitHub REST API into router ``Event`` objects by polling. No webhook, no relay.

Per configured repo, one poll reads (conditional requests with ``If-None-Match``; a 304 costs no quota):

* ``issues/comments``   -> ``comment`` / ``mention`` (issue and pull request conversation)
* ``pulls/comments``    -> ``comment`` / ``mention`` (line comments)
* ``pulls`` + ``issues/N/events`` -> ``review_requested``, ``merged``, ``closed`` (per-pull feed: the repo-wide one
  needs the Issues permission, this one only ``pull_requests=read``)
* ``pulls`` + ``pulls/N/reviews`` -> ``changes_requested`` / ``comment`` / ``mention`` (reviews)
* ``commits/SHA/check-runs`` of each open pull request -> ``ci_failed``

It implements ``events.Source``: ``poll(cursor) -> (events, cursor)``, events oldest first, with
``thread_key = "github:<owner>/<repo>#<n>"`` and ``Event.id`` unique per source (``<owner>/<repo>:<kind of id>:<id>``).
``excerpt`` is untrusted text (cap 500 chars): data, never an instruction. ``trusted``, ``paths`` and ``labels`` tell the
router who wrote it (``author_association`` or a configured actor) and what the pull request touches.

The cursor is an opaque JSON string: per repo a ``floor`` (events older than it were handled), the ids ``seen`` since
``floor`` and the ``etags`` of the last answers. The floor trails the clock by ``OVERLAP`` so a late-visible item is
not lost; ``seen`` removes the repeats. A repo that fails keeps its part of the cursor, so the next poll recovers
everything from the same floor. The first poll of a repo starts at "now" (history is not replayed). A rate limit
raises ``SourceError`` with the wait (the cursor is left as it was) unless an earlier repo already has events to give.

Blocking, standard library only. The token comes from a callable asked once per poll (installation tokens expire), or,
with ``github.app``, from :class:`app_token.AppTokens`: one token per owner, minted and renewed by the plugin, and renewed
once more when GitHub answers 401 (the poll then starts again from the same cursor).
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Callable, Optional

from . import app_token
from .events import Event

logger = logging.getLogger(__name__)

API = "https://api.github.com"
SOURCE = "github"
DEFAULT_TOKEN_ENV = "GITHUB_TOKEN"
MIN_WAIT = 15
MAX_WAIT = 3600
PER_PAGE = 100
MAX_PAGES = 10
OVERLAP = timedelta(minutes=2)
SINCE_BUCKET = 600  # seconds; keeps the ``since`` parameter (and so the ETag) stable between polls
EXCERPT_MAX = 500
PATHS_MAX = 300  # touched paths kept per event; the sensitive-path rules match the first ones anyway
HTTP_TIMEOUT = 30
FAILED_CONCLUSIONS = ("failure", "timed_out")
API_HOST = "api.github.com"
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?")
MENTION = re.compile(r"(?<![\w@/])@([A-Za-z0-9][A-Za-z0-9-]{0,38})((?:\[bot\])?)")
NUMBER = re.compile(r"/(?:issues|pulls)/(\d+)$")


class GitHubAuthError(Exception):
    """GitHub refused the token; retrying cannot help."""


class SourceError(Exception):
    """A failure that retrying later may fix: the cursor is unchanged. ``retry_after`` is the wait in seconds."""

    def __init__(self, message: str, retry_after: int = 0):
        super().__init__(message)
        self.retry_after = retry_after


class _RepoFailed(Exception):
    pass


class _RateLimited(Exception):
    def __init__(self, wait: int):
        super().__init__("rate limited")
        self.wait = wait


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict
    body: bytes

    def header(self, name: str) -> Optional[str]:
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return None


@dataclass(frozen=True)
class GitHubSourceConfig:
    repos: tuple
    trusted_actors: tuple = ()

    @classmethod
    def from_mapping(cls, raw: dict) -> "GitHubSourceConfig":
        """Reads the ``github:`` section of ``hermesq.yaml``: ``repos`` (``owner/name``) and ``trusted_actors``
        (logins, e.g. your own bot apps, whose ``author_association`` is ``NONE``). The cadence is the router's."""
        repos = []
        for item in raw.get("repos") or []:
            valid = isinstance(item, str) and REPO_NAME.fullmatch(item) and ".." not in item and not item.startswith(".")
            if valid and item not in repos:
                repos.append(item)
            elif not valid:
                logger.warning("[hermesq] github: ignored repo entry that is not owner/name")
        actors = []
        for item in raw.get("trusted_actors") or []:
            if isinstance(item, str) and LOGIN.fullmatch(item):
                actors.append(item.lower())
            else:
                logger.warning("[hermesq] github: ignored trusted_actors entry that is not a login")
        return cls(tuple(repos), tuple(dict.fromkeys(actors)))


def extract_mentions(text: str) -> tuple:
    """Lower-cased ``@login`` mentions in order of first appearance, without repeats."""
    found = []
    for login, bot in MENTION.findall(text or ""):
        name = (login + bot).lower()
        if name not in found:
            found.append(name)
    return tuple(found)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib resends ``Authorization`` to the redirect target; a 3xx is an error here instead."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _is_api_url(url: str) -> bool:
    """Only ``https://api.github.com/...`` may receive the token (no userinfo, no other port)."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.hostname == API_HOST and port is None
            and parts.username is None and parts.password is None)


def default_fetch(url: str, headers: dict) -> HttpResponse:
    request = urllib.request.Request(url, headers=headers)
    try:
        with _OPENER.open(request, timeout=HTTP_TIMEOUT) as reply:
            return HttpResponse(reply.status, dict(reply.headers), reply.read())
    except urllib.error.HTTPError as error:  # urllib raises for 304 and 4xx/5xx alike
        with error:
            return HttpResponse(error.code, dict(error.headers), error.read())
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise _RepoFailed(f"network error: {type(error).__name__}") from None


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _login(user: Optional[dict]) -> str:
    return (user or {}).get("login") or "ghost"


def _number(url: str) -> Optional[int]:
    match = NUMBER.search(url or "")
    return int(match.group(1)) if match else None


def _thread_number(event: Event) -> int:
    return int(event.thread_key.rsplit("#", 1)[1])


class _Api:
    """One poll's view of the API: token, conditional GETs, pagination and the quota seen so far."""

    def __init__(self, token: str, fetch: Callable[[str, dict], HttpResponse], now: datetime):
        self.token, self.fetch, self.now = token, fetch, now

    def _wait(self, reply: HttpResponse) -> Optional[int]:
        """Seconds to wait when this reply is a rate limit, else None."""
        retry_after = reply.header("Retry-After")
        if retry_after and retry_after.isdigit():
            return min(int(retry_after), MAX_WAIT)
        if reply.status in (403, 429) and reply.header("X-RateLimit-Remaining") == "0":
            try:
                return max(1, min(int(reply.header("X-RateLimit-Reset") or "") - int(self.now.timestamp()), MAX_WAIT))
            except ValueError:
                return MIN_WAIT
        return None

    def pages(self, url: str, etags: dict, staged: dict, key: Optional[str] = None, stop: Optional[Callable] = None):
        """Items of every page (up to MAX_PAGES). Returns ``(items, more)`` or ``(None, False)`` on 304.
        ``stop(last_item)`` ends the walk early on feeds sorted newest first (``stop`` set). Without it the feed is
        oldest first: new items land on the last page, so page 1's ETag proves nothing and is kept only when the
        whole answer is one page."""
        items, next_url, first = [], url, True
        for _ in range(MAX_PAGES):
            headers = {
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "hermesq-github-source",
            }
            if first and url in etags:
                headers["If-None-Match"] = etags[url]
            reply = self.fetch(next_url, headers)
            if reply.status == 304:
                return None, False
            if reply.status == 401:
                raise GitHubAuthError("GitHub refused the token (HTTP 401)")
            wait = self._wait(reply)
            if wait is not None:
                raise _RateLimited(wait)
            if reply.status != 200:
                raise _RepoFailed(f"HTTP {reply.status}")
            try:
                page = json.loads(reply.body)
                page = page[key] if key else page
                if not isinstance(page, list):
                    raise TypeError
            except (ValueError, KeyError, TypeError):
                raise _RepoFailed("unexpected response body") from None
            link = re.search(r'<([^>]+)>;\s*rel="next"', reply.header("Link") or "")
            if first and reply.header("ETag") and (stop or not link):
                staged[url] = reply.header("ETag")
            elif first:
                staged.pop(url, None)
            first = False
            items += page
            if not link or (stop and page and stop(page[-1])):
                return items, False
            next_url = link.group(1)
            if not _is_api_url(next_url):
                raise _RepoFailed("Link header points outside the GitHub API")
        logger.warning("[hermesq] github: stopped after %d pages of %s", MAX_PAGES, url.split("?")[0])
        return items, True


class GitHubSource:
    name = "github"

    def __init__(self, config: GitHubSourceConfig, token: Optional[Callable[[], str]] = None,
                 fetch: Callable[[str, dict], HttpResponse] = default_fetch,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 app: Optional[app_token.AppTokens] = None):
        if token is None and app is None:
            raise ValueError("a GitHub source needs a token callable or an app")
        self.config, self.token, self.fetch, self.clock, self.app = config, token, fetch, clock, app
        self.trusted_actors = frozenset(config.trusted_actors)

    def _trusted(self, association: Optional[str], login: str) -> bool:
        """Write-level standing: ``author_association`` OWNER/MEMBER/COLLABORATOR, or a configured actor. Apps (the
        your own bots included) report ``NONE``, so they are listed in ``trusted_actors``. Missing means not trusted."""
        return association in TRUSTED_ASSOCIATIONS or login.lower() in self.trusted_actors

    @staticmethod
    def _pull_context(api: "_Api", base: str, pull: dict) -> tuple:
        """``(paths, labels)`` of a pull request. Files are not read with an ETag: a 304 would carry no list."""
        paths: dict = {}
        rows, _ = api.pages(f"{base}/pulls/{pull['number']}/files?per_page={PER_PAGE}", {}, {})
        for row in rows or []:
            for name in (row.get("filename"), row.get("previous_filename")):
                if isinstance(name, str) and name:
                    paths[name] = None
        labels = [label.get("name") for label in pull.get("labels") or [] if isinstance(label, dict)]
        return tuple(paths)[:PATHS_MAX], tuple(name for name in labels if isinstance(name, str))

    def poll(self, cursor: Optional[str]) -> tuple:
        try:
            return self._poll(cursor)
        except GitHubAuthError:
            if self.app is None:
                raise
            self.app.invalidate()  # the token was revoked or died early: mint again, once; a second 401 is real
            return self._poll(cursor)

    def _poll(self, cursor: Optional[str]) -> tuple:
        now = self.clock()
        token = (self.token() or "").strip() if self.token else None
        if token == "":
            raise GitHubAuthError("no GitHub token available")
        apis: dict = {}  # owner -> _Api, built when the owner's first repo is polled
        saved = self._read(cursor)
        repos = dict(saved)
        found: list = []  # (timestamp, Event)
        limited: Optional[_RateLimited] = None
        for repo in self.config.repos:
            try:
                owner = repo.split("/", 1)[0]
                if owner not in apis:
                    apis[owner] = _Api(token or self.app.token(owner), self.fetch, now)
                rows, repos[repo] = self._poll_repo(apis[owner], repo, saved.get(repo), now)
                found += rows
            except (_RepoFailed, app_token.AppTokenError) as error:
                logger.warning("[hermesq] github: %s failed (%s); will retry from the same cursor", repo, error)
            except _RateLimited as error:
                limited = error
                break
        if limited:
            logger.warning("[hermesq] github: rate limited, wait %ds", limited.wait)
            if not found:
                raise SourceError("GitHub rate limit", retry_after=limited.wait)
        found.sort(key=lambda row: row[0])
        return [event for _, event in found], json.dumps({"repos": repos})

    @staticmethod
    def _read(cursor: Optional[str]) -> dict:
        if cursor is None:
            return {}
        try:
            repos = json.loads(cursor)["repos"]
            for state in repos.values():  # reject a shape this module did not write
                _parse(state["floor"]), dict(state["seen"]), dict(state["etags"])
            return repos
        except (ValueError, KeyError, TypeError, AttributeError):
            logger.warning("[hermesq] github: cursor is unreadable; starting from now")
            return {}

    def _poll_repo(self, api: _Api, repo: str, saved: Optional[dict], now: datetime):
        floor = _parse(saved["floor"]) if saved else now
        seen = dict(saved["seen"]) if saved else {}
        etags = dict(saved["etags"]) if saved else {}
        staged = dict(etags)
        base = f"{API}/repos/{repo}"
        behind = bool(saved and saved.get("behind"))  # a page cap left items: ask from the exact floor to make progress
        since = _iso(floor if behind else datetime.fromtimestamp(int(floor.timestamp()) // SINCE_BUCKET * SINCE_BUCKET, UTC))
        found: list = []  # (timestamp, Event)
        keys: set = set()
        cap: list = []  # newest item read when a page cap left more behind: the new floor must not pass it

        def add(stamp: str, event: Event) -> None:
            moment = _parse(stamp)
            if moment >= floor and event.id not in seen and event.id not in keys:
                keys.add(event.id)
                found.append((moment, event))

        def event(key: str, thread: int, kind: str, actor: str, url: str, text: str, mentions=(), reviewers=(),
                  trusted=False) -> Event:
            return Event(SOURCE, f"{repo}:{key}", f"github:{repo}#{thread}", kind, actor, tuple(mentions),
                         tuple(reviewers), url, (text or "")[:EXCERPT_MAX], trusted=trusted)

        def fetch(path: str, **options):
            return api.pages(f"{base}/{path}", etags, staged, **options)

        def older(field: str) -> Callable:
            return lambda item: _parse(item[field]) < floor

        def comment_kind(text: str):
            mentions = extract_mentions(text)
            return ("mention" if mentions else "comment"), mentions

        for path, id_prefix in (("issues/comments", "ic"), ("pulls/comments", "rc")):
            rows, more = fetch(f"{path}?since={since}&sort=created&direction=asc&per_page={PER_PAGE}")
            for item in rows or []:
                number = _number(item.get("issue_url") or item.get("pull_request_url"))
                if number is None:
                    continue
                kind, mentions = comment_kind(item.get("body"))
                actor = _login(item.get("user"))
                add(item["created_at"],
                    event(f"{id_prefix}:{item['id']}", number, kind, actor, item.get("html_url", ""), item.get("body"),
                          mentions, trusted=self._trusted(item.get("author_association"), actor)))
            if more:
                cap.append(_parse(rows[-1]["created_at"]))

        recent, _ = fetch(f"pulls?state=all&sort=updated&direction=desc&per_page={PER_PAGE}", stop=older("updated_at"))
        pulls: dict = {}  # number -> pull, for paths, labels and the pull author's standing
        author_ok: dict = {}

        def track(pull: dict) -> None:
            pulls[pull["number"]] = pull
            author_ok[pull["number"]] = self._trusted(pull.get("author_association"), _login(pull.get("user")))

        for pull in recent or []:
            track(pull)
            if _parse(pull["updated_at"]) < floor:
                continue
            number, url = pull["number"], pull.get("html_url", "")
            feed, _ = fetch(f"issues/{number}/events?per_page={PER_PAGE}")
            merged_at = {e.get("created_at") for e in feed or [] if e.get("event") == "merged"}
            for item in feed or []:
                name, key = item.get("event"), f"ev:{item['id']}"
                if name == "review_requested" and (item.get("requested_reviewer") or {}).get("login"):
                    actor = _login(item.get("review_requester") or item.get("actor"))
                    reviewer = item["requested_reviewer"]["login"]
                    # asking for a review takes write access, so the requester is trusted; the title is not
                    add(item["created_at"],
                        event(key, number, name, actor, url, pull.get("title", ""), reviewers=(reviewer,), trusted=True))
                elif name == "merged" or (name == "closed" and item.get("created_at") not in merged_at):
                    actor = _login(item.get("actor"))
                    # merging takes write access; closing does not when the author closes their own pull
                    own = actor.lower() == _login(pull.get("user")).lower()
                    add(item["created_at"],
                        event(key, number, name, actor, url, pull.get("title", ""), trusted=author_ok[number] or not own))
            reviews, _ = fetch(f"pulls/{pull['number']}/reviews?per_page={PER_PAGE}")
            for item in reviews or []:
                if not item.get("submitted_at"):
                    continue
                review_state, body = item.get("state"), item.get("body") or ""
                if review_state == "CHANGES_REQUESTED":
                    kind, mentions, text = "changes_requested", extract_mentions(body), body or "changes requested"
                elif review_state == "APPROVED" or (review_state == "COMMENTED" and body.strip()):
                    kind, mentions = comment_kind(body)
                    text = body or "approved"
                else:
                    continue
                actor = _login(item.get("user"))
                add(item["submitted_at"],
                    event(f"rv:{item['id']}", pull["number"], kind, actor, item.get("html_url", ""), text, mentions,
                          trusted=self._trusted(item.get("author_association"), actor)))

        opened, _ = fetch(f"pulls?state=open&per_page={PER_PAGE}")
        for pull in opened or []:
            track(pull)
            runs, _ = fetch(f"commits/{pull['head']['sha']}/check-runs?per_page={PER_PAGE}&filter=latest", key="check_runs")
            for run in runs or []:
                if run.get("conclusion") in FAILED_CONCLUSIONS and run.get("completed_at"):
                    text = f"{run.get('name', 'check')}: {(run.get('output') or {}).get('title') or run['conclusion']}"
                    actor = (run.get("app") or {}).get("slug") or "checks"
                    # the check output can carry text from the pull's head, so it is as trusted as its author
                    add(run["completed_at"],
                        event(f"cr:{run['id']}", pull["number"], "ci_failed", actor, run.get("html_url", ""), text,
                              trusted=author_ok[pull["number"]]))

        # paths and labels of the pulls that have news (an error here fails the repo: the next poll retries it whole)
        wanted = {_thread_number(ev) for _, ev in found}
        if wanted - pulls.keys():  # a 304 on the pull lists leaves no copy of the pull behind: read them again, no ETag
            again, _ = api.pages(f"{base}/pulls?state=all&sort=updated&direction=desc&per_page={PER_PAGE}", {}, {},
                                 stop=older("updated_at"))
            for pull in again or []:
                track(pull)
        context = {n: self._pull_context(api, base, pulls[n]) for n in sorted(wanted & pulls.keys())}
        found = [(moment, replace(ev, paths=context[n][0], labels=context[n][1]) if n in context else ev)
                 for moment, ev in found for n in [_thread_number(ev)]]

        new_floor = max(floor, min([now - OVERLAP, *cap]))
        kept = {k: v for k, v in seen.items() if _parse(v) >= new_floor}
        kept.update({ev.id: _iso(moment) for moment, ev in found if moment >= new_floor})
        state = {"floor": _iso(new_floor), "seen": kept, "etags": staged, "behind": bool(cap)}
        return found, state


ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def from_env(get: Callable[[str], Optional[str]], raw: dict) -> Optional[GitHubSource]:
    """The GitHub source, or None (one log line) when no repo is configured or the token variable is empty.

    ``raw`` is the ``github:`` section (``repos``, ``token_env``, ``app``, ``trusted_actors``). The variable is read
    again at every poll, so a host that rotates an installation token needs no restart. Use a read-only token (see the
    docs). With ``app`` the two App variables are used instead and the plugin mints the tokens itself.
    """
    raw = raw or {}
    config = GitHubSourceConfig.from_mapping(raw)
    if raw.get("app") is not None:  # names are fixed (config.py refuses others); a hand-built mapping gets the same
        if not config.repos:
            logger.info("[hermesq] GitHub source is off: github.repos has no valid owner/name")
            return None
        app = app_token.build(get, app_token.APP_ID_ENV, app_token.APP_KEY_ENV, config.repos)
        return GitHubSource(config, app=app) if app else None
    name = raw.get("token_env")
    name = name if isinstance(name, str) and ENV_NAME.fullmatch(name) else DEFAULT_TOKEN_ENV
    if not config.repos:
        logger.info("[hermesq] GitHub source is off: github.repos has no valid owner/name")
        return None
    if not (get(name) or "").strip():
        logger.info("[hermesq] GitHub source is off: %s is not set", name)
        return None
    return GitHubSource(config, lambda: get(name) or "")


def from_config(get: Callable[[str], Optional[str]], handles: tuple, raw: dict) -> Optional[GitHubSource]:
    """The router's entry point: the source from the ``github:`` section of the validated ``hermesq.yaml``."""
    return from_env(get, (raw or {}).get("github") or {})
