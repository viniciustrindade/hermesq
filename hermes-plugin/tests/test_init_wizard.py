"""Stdlib tests for `hermes hermesq init`: the whole run against fakes (the native hermes CLI, the credential
store, the GitHub app page, the prompts), checking what was created, what was written, in which order and,
above all, that no credential reaches argv, output, hermesq.yaml or a profile file."""

import argparse
import io
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _plugin_pkg import load  # noqa: E402

wiz = load("init_wizard")
team = load("team")
cr = load("credentials")
runner = load("runner")
apps = load("apps")
RouterConfig = load("config").RouterConfig

TEAM = "manager=1,tech-lead=1,dev=2,qa=1"
PEM = "\n".join(("-----BEGIN RSA " + "PRIVATE KEY-----", "MIIEowIBAAKCAQEAxxxxSECRETxxxx", "-----END RSA " + "PRIVATE KEY-----")) + "\n"
SLACK_BOT = "xoxb-1111-2222-SLACKBOTSECRET"
SLACK_APP = "xa" + "pp-1-A0123-3333-SLACKAPPSECRET"
LINEAR_VALUE = "LINEARSECRET0123456789"
SECRETS = (PEM, cr.b64(PEM), "MIIEowIBAAKCAQEAxxxxSECRETxxxx", SLACK_BOT, SLACK_APP, LINEAR_VALUE)


class FakeStore:
    def __init__(self, existing=()):
        self.values = {name: "present" for name in existing}
        self.linked = {}
        self.puts = []

    def has(self, name):
        return name in self.values or name in self.linked

    def put(self, name, value):
        self.puts.append(name)
        self.values[name] = value

    def link(self, name, reference):
        self.linked[name] = reference


class FakeHermes:
    """The native CLI as far as the wizard uses it, with profiles as folders in a temp dir."""

    def __init__(self, root, existing=(), fail=(), kanban_status="done", fail_text="boom", clone_env=None):
        self.root, self.calls, self.fail, self.kanban_status = Path(root), [], set(fail), kanban_status
        self.cards, self.fail_text = {}, fail_text
        self.clone_env = clone_env  # the .env of the profile being cloned: `profile create --clone` copies it
        for name in existing:
            self._make(name)

    def _make(self, name):
        folder = self.root / "profiles" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "profile.yaml").write_text(f"description: 'old {name}'\n")
        (folder / "SOUL.md").write_text(f"old soul of {name}\n")
        return folder

    def run(self, *args, **kw):
        self.calls.append(args)
        head = args[:2]
        if head == ("profile", "show"):
            folder = self.root / "profiles" / args[2]
            if folder.is_dir():
                return runner.Result(0, f"\nProfile: {args[2]}\nPath:    {folder}\nGateway: stopped\n", "")
            return runner.Result(1, "", f"Error: Profile '{args[2]}' does not exist.")
        if head == ("profile", "create"):
            if "create" in self.fail:
                return runner.Result(1, "", "profile creation failed: " + self.fail_text)
            (self.root / "profiles" / args[2]).exists() or self._make(args[2])
            if self.clone_env is not None and "--clone" in args:
                (self.root / "profiles" / args[2] / ".env").write_text(self.clone_env)
            return runner.Result(0, "created", "")
        if head == ("profile", "describe"):
            return runner.Result(1 if "describe" in self.fail else 0, "", "")
        if head == ("gateway", "restart"):
            return runner.Result(1 if "restart" in self.fail else 0, "", "restart failed" if "restart" in self.fail else "")
        if head == ("kanban", "create"):
            card = f"t_{len(self.cards) + 1}"
            self.cards[card] = args
            return runner.Result(0, json.dumps({"id": card, "status": "ready"}), "")
        if head == ("kanban", "show"):
            return runner.Result(0, json.dumps({"task": {"id": args[2], "status": self.kanban_status}}), "")
        return runner.Result(0, "", "")

    def verbs(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == prefix]


class FakeFlow:
    """Stands in for the GitHub app page: when waited on, the owner has created and installed the apps."""

    instances = []

    def __init__(self, kinds, *, owner, owner_type, app_prefix, store, console, complete=True, **kw):
        self.kinds, self.owner, self.owner_type, self.prefix = tuple(kinds), owner, owner_type, app_prefix
        self.store, self.console, self.complete, self.closed = store, console, complete, False
        self.base_url = "http://" + "127.0.0.1" + ":5555"
        FakeFlow.instances.append(self)

    def wait(self, timeout):
        self.timeout = timeout
        if not self.complete:
            return False
        console_secret = PEM
        self.console.register(console_secret)
        for kind in self.kinds:
            id_name, pem_name, inst_name = apps.github_env_names(kind)
            self.store.put(pem_name, cr.b64(PEM))
            self.store.put(id_name, "4242")
            self.store.put(inst_name, "99")
        return True

    def status(self):
        done = "installed" if self.complete else "pending"
        return {k: done for k in self.kinds}

    def slugs(self):
        return {k: f"{self.prefix}-{k}" for k in self.kinds}

    def close(self):
        self.closed = True


class Prompter:
    """Scripted answers by key; an unknown key takes the default. Records what was asked."""

    def __init__(self, **answers):
        self.answers, self.asked = answers, []

    def _next(self, key, default):
        self.asked.append(key)
        value = self.answers.get(key, default)
        if isinstance(value, list):
            value = value.pop(0) if value else default
        return value

    def text(self, key, question, default=""):
        return self._next(key, default)

    def secret(self, key, question):
        return self._next(key, "")

    def yes_no(self, key, question, default=True):
        return self._next(key, default)


class Rig:
    def __init__(self, test, existing_profiles=(), store=None, fail=(), post=None, flow_complete=True, **hermes_kw):
        self.tmp = Path(tempfile.mkdtemp())
        test.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.hermes = FakeHermes(self.tmp, existing_profiles, fail, **hermes_kw)
        self.store = store or FakeStore()
        self.out = io.StringIO()
        self.console = cr.Console(self.out)
        self.config_path = self.tmp / "hermesq.yaml"
        self.opened = []
        self.sleeps = []
        FakeFlow.instances = []
        self.flow_complete = flow_complete
        self.post = post or self.default_post

    @staticmethod
    def default_post(url, headers, data):
        if "slack.com" in url:
            return 200, {"ok": True, "team": "Octo"}
        return 200, {"access_token": "lin_TOKEN_VALUE_123"}

    def options(self, **kw):
        base = dict(team=TEAM, repos=["octo/app"], linear_teams=[], skip={"github", "slack", "linear"}, yes=True,
                    config=self.config_path, no_restart=True)
        base.update(kw)
        return wiz.Options(**base)

    def run(self, opts=None, prompter=None, **kw):
        opts = opts or self.options()

        def factory(kinds, **fkw):
            return FakeFlow(kinds, complete=self.flow_complete, **fkw)

        return wiz.run_init(opts, hermes=self.hermes, store=self.store, console=self.console, prompter=prompter,
                            flow_factory=factory, open_url=self.opened.append, post=self.post,
                            sleep=self.sleeps.append, clock=self.clock, **kw)

    _now = 0

    def clock(self):
        Rig._now += 1
        return Rig._now

    def everything_written(self):
        """Every byte the wizard could have left behind: output, argv, config, profile files, backups."""
        parts = [self.out.getvalue(), json.dumps(self.hermes.calls)]
        for path in self.tmp.rglob("*"):
            if path.is_file():
                parts.append(path.read_text(errors="replace"))
        return "\n".join(parts)

    def yaml_text(self):
        return self.config_path.read_text()


class NonInteractiveTest(unittest.TestCase):
    def test_creates_every_profile_in_plan_order_then_writes_the_config(self):
        rig = Rig(self)
        self.assertEqual(rig.run(), 0)
        creates = [c[2] for c in rig.hermes.verbs("profile", "create")]
        self.assertEqual(creates, ["manager", "tech-lead", "dev-1", "dev-2", "qa"])
        self.assertTrue(rig.config_path.is_file())

    def test_the_file_it_writes_passes_the_strict_loader_behind_hermes_hermesq_check(self):
        """The file on disk, read back through load_config (unknown keys refused): what `hermes hermesq check` and
        the plugin do with it after the wizard is done."""
        rig = Rig(self)
        self.assertEqual(rig.run(rig.options(linear_teams=["ENG"])), 0)
        cfg = load("config").load_config(rig.config_path, env={})
        self.assertEqual(cfg.github_repos, ("octo/app",))
        self.assertEqual(cfg.linear_teams, ("ENG",))
        self.assertEqual(cfg.router.owner_profile, "manager")
        self.assertEqual(cfg.profile_for("dev-2"), "dev-2")
        self.assertEqual(cfg.profile_for("team"), "role:auto")

    def test_profile_create_uses_the_native_flags_and_one_description_argument(self):
        rig = Rig(self)
        rig.run()
        call = rig.hermes.verbs("profile", "create", "dev-1")[0]
        self.assertIn("--clone", call)
        self.assertIn("--no-alias", call)
        description = call[call.index("--description") + 1]
        self.assertIn("Developer (fullstack)", description)
        self.assertIn("tech-lead", description)
        self.assertNotIn("--clone-from", call)

    def test_clone_from_is_passed_on(self):
        rig = Rig(self)
        rig.run(rig.options(clone_from="base"))
        for call in rig.hermes.verbs("profile", "create"):
            self.assertEqual(call[call.index("--clone-from") + 1], "base")

    def test_each_profile_gets_the_soul_of_its_template(self):
        rig = Rig(self)
        rig.run()
        soul = (rig.tmp / "profiles" / "tech-lead" / "SOUL.md").read_text()
        self.assertIn("# Tech lead", soul)
        self.assertIn("Reports to: `manager`", soul)
        self.assertIn("`dev-1`", soul)
        self.assertIn("# Developer (fullstack)", (rig.tmp / "profiles" / "dev-2" / "SOUL.md").read_text())

    def test_config_is_what_the_router_accepts_and_matches_the_plan(self):
        rig = Rig(self)
        rig.run()
        expected = team.build_config(team.plan_team(team.parse_team(TEAM), team.load_templates()), repos=["octo/app"])
        self.assertTrue(rig.yaml_text().startswith("# "))
        self.assertTrue(rig.yaml_text().endswith(team.dump_yaml(expected)))
        self.assertIsNotNone(RouterConfig.from_mapping(expected).distribution)

    def test_the_run_prints_the_plan_with_the_reporting_lines(self):
        rig = Rig(self)
        rig.run()
        out = rig.out.getvalue()
        self.assertIn("dev-1", out)
        self.assertIn("reports to tech-lead", out)
        self.assertIn("manager", out)

    def test_no_questions_are_asked_without_a_prompter(self):
        rig = Rig(self)
        self.assertEqual(rig.run(prompter=None), 0)

    def test_missing_team_is_a_usage_error_naming_the_flag(self):
        rig = Rig(self)
        self.assertEqual(rig.run(rig.options(team="")), 2)
        self.assertIn("--team", rig.out.getvalue())
        self.assertEqual(rig.hermes.verbs("profile", "create"), [])

    def test_missing_source_is_a_usage_error_naming_the_flags(self):
        rig = Rig(self)
        self.assertEqual(rig.run(rig.options(repos=[], linear_teams=[])), 2)
        self.assertIn("--repo", rig.out.getvalue())

    def test_a_bad_team_is_reported_and_nothing_is_touched(self):
        rig = Rig(self)
        self.assertEqual(rig.run(rig.options(team="wizard=1")), 2)
        self.assertIn("wizard", rig.out.getvalue())
        self.assertEqual(rig.hermes.calls, [])
        self.assertFalse(rig.config_path.exists())


class SafetyTest(unittest.TestCase):
    def test_existing_profile_is_never_overwritten_and_nothing_else_happens(self):
        rig = Rig(self, existing_profiles=["dev-2"])
        self.assertEqual(rig.run(), 2)
        out = rig.out.getvalue()
        self.assertIn("dev-2", out)
        self.assertIn("--adopt", out)
        self.assertIn("--prefix", out)
        self.assertEqual(rig.hermes.verbs("profile", "create"), [])
        self.assertFalse(rig.config_path.exists())
        self.assertEqual((rig.tmp / "profiles" / "dev-2" / "SOUL.md").read_text(), "old soul of dev-2\n")

    def test_existing_config_is_not_replaced_without_force(self):
        rig = Rig(self)
        rig.config_path.write_text("mine: true\n")
        self.assertEqual(rig.run(), 2)
        self.assertIn("--force", rig.out.getvalue())
        self.assertEqual(rig.config_path.read_text(), "mine: true\n")
        self.assertEqual(rig.hermes.verbs("profile", "create"), [])

    def test_force_keeps_a_backup_of_the_old_config(self):
        rig = Rig(self)
        rig.config_path.write_text("mine: true\n")
        self.assertEqual(rig.run(rig.options(force=True)), 0)
        backups = list(rig.tmp.glob("hermesq.yaml.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "mine: true\n")
        self.assertIn("interval_seconds", rig.yaml_text())

    def test_the_config_is_swapped_in_whole_and_leaves_no_temp_file(self):
        rig = Rig(self)
        with unittest.mock.patch("os.replace", wraps=os.replace) as replace:
            self.assertEqual(rig.run(), 0)
        self.assertEqual(replace.call_count, 1)
        source, target = replace.call_args.args
        self.assertEqual(Path(target), rig.config_path)
        self.assertNotEqual(Path(source), rig.config_path)
        self.assertEqual(list(rig.tmp.glob(".hermesq.yaml*")), [])

    def test_dry_run_changes_nothing(self):
        rig = Rig(self)
        self.assertEqual(rig.run(rig.options(dry_run=True)), 0)
        self.assertEqual(rig.hermes.calls, [])
        self.assertFalse(rig.config_path.exists())
        self.assertIn("dry run", rig.out.getvalue().lower())
        self.assertIn("distribution:", rig.out.getvalue())

    def test_a_failed_profile_stops_the_run_and_says_what_exists(self):
        rig = Rig(self, fail=["create"])
        self.assertEqual(rig.run(), 1)
        self.assertIn("boom", rig.out.getvalue())
        self.assertFalse(rig.config_path.exists())
        self.assertEqual(len(rig.hermes.verbs("profile", "create")), 1)

    def test_a_config_folder_that_does_not_exist_is_caught_before_any_profile_is_created(self):
        rig = Rig(self)
        bad = rig.tmp / "no-such-dir" / "deeper" / "hermesq.yaml"
        self.assertEqual(rig.run(rig.options(config=bad)), 2)
        self.assertIn("hermesq.yaml", rig.out.getvalue())
        self.assertEqual(rig.hermes.verbs("profile", "create"), [])

    def test_a_soul_path_is_required_to_write_a_soul(self):
        rig = Rig(self)
        original = rig.hermes.run

        def no_path(*args, **kw):
            res = original(*args, **kw)
            if args[:2] == ("profile", "show") and res.ok and rig.hermes.verbs("profile", "create"):
                return runner.Result(0, "Profile: x\n", "")
            return res

        rig.hermes.run = no_path
        self.assertEqual(rig.run(), 1)
        self.assertIn("Path", rig.out.getvalue())


class AdoptTest(unittest.TestCase):
    def test_an_adopted_profile_gets_a_description_and_a_backup_not_a_new_soul(self):
        rig = Rig(self, existing_profiles=["legacy"])
        self.assertEqual(rig.run(rig.options(team="dev=1,qa=1", adopt={"legacy": "qa"})), 0)
        self.assertEqual([c[2] for c in rig.hermes.verbs("profile", "create")], ["dev", "qa"])
        describe = rig.hermes.verbs("profile", "describe", "legacy")[0]
        self.assertIn("QA engineer", describe[describe.index("--text") + 1])
        backups = list((rig.tmp / "profiles" / "legacy").glob("profile.yaml.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "description: 'old legacy'\n")
        self.assertEqual((rig.tmp / "profiles" / "legacy" / "profile.yaml").read_text(), "description: 'old legacy'\n")
        self.assertEqual((rig.tmp / "profiles" / "legacy" / "SOUL.md").read_text(), "old soul of legacy\n")

    def test_the_adopted_profile_joins_the_pools_in_the_config(self):
        rig = Rig(self, existing_profiles=["legacy"])
        rig.run(rig.options(team="dev=1,qa=1", adopt={"legacy": "qa"}))
        self.assertIn('"legacy"', rig.yaml_text())

    def test_adopting_a_missing_profile_is_refused_before_anything_happens(self):
        rig = Rig(self)
        self.assertEqual(rig.run(rig.options(adopt={"ghost": "qa"})), 2)
        self.assertIn("ghost", rig.out.getvalue())
        self.assertEqual(rig.hermes.verbs("profile", "create"), [])


class InteractiveTest(unittest.TestCase):
    def answers(self, **extra):
        base = dict(team=TEAM, repos="octo/app", linear_teams="", github_owner="octo", github_owner_type="org",
                    app_prefix="octo", proceed=True, slack=False, linear=False)
        base.update(extra)
        return Prompter(**base)

    def test_interactive_gives_the_same_config_and_profiles_as_the_flags(self):
        flags = Rig(self)
        flags.run(flags.options(skip={"github", "slack", "linear"}))
        asked = Rig(self)
        opts = wiz.Options(config=asked.config_path, no_restart=True)
        self.assertEqual(asked.run(opts, prompter=self.answers()), 0)
        self.assertEqual(asked.yaml_text(), flags.yaml_text())
        self.assertEqual(asked.hermes.verbs("profile", "create"), flags.hermes.verbs("profile", "create"))
        souls = lambda r: {p.parent.name: p.read_text() for p in (r.tmp / "profiles").glob("*/SOUL.md")}
        self.assertEqual(souls(asked), souls(flags))

    def test_arguments_given_are_not_asked_again(self):
        rig = Rig(self)
        prompter = self.answers()
        rig.run(rig.options(yes=False, linear_teams=["ENG"], skip={"github", "slack", "linear"}), prompter=prompter)
        for key in ("team", "repos", "linear_teams"):
            self.assertNotIn(key, prompter.asked)

    def test_declining_at_the_end_changes_nothing(self):
        rig = Rig(self)
        opts = wiz.Options(config=rig.config_path, no_restart=True)
        self.assertEqual(rig.run(opts, prompter=self.answers(proceed=False)), 0)
        self.assertEqual(rig.hermes.verbs("profile", "create"), [])
        self.assertFalse(rig.config_path.exists())

    def test_an_invalid_answer_is_asked_again_up_to_three_times(self):
        rig = Rig(self)
        opts = wiz.Options(config=rig.config_path, no_restart=True)
        prompter = self.answers(team=["wizard=1", "dev=0", TEAM])
        self.assertEqual(rig.run(opts, prompter=prompter), 0)
        self.assertEqual(prompter.asked.count("team"), 3)

    def test_three_invalid_answers_end_the_run(self):
        rig = Rig(self)
        opts = wiz.Options(config=rig.config_path, no_restart=True)
        self.assertEqual(rig.run(opts, prompter=self.answers(team=["x=1", "y=1", "z=1"])), 2)
        self.assertEqual(rig.hermes.verbs("profile", "create"), [])


class ServicesTest(unittest.TestCase):
    def interactive_opts(self, rig, **kw):
        return rig.options(yes=False, skip=kw.pop("skip", set()), linear_teams=kw.pop("linear_teams", ["ENG"]),
                           github_owner="octo", github_owner_type="org", app_prefix="octo", **kw)

    def prompter(self, **extra):
        base = dict(proceed=True, slack=True, linear=True, slack_bot_token=SLACK_BOT, slack_app_token=SLACK_APP,
                    slack_user="U012ABCDE", linear_client_id="cid-123456", linear_client_secret=LINEAR_VALUE)
        base.update(extra)
        return Prompter(**base)

    def test_the_full_interactive_run_stores_every_credential_and_leaks_none(self):
        rig = Rig(self)
        self.assertEqual(rig.run(self.interactive_opts(rig), prompter=self.prompter()), 0)
        stored = set(rig.store.values)
        for name in ("HERMESQ_GITHUB_AUTHOR_APP_PEM_B64", "HERMESQ_GITHUB_REVIEWER_APP_ID", "SLACK_BOT_TOKEN",
                     "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS", "LINEAR_CLIENT_ID", "LINEAR_CLIENT_SECRET"):
            self.assertIn(name, stored)
        self.assertEqual(rig.store.values["SLACK_BOT_TOKEN"], SLACK_BOT)
        everything = rig.everything_written()
        for secret in SECRETS:
            self.assertNotIn(secret, everything, secret[:12])

    def test_an_error_text_that_echoes_a_typed_credential_is_masked(self):
        rig = Rig(self, fail=["create"], fail_text=f"could not copy settings that held {SLACK_BOT} and {LINEAR_VALUE}")
        opts = self.interactive_opts(rig, skip={"github"})
        self.assertEqual(rig.run(opts, prompter=self.prompter()), 1)
        shown = rig.out.getvalue()
        self.assertIn("could not copy settings", shown)
        self.assertNotIn(SLACK_BOT, shown)
        self.assertNotIn(LINEAR_VALUE, shown)

    def test_the_github_page_is_opened_and_closed(self):
        rig = Rig(self)
        rig.run(self.interactive_opts(rig, skip={"slack", "linear"}), prompter=self.prompter())
        (flow,) = FakeFlow.instances
        self.assertEqual(flow.kinds, ("author", "reviewer"))
        self.assertEqual((flow.owner, flow.owner_type, flow.prefix), ("octo", "org", "octo"))
        self.assertTrue(flow.closed)
        self.assertIn("http://" + "127.0.0.1" + ":5555", rig.opened)

    def test_apps_that_already_have_credentials_are_kept(self):
        names = [n for k in ("author", "reviewer") for n in apps.github_env_names(k)]
        rig = Rig(self, store=FakeStore(existing=names))
        rig.run(self.interactive_opts(rig, skip={"slack", "linear"}), prompter=self.prompter())
        self.assertEqual(FakeFlow.instances, [])
        self.assertIn("kept", rig.out.getvalue())

    def test_only_the_missing_app_is_created(self):
        have = list(apps.github_env_names("author"))
        rig = Rig(self, store=FakeStore(existing=have))
        rig.run(self.interactive_opts(rig, skip={"slack", "linear"}), prompter=self.prompter())
        self.assertEqual(FakeFlow.instances[0].kinds, ("reviewer",))

    def test_an_incomplete_github_flow_is_reported_not_fatal(self):
        rig = Rig(self, flow_complete=False)
        self.assertEqual(rig.run(self.interactive_opts(rig, skip={"slack", "linear"}), prompter=self.prompter()), 0)
        self.assertIn("not finished", rig.out.getvalue())
        self.assertTrue(FakeFlow.instances[0].closed)

    def test_non_interactive_never_opens_a_browser_or_asks_and_lists_what_is_missing(self):
        rig = Rig(self)
        self.assertEqual(rig.run(rig.options(skip=set(), linear_teams=["ENG"], github_owner="octo")), 0)
        self.assertEqual(FakeFlow.instances, [])
        self.assertEqual(rig.opened, [])
        out = rig.out.getvalue()
        for name in ("SLACK_BOT_TOKEN", "LINEAR_CLIENT_SECRET", "HERMESQ_GITHUB_AUTHOR_APP_PEM_B64"):
            self.assertIn(name, out)
        self.assertEqual(rig.store.puts, [])

    def test_secret_refs_link_instead_of_storing(self):
        rig = Rig(self)
        ref = {"SLACK_BOT_TOKEN": "op://Team/Slack/bot", "LINEAR_CLIENT_SECRET": "op://Team/Linear/secret"}
        rig.run(rig.options(skip=set(), linear_teams=["ENG"], github_owner="octo", secret_refs=ref))
        self.assertEqual(rig.store.linked, ref)
        self.assertEqual(rig.store.puts, [])

    def test_a_bad_secret_ref_is_a_usage_error(self):
        rig = Rig(self)
        self.assertEqual(rig.run(rig.options(secret_refs={"slack_bot_token": "x"})), 2)
        self.assertEqual(rig.run(rig.options(secret_refs={"SLACK_BOT_TOKEN": "xoxb-real-token"})), 2)
        self.assertNotIn("xoxb-real-token", rig.out.getvalue())

    # -- Slack ----------------------------------------------------------------------------------------

    def slack_opts(self, rig):
        return self.interactive_opts(rig, skip={"github", "linear"})

    def test_slack_shows_the_manifest_url_and_stores_after_the_check(self):
        rig = Rig(self)
        rig.run(self.slack_opts(rig), prompter=self.prompter())
        self.assertTrue(any(u.startswith("https://api.slack.com/apps?new_app=1&manifest_json=") for u in rig.opened))
        self.assertEqual(rig.store.values["SLACK_ALLOWED_USERS"], "U012ABCDE")
        self.assertIn("workspace Octo", rig.out.getvalue())

    def test_a_token_of_the_wrong_shape_is_asked_again(self):
        rig = Rig(self)
        prompter = self.prompter(slack_bot_token=["xapp-wrong-kind-of-token", "hello", SLACK_BOT])
        rig.run(self.slack_opts(rig), prompter=prompter)
        self.assertEqual(prompter.asked.count("slack_bot_token"), 3)
        self.assertEqual(rig.store.values["SLACK_BOT_TOKEN"], SLACK_BOT)
        self.assertNotIn("xapp-wrong-kind-of-token", rig.everything_written())

    def test_a_token_slack_refuses_is_not_stored(self):
        def post(url, headers, data):
            return 200, {"ok": False, "error": "invalid_auth"}

        rig = Rig(self, post=post)
        rig.run(self.slack_opts(rig), prompter=self.prompter())
        self.assertNotIn("SLACK_BOT_TOKEN", rig.store.values)
        self.assertIn("invalid_auth", rig.out.getvalue())
        self.assertIn("Slack was not set up", rig.out.getvalue())

    def test_slack_can_be_declined(self):
        rig = Rig(self)
        rig.run(self.slack_opts(rig), prompter=self.prompter(slack=False))
        self.assertEqual(rig.opened, [])
        self.assertNotIn("SLACK_BOT_TOKEN", rig.store.values)

    def test_an_invalid_user_id_is_asked_again(self):
        rig = Rig(self)
        prompter = self.prompter(slack_user=["alice", "U012ABCDE"])
        rig.run(self.slack_opts(rig), prompter=prompter)
        self.assertEqual(rig.store.values["SLACK_ALLOWED_USERS"], "U012ABCDE")

    def test_slack_is_not_set_up_without_the_member_who_may_talk_to_the_bot(self):
        # No allowlist is not "closed" for the wizard to rely on: the member id is required, and nothing is
        # stored until it is given (Review of #19).
        for answer in ("", "alice"):
            rig = Rig(self)
            rig.run(self.slack_opts(rig), prompter=self.prompter(slack_user=answer))
            for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS"):
                self.assertNotIn(name, rig.store.values, (answer, name))
            self.assertIn("Slack was not set up", rig.out.getvalue())
            self.assertIn("member id", rig.out.getvalue())

    def test_the_member_id_is_a_missing_credential_like_the_tokens(self):
        rig = Rig(self)
        rig.run(rig.options(skip={"github", "linear"}))
        self.assertIn("SLACK_ALLOWED_USERS", rig.out.getvalue())

    # -- Linear ---------------------------------------------------------------------------------------

    def linear_opts(self, rig):
        return self.interactive_opts(rig, skip={"github", "slack"})

    def test_linear_shows_the_values_to_paste_then_checks_and_stores(self):
        rig = Rig(self)
        rig.run(self.linear_opts(rig), prompter=self.prompter())
        out = rig.out.getvalue()
        self.assertIn("https://linear.app/settings/api/applications/new", out)
        self.assertIn("client credentials", out.lower())
        self.assertEqual(rig.store.values["LINEAR_CLIENT_ID"], "cid-123456")
        self.assertEqual(rig.store.values["LINEAR_CLIENT_SECRET"], LINEAR_VALUE)
        self.assertIn("Linear accepted", out)

    def test_linear_that_refuses_the_app_is_not_stored(self):
        def post(url, headers, data):
            return 400, {"error": "invalid_client"}

        rig = Rig(self, post=post)
        rig.run(self.linear_opts(rig), prompter=self.prompter())
        self.assertNotIn("LINEAR_CLIENT_SECRET", rig.store.values)
        self.assertIn("invalid_client", rig.out.getvalue())
        self.assertIn("Linear was not set up", rig.out.getvalue())

    def test_a_linear_secret_typed_twice_is_asked_again_until_it_works(self):
        answers = iter([(400, {"error": "invalid_client"}), (200, {"access_token": "t"})])
        rig = Rig(self, post=lambda url, headers, data: next(answers))
        rig.run(self.linear_opts(rig), prompter=self.prompter(linear_client_secret=["BADSECRET0123", LINEAR_VALUE]))
        self.assertEqual(rig.store.values["LINEAR_CLIENT_SECRET"], LINEAR_VALUE)
        self.assertNotIn("BADSECRET0123", rig.everything_written())


GATEWAY_ENV = "\n".join([
    "OPENAI_API_KEY=model-key-the-agents-need",
    *(f"{name}=VALUE-{name}" for name in (
        "HERMESQ_GITHUB_AUTHOR_APP_ID", "HERMESQ_GITHUB_AUTHOR_APP_PEM_B64", "HERMESQ_GITHUB_AUTHOR_INSTALLATION_ID",
        "HERMESQ_GITHUB_REVIEWER_APP_ID", "HERMESQ_GITHUB_REVIEWER_APP_PEM_B64", "HERMESQ_GITHUB_REVIEWER_INSTALLATION_ID",
        "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS", "LINEAR_CLIENT_ID", "LINEAR_CLIENT_SECRET",
        "HERMESQ_SECRET")),
    "export LINEAR_CLIENT_SECRET=VALUE-exported",
    "# a comment that mentions LINEAR_CLIENT_SECRET=nothing",
    "TERMINAL_CWD=/work", ""])
CREDENTIAL_NAMES = {line.split("=", 1)[0].replace("export ", "") for line in GATEWAY_ENV.splitlines()
                    if "=" in line and not line.startswith(("#", "OPENAI", "TERMINAL"))}


def env_names(path):
    return {line.split("=", 1)[0].replace("export ", "").strip() for line in path.read_text().splitlines()
            if "=" in line and not line.lstrip().startswith("#")}


class AgentProfilesHoldNoCredentialsTest(unittest.TestCase):
    """`hermes profile create --clone` copies the .env of the active profile, where the wizard keeps the apps' keys.
    An agent that can read its own .env or its environment could author and approve its own pull request, so
    the new profiles must come out without any credential of the wizard (Review of #19)."""

    def test_no_new_profile_keeps_a_credential_of_the_wizard_after_the_clone(self):
        rig = Rig(self, clone_env=GATEWAY_ENV)
        self.assertEqual(rig.run(), 0)
        for name in ("manager", "tech-lead", "dev-1", "dev-2", "qa"):
            env = rig.tmp / "profiles" / name / ".env"
            self.assertTrue(env.is_file(), name)
            self.assertEqual(env_names(env) & (CREDENTIAL_NAMES | {"HERMESQ_SECRET"}), set(), name)
            self.assertNotIn("VALUE-", env.read_text(), name)

    def test_what_the_agents_need_survives_the_cleaning(self):
        rig = Rig(self, clone_env=GATEWAY_ENV)
        rig.run()
        text = (rig.tmp / "profiles" / "dev-1" / ".env").read_text()
        self.assertIn("OPENAI_API_KEY=model-key-the-agents-need", text)
        self.assertIn("TERMINAL_CWD=/work", text)
        self.assertEqual((rig.tmp / "profiles" / "dev-1" / ".env").stat().st_mode & 0o777, 0o600)

    def test_a_profile_cloned_from_another_one_is_cleaned_the_same_way(self):
        rig = Rig(self, clone_env=GATEWAY_ENV)
        rig.run(rig.options(clone_from="base"))
        self.assertEqual(env_names(rig.tmp / "profiles" / "qa" / ".env") & CREDENTIAL_NAMES, set())

    def test_the_credentials_stay_where_the_wizard_put_them(self):
        names = [n for k in ("author", "reviewer") for n in apps.github_env_names(k)]
        rig = Rig(self, store=FakeStore(existing=names), clone_env=GATEWAY_ENV)
        rig.run()
        for name in names:
            self.assertTrue(rig.store.has(name), name)

    def test_a_clean_that_cannot_be_done_stops_the_run_instead_of_leaving_a_key_behind(self):
        rig = Rig(self, clone_env=GATEWAY_ENV)
        original = rig.hermes.run

        def run(*args, **kw):
            result = original(*args, **kw)
            if args[:2] == ("profile", "create"):  # the .env turns into something that cannot be rewritten
                env = rig.tmp / "profiles" / args[2] / ".env"
                env.unlink()
                env.mkdir()
            return result

        rig.hermes.run = run
        self.assertEqual(rig.run(), 1)
        self.assertIn("manager", rig.out.getvalue())
        self.assertFalse(rig.config_path.exists())

    def test_an_adopted_profile_is_not_edited_but_the_wizard_says_it_holds_credentials(self):
        rig = Rig(self, existing_profiles=["legacy"])
        env = rig.tmp / "profiles" / "legacy" / ".env"
        env.write_text("LINEAR_CLIENT_SECRET=VALUE-adopted\nOTHER=1\n")
        self.assertEqual(rig.run(rig.options(team="dev=1,qa=1", adopt={"legacy": "qa"})), 0)
        self.assertEqual(env.read_text(), "LINEAR_CLIENT_SECRET=VALUE-adopted\nOTHER=1\n")  # never edited: the owner's profile
        shown = rig.out.getvalue()
        self.assertIn("legacy holds", shown)
        self.assertIn("LINEAR_CLIENT_SECRET", shown)
        self.assertNotIn("VALUE-adopted", shown)

    def test_the_plugin_manifest_declares_every_secret_so_hermes_cuts_it_from_the_tools(self):
        manifest = (Path(wiz.__file__).parent / "plugin.yaml").read_text()
        self.assertIn("HERMESQ_GITHUB_AUTHOR_APP_PEM_B64", wiz.SECRET_NAMES)
        self.assertIn("LINEAR_CLIENT_SECRET", wiz.SECRET_NAMES)
        for name in wiz.SECRET_NAMES:
            if name in wiz.CORE_SECRETS:
                continue  # Hermes already treats the SLACK_* tokens as secrets
            block = manifest.split(f"- name: {name}\n", 1)
            self.assertEqual(len(block), 2, f"{name} is not declared in plugin.yaml")
            entry = block[1].split("\n  - name:", 1)[0]
            self.assertRegex(entry, r"password: true", name)


class AppLoginsTest(unittest.TestCase):
    """The router's anti-echo and `reviewer is never the author` look at the actor's login. The wizard does not
    map the apps' bot logins (one author app serves a whole pool of profiles), so it says so and names them."""

    def test_the_wizard_names_the_bot_logins_and_says_they_are_not_mapped(self):
        rig = Rig(self)
        opts = rig.options(yes=False, skip={"slack", "linear"}, github_owner="octo", app_prefix="octo")
        rig.run(opts, prompter=Prompter(proceed=True, github=True))
        out = rig.out.getvalue()
        self.assertIn("octo-author[bot]", out)
        self.assertIn("octo-reviewer[bot]", out)
        self.assertRegex(out, r"not mapped|does not map")
        self.assertIn("profiles:", out)

    def test_without_apps_created_here_the_note_still_explains_the_mapping(self):
        rig = Rig(self)
        rig.run()
        self.assertRegex(rig.out.getvalue(), r"not mapped|does not map")


class TokenAdviceTest(unittest.TestCase):
    def test_polling_is_advised_a_read_only_reviewer_installation_token_not_the_authors(self):
        rig = Rig(self)
        rig.run()
        out = rig.out.getvalue()
        self.assertRegex(out, r"reviewer")
        self.assertRegex(out, r"contents: read|read-only|read only")
        self.assertNotIn("installation token of the author", out)


class FinishTest(unittest.TestCase):
    def test_the_gateway_restart_is_the_last_step_and_can_be_skipped(self):
        rig = Rig(self)
        rig.run(rig.options(no_restart=False))
        self.assertEqual(rig.hermes.calls[-1], ("gateway", "restart"))
        self.assertTrue(rig.config_path.exists())
        other = Rig(self)
        other.run(other.options(no_restart=True))
        self.assertEqual(other.hermes.verbs("gateway", "restart"), [])

    def test_a_failed_restart_is_a_warning_with_the_command_to_run(self):
        rig = Rig(self, fail=["restart"])
        self.assertEqual(rig.run(rig.options(no_restart=False)), 0)
        self.assertIn("hermes gateway restart", rig.out.getvalue())

    def test_prove_sends_one_card_per_profile_and_waits_for_each(self):
        rig = Rig(self)
        self.assertEqual(rig.run(rig.options(prove=True)), 0)
        cards = list(rig.hermes.cards.values())
        self.assertEqual([c[c.index("--assignee") + 1] for c in cards], ["manager", "tech-lead", "dev-1", "dev-2", "qa"])
        for card in cards:
            self.assertIn("--idempotency-key", card)
        self.assertIn("5/5", rig.out.getvalue())

    def test_prove_that_gets_no_answer_says_which_profiles_stayed_silent(self):
        rig = Rig(self, kanban_status="ready")
        self.assertEqual(rig.run(rig.options(prove=True, prove_timeout=30)), 3)
        out = rig.out.getvalue()
        self.assertIn("0/5", out)
        self.assertIn("dev-1", out)
        self.assertTrue(rig.sleeps)

    def test_prove_is_off_by_default(self):
        rig = Rig(self)
        rig.run()
        self.assertEqual(rig.hermes.verbs("kanban"), [])


class RoutedByTheWizardConfigTest(unittest.TestCase):
    """The config the wizard writes drives the real router: this is the issue's end-to-end case
    (init with a manager, 2 devs and a qa -> a card goes to the least loaded dev) without a container."""

    def setUp(self):
        from test_router import FakeKanban
        events, rt, st = load("events"), load("router"), load("state")
        self.events = events
        plan = team.plan_team(team.parse_team("manager=1,tech-lead=1,dev=2,qa=1,security=1"), team.load_templates())
        config = RouterConfig.from_mapping(team.build_config(plan, repos=["octo/app"]))
        handle, path = tempfile.mkstemp(suffix=".sqlite3")
        os.close(handle)
        self.path = Path(path)
        self.addCleanup(self.path.unlink, missing_ok=True)
        self.db = st.RouterState(self.path)
        self.addCleanup(self.db.close)
        self.kanban = FakeKanban()
        self.router = rt.Router(config, self.db, self.kanban, clock=lambda: 1_800_000)

    def event(self, **kw):
        base = dict(source="github", id="e1", thread_key="github:octo/app#7", kind="assigned", actor="the-human",
                    mentions=("team",), url="https://github.com/octo/app/issues/7", excerpt="please look", trusted=True)
        base.update(kw)
        return self.events.Event(**base)

    def busy(self, profile, n):
        for i in range(n):
            self.kanban.create_card(title="x", body="", assignee=profile, thread_key=f"busy:{profile}:{i}")

    def assignee(self, thread="github:octo/app#7"):
        return self.kanban.cards[self.db.thread_task(thread)]["assignee"]

    def test_a_card_for_the_team_goes_to_the_least_loaded_dev(self):
        self.busy("dev-1", 2)
        self.assertEqual(self.router.route(self.event()), "created")
        self.assertEqual(self.assignee(), "dev-2")

    def test_a_security_label_goes_to_the_security_profile(self):
        self.router.route(self.event(labels=("security",)))
        self.assertEqual(self.assignee(), "security")

    def test_a_pull_request_by_a_dev_is_reviewed_by_qa_and_never_by_its_author(self):
        review = self.event(kind="review_requested", actor="dev-1", mentions=(), paths=("src/app.py",),
                            url="https://github.com/octo/app/pull/7")
        self.assertEqual(self.router.route(review), "review")
        self.assertEqual(self.assignee(), "qa")
        self.assertNotIn("dev-1", [c["assignee"] for c in self.kanban.cards.values()])

    def test_a_mention_of_a_role_reaches_its_pool_and_of_a_profile_that_profile(self):
        self.router.route(self.event(mentions=("qa",), id="a", thread_key="github:octo/app#8"))
        self.assertEqual(self.assignee("github:octo/app#8"), "qa")
        self.router.route(self.event(mentions=("dev-2",), id="b", thread_key="github:octo/app#9"))
        self.assertEqual(self.assignee("github:octo/app#9"), "dev-2")


class ArgsTest(unittest.TestCase):
    def parse(self, *argv):
        parser = argparse.ArgumentParser()
        wiz.add_init_parser(parser.add_subparsers(dest="cmd"))
        return wiz.options_from_args(parser.parse_args(["init", *argv]))

    def test_flags_become_options(self):
        o = self.parse("--team", TEAM, "--repo", "a/b", "--repo", "c/d", "--linear-team", "ENG", "--prefix", "acme",
                       "--adopt", "old=qa", "--skip", "slack", "--skip", "linear", "--secret-ref", "SLACK_BOT_TOKEN=op://a/b/c",
                       "--interval", "45", "--yes", "--dry-run", "--no-restart", "--prove", "--force", "--clone-from", "base",
                       "--github-owner", "octo", "--github-owner-type", "user", "--app-prefix", "octo", "--config", "/tmp/x.yaml")
        self.assertEqual((o.team, o.repos, o.linear_teams, o.prefix), (TEAM, ["a/b", "c/d"], ["ENG"], "acme"))
        self.assertEqual(o.adopt, {"old": "qa"})
        self.assertEqual(o.skip, {"slack", "linear"})
        self.assertEqual(o.secret_refs, {"SLACK_BOT_TOKEN": "op://a/b/c"})
        self.assertEqual((o.interval, o.yes, o.dry_run, o.no_restart, o.prove, o.force), (45, True, True, True, True, True))
        self.assertEqual((o.clone_from, o.github_owner, o.github_owner_type, o.app_prefix), ("base", "octo", "user", "octo"))
        self.assertEqual(o.config, Path("/tmp/x.yaml"))

    def test_defaults_ask_nothing_of_the_run(self):
        o = self.parse()
        self.assertEqual((o.team, o.repos, o.skip, o.interval, o.yes), ("", [], set(), 60, False))
        self.assertEqual(o.github_owner_type, "org")

    def test_malformed_pairs_and_unknown_services_exit_with_a_usage_error(self):
        for bad in (["--adopt", "noequals"], ["--secret-ref", "noequals"], ["--skip", "email"], ["--interval", "x"],
                    ["--github-owner-type", "team"]):
            with self.assertRaises(SystemExit, msg=bad), unittest.mock.patch("sys.stderr", io.StringIO()):
                self.parse(*bad)


if __name__ == "__main__":
    import unittest.mock  # noqa: F401
    unittest.main()
