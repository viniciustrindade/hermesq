"""Read-only GitHub tokens minted from a GitHub App, so the router never depends on a token somebody pasted.

With ``github.app`` in ``hermesq.yaml`` the plugin holds the App's id and private key (two variables Hermes keeps out
of the agents' tools, see ``plugin.yaml``) and makes its own tokens:

1. a 10-minute RS256 JWT as the App (:func:`apps.github_app_jwt`, PyJWT);
2. ``GET /repos/{owner}/{repo}/installation`` finds the installation of an owner (one token per owner);
3. ``POST /app/installations/{id}/access_tokens`` asks for a token narrowed to :data:`PERMISSIONS` (all ``read``) and to
   the repositories of ``github.repos`` that belong to that owner, whatever the installation itself can do. GitHub
   answers 422 to a permission the installation does not hold, so the request carries only the ones it does (the
   lookup lists them); without ``pull_requests`` or ``metadata`` there is nothing to read and the mint fails.

A token is reused until it has less than :data:`RENEW_BEFORE` left; :meth:`AppTokens.invalidate` drops everything (the
source calls it on a 401, once per poll). Nothing here logs or raises a token, a JWT or the key: errors carry a status
or the *name* of a failure. Standard library plus PyJWT, which ships with Hermes; without it the source stays off.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from typing import Callable, Mapping, Optional

from . import apps

logger = logging.getLogger(__name__)

# The only names `github.app` accepts: Hermes keeps both out of the agents' tools (`password: true` in plugin.yaml).
APP_ID_ENV = "HERMESQ_GITHUB_APP_ID"
APP_KEY_ENV = "HERMESQ_GITHUB_APP_PEM_B64"
# What the source reads, and nothing more: the token is narrowed to this even if the installation can do more.
PERMISSIONS = {"metadata": "read", "pull_requests": "read", "issues": "read", "checks": "read", "statuses": "read"}
REQUIRED = ("metadata", "pull_requests")  # without these the source reads nothing
RENEW_BEFORE = timedelta(minutes=10)
API = apps.GITHUB_API


class AppTokenError(Exception):
    """A token could not be minted; retrying later may fix it. The message never carries a credential."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib resends ``Authorization`` to the redirect target; a 3xx is an error here instead."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _get(url: str, headers: Mapping[str, str]):
    return apps.http_get(url, headers, opener=_OPENER.open)


def _post(url: str, headers: Mapping[str, str], data: str):
    return apps.http_post(url, headers, data, opener=_OPENER.open)


def _expiry(value) -> datetime:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except (AttributeError, ValueError):
        raise AppTokenError("GitHub's answer has no usable expiry") from None


class AppTokens:
    """Installation tokens per owner, for the repositories ``repos`` (``owner/name``)."""

    def __init__(self, app_id: int, pem: str, repos, *, get: apps.Get = _get, post: apps.Post = _post,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC), sign: Optional[Callable] = None):
        self._app_id, self._pem = app_id, pem
        self._get, self._post, self._clock = get, post, clock
        self._sign = sign or apps.github_app_jwt
        self._names: dict = {}  # owner -> names of its repositories
        for repo in repos:
            owner, name = repo.split("/", 1)
            self._names.setdefault(owner, []).append(name)
        self._installations: dict = {}  # owner -> (installation id, permissions to ask for)
        self._tokens: dict = {}  # owner -> (token, expires_at)

    def token(self, owner: str) -> str:
        cached = self._tokens.get(owner)
        if cached and cached[1] - self._clock() > RENEW_BEFORE:
            return cached[0]
        return self._mint(owner)

    def invalidate(self) -> None:
        """Forget every token and installation id: the next :meth:`token` starts from the JWT."""
        self._tokens.clear()
        self._installations.clear()

    def _call(self, send: Callable, *args):
        try:
            return send(*args)
        except (OSError, ValueError):
            raise AppTokenError("GitHub could not be reached") from None

    def _mint(self, owner: str) -> str:
        names = self._names.get(owner)
        if not names:
            raise AppTokenError(f"no repository of {owner} is configured")
        try:
            jwt = self._sign(self._app_id, self._pem)
        except Exception as err:  # the message may quote the key: say only the kind of failure
            raise AppTokenError(f"the app key could not sign a request ({type(err).__name__})") from None
        headers = {"Authorization": f"Bearer {jwt}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "hermesq-github-source"}
        found = self._installations.get(owner)
        if found is None:
            url = f"{API}/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(names[0], safe='')}/installation"
            status, answer = self._call(self._get, url, headers)
            installation = answer.get("id")
            if status != 200:
                raise AppTokenError(f"finding the installation for {owner} answered HTTP {status}")
            if not isinstance(installation, int) or isinstance(installation, bool) or installation <= 0:
                raise AppTokenError(f"GitHub named no installation for {owner}")
            held = answer.get("permissions") if isinstance(answer.get("permissions"), dict) else {}
            wanted = {name: level for name, level in PERMISSIONS.items() if name in held}
            if any(name not in wanted for name in REQUIRED):
                raise AppTokenError(f"the installation for {owner} lacks the {' and '.join(REQUIRED)} permissions")
            if len(wanted) < len(PERMISSIONS):
                logger.warning("[hermesq] github: the installation for %s does not hold %s; the token is asked without it",
                               owner, ", ".join(name for name in PERMISSIONS if name not in wanted))
            found = self._installations[owner] = (installation, wanted)
        installation, wanted = found
        body = json.dumps({"permissions": wanted, "repositories": names})
        status, answer = self._call(self._post, f"{API}/app/installations/{installation}/access_tokens",
                                    {**headers, "Content-Type": "application/json"}, body)
        if status != 201:
            self._installations.pop(owner, None)  # maybe the installation changed: look it up again next time
            raise AppTokenError(f"minting a token for {owner} answered HTTP {status}")
        token = answer.get("token")
        if not isinstance(token, str) or not token:
            raise AppTokenError(f"GitHub sent no token for {owner}")
        expires = _expiry(answer.get("expires_at"))
        self._tokens[owner] = (token, expires)
        logger.debug("[hermesq] github: minted a read-only token for %s, valid until %s", owner, expires.isoformat())
        return token


def build(read_env: Callable[[str], Optional[str]], id_name: str, key_name: str, repos, sign: Optional[Callable] = None,
          **options) -> Optional[AppTokens]:
    """:class:`AppTokens` from the two variables, or None with ONE log line naming the problem (never a value).

    The key is used once to sign, so a key that cannot sign (or a Hermes without PyJWT) turns the source off at start
    instead of failing on every poll."""
    def off(reason: str, *args) -> None:
        logger.warning("[hermesq] GitHub source is off: " + reason, *args)

    app_id, key = (read_env(id_name) or "").strip(), "".join((read_env(key_name) or "").split())
    for name, value in ((id_name, app_id), (key_name, key)):
        if not value:
            return off("%s is not set", name)
    if not app_id.isdigit() or int(app_id) == 0:
        return off("%s must be the numeric id of the App", id_name)
    try:
        pem = base64.b64decode(key, validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        return off("%s is not base64", key_name)
    if "PRIVATE KEY-----" not in pem:
        return off("%s does not hold a base64 PEM private key", key_name)
    sign = sign or apps.github_app_jwt
    try:
        sign(int(app_id), pem)
    except apps.AppError:
        return off("PyJWT is not available, so the App cannot sign requests")
    except Exception as err:  # the message may quote the key: say only the kind of failure
        return off("the key in %s cannot sign a request (%s)", key_name, type(err).__name__)
    return AppTokens(int(app_id), pem, repos, sign=sign, **options)
