"""`hermes hermesq init`: from an empty Hermes to a working agent team in one command.

It plans a team from the role templates (``team.py``), sets up one app per service (``apps.py``), creates
the profiles with the native ``hermes profile`` commands, writes ``hermesq.yaml`` and restarts the gateway.
With flags it runs without questions; without them it asks, and both ways reach the same plan.

Order of a run: plan (pure) -> checks that change nothing (profile names free, config not in the way) ->
confirmation -> credentials -> profiles -> ``hermesq.yaml`` -> gateway restart -> optional proof. Nothing
is overwritten: a taken profile name or an existing config stops the run before it starts, and an adopted
profile or a replaced config keeps a backup. Credentials only go through the credential store (see
``credentials.py``); every line printed is masked.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import shutil
import sys
import time
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional

from . import apps
from . import team as tm
from .credentials import Console, CredentialError, HermesCredentialStore
from .runner import Hermes, HermesNotFound

SERVICES = ("github", "slack", "linear")
SLACK_NAMES = ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS")
LINEAR_NAMES = ("LINEAR_CLIENT_ID", "LINEAR_CLIENT_SECRET")
DEFAULT_TEAM = "manager=1,tech-lead=1,dev=3,qa=1,security=1,infra=1"
ATTEMPTS = 3
HEADER = ("# Written by `hermes hermesq init`. It names profiles, roles and repositories only: credentials live in\n"
          "# the Hermes credential store (see `hermes secrets`), never in this file.\n")
_PATH_LINE = re.compile(r"^Path:\s+(\S.*?)\s*$", re.MULTILINE)
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


class Usage(Exception):
    """The run cannot start as asked; the message says what to change."""


@dataclass
class Options:
    team: str = ""
    prefix: str = ""
    adopt: dict = field(default_factory=dict)
    repos: list = field(default_factory=list)
    linear_teams: list = field(default_factory=list)
    interval: int = tm.DEFAULT_INTERVAL
    github_token_env: str = "GITHUB_TOKEN"
    team_handle: str = "team"
    skip: set = field(default_factory=set)
    github_owner: str = ""
    github_owner_type: str = "org"
    app_prefix: str = ""
    port: int = 0
    timeout: int = 900
    secret_refs: dict = field(default_factory=dict)
    clone_from: str = ""
    config: Optional[Path] = None
    force: bool = False
    yes: bool = False
    dry_run: bool = False
    no_restart: bool = False
    prove: bool = False
    prove_timeout: int = 180


class TerminalPrompter:
    """Questions on the terminal; the secret prompt masks what is typed."""

    def text(self, key: str, question: str, default: str = "") -> str:
        suffix = f" [{default}]" if default else ""
        return input(f"{question}{suffix}: ").strip() or default

    def secret(self, key: str, question: str) -> str:
        try:
            from hermes_cli.secret_prompt import masked_secret_prompt  # type: ignore[import-not-found]
        except Exception:
            import getpass

            return getpass.getpass(f"{question} (hidden): ").strip()
        return masked_secret_prompt(f"{question} (hidden): ").strip()

    def yes_no(self, key: str, question: str, default: bool = True) -> bool:
        answer = input(f"{question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
        return default if not answer else answer.startswith("y")


def default_config_path() -> Path:
    from .kanban_bridge import config_path  # the path the router reads: HERMESQ_CONFIG or <Hermes home>/hermesq.yaml

    return config_path()


def credential_names(service: str, kinds=apps.GITHUB_KINDS) -> tuple:
    if service == "github":
        return tuple(n for kind in kinds for n in apps.github_env_names(kind))
    return SLACK_NAMES if service == "slack" else LINEAR_NAMES


def known_credentials() -> set:
    return {n for s in SERVICES for n in credential_names(s)}


# Values that decide who may write code, approve it or talk to the team. They live in the .env of the profile
# that runs the gateway and the router, and nowhere else: `hermes profile create --clone` copies that .env, so
# every new profile is cleaned of these names, and `plugin.yaml` declares the secrets so that Hermes also keeps
# them out of the environment its tools get.
SECRET_NAMES = tuple(sorted({n for kind in apps.GITHUB_KINDS for n in apps.github_env_names(kind) if n.endswith("_PEM_B64")}
                            | {"LINEAR_CLIENT_SECRET", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"}))
CORE_SECRETS = ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN")  # Hermes already treats these as secrets
# HERMESQ_SECRET (the webhook secret) is no longer declared in plugin.yaml: the plugin polls and has no webhook. A
# profile cloned from an install that still has it in its .env is cleaned of it all the same.
AGENT_BLOCKED = frozenset(known_credentials() | {"HERMESQ_SECRET"})


def _env_name(line: str) -> str:
    match = _ENV_LINE.match(line)
    return match.group(1) if match else ""


def held_credentials(env_file: Path) -> list:
    """The names (never values) of the wizard's credentials a profile's .env holds."""
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    return sorted({_env_name(line) for line in lines} & AGENT_BLOCKED)


def scrub_agent_env(env_file: Path) -> list:
    """Drop the wizard's credentials from a new profile's .env (mode 600, swapped in whole); returns the names dropped."""
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines(keepends=True)
    except FileNotFoundError:
        return []
    kept = [line for line in lines if _env_name(line) not in AGENT_BLOCKED]
    dropped = sorted({_env_name(line) for line in lines} & AGENT_BLOCKED)
    if dropped:
        tmp = env_file.with_name(f".{env_file.name}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("".join(kept))
        os.replace(tmp, env_file)
    return dropped


# -- the plan --------------------------------------------------------------------------------------


def _ask_valid(prompter, key: str, question: str, default: str, check: Callable[[str], object], console: Console):
    for _ in range(ATTEMPTS):
        answer = prompter.text(key, question, default)
        try:
            return check(answer)
        except (tm.TeamError, apps.AppError) as err:
            console.error(f"  {err}")
    raise Usage(f"{question}: no valid answer after {ATTEMPTS} tries")


def _split(text: str) -> list:
    return [part.strip() for part in re.split(r"[,\s]+", text) if part.strip()]


def _collect(opts: Options, prompter, console: Console) -> Options:
    """Fill what the flags left out, by asking (interactive) or by failing with the flag to use (not)."""
    ask = prompter if (prompter is not None and not opts.yes) else None
    if not opts.team.strip():
        if ask is None:
            raise Usage("--team is required without questions, for example --team " + DEFAULT_TEAM)
        opts = dataclasses.replace(opts, team=_ask_valid(
            ask, "team", "Team size, role=count (roles: manager, tech-lead, dev, qa, security, infra, ux-pm)", DEFAULT_TEAM,
            lambda a: (tm.parse_team(a), a)[1], console))
    if not opts.repos and not opts.linear_teams:
        if ask is None:
            raise Usage("give at least one source: --repo owner/name and/or --linear-team KEY")
        repos = _split(ask.text("repos", "GitHub repositories to watch (owner/name, separated by commas; empty for none)", ""))
        keys = _split(ask.text("linear_teams", "Linear team keys to watch (for example ENG; empty for none)", ""))
        opts = dataclasses.replace(opts, repos=repos, linear_teams=keys)
    return opts


def _plan(opts: Options, templates) -> tuple:
    counts = tm.parse_team(opts.team)
    plan = tm.plan_team(counts, templates, prefix=opts.prefix, adopt=opts.adopt)
    config = tm.build_config(plan, repos=opts.repos, linear_teams=opts.linear_teams, interval=opts.interval,
                               github_token_env=opts.github_token_env, team_handle=opts.team_handle)
    return plan, config


def _print_plan(plan: tm.Team, console: Console) -> None:
    console.say(f"Team ({len(plan.members)} profiles):")
    width = max(len(m.profile) for m in plan.members)
    for m in plan.members:
        boss = f"reports to {m.reports_to}" if m.reports_to else "reports to the owner"
        note = "  (existing profile, adopted)" if m.adopted else ""
        console.say(f"  {m.profile:<{width}}  {m.label:<24} {boss}{note}")


def _check_refs(refs: Mapping[str, str]) -> None:
    known = known_credentials()
    for name, ref in refs.items():
        if name not in known:
            raise Usage(f"--secret-ref {name}: not a credential hermesQ uses (choose from: {', '.join(sorted(known))})")
        if not isinstance(ref, str) or not ref.startswith("op://"):
            raise Usage(f"--secret-ref {name}: the value must be a 1Password reference (op://vault/item/field)")


# -- checks that change nothing --------------------------------------------------------------------


def _profile_path(hermes: Hermes, name: str) -> Optional[Path]:
    result = hermes.run("profile", "show", name)
    match = _PATH_LINE.search(result.stdout) if result.ok else None
    return Path(match.group(1)) if match else None


def _profile_exists(hermes: Hermes, name: str) -> bool:
    return hermes.run("profile", "show", name).ok


def _preflight(opts: Options, plan: tm.Team, hermes: Hermes, config_path: Path) -> None:
    if not config_path.parent.is_dir():
        raise Usage(f"the folder for {config_path.name} does not exist: {config_path.parent}")
    if config_path.exists() and not opts.force:
        raise Usage(f"{config_path} already exists; use --force to replace it (a backup is kept)")
    taken = [m.profile for m in plan.members if not m.adopted and _profile_exists(hermes, m.profile)]
    if taken:
        raise Usage(f"profile {', '.join(taken)} already exists and is never overwritten; reuse it with --adopt NAME=<role> "
                    "(for example --adopt " + taken[0] + "=qa) or pick other names with --prefix")
    missing = [m.profile for m in plan.members if m.adopted and not _profile_exists(hermes, m.profile)]
    if missing:
        raise Usage(f"cannot adopt {', '.join(missing)}: no such profile")


# -- credentials -----------------------------------------------------------------------------------


def _ask_token(prompter, console: Console, key: str, question: str, shaped: Callable[[str], bool], hint: str,
               check: Optional[Callable[[str], apps.Check]] = None) -> Optional[str]:
    for _ in range(ATTEMPTS):
        value = prompter.secret(key, question).strip()
        console.register(value)
        if not shaped(value):
            console.say(f"  That does not look like {hint}; copy it again.")
            continue
        if check is not None:
            outcome = check(value)
            console.say(f"  {outcome.message}")
            if not outcome.ok:
                continue
        return value
    return None


def _slack(opts: Options, store, console: Console, prompter, open_url, post) -> None:
    name = f"{opts.app_prefix or 'hermesq'} team"
    url = apps.slack_create_url(apps.slack_manifest(name))
    console.say("Slack: creating the app from a manifest (Socket Mode, bot scopes only).")
    console.say(f"  1. Open {url}")
    console.say("  2. Pick the workspace, create the app, then Install App and copy the Bot User OAuth Token (xoxb-...).")
    console.say("  3. Basic Information > App-Level Tokens > generate one with the scope connections:write (xapp-...).")
    open_url(url)
    tokens_kept = all(store.has(n) or n in opts.secret_refs for n in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"))
    bot = app = None
    if not tokens_kept:
        bot = _ask_token(prompter, console, "slack_bot_token", "Bot token", apps.looks_like_slack_bot_token,
                         "a bot token (xoxb-...)", lambda v: apps.check_slack(v, post))
        app = (_ask_token(prompter, console, "slack_app_token", "App-level token", apps.looks_like_slack_app_token,
                          "an app-level token (xapp-...)") if bot else None)
        if not bot or not app:
            console.say("Slack was not set up: nothing was stored. Run this again when you have the tokens.")
            return
    # The member id is required, not optional: it is the allowlist that says who may talk to the team's bot, and
    # nothing is stored until it is known (no allowlist is a setting to hope is closed, not one to rely on).
    user = ""
    for _ in range(ATTEMPTS):
        user = prompter.text("slack_user", "Your Slack member id (U..., the only person who may talk to the bot)", "").strip()
        if apps.looks_like_slack_user_id(user):
            break
        console.say("  A member id is required (U012ABCDE: profile > ... > Copy member ID).")
        user = ""
    if not user:
        console.say("Slack was not set up: nothing was stored. The member id of who may talk to the bot is required. "
                    "Run this again with it.")
        return
    if bot and app:
        store.put("SLACK_BOT_TOKEN", bot)
        store.put("SLACK_APP_TOKEN", app)
    store.put("SLACK_ALLOWED_USERS", user)
    console.say("Slack: credentials stored.")


def _linear(opts: Options, store, console: Console, prompter, open_url, post) -> None:
    guide = apps.linear_guide(f"{opts.app_prefix or 'hermesq'} team")
    console.say("Linear: the API cannot create an app, so create it by hand with these values:")
    console.say(f"  Open {guide.url}")
    for label, value in guide.fields:
        console.say(f"    {label}: {value}")
    open_url(guide.url)
    for _ in range(ATTEMPTS):
        client_id = prompter.text("linear_client_id", "Client ID", "").strip()
        secret = prompter.secret("linear_client_secret", "Client secret").strip()
        console.register(secret)
        if not client_id or not secret:
            console.say("  Both values are needed.")
            continue
        outcome = apps.check_linear(client_id, secret, post)
        console.say(f"  {outcome.message}")
        if outcome.ok:
            store.put("LINEAR_CLIENT_ID", client_id)
            store.put("LINEAR_CLIENT_SECRET", secret)
            console.say("Linear: credentials stored.")
            return
    console.say("Linear was not set up: nothing was stored. Run this again when the app works.")


def _github(opts: Options, kinds: tuple, store, console: Console, flow_factory, open_url) -> dict:
    """Runs the app page; returns the slug of each app created (the bots log in as ``<slug>[bot]``)."""
    flow = flow_factory(kinds, owner=opts.github_owner, owner_type=opts.github_owner_type, app_prefix=opts.app_prefix,
                        store=store, console=console, port=opts.port)
    try:
        console.say(f"GitHub: creating {' and '.join(kinds)} app by manifest (one click each).")
        console.say(f"  Open {flow.base_url} and follow the buttons; GitHub sends you back here. Waiting up to {opts.timeout}s.")
        open_url(flow.base_url)
        try:
            finished = flow.wait(opts.timeout)
        except KeyboardInterrupt:
            finished = False
        status = flow.status()
        slugs = flow.slugs()
    finally:
        flow.close()
    if finished:
        console.say("GitHub: apps created and installed, credentials stored.")
    else:
        console.say(f"GitHub: not finished ({', '.join(f'{k} {v}' for k, v in status.items())}). Apps already created are kept; "
                    "run this again to finish the rest.")
    return slugs


def _credentials(opts: Options, store, console: Console, prompter, flow_factory, open_url, post, slugs: dict) -> list:
    """Set up what is missing, one service at a time; returns the names still missing afterwards.
    ``slugs`` collects the slug of every GitHub app created on the way."""
    asking = prompter is not None and not opts.yes
    still_missing: list = []
    for name, ref in opts.secret_refs.items():
        store.link(name, ref)
        console.say(f"{name}: linked to a secret manager reference (the value stays there)")
    for service in SERVICES:
        if service in opts.skip or (service == "github" and not opts.repos) or (service == "linear" and not opts.linear_teams):
            continue
        if service == "github":
            missing_kinds = tuple(k for k in apps.GITHUB_KINDS
                                  if not all(store.has(n) or n in opts.secret_refs for n in apps.github_env_names(k)))
            names = credential_names("github", missing_kinds)
        else:
            names = tuple(n for n in credential_names(service) if not (store.has(n) or n in opts.secret_refs))
            missing_kinds = ()
        if not names:
            console.say(f"{service}: credentials already set, kept")
            continue
        if not asking:
            still_missing += names
            continue
        if not prompter.yes_no(service, f"Set up {service} now?", True):
            still_missing += names
            continue
        before = {n for n in names if store.has(n)}
        if service == "github":
            if not opts.github_owner:
                raise Usage("--github-owner is needed to create the GitHub apps")
            slugs.update(_github(opts, missing_kinds, store, console, flow_factory, open_url))
        elif service == "slack":
            _slack(opts, store, console, prompter, open_url, post)
        else:
            _linear(opts, store, console, prompter, open_url, post)
        still_missing += [n for n in names if not store.has(n) and n not in before]
    return still_missing


# -- profiles, config, restart, proof --------------------------------------------------------------


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _fail(console: Console, text: str) -> int:
    console.error(text)
    return 1


def _profiles(opts: Options, plan: tm.Team, hermes: Hermes, console: Console) -> int:
    created: list = []
    for m in plan.members:
        if m.adopted:
            folder = _profile_path(hermes, m.profile)
            if folder and (folder / "profile.yaml").is_file():
                shutil.copy2(folder / "profile.yaml", folder / f"profile.yaml.bak-{_stamp()}")
            result = hermes.run("profile", "describe", m.profile, "--text", m.description)
            if not result.ok:
                return _fail(console, f"Could not describe {m.profile}: {result.text}")
            console.say(f"  adopted {m.profile} (description set, backup kept)")
            held = held_credentials(folder / ".env") if folder else []
            if held:  # it is the owner's profile: say it, never edit it
                console.say(f"  Warning: {m.profile} holds hermesQ credentials in its .env ({', '.join(held)}). The wizard did not "
                            "edit your profile; remove them there: an agent that can read the apps' keys can write and approve its own code.")
            continue
        args = ["profile", "create", m.profile, "--clone", "--no-alias", "--description", m.description]
        if opts.clone_from:
            args += ["--clone-from", opts.clone_from]
        result = hermes.run(*args)
        if not result.ok:
            made = f" Created before the failure: {', '.join(created)}." if created else ""
            return _fail(console, f"Could not create profile {m.profile}: {result.text}{made} Nothing else was written.")
        folder = _profile_path(hermes, m.profile)
        if folder is None:
            return _fail(console, f"Created {m.profile} but `hermes profile show` gave no Path line to write its SOUL.md into.")
        created.append(m.profile)
        try:  # `--clone` copied the active profile's .env, where the apps' keys are kept
            scrub_agent_env(folder / ".env")
        except OSError as err:
            return _fail(console, f"Created {m.profile} but could not remove the hermesQ credentials copied into its .env "
                                  f"({err.strerror or type(err).__name__}). Delete it (`hermes profile delete {m.profile}`) and "
                                  f"run again; no agent may keep the apps' keys. Created so far: {', '.join(created)}.")
        (folder / "SOUL.md").write_text(m.soul, encoding="utf-8")
        console.say(f"  created {m.profile}")
    return 0


def _write_config(path: Path, config: Mapping, force_backup: bool) -> None:
    if path.exists() and force_backup:
        shutil.copy2(path, path.with_name(f"{path.name}.bak-{_stamp()}"))
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(HEADER + tm.dump_yaml(config), encoding="utf-8")
    os.replace(tmp, path)


def _prove(plan: tm.Team, opts: Options, hermes: Hermes, console: Console, sleep, clock) -> int:
    console.say("Proof: one test card per profile; each agent must answer it.")
    pending: dict = {}
    silent: list = []
    for m in plan.members:
        body = "hermesQ setup check. Complete this card with the summary `pong` and do nothing else."
        res = hermes.run("kanban", "create", f"hermesq init proof: {m.profile}", "--assignee", m.profile, "--body", body,
                         "--idempotency-key", f"hermesq-init-proof-{m.profile}", "--json")
        try:
            pending[m.profile] = json.loads(res.stdout)["id"] if res.ok else None
        except (ValueError, KeyError, TypeError):
            pending[m.profile] = None
        if pending[m.profile] is None:
            silent.append(m.profile)
            del pending[m.profile]
    answered = 0
    deadline = clock() + opts.prove_timeout
    while pending and clock() < deadline:
        for profile, card in list(pending.items()):
            shown = hermes.run("kanban", "show", card, "--json")
            try:
                status = json.loads(shown.stdout)["task"]["status"] if shown.ok else ""
            except (ValueError, KeyError, TypeError):
                status = ""
            if status in ("done", "review"):
                answered += 1
                del pending[profile]
        if pending:
            sleep(5)
    silent += list(pending)
    console.say(f"Proof: {answered}/{len(plan.members)} profiles answered.")
    if silent:
        console.say(f"  No answer from: {', '.join(silent)}. Check `hermes gateway status` and the dispatcher, then retry.")
        return 3
    return 0


def _next_steps(opts: Options, missing: list, config_path: Path, console: Console, slugs: Mapping[str, str]) -> None:
    console.say("")
    console.say(f"Done. hermesq.yaml: {config_path}")
    if missing:
        console.say("Credentials still missing (names only): " + ", ".join(missing))
        console.say("  Store them with your secret manager (`hermes secrets onepassword set NAME op://...`, or "
                    "`hermes secrets bitwarden setup`) or run `hermes hermesq init` again without --yes.")
    if opts.repos:
        console.say(f"GitHub polling reads its token from ${opts.github_token_env}. Polling only reads, so give it a "
                    "read-only installation token of the reviewer app (minted with `contents: read`), never the author "
                    "app's token (it can write code) and never a personal one; set it in the Hermes credential store of "
                    "the gateway profile before the gateway polls.")
        logins = ", ".join(f"{slug}[bot] ({kind})" for kind, slug in sorted(slugs.items())) or "<app-slug>[bot]"
        console.say(f"The apps' own logins are not mapped in hermesq.yaml ({logins}): the router's anti-echo and its rule "
                    "that a reviewer is never the author only see agents mapped under `profiles:` (login -> profile), so "
                    "they do not apply to the apps' own events until you map them.")
    console.say("Check the file any time with `hermes hermesq check`.")


# -- the run ---------------------------------------------------------------------------------------


def run_init(opts: Options, *, hermes: Hermes, store, console: Console, prompter=None,
             flow_factory: Callable = apps.ManifestFlow, open_url: Callable[[str], object] = webbrowser.open,
             post: Callable = apps.http_post, sleep: Callable[[float], object] = time.sleep,
             clock: Callable[[], float] = time.monotonic, templates=None) -> int:
    """0 done, 1 a step failed, 2 the request cannot be met (nothing changed), 3 done but the proof got no answer."""
    try:
        _check_refs(opts.secret_refs)
        opts = _collect(opts, prompter, console)
        plan, config = _plan(opts, templates if templates is not None else tm.load_templates())
    except (Usage, tm.TeamError) as err:
        console.error(str(err))
        return 2
    asking = prompter is not None and not opts.yes
    slugs: dict = {}
    _print_plan(plan, console)
    config_path = Path(opts.config) if opts.config else default_config_path()
    if opts.dry_run:
        console.say("")
        console.say(f"Dry run: nothing was changed. This is what would be written to {config_path}:")
        console.say(tm.dump_yaml(config))
        return 0
    try:
        _preflight(opts, plan, hermes, config_path)
        if asking and not prompter.yes_no("proceed", f"Create {sum(not m.adopted for m in plan.members)} profiles and write {config_path.name}?", True):
            console.say("Nothing was changed.")
            return 0
        if asking and not opts.github_owner and opts.repos and "github" not in opts.skip:
            owner = opts.repos[0].split("/")[0]
            opts = dataclasses.replace(
                opts,
                github_owner=_ask_valid(prompter, "github_owner", "GitHub account that will own the apps", owner,
                                        lambda a: (apps.github_create_url(a, "org", "x"), a)[1], console),
                github_owner_type=prompter.text("github_owner_type", "Is it an org or a user account?", opts.github_owner_type),
                app_prefix=opts.app_prefix or _ask_valid(prompter, "app_prefix", "Name prefix for the apps", owner.lower(),
                                                         apps.check_app_prefix, console))
        elif asking and not opts.app_prefix:
            opts = dataclasses.replace(opts, app_prefix=opts.github_owner.lower())
        missing = _credentials(opts, store, console, prompter, flow_factory, open_url, post, slugs)
    except (Usage, apps.AppError) as err:
        console.error(str(err))
        return 2
    except CredentialError as err:
        return _fail(console, f"A credential could not be stored: {err}")
    console.say("")
    console.say("Profiles:")
    code = _profiles(opts, plan, hermes, console)
    if code:
        return code
    try:
        _write_config(config_path, config, force_backup=True)
    except OSError as err:
        return _fail(console, f"Could not write {config_path}: {err.strerror or type(err).__name__}")
    if not opts.no_restart:
        restart = hermes.run("gateway", "restart")
        if not restart.ok:
            console.say(f"Warning: the gateway did not restart ({restart.text[:200]}). Run `hermes gateway restart` yourself.")
    code = _prove(plan, opts, hermes, console, sleep, clock) if opts.prove else 0
    _next_steps(opts, missing, config_path, console, slugs)
    return code


# -- the command line ------------------------------------------------------------------------------


def _pair(text: str) -> tuple:
    name, sep, value = text.partition("=")
    if not sep or not name.strip() or not value.strip():
        raise argparse.ArgumentTypeError(f"{text!r} must look like NAME=VALUE")
    return name.strip(), value.strip()


def add_init_parser(sub) -> None:
    p = sub.add_parser(
        "init", help="create a team of agents (profiles, apps, hermesq.yaml) from role templates",
        description="Plans a team from the role templates, sets up the GitHub, Slack and Linear apps, creates the "
                    "profiles with `hermes profile create`, writes hermesq.yaml and restarts the gateway. With --team "
                    "and the sources given (and --yes) it asks nothing. Credentials go to the Hermes credential store "
                    "or stay in your secret manager; they are never printed, logged or written to hermesq.yaml.")
    p.add_argument("--team", default="", help=f"size per role, e.g. {DEFAULT_TEAM} (dev = fullstack; also dev-backend, dev-frontend, dev-mobile)")
    p.add_argument("--prefix", default="", help="prefix for the profile names (letters, digits, -)")
    p.add_argument("--adopt", action="append", type=_pair, default=[], metavar="PROFILE=ROLE",
                   help="reuse an existing profile as a member of this role (its description is set, a backup is kept)")
    p.add_argument("--repo", action="append", default=[], metavar="OWNER/NAME", help="GitHub repository to watch (repeatable)")
    p.add_argument("--linear-team", action="append", default=[], metavar="KEY", help="Linear team key to watch (repeatable)")
    p.add_argument("--interval", type=int, default=tm.DEFAULT_INTERVAL, help="seconds between polls (30-3600)")
    p.add_argument("--github-token-env", default="GITHUB_TOKEN", help="NAME of the variable that holds the GitHub token")
    p.add_argument("--team-handle", default="team", help="the @handle that sends work to the whole team")
    p.add_argument("--skip", action="append", choices=SERVICES, default=[], help="do not set up this service (repeatable)")
    p.add_argument("--github-owner", default="", help="account that owns the GitHub apps")
    p.add_argument("--github-owner-type", choices=("org", "user"), default="org")
    p.add_argument("--app-prefix", default="", help="name prefix of the apps (default: the owner)")
    p.add_argument("--port", type=int, default=0, help="loopback port of the app page (default: a free one)")
    p.add_argument("--timeout", type=int, default=900, help="seconds to wait for the GitHub apps")
    p.add_argument("--secret-ref", action="append", type=_pair, default=[], metavar="NAME=op://...",
                   help="keep this credential in 1Password: map the variable to a reference (repeatable)")
    p.add_argument("--clone-from", default="", help="profile whose model and settings the new profiles copy (default: the active one)")
    p.add_argument("--config", type=Path, default=None, help="where to write hermesq.yaml (default: where the router reads it)")
    p.add_argument("--force", action="store_true", help="replace an existing hermesq.yaml (a backup is kept)")
    p.add_argument("-y", "--yes", action="store_true", help="ask nothing; fail when something is missing")
    p.add_argument("--dry-run", action="store_true", help="print the plan and hermesq.yaml, change nothing")
    p.add_argument("--no-restart", action="store_true", help="do not restart the gateway")
    p.add_argument("--prove", action="store_true", help="send one test card to every profile and wait for the answers")
    p.add_argument("--prove-timeout", type=int, default=180, help="seconds to wait for the proof")
    p.set_defaults(func=run_from_args)


def options_from_args(args: argparse.Namespace) -> Options:
    return Options(
        team=args.team, prefix=args.prefix, adopt=dict(args.adopt), repos=list(args.repo), linear_teams=list(args.linear_team),
        interval=args.interval, github_token_env=args.github_token_env, team_handle=args.team_handle, skip=set(args.skip),
        github_owner=args.github_owner, github_owner_type=args.github_owner_type, app_prefix=args.app_prefix, port=args.port,
        timeout=args.timeout, secret_refs=dict(args.secret_ref), clone_from=args.clone_from, config=args.config,
        force=args.force, yes=args.yes, dry_run=args.dry_run, no_restart=args.no_restart, prove=args.prove,
        prove_timeout=args.prove_timeout)


def run_from_args(args: argparse.Namespace) -> int:
    console = Console(sys.stdout, sys.stderr)
    hermes = Hermes()
    interactive = sys.stdin.isatty() and not args.yes
    try:
        return run_init(options_from_args(args), hermes=hermes, store=HermesCredentialStore(hermes), console=console,
                        prompter=TerminalPrompter() if interactive else None)
    except HermesNotFound as err:
        console.error(str(err))
        return 1
    except (KeyboardInterrupt, EOFError):
        console.error("\nStopped. Nothing is undone: run it again to continue (existing profiles are never overwritten).")
        return 130
