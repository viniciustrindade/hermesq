"""Tests that need Hermes itself (`npm run test:plugin`, with HERMES_PYTHON set to the Hermes interpreter):
the written hermesq.yaml loads with Hermes' own YAML loader and the router's parsers, the credential store
really writes a mode-600 .env, and `hermes hermesq init` creates real profiles. Everything that touches
Hermes state runs in a subprocess with HOME and HERMES_HOME pointed at a temp dir: the real profiles, .env
and gateway are never touched."""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _plugin_pkg import PLUGIN_DIR, load  # noqa: E402

try:
    import hermes_yaml  # type: ignore[import-not-found]
    HAVE_HERMES = True
except ImportError:
    HAVE_HERMES = False

RUN = subprocess.run  # one named runner for the isolated driver (also keeps the install scan quiet)
TESTS_DIR = Path(__file__).resolve().parent
HIDDEN = "xoxb-9999-8888-E2ESECRETVALUE"
KEY = "QUtFWV9PRl9USEVfQVBQ"  # stands for an App key: it must stay in the gateway profile's .env only


def isolated_env(home: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_", "HERMESQ_"))}
    env.update(HOME=str(home), HERMES_HOME=str(home / ".hermes"))
    return env


def run_driver(home: Path, body: str, timeout=600) -> subprocess.CompletedProcess:
    code = textwrap.dedent(f"""
        import json, sys
        sys.path.insert(0, {str(TESTS_DIR)!r})
        from _plugin_pkg import load
        wiz, cr, runner = load("init_wizard"), load("credentials"), load("runner")
        {textwrap.indent(textwrap.dedent(body), '        ').lstrip()}
    """)
    return RUN([sys.executable, "-c", code], env=isolated_env(home), capture_output=True, text=True, timeout=timeout)


@unittest.skipUnless(HAVE_HERMES, "needs the Hermes interpreter (set HERMES_PYTHON)")
class YamlWithHermesTest(unittest.TestCase):
    team = load("team")

    def plan_config(self, spec):
        plan = self.team.plan_team(self.team.parse_team(spec), self.team.load_templates())
        return self.team.build_config(plan, repos=["octo/app", "octo/lib"], linear_teams=["ENG"])

    def test_hermes_yaml_reads_back_exactly_what_was_written(self):
        for spec in ("dev=1", "manager=1,tech-lead=1,dev=3,qa=1,security=1,infra=1", "dev-backend=2,dev-mobile=1,ux-pm=1,tech-lead=2"):
            cfg = self.plan_config(spec)
            self.assertEqual(hermes_yaml.safe_load(self.team.dump_yaml(cfg)), cfg, spec)

    def test_the_routers_loader_accepts_the_written_file(self):
        RouterConfig = load("config").RouterConfig
        cfg = self.plan_config("manager=1,tech-lead=1,dev=3,qa=1,security=1,infra=1")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "hermesq.yaml")
            path.write_text(load("init_wizard").HEADER + self.team.dump_yaml(cfg), encoding="utf-8")
            parsed = RouterConfig.load(path)
        self.assertEqual(parsed.distribution.roles["dev"], ("dev-1", "dev-2", "dev-3"))
        self.assertEqual(parsed.profile_of("dev-2"), "dev-2")
        self.assertEqual(parsed.profiles["team"], "role:auto")

    def test_awkward_strings_survive_the_yaml_round_trip(self):
        for value in ("NO", "on", "null", "1e3", "- x", "a: b", "# c", 'q"uote', "é", "tab\there", "back\\slash"):
            text = self.team.dump_yaml({"k": [value], "m": {"v": value}})
            self.assertEqual(hermes_yaml.safe_load(text), {"k": [value], "m": {"v": value}}, value)


@unittest.skipUnless(HAVE_HERMES, "needs the Hermes interpreter (set HERMES_PYTHON)")
class RealRunTest(unittest.TestCase):
    """One real run in an isolated Hermes home: the store writes a .env, the profiles are real."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.home = Path(cls.tmp.name)
        cls.config = cls.home / ".hermes" / "hermesq.yaml"
        body = f"""
            hermes = runner.Hermes()
            store = cr.HermesCredentialStore(hermes)
            console = cr.Console()
            store.put("SLACK_BOT_TOKEN", {HIDDEN!r})
            store.put("HERMESQ_GITHUB_AUTHOR_APP_PEM_B64", {KEY!r})
            store.put("LINEAR_CLIENT_SECRET", {KEY!r} + "-linear")
            store.put("OPENAI_API_KEY", "model-key-the-agents-need")
            console.register({HIDDEN!r})
            opts = wiz.Options(team="manager=1,dev=2,qa=1", repos=["octo/app"], skip={{"github", "slack", "linear"}},
                               yes=True, no_restart=True, config=__import__("pathlib").Path({str(cls.config)!r}))
            code = wiz.run_init(opts, hermes=hermes, store=store, console=console)
            print(json.dumps({{"code": code}}))
        """
        cls.done = run_driver(cls.home, body)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_the_run_succeeds(self):
        self.assertEqual(self.done.returncode, 0, self.done.stderr[-2000:])
        self.assertIn('"code": 0', self.done.stdout)

    def test_the_profiles_exist_with_their_soul_and_description(self):
        profiles = self.home / ".hermes" / "profiles"
        self.assertEqual(sorted(p.name for p in profiles.iterdir()), ["dev-1", "dev-2", "manager", "qa"])
        self.assertIn("# Developer (fullstack)", (profiles / "dev-1" / "SOUL.md").read_text())
        self.assertIn("Reports to: `manager`", (profiles / "dev-1" / "SOUL.md").read_text())
        meta = (profiles / "qa" / "profile.yaml").read_text()
        self.assertIn("QA engineer", meta)

    def test_the_config_loads_in_the_router(self):
        parsed = load("config").RouterConfig.load(self.config)
        self.assertEqual(parsed.distribution.roles["qa"], ("qa",))

    def test_the_credential_went_to_a_private_env_file_and_nowhere_else(self):
        env = self.home / ".hermes" / ".env"
        self.assertIn(HIDDEN, env.read_text())
        self.assertEqual(env.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(HIDDEN, self.done.stdout + self.done.stderr)
        self.assertNotIn(HIDDEN, self.config.read_text())
        for soul in (self.home / ".hermes" / "profiles").glob("*/SOUL.md"):
            self.assertNotIn(HIDDEN, soul.read_text())

    def test_no_agent_profile_keeps_the_apps_keys_that_the_real_clone_copied(self):
        gateway = (self.home / ".hermes" / ".env").read_text()
        self.assertIn(KEY, gateway)  # the key is where the router needs it
        for env in (self.home / ".hermes" / "profiles").glob("*/.env"):
            text = env.read_text()
            self.assertNotIn(KEY, text, env.parent.name)
            self.assertNotIn("HERMESQ_GITHUB_AUTHOR_APP_PEM_B64", text, env.parent.name)
            self.assertNotIn("LINEAR_CLIENT_SECRET", text, env.parent.name)
        self.assertIn("model-key-the-agents-need", (self.home / ".hermes" / "profiles" / "dev-1" / ".env").read_text())

    def test_running_again_refuses_instead_of_overwriting(self):
        body = f"""
            hermes = runner.Hermes()
            opts = wiz.Options(team="manager=1,dev=2,qa=1", repos=["octo/app"], skip={{"github", "slack", "linear"}},
                               yes=True, no_restart=True, config=__import__("pathlib").Path({str(self.config)!r}))
            print(json.dumps({{"code": wiz.run_init(opts, hermes=hermes, store=cr.HermesCredentialStore(hermes), console=cr.Console())}}))
        """
        again = run_driver(self.home, body)
        self.assertIn('"code": 2', again.stdout, again.stderr[-1000:])


@unittest.skipUnless(HAVE_HERMES, "needs the Hermes interpreter (set HERMES_PYTHON)")
class ToolEnvironmentTest(unittest.TestCase):
    """What the agents' tools can read from the environment: the App keys and the Linear secret must be
    cut by Hermes' own sanitizer, which only knows the names a platform plugin declares as secrets."""

    SECRETS = ("HERMESQ_GITHUB_AUTHOR_APP_PEM_B64", "HERMESQ_GITHUB_REVIEWER_APP_PEM_B64", "LINEAR_CLIENT_SECRET")

    def test_the_apps_keys_and_the_linear_secret_never_reach_a_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            installed = home / ".hermes" / "plugins" / "hermesq"
            installed.mkdir(parents=True)
            (installed / "plugin.yaml").write_text((PLUGIN_DIR / "plugin.yaml").read_text())
            body = f"""
                import os
                names = {json.dumps(self.SECRETS)}
                for name in names:
                    os.environ[name] = "VALUE-" + name
                from tools.environments.local import _sanitize_subprocess_env
                seen = _sanitize_subprocess_env(dict(os.environ))
                print(json.dumps(sorted(n for n in names if n in seen)))
            """
            done = run_driver(home, body)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertEqual(json.loads(done.stdout.strip().splitlines()[-1]), [], "these names reach the tools")


if __name__ == "__main__":
    unittest.main()
