"""`hermes hermesq check`: validate hermesq.yaml and show what the plugin will do with it. `hermes hermesq init`: create a team."""

import os
from pathlib import Path

from . import config as cfg_mod
from . import init_wizard

LINEAR_ENV = ("LINEAR_CLIENT_ID", "LINEAR_CLIENT_SECRET")


def check(args) -> int:
    """Exit 0 and a summary when hermesq.yaml is valid; exit 1 and the reason when it is not.

    Prints the names of the environment variables the sources need and whether each is set, never a value.
    """
    path = Path(args.config) if args.config else cfg_mod.config_path()
    try:
        cfg = cfg_mod.load_config(path)
    except cfg_mod.ConfigError as err:
        print(f"hermesQ: {err}")
        return 1
    print(f"hermesQ: {path} is valid")
    print(f"  interval: {cfg.interval_seconds}s")
    print(f"  github repos: {', '.join(cfg.github_repos) or '-'}")
    print(f"  github trusted actors: {', '.join(cfg.github_trusted_actors) or '-'}")
    print(f"  linear teams: {', '.join(cfg.linear_teams) or '-'}")
    print(f"  owner profile: {cfg.router.owner_profile or '-'}")
    for login, profile in cfg.profiles.items():
        print(f"  {login} -> {profile}")
    wanted = []
    if cfg.github_repos:
        print(f"  github auth: {'app' if cfg.github_app else 'token'}")
        wanted += list(cfg.github_app or (cfg.github_token_env,))
    if cfg.linear_teams:
        wanted += list(LINEAR_ENV)
    for name in wanted:
        state = "set" if (os.environ.get(name) or "").strip() else "missing (not set in this environment)"
        print(f"  env {name}: {state}")
    return 0


def setup(parser) -> None:
    sub = parser.add_subparsers(dest="hermesq_command", required=True)
    check_parser = sub.add_parser(
        "check",
        help="validate hermesq.yaml and show what it configures",
        description="Reads $HERMESQ_CONFIG, else hermesq.yaml in the Hermes home of the profile. "
                    "Prints variable names, never values.",
    )
    check_parser.add_argument("--config", help="path to hermesq.yaml (default: see above)")
    check_parser.set_defaults(func=check)
    init_wizard.add_init_parser(sub)


def register_cli(ctx) -> None:
    ctx.register_cli_command(name="hermesq", help="hermesQ tools (init: create a team; check: validate hermesq.yaml)", setup_fn=setup)
