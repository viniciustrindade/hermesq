"""`hermesq.yaml`: the one file an operator edits to point hermesQ at repositories and Linear teams.

It lives in the Hermes home (`HERMESQ_CONFIG` points elsewhere), next to the profile's `.env`, so it survives
a plugin update or removal. It holds no credentials, only the *names* of the environment variables that carry
them. Two layers read it, in one pass:

* :class:`RouterConfig` — the keys the router owns (``interval_seconds``, ``owner_profile``, ``profiles``,
  ``board``, ``distribution``); parsing is injected so the standard-library tests need no YAML dependency.
* :func:`parse_config` / :func:`load_config` — the strict loader the plugin and ``hermes hermesq check`` use. An
  unknown key, a malformed repository, a token pasted where a variable name belongs or a login that maps to
  nothing usable is a :class:`ConfigError` that names the offending key, never a silent default and never the
  value of a credential.

Layout::

    interval_seconds: 60            # 15-3600, default 60
    owner_profile: manager          # gets the one card per thread when the anti-ping-pong limit is hit
    board: ""                       # optional Kanban board slug, empty = the current board
    github:
      repos: [owner/name]
      token_env: HERMESQ_GITHUB_TOKEN   # NAME of the variable (see ALLOWED_TOKEN_ENVS), default GITHUB_TOKEN
      # app: {}                         # instead of token_env: mint read-only tokens from a GitHub App, see app_token.py
      trusted_actors: ["my-bot[bot]"]   # logins trusted whatever their association, lower-case, [bot] kept
    linear:
      teams: [ENG]                  # or LINEAR_TEAM_KEYS in the environment
    profiles:                       # THE login -> Hermes profile map, lower-case, no leading @
      "coder-bot[bot]": coder       # the login an agent acts as (its own events never wake it)
      coder: coder                  # the same agent when it is mentioned (@coder)
      "reviewer-bot[bot]": "role:qa"   # with `distribution`, a role handle picks the least-loaded profile
    distribution: {...}             # optional, see areas.py and docs/distribution.md
"""

from __future__ import annotations

import importlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Tuple

from . import areas
from .app_token import APP_ID_ENV, APP_KEY_ENV
from .github_source import LOGIN as GITHUB_LOGIN

MIN_INTERVAL_SECONDS = 15
MAX_INTERVAL_SECONDS = 3600
DEFAULT_INTERVAL_SECONDS = 60
DEFAULT_TOKEN_ENV = "GITHUB_TOKEN"
EXAMPLE_NAME = "hermesq.example.yaml"
CONFIG_NAME = "hermesq.yaml"

# Variables Hermes keeps out of the environment its tools (and so the agents) get. GITHUB_TOKEN and GH_TOKEN are
# cut by Hermes itself; HERMESQ_GITHUB_TOKEN is declared `password: true` in plugin.yaml, which works because the
# manifest is `kind: platform`. `github.token_env` is limited to these names so that a read-only token can never
# sit in a variable the agents' tools can read.
ALLOWED_TOKEN_ENVS = ("GITHUB_TOKEN", "GH_TOKEN", "HERMESQ_GITHUB_TOKEN")

_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
# What a pasted credential starts with, upper-cased: GitHub (ghp_ gho_ ghu_ ghs_ ghr_ github_pat_), Linear
# (lin_api_ lin_oauth_), Slack (xox?-), OpenAI/Anthropic style (sk-/sk_), AWS, Stripe, npm, Google, a JWT.
_TOKEN_PREFIXES = (
    "GHP_", "GHO_", "GHU_", "GHS_", "GHR_", "GITHUB_PAT_", "LIN_", "XOX", "SK_", "SK-", "AKIA", "ASIA",
    "NPM_", "PK_", "RK_", "AIZA", "EYJ",
)
_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
_TEAM_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,9}$")
_PROFILE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ROLE = re.compile(r"^role:[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_LOGIN_KEY = re.compile(r"^[a-z0-9][a-z0-9 ._\[\]-]{0,99}$")
PLACEHOLDER_OWNERS = ("example-org",)

_TOP_KEYS = {"interval_seconds", "owner_profile", "board", "github", "linear", "profiles", "distribution"}
_GITHUB_KEYS = {"repos", "token_env", "app", "trusted_actors"}
_APP_KEYS = {"id_env", "key_env"}
_LINEAR_KEYS = {"teams"}


class ConfigError(ValueError):
    """The configuration cannot be used; the message says why and which key."""


# --------------------------------------------------------------------------------------------------------------
# Router settings (the keys the router owns)
# --------------------------------------------------------------------------------------------------------------


def _text(value: object, name: str, *, allow_blank: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string, not {type(value).__name__}")
    if not allow_blank and not value.strip():
        raise ValueError(f"{name} must not be blank")
    return value.strip()


def _interval(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError("interval_seconds must be a number")
    if isinstance(value, int):
        seconds = value
    elif isinstance(value, str):
        try:
            seconds = int(value.strip())
        except ValueError:
            raise ValueError(f"interval_seconds must be a number, not {value!r}") from None
    else:
        raise ValueError(f"interval_seconds must be a number, not {value!r}")
    return max(MIN_INTERVAL_SECONDS, min(MAX_INTERVAL_SECONDS, seconds))


@dataclass(frozen=True)
class RouterConfig:
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    owner_profile: str = ""
    profiles: Mapping[str, str] = field(default_factory=dict)
    board: str = ""
    distribution: Optional[areas.Distribution] = None

    @classmethod
    def from_mapping(cls, mapping: Optional[Mapping]) -> "RouterConfig":
        data = dict(mapping or {})
        profiles: dict[str, str] = {}
        raw_profiles = data.get("profiles", {})
        if not isinstance(raw_profiles, Mapping):
            raise ValueError("profiles must be a mapping of login -> profile")
        for login, profile in raw_profiles.items():
            profiles[_text(login, "profiles key").lower()] = _text(profile, f"profiles[{login!r}]")
        distribution = areas.parse(data)
        for login, profile in profiles.items():
            role = role_of(profile)
            if role is not None and (distribution is None
                                     or (role != areas.AUTO_ROLE and role not in distribution.roles)):
                raise ValueError(f"profiles[{login!r}] is {profile!r}, which needs that role in distribution.roles")
        return cls(
            interval_seconds=_interval(data.get("interval_seconds", DEFAULT_INTERVAL_SECONDS)),
            owner_profile=_text(data.get("owner_profile", ""), "owner_profile", allow_blank=True),
            profiles=profiles,
            board=_text(data.get("board", ""), "board", allow_blank=True),
            distribution=distribution,
        )

    def profile_of(self, login: str) -> Optional[str]:
        """The agent profile a login/bot slug maps to, or None when it is not ours."""
        return self.profiles.get(str(login).strip().lower())

    @classmethod
    def load(cls, path: Path, parse: Optional[Callable[[str], Mapping]] = None) -> "RouterConfig":
        text = Path(path).read_text(encoding="utf-8")
        return cls.from_mapping((parse or default_parse)(text))


def role_of(profile: str) -> Optional[str]:
    """The role a ``role:<name>`` profiles value points at, None for a plain profile."""
    return profile[len("role:"):].strip() if profile.startswith("role:") else None


def default_parse(text: str) -> Mapping:
    """The YAML loader Hermes ships (ruamel)."""
    from ruamel.yaml import YAML  # type: ignore[import-not-found]

    return YAML(typ="safe").load(text) or {}


# --------------------------------------------------------------------------------------------------------------
# The strict loader
# --------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    """Everything hermesq.yaml says, validated: the router's keys plus the sources' sections."""

    router: RouterConfig
    github_repos: Tuple[str, ...]
    github_token_env: str
    github_trusted_actors: Tuple[str, ...]
    linear_teams: Tuple[str, ...]
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)
    github_app: Optional[Tuple[str, str]] = None  # (id variable, key variable) when `github.app` is set

    @property
    def interval_seconds(self) -> int:
        return self.router.interval_seconds

    @property
    def profiles(self) -> Mapping[str, str]:
        """The one login -> profile map (also what the sources receive as the mentionable handles)."""
        return self.router.profiles

    def profile_for(self, handle: str) -> Optional[str]:
        return self.router.profile_of(handle)


def hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:  # outside a Hermes install (plain tests)
        return Path(os.path.expanduser("~/.hermes"))


def config_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """`HERMESQ_CONFIG`, else `hermesq.yaml` in the Hermes home of the running profile."""
    env = os.environ if env is None else env
    explicit = (env.get("HERMESQ_CONFIG") or "").strip()
    return Path(explicit).expanduser() if explicit else hermes_home() / CONFIG_NAME


class _RuamelSafe:
    """`safe_load` / `YAMLError` over ruamel, the shape the other two backends have."""

    def __init__(self, module):
        self._module = module
        self.YAMLError = module.YAMLError

    def safe_load(self, text: str):
        return self._module.YAML(typ="safe").load(text)


def _yaml():
    """The YAML module to use: Hermes' own `hermes_yaml` (plugins run without PyYAML), ruamel, else PyYAML."""
    for name in ("hermes_yaml", "ruamel.yaml", "yaml"):
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        return _RuamelSafe(module) if name == "ruamel.yaml" else module
    raise ConfigError("no YAML module found: run inside Hermes, or install PyYAML") from None


def load_config(path: Optional[Path] = None, env: Optional[Mapping[str, str]] = None) -> Config:
    path = Path(path) if path is not None else config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(
            f"{path} not found; copy {EXAMPLE_NAME} from the plugin directory to that path and edit it"
        ) from None
    except OSError as err:
        raise ConfigError(f"{path} cannot be read: {err.strerror or type(err).__name__}") from None
    yaml = _yaml()
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ConfigError(f"{path} is not valid YAML") from None
    return parse_config(data, env=env)


def _mapping(value: Any, where: str, allowed: set) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{where} must be a mapping")
    unknown = sorted(str(k) for k in value if k not in allowed)
    if unknown:
        raise ConfigError(f"unknown key {', '.join(unknown)} in {where} (allowed: {', '.join(sorted(allowed))})")
    return value


def _string_list(value: Any, where: str) -> Tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{where} must be a list of strings (quote values such as NO or ON, and logins ending in [bot])")
    return tuple(item.strip() for item in value)


def _token_env(value: Any) -> str:
    """The NAME of the variable that holds the GitHub token. Never echoes `value`: a pasted token must not reach
    a terminal, a log or a ticket through an error message."""
    if value is None:
        return DEFAULT_TOKEN_ENV
    if not isinstance(value, str) or not _ENV_NAME.match(value) or value.upper().startswith(_TOKEN_PREFIXES):
        raise ConfigError(
            "github.token_env must be the NAME of an environment variable (capital letters, digits and _), "
            "not a token; the value is not shown. Put the token in the profile's .env and write its name here"
        )
    if value not in ALLOWED_TOKEN_ENVS:
        raise ConfigError(
            f"github.token_env must be one of {', '.join(ALLOWED_TOKEN_ENVS)}: Hermes keeps only those out of the "
            "environment of the agents' tools (value not shown)"
        )
    return value


def _app_env(app: Mapping[str, Any], key: str, only: str) -> str:
    """One variable name of `github.app`: exactly `only` (the one Hermes keeps from the tools), or left out for it.
    Never echoes the value: someone may have pasted the secret itself."""
    value = app.get(key, only)
    if value != only:
        raise ConfigError(f"github.app.{key} must be {only}: the only name Hermes keeps out of the environment of the "
                          "agents' tools (value not shown)")
    return only


def _github_app(github: Mapping[str, Any]) -> Optional[Tuple[str, str]]:
    if "app" not in github:
        return None
    if "token_env" in github:
        raise ConfigError("github.app and github.token_env cannot be used together: choose the App or a token")
    app = _mapping(github["app"], "github.app", _APP_KEYS)
    return _app_env(app, "id_env", APP_ID_ENV), _app_env(app, "key_env", APP_KEY_ENV)


def _trusted_actors(value: Any) -> Tuple[str, ...]:
    """Logins as the GitHub source compares them: lower-case, `[bot]` kept (never `normalize_handle`)."""
    actors = []
    for item in _string_list(value, "github.trusted_actors"):
        if not GITHUB_LOGIN.fullmatch(item):
            raise ConfigError("github.trusted_actors entries must be GitHub logins such as my-bot[bot] (value not shown)")
        actors.append(item.lower())
    return tuple(dict.fromkeys(actors))


def _repos(value: Any) -> Tuple[str, ...]:
    repos = _string_list(value, "github.repos")
    for repo in repos:
        if not _REPO.match(repo):
            raise ConfigError(f"github.repos entry {repo!r} must look like owner/name")
        if repo.split("/", 1)[0].lower() in PLACEHOLDER_OWNERS:
            raise ConfigError(f"github.repos entry {repo!r} is a placeholder from {EXAMPLE_NAME}; use your own repository")
    return repos


def _teams(value: Any) -> Tuple[str, ...]:
    teams = _string_list(value, "linear.teams")
    for key in teams:
        if not _TEAM_KEY.match(key):
            raise ConfigError(f"linear.teams entry {key!r} is not a valid team key (letters and digits, up to 10)")
    return tuple(dict.fromkeys(key.upper() for key in teams))


def _profiles(value: Any) -> None:
    """Shape of the login -> profile map beyond what the router needs (the router stays lenient for its own tests)."""
    if not isinstance(value, Mapping) or not value:
        raise ConfigError("profiles must map at least one login to a Hermes profile")
    for login, profile in value.items():
        if not isinstance(login, str) or not isinstance(profile, str):
            raise ConfigError("profiles keys and values must be strings (quote logins ending in [bot])")
        if login.lstrip().startswith("@"):
            raise ConfigError(f"profiles key {login!r} must not start with @: the sources strip it, so it would never match")
        if not _LOGIN_KEY.match(login.strip().lower()):
            raise ConfigError(f"profiles key {login!r} is not a login (letters, digits, space, . _ - [bot])")
        if not (_PROFILE.match(profile.strip()) or _ROLE.match(profile.strip())):
            raise ConfigError(
                f"profiles[{login!r}] = {profile!r} must be a profile name (lower-case letters, digits, - or _) "
                "or role:<role>"
            )


def parse_config(data: Any, env: Optional[Mapping[str, str]] = None) -> Config:
    env = os.environ if env is None else env
    top = _mapping(data if data is not None else {}, "the top level of hermesq.yaml", _TOP_KEYS)

    interval = top.get("interval_seconds", DEFAULT_INTERVAL_SECONDS)
    if (isinstance(interval, bool) or not isinstance(interval, int)
            or not MIN_INTERVAL_SECONDS <= interval <= MAX_INTERVAL_SECONDS):
        raise ConfigError(f"interval_seconds must be an integer from {MIN_INTERVAL_SECONDS} to {MAX_INTERVAL_SECONDS}")

    github = _mapping(top.get("github") or {}, "github", _GITHUB_KEYS)
    repos = _repos(github.get("repos"))
    github_app = _github_app(github)
    token_env = _token_env(github.get("token_env"))
    trusted = _trusted_actors(github.get("trusted_actors"))

    linear = _mapping(top.get("linear") or {}, "linear", _LINEAR_KEYS)
    teams = _teams(linear.get("teams"))
    if not teams:
        # `LINEAR_TEAM_KEYS` in the environment is the other way to name the teams (see docs/linear-source.md).
        teams = tuple(dict.fromkeys(part.strip().upper() for part in (env.get("LINEAR_TEAM_KEYS") or "").split(",")
                                    if _TEAM_KEY.match(part.strip())))

    if not repos and not teams:
        raise ConfigError("configure at least one source: github.repos or linear.teams")

    _profiles(top.get("profiles"))
    for key in ("owner_profile", "board"):
        if key in top and not isinstance(top[key], str):
            raise ConfigError(f"{key} must be a string")
    owner = top.get("owner_profile")
    if owner and not _PROFILE.match(owner.strip()):
        raise ConfigError("owner_profile must be a profile name (lower-case letters, digits, - or _)")
    try:
        router = RouterConfig.from_mapping(top)
    except ValueError as err:  # includes areas.parse errors, which name their key
        raise ConfigError(str(err)) from None

    return Config(
        router=router,
        github_repos=repos,
        github_token_env=token_env,
        github_trusted_actors=trusted,
        linear_teams=teams,
        raw=dict(top),
        github_app=github_app,
    )
