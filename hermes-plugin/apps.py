"""The service apps the init wizard sets up: one per service, as few clicks as the service allows.

* GitHub: two Apps by manifest, an *author* (writes code and pull requests) and a *reviewer* (reads
  code, reviews), so whoever opens a pull request cannot approve it. :class:`ManifestFlow` is a page on
  the loopback interface that posts the manifest to GitHub, receives the one-time code, exchanges it and
  stores the App id and key through the credential port. The webhook secret and the client secret of the
  conversion are dropped: the apps have no webhook and the plugin polls the API.
* Slack: one app by manifest URL (Socket Mode, minimal bot scopes), tokens pasted by the owner.
* Linear: the API cannot create an app, so the wizard shows what to paste and checks the OAuth app.

Standard library only; the network sits behind injected functions so tests never leave the machine.
"""

from __future__ import annotations

import hmac
import html
import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Mapping, Optional, Sequence, Tuple

from .credentials import CredentialError, Console, b64

LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
GITHUB_KINDS = ("author", "reviewer")
# Least privilege per role: no workflows, actions, administration, secrets or members, and no webhook.
_AUTHOR = {"contents": "write", "pull_requests": "write", "issues": "write", "checks": "read",
           "statuses": "read", "metadata": "read"}
_REVIEWER = {"contents": "read", "pull_requests": "write", "issues": "read", "checks": "read",
             "statuses": "read", "metadata": "read"}
_PERMISSIONS = {"author": _AUTHOR, "reviewer": _REVIEWER}
_DESCRIPTIONS = {
    "author": "Opens branches and pull requests for the agent team (hermesQ). Cannot approve its own work.",
    "reviewer": "Reads code and reviews pull requests for the agent team (hermesQ). Cannot push code.",
}
SLACK_BOT_SCOPES = ("app_mentions:read", "chat:write", "im:history", "im:read", "im:write")
GITHUB_API = "https://api.github.com"
LINEAR_APP_URL = "https://linear.app/settings/api/applications/new"
LINEAR_TOKEN_URL = "https://api.linear.app/oauth/token"
SLACK_AUTH_TEST_URL = "https://slack.com/api/auth.test"

_OWNER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")
_PREFIX = re.compile(r"^[a-z0-9][a-z0-9-]{0,24}$")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_CODE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_INSTALLATION = re.compile(r"^[0-9]{1,12}$")

Post = Callable[[str, Mapping[str, str], str], Tuple[int, Mapping]]
Get = Callable[[str, Mapping[str, str]], Tuple[int, Mapping]]
Verify = Callable[[int, str, str], "Check"]  # (App id, PEM, installation id) -> was the installation accepted


class AppError(ValueError):
    """An app flow cannot continue; the message never carries a code or a credential."""


@dataclass(frozen=True)
class Check:
    ok: bool
    message: str


# -- GitHub ----------------------------------------------------------------------------------------


def check_app_prefix(prefix: str) -> str:
    if not isinstance(prefix, str) or not _PREFIX.match(prefix):
        raise AppError(f"app prefix {prefix!r} must be lowercase letters, digits or - (25 at most)")
    return prefix


def github_env_names(kind: str) -> Tuple[str, str, str]:
    """(App id, base64 private key, installation id): the variables a GitHub App is kept in."""
    if kind not in GITHUB_KINDS:
        raise AppError(f"unknown GitHub app kind {kind!r}")
    base = f"HERMESQ_GITHUB_{kind.upper()}"
    return f"{base}_APP_ID", f"{base}_APP_PEM_B64", f"{base}_INSTALLATION_ID"


def github_manifest(kind: str, *, name: str, owner: str, redirect_url: str, setup_url: str) -> dict:
    if kind not in GITHUB_KINDS:
        raise AppError(f"unknown GitHub app kind {kind!r}: use one of {', '.join(GITHUB_KINDS)}")
    return {
        "name": name,
        "url": f"https://github.com/{owner}",
        "description": _DESCRIPTIONS[kind],
        "hook_attributes": {"url": f"https://github.com/{owner}", "active": False},
        "redirect_url": redirect_url,
        "setup_url": setup_url,
        "setup_on_update": True,  # changing the repository selection brings the owner back to be checked again
        "public": False,
        "default_permissions": dict(_PERMISSIONS[kind]),
        "default_events": [],
    }


def github_create_url(owner: str, owner_type: str, state: str) -> str:
    if not _OWNER.match(owner or ""):
        raise AppError(f"GitHub owner {owner!r} is not a valid account name")
    quoted = urllib.parse.quote(state, safe="")
    if owner_type == "org":
        return f"https://github.com/organizations/{owner}/settings/apps/new?state={quoted}"
    if owner_type == "user":
        return f"https://github.com/settings/apps/new?state={quoted}"
    raise AppError(f"GitHub owner type {owner_type!r} must be org or user")


def github_convert(code: str, opener: Callable = urllib.request.urlopen) -> dict:
    """Exchange the one-time manifest code for the App (id, slug, key)."""
    request = urllib.request.Request(
        f"https://api.github.com/app-manifests/{urllib.parse.quote(code, safe='')}/conversions", data=b"", method="POST",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "hermesq-init"})
    try:
        with opener(request, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raise AppError(f"GitHub answered HTTP {err.code} to the code exchange") from None
    except (OSError, ValueError):
        raise AppError("the code exchange with GitHub failed") from None


def github_app_jwt(app_id: int, pem: str, now: Optional[float] = None) -> str:
    """A 10-minute RS256 JWT that authenticates as the App itself (not as an installation)."""
    try:
        import jwt  # type: ignore[import-not-found]  # PyJWT ships with Hermes, where the wizard runs
    except ImportError:
        raise AppError("PyJWT is not available, so the installation cannot be checked") from None
    issued = int(time.time() if now is None else now)
    return jwt.encode({"iat": issued - 60, "exp": issued + 540, "iss": str(app_id)}, pem, algorithm="RS256")


def verify_installation(app_id: int, pem: str, installation_id: str, get: Optional[Get] = None,
                        mint: Callable[[int, str], str] = github_app_jwt) -> "Check":
    """Trust an installation id only when GitHub says it belongs to this App and is limited to selected repositories.

    The id arrives in a redirect; ``GET /app/installations/{id}`` with the App's own JWT is the proof. An App
    installed on every repository of the owner can read and write far more than the team needs.
    """
    try:
        token = mint(app_id, pem)
    except Exception as err:  # the message may quote the key: say only the kind of failure
        return Check(False, f"could not sign a request with the app key ({type(err).__name__}); nothing was stored")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "hermesq-init"}
    try:
        status, answer = (get or http_get)(f"{GITHUB_API}/app/installations/{urllib.parse.quote(str(installation_id), safe='')}",
                                           headers)
    except (OSError, ValueError):
        return Check(False, "could not reach GitHub to check the installation")
    if status != 200:
        return Check(False, f"GitHub answered HTTP {status} when checking the installation")
    if not isinstance(answer, dict) or str(answer.get("id")) != str(installation_id):
        return Check(False, "GitHub's answer does not describe this installation")
    if answer.get("app_id") != app_id:
        return Check(False, "this installation belongs to another app")
    selection = answer.get("repository_selection")
    if selection == "all":
        return Check(False, "this installation covers all repositories. In the app's installation settings choose "
                            "'Only select repositories', pick the ones hermesQ should work in and save: GitHub brings you back here")
    if selection != "selected":
        return Check(False, "GitHub did not say which repositories the installation covers")
    return Check(True, "installation checked: this app, selected repositories only")


def _page(title: str, body: str) -> str:
    return ("<!doctype html><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width\">"
            f"<title>{html.escape(title)}</title><body style=\"font-family:sans-serif;max-width:40em;margin:2em auto;padding:0 1em\">"
            f"<h2>{html.escape(title)}</h2>{body}</body>")


class ManifestFlow:
    """A loopback page that creates the GitHub Apps and keeps their credentials in the store.

    Per app: ``/app/<kind>`` posts the manifest to GitHub with a one-time ``state``; GitHub redirects
    to ``/callback`` with a one-time ``code``, exchanged here; after the install GitHub redirects to
    ``/installed/<nonce>?installation_id=N``. The server only answers a ``Host`` that is itself, so a
    page on the web cannot drive it by DNS rebinding.
    """

    def __init__(self, kinds: Sequence[str], *, owner: str, owner_type: str, app_prefix: str, store, console: Console,
                 convert: Callable[[str], Mapping] = github_convert, verify: Optional[Verify] = None,
                 host: str = "127.0.0.1", port: int = 0):
        if host not in LOOPBACK_HOSTS:
            raise AppError("the app page only binds to the loopback interface (127.0.0.1); use `ssh -L` to reach it from another machine")
        for kind in kinds:
            github_env_names(kind)
        github_create_url(owner, owner_type, "x")  # validates owner and type
        self._kinds = tuple(kinds)
        self.owner, self.owner_type, self.prefix = owner, owner_type, check_app_prefix(app_prefix)
        self._store, self._console, self._convert = store, console, convert
        self._verify = verify if verify is not None else verify_installation
        self._pending: dict = {}  # kind -> (App id, PEM) until the installation is checked; then dropped
        self._lock = threading.Lock()
        self._state = {k: secrets.token_urlsafe(24) for k in self._kinds}
        self._nonce = {k: secrets.token_urlsafe(24) for k in self._kinds}
        self._status = {k: "pending" for k in self._kinds}
        self._slug: dict = {}
        self._done = threading.Event()
        flow = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "hermesq-init"

            def log_message(self, format, *args):  # the query string carries the one-time code: log nothing
                pass

            def do_GET(self):
                flow._handle(self)

        self._server = ThreadingHTTPServer((host, port), Handler)
        self.host, self.port = host, self._server.server_address[1]
        self.base_url = f"http://{host}:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
                                        name="hermesq-init-apps", daemon=True)
        self._thread.start()

    # -- public ------------------------------------------------------------------------------------

    def name(self, kind: str) -> str:
        return f"{self.prefix}-{kind}"

    def status(self) -> dict:
        with self._lock:
            return dict(self._status)

    def slugs(self) -> dict:
        """kind -> App slug of the apps created so far (the bot logs in as ``<slug>[bot]``)."""
        with self._lock:
            return dict(self._slug)

    def wait(self, timeout: float) -> bool:
        """True when every app is created and installed, False when ``timeout`` passed first."""
        return self._done.wait(timeout)

    def close(self) -> None:
        with self._lock:
            self._pending.clear()  # a key of an app that was never installed does not outlive the page
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    # -- request handling --------------------------------------------------------------------------

    def _reply(self, h: BaseHTTPRequestHandler, status: int, title: str, body: str) -> None:
        payload = _page(title, body).encode("utf-8")
        h.send_response(status)
        h.send_header("Content-Type", "text/html; charset=utf-8")
        h.send_header("Content-Length", str(len(payload)))
        h.send_header("Cache-Control", "no-store")
        h.send_header("Referrer-Policy", "no-referrer")
        h.send_header("X-Content-Type-Options", "nosniff")
        h.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action https://github.com")
        h.end_headers()
        h.wfile.write(payload)

    def _handle(self, h: BaseHTTPRequestHandler) -> None:
        if (h.headers.get("Host") or "") not in {f"{name}:{self.port}" for name in LOOPBACK_HOSTS}:
            return self._reply(h, 421, "Wrong host", "<p>Open this page on the machine running the wizard.</p>")
        url = urllib.parse.urlsplit(h.path)
        query = urllib.parse.parse_qs(url.query, keep_blank_values=True)
        parts = [p for p in url.path.split("/") if p]
        if not parts:
            links = "".join(f'<li><a href="/app/{k}">Create the {k} app</a></li>' for k in self._kinds)
            return self._reply(h, 200, "hermesQ: GitHub apps", f"<ul>{links}</ul>")
        if len(parts) == 2 and parts[0] == "app" and parts[1] in self._kinds:
            return self._app_page(h, parts[1])
        if parts == ["callback"]:
            return self._callback(h, query)
        if len(parts) == 2 and parts[0] == "installed":
            return self._installed(h, parts[1], query)
        self._reply(h, 404, "Not found", "<p>Nothing here.</p>")

    def _app_page(self, h: BaseHTTPRequestHandler, kind: str) -> None:
        with self._lock:
            state = self._state[kind] = secrets.token_urlsafe(24)  # a fresh one-time state per page load
            nonce = self._nonce[kind]
        manifest = github_manifest(kind, name=self.name(kind), owner=self.owner, redirect_url=f"{self.base_url}/callback",
                                   setup_url=f"{self.base_url}/installed/{nonce}")
        action = html.escape(github_create_url(self.owner, self.owner_type, state), quote=True)
        perms = ", ".join(f"{k}: {v}" for k, v in manifest["default_permissions"].items())
        body = (f"<p>Creates the GitHub App <b>{html.escape(manifest['name'])}</b> ({html.escape(manifest['description'])}).</p>"
                f"<p>Permissions: {html.escape(perms)}. No webhook, private.</p>"
                f'<form method="post" action="{action}"><input type="hidden" name="manifest" '
                f'value="{html.escape(json.dumps(manifest), quote=True)}"><button style="font-size:1.1em;padding:.5em 1em">'
                f"Create {html.escape(manifest['name'])}</button></form>")
        self._reply(h, 200, f"GitHub App {manifest['name']}", body)

    def _callback(self, h: BaseHTTPRequestHandler, query: Mapping) -> None:
        code, state = (query.get("code") or [""])[0], (query.get("state") or [""])[0]
        with self._lock:
            kind = next((k for k, s in self._state.items() if hmac.compare_digest(s, state)), None) if state else None
            if kind is not None:
                self._state[kind] = secrets.token_urlsafe(24)  # single use
        if kind is None or not _CODE.match(code):
            return self._reply(h, 400, "Invalid request", "<p>The link is not valid or was already used. Start again from the app page.</p>")
        id_name, pem_name, _ = github_env_names(kind)
        try:
            data = self._convert(code)
            app_id, pem, slug = data.get("id"), data.get("pem"), data.get("slug")
            if (not isinstance(app_id, int) or isinstance(app_id, bool) or app_id <= 0 or not isinstance(pem, str)
                    or not pem.strip() or not isinstance(slug, str) or not _SLUG.match(slug)):
                raise AppError("unexpected answer")
        except Exception as err:  # the message may quote the code: say only what kind of failure
            self._console.error(f"GitHub app {kind}: the code exchange failed ({type(err).__name__})")
            return self._reply(h, 502, "GitHub did not accept the code", "<p>Nothing was stored. Open the app page again and retry.</p>")
        self._console.register(pem)
        try:
            self._store.put(pem_name, b64(pem))
            self._store.put(id_name, str(app_id))
        except CredentialError:
            self._console.error(f"GitHub app {kind}: the credential store refused the key")
            return self._reply(h, 500, "Could not store the credentials", "<p>The App exists on GitHub; delete it there and retry.</p>")
        with self._lock:
            self._status[kind] = "created"
            self._slug[kind] = slug
            self._pending[kind] = (app_id, pem)
        self._console.say(f"GitHub app {kind} created: {slug}")
        install = f"https://github.com/apps/{slug}/installations/new"
        self._reply(h, 200, f"{slug} created", (
            f'<p>Created. Now <a href="{html.escape(install, quote=True)}">install it</a> and pick <b>only</b> the repositories '
            "hermesQ should work in; GitHub sends you back here when it is done.</p>"))

    def _installed(self, h: BaseHTTPRequestHandler, nonce: str, query: Mapping) -> None:
        with self._lock:
            kind = next((k for k, n in self._nonce.items() if hmac.compare_digest(n, nonce)), None)
            current = self._status.get(kind) if kind else None
        raw = (query.get("installation_id") or [""])[0]
        if kind is None:
            return self._reply(h, 400, "Invalid request", "<p>Unknown link.</p>")
        if current != "created":
            return self._reply(h, 409, "Not now", "<p>This app is not waiting for an installation.</p>")
        if not _INSTALLATION.match(raw):
            return self._reply(h, 400, "Invalid request", "<p>Missing or invalid installation id.</p>")
        with self._lock:
            app_id, pem = self._pending[kind]
        try:
            verdict = self._verify(app_id, pem, raw)
        except Exception as err:  # the message may quote a token or the key: say only the kind of failure
            verdict = Check(False, f"the installation could not be checked ({type(err).__name__})")
        if not verdict.ok:
            self._console.error(f"GitHub app {kind}: installation not accepted: {verdict.message}")
            return self._reply(h, 400, "Installation not accepted", (
                f"<p>{html.escape(verdict.message)}</p><p>Nothing was stored. Fix it and come back through the install link.</p>"))
        try:
            self._store.put(github_env_names(kind)[2], raw)
        except CredentialError:
            self._console.error(f"GitHub app {kind}: the credential store refused the installation id")
            return self._reply(h, 500, "Could not store the installation", "<p>Retry the installation.</p>")
        with self._lock:
            self._pending.pop(kind, None)  # the key is not needed in memory any more
            self._status[kind] = "installed"
            finished = all(s == "installed" for s in self._status.values())
        self._console.say(f"GitHub app {kind} installed")
        if finished:
            self._done.set()
        self._reply(h, 200, "Installed", "<p>Done. You can close this tab.</p>")


# -- Slack -----------------------------------------------------------------------------------------


def slack_manifest(name: str) -> dict:
    return {
        "display_information": {"name": name, "description": "Talks to the owner for the hermesQ agent team."},
        "features": {
            "app_home": {"home_tab_enabled": False, "messages_tab_enabled": True, "messages_tab_read_only_enabled": False},
            "bot_user": {"display_name": name, "always_online": False},
        },
        "oauth_config": {"scopes": {"bot": list(SLACK_BOT_SCOPES)}},
        "settings": {
            "event_subscriptions": {"bot_events": ["app_mention", "message.im"]},
            "org_deploy_enabled": False,
            "socket_mode_enabled": True,
            "token_rotation_enabled": False,
        },
    }


def slack_create_url(manifest: Mapping) -> str:
    return "https://api.slack.com/apps?new_app=1&manifest_json=" + urllib.parse.quote(
        json.dumps(manifest, separators=(",", ":")), safe="")


def looks_like_slack_bot_token(value: str) -> bool:
    return bool(re.fullmatch(r"xoxb-[A-Za-z0-9-]{10,}", value or ""))


def looks_like_slack_app_token(value: str) -> bool:
    return bool(re.fullmatch(r"xapp-[A-Za-z0-9-]{10,}", value or ""))


def looks_like_slack_user_id(value: str) -> bool:
    return bool(re.fullmatch(r"[UW][A-Z0-9]{2,20}", value or ""))


def _reason(answer: Mapping, key: str = "error") -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "", str(answer.get(key) or "unknown"))[:60] or "unknown"


def check_slack(token: str, post: Post) -> Check:
    """``auth.test`` with the bot token; reports the workspace, never the token."""
    try:
        _, answer = post(SLACK_AUTH_TEST_URL, {"Authorization": f"Bearer {token}",
                                               "Content-Type": "application/x-www-form-urlencoded"}, "")
    except (OSError, ValueError):
        return Check(False, "could not reach Slack to check the token")
    if answer.get("ok") is True:
        team = re.sub(r"[^\w .-]", "", str(answer.get("team") or "your workspace"))[:60]
        return Check(True, f"Slack accepted the bot token (workspace {team})")
    return Check(False, f"Slack refused the bot token: {_reason(answer)}")


# -- Linear ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LinearGuide:
    url: str
    fields: tuple


def linear_guide(name: str) -> LinearGuide:
    return LinearGuide(LINEAR_APP_URL, (
        ("Application name", name),
        ("Developer name", name),
        ("Developer URL", "https://example.com"),
        ("Callback URLs", "https://localhost/callback   (not used: the plugin signs in with client credentials)"),
        ("Client credentials tokens", "turn ON (Linear refuses the sign-in otherwise)"),
        ("Scopes", "read, write, app:assignable, app:mentionable"),
        ("Then copy", "the Client ID and the Client secret; the wizard asks for them next"),
    ))


def check_linear(client_id: str, client_secret: str, post: Post) -> Check:
    """Signs in with client credentials; reports success or Linear's reason, never the token or the secret."""
    form = urllib.parse.urlencode({"grant_type": "client_credentials", "scope": "read", "client_id": client_id,
                                   "client_secret": client_secret})
    try:
        _, answer = post(LINEAR_TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, form)
    except (OSError, ValueError):
        return Check(False, "could not reach Linear to check the OAuth app")
    token = answer.get("access_token")
    if isinstance(token, str) and token:
        return Check(True, "Linear accepted the OAuth app (client credentials)")
    reason = _reason(answer)
    text = f"{answer.get('error_description') or ''} {reason}".lower()
    if "client_credentials" in text or "unsupported_grant_type" in text:
        return Check(False, f"Linear refused the sign-in ({reason}): turn on client credentials tokens in the app settings")
    return Check(False, f"Linear refused the OAuth app: {reason}")


# -- the network behind the checks -----------------------------------------------------------------


def http_get(url: str, headers: Mapping[str, str], opener: Callable = urllib.request.urlopen) -> Tuple[int, Mapping]:
    """GET and return (status, JSON object); a non-JSON answer is ``{}``."""
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with opener(request, timeout=20) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as err:
        with err:
            status, raw = err.code, err.read()
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except ValueError:
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}


def http_post(url: str, headers: Mapping[str, str], data: str, opener: Callable = urllib.request.urlopen) -> Tuple[int, Mapping]:
    """POST ``data`` and return (status, JSON object); a non-JSON answer is ``{}``."""
    request = urllib.request.Request(url, data=data.encode("utf-8"), headers=dict(headers), method="POST")
    try:
        with opener(request, timeout=20) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as err:
        with err:
            status, raw = err.code, err.read()
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except ValueError:
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}
