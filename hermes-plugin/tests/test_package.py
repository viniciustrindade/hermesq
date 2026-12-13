"""The plugin as an operator gets it: the install layout, the `hermesq.yaml` template, `hermes hermesq check` and the
README promises. The plugin directory is copied to a temp dir first (what `hermes plugins install` leaves) and loaded
as a package from there, so a file missing from the install fails the test. Needs PyYAML.
"""

import argparse
import contextlib
import importlib.util
import io
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _plugin_pkg import load  # noqa: E402

PLUGIN_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = PLUGIN_DIR.parent

SECRETS_IN_ENV = {
    "HERMESQ_GITHUB_TOKEN": "ghs_" + "Aa1" * 12,
    "LINEAR_CLIENT_ID": "id-value-123",
    "LINEAR_CLIENT_SECRET": "sec-value-456",
}


def uncomment_sources(example: str, repo: str = "acme/widgets") -> str:
    """STEP A of the template, done the way the README tells the operator: uncomment `github:` and name a repo."""
    out = []
    in_github = False
    for line in example.splitlines():
        if line.startswith("# github:"):
            in_github = True
        elif in_github and not line.startswith("#"):
            in_github = False
        if in_github:
            line = re.sub(r"^# ?", "", line)
            line = line.replace("example-org/example-repo", repo)
        out.append(line)
    return "\n".join(out) + "\n"


class InstalledBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="hermesq-package-test-")
        cls.installed = Path(cls.tmp) / "plugins" / "hermesq"
        shutil.copytree(PLUGIN_DIR, cls.installed, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        spec = importlib.util.spec_from_file_location(
            "hermesq_installed", cls.installed / "__init__.py", submodule_search_locations=[str(cls.installed)])
        assert spec and spec.loader
        cls.package = importlib.util.module_from_spec(spec)
        sys.modules["hermesq_installed"] = cls.package
        spec.loader.exec_module(cls.package)
        cls.config = sys.modules["hermesq_installed.config"]
        cls.cli = sys.modules["hermesq_installed.cli"]

    @classmethod
    def tearDownClass(cls):
        for name in [n for n in sys.modules if n == "hermesq_installed" or n.startswith("hermesq_installed.")]:
            del sys.modules[name]
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def write(self, text: str, name: str = "hermesq.yaml") -> Path:
        path = Path(tempfile.mkdtemp(dir=self.tmp)) / name
        path.write_text(text, encoding="utf-8")
        return path

    def run_check(self, argv, env=None):
        registered = {}

        class Ctx:
            def register_cli_command(self, **kw):
                registered.update(kw)

            def register_hook(self, *_a, **_kw):
                pass

        self.package.register(Ctx())
        parser = argparse.ArgumentParser(prog="hermes")
        sub = parser.add_subparsers(dest="command")
        registered["setup_fn"](sub.add_parser(registered["name"], help=registered["help"]))
        args = parser.parse_args(["hermesq", "check", *argv])
        out = io.StringIO()
        with mock.patch.dict(os.environ, env or {}, clear=False), contextlib.redirect_stdout(out):
            rc = args.func(args)
        return rc, out.getvalue()


class InstallLayout(InstalledBase):
    def test_the_install_leaves_nothing_active_and_asks_for_nothing(self):
        names = {p.name for p in self.installed.iterdir()}
        self.assertIn("plugin.yaml", names)
        self.assertIn("__init__.py", names)
        self.assertIn("hermesq.example.yaml", names)
        self.assertNotIn("hermesq.yaml", names, "an installed config would start polling before anyone edited it")
        # `hermes plugins install` copies every *.example file to its real name; the template must not match
        self.assertEqual([n for n in names if n.endswith(".example")], [])
        self.assertNotIn("adapter.py", names, "the Worker-facing adapter is gone from the package")

    def test_the_manifest_has_no_required_environment_and_no_worker(self):
        import yaml

        manifest = (self.installed / "plugin.yaml").read_text(encoding="utf-8")
        data = yaml.safe_load(manifest)
        self.assertNotIn("requires_env", data, "a required variable makes `hermes plugins install` prompt")
        self.assertNotIn("HERMESQ_URL", manifest)
        self.assertNotIn("HERMESQ_SECRET", manifest)
        for word in ("worker", "cloudflare"):
            self.assertNotIn(word, manifest.lower())

    def test_the_default_config_path_is_hermesq_yaml_in_the_hermes_home(self):
        with mock.patch.object(self.config, "hermes_home", return_value=Path("/profile/home")):
            self.assertEqual(self.config.config_path({}), Path("/profile/home/hermesq.yaml"))

    def test_the_router_reads_the_same_path_the_check_does(self):
        bridge = sys.modules["hermesq_installed.kanban_bridge"]
        self.assertIs(bridge.config_path, self.config.config_path)


class ShippedTemplate(InstalledBase):
    def template(self) -> str:
        return (self.installed / "hermesq.example.yaml").read_text(encoding="utf-8")

    def test_it_fails_the_check_until_a_source_is_uncommented(self):
        rc, out = self.run_check(["--config", str(self.write(self.template()))])
        self.assertEqual(rc, 1, out)
        self.assertIn("github.repos", out)
        self.assertIn("linear.teams", out)

    def test_uncommenting_the_source_without_replacing_the_placeholder_still_fails(self):
        rc, out = self.run_check(["--config", str(self.write(uncomment_sources(self.template(), "example-org/example-repo")))])
        self.assertEqual(rc, 1, out)
        self.assertIn("placeholder", out)

    def test_an_edited_template_passes(self):
        text = uncomment_sources(self.template())
        rc, out = self.run_check(["--config", str(self.write(text))], dict(SECRETS_IN_ENV))
        self.assertEqual(rc, 0, out)
        for expected in ("acme/widgets", "dev-bot[bot] -> dev-1", "qa-bot[bot] -> qa-1", "HERMESQ_GITHUB_TOKEN"):
            self.assertIn(expected, out)

    def test_it_stays_generic(self):
        text = self.template().lower()
        for word in ("solidareasy", "hermes-agent.local", "viniciustrindade"):
            self.assertNotIn(word, text)

    def test_the_edited_template_routes_a_pull_request_to_the_qa_role(self):
        """The README promise, end to end: an agent of the `dev` role opens a pull request and asks for review; the
        card lands on the `qa` profile. The config is the shipped template, edited as the README says, parsed by the
        strict loader; the router and the state are the real ones, only the Kanban is the in-memory fake."""
        import yaml

        from test_router import FakeKanban  # noqa: E402

        events, rt, st = load("events"), load("router"), load("state")
        config = load("config").parse_config(yaml.safe_load(uncomment_sources(self.template())), env={})
        kanban = FakeKanban()
        tmp = Path(tempfile.mkdtemp(dir=self.tmp)) / "state.sqlite3"
        state = st.RouterState(tmp)
        self.addCleanup(state.close)
        router = rt.Router(config.router, state, kanban)
        opened = events.Event(
            source="github", id="acme/widgets:ev:1", thread_key="github:acme/widgets#7", kind="review_requested",
            actor="dev-bot[bot]", mentions=(), reviewers=(), url="https://github.com/acme/widgets/pull/7",
            trusted=True, excerpt="Adds the parser", paths=("src/parser.py",), labels=())
        self.assertEqual(router.route(opened), "review")
        task = next(iter(kanban.cards.values()))
        self.assertEqual([reviewer for _task, reviewer in kanban.reviews], ["qa-1"])
        self.assertEqual((task["status"], task["assignee"], task["implementer"]), ("review", "qa-1", "dev-1"))


class CheckCommand(InstalledBase):
    FULL = """
    interval_seconds: 45
    github:
      repos: [acme/api]
      token_env: HERMESQ_GITHUB_TOKEN
      trusted_actors: ["helper[bot]"]
    linear:
      teams: [ENG]
    profiles:
      "coder-bot[bot]": coder
    """

    def text(self, body=None):
        import textwrap

        return textwrap.dedent(body or self.FULL)

    def test_a_valid_config_prints_a_summary_and_exits_0(self):
        rc, out = self.run_check(["--config", str(self.write(self.text()))], dict(SECRETS_IN_ENV))
        self.assertEqual(rc, 0, out)
        for expected in ("acme/api", "ENG", "45", "helper[bot]", "coder-bot[bot] -> coder"):
            self.assertIn(expected, out)

    def test_it_never_prints_credential_values(self):
        _, out = self.run_check(["--config", str(self.write(self.text()))], dict(SECRETS_IN_ENV))
        for value in SECRETS_IN_ENV.values():
            self.assertNotIn(value, out)

    def test_it_reports_missing_credentials_by_name_only(self):
        env = {name: "" for name in SECRETS_IN_ENV}
        rc, out = self.run_check(["--config", str(self.write(self.text()))], env)
        self.assertEqual(rc, 0)
        for name in ("HERMESQ_GITHUB_TOKEN", "LINEAR_CLIENT_ID", "LINEAR_CLIENT_SECRET"):
            self.assertRegex(out, rf"{name}.*(missing|not set)")

    APP = """
    github:
      repos: [acme/api]
      app: {id_env: HERMESQ_GITHUB_APP_ID, key_env: HERMESQ_GITHUB_APP_PEM_B64}
    profiles:
      "coder-bot[bot]": coder
    """
    APP_ENV = {"HERMESQ_GITHUB_APP_ID": "4242", "HERMESQ_GITHUB_APP_PEM_B64": "LS0tU0VDUkVULVBFTS0tLQ=="}

    def test_with_an_app_it_says_so_and_shows_each_variable_as_set_without_its_value(self):
        rc, out = self.run_check(["--config", str(self.write(self.text(self.APP)))], dict(self.APP_ENV))
        self.assertEqual(rc, 0, out)
        self.assertIn("github auth: app", out)
        for name in self.APP_ENV:
            self.assertRegex(out, rf"{name}: set")
        for value in self.APP_ENV.values():
            self.assertNotIn(value, out)
        self.assertNotIn("HERMESQ_GITHUB_TOKEN", out, "the token variable is not used with an app")

    def test_with_an_app_a_missing_variable_is_reported_by_name_only(self):
        rc, out = self.run_check(["--config", str(self.write(self.text(self.APP)))],
                                 {"HERMESQ_GITHUB_APP_ID": "4242", "HERMESQ_GITHUB_APP_PEM_B64": ""})
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"HERMESQ_GITHUB_APP_ID: set")
        self.assertRegex(out, r"HERMESQ_GITHUB_APP_PEM_B64.*(missing|not set)")

    def test_with_a_token_it_says_token(self):
        _, out = self.run_check(["--config", str(self.write(self.text()))], dict(SECRETS_IN_ENV))
        self.assertIn("github auth: token", out)

    def test_app_and_token_env_together_exit_1_citing_both_keys(self):
        body = "github: {repos: [acme/api], token_env: HERMESQ_GITHUB_TOKEN, app: {}}\nprofiles: {coder: coder}\n"
        rc, out = self.run_check(["--config", str(self.write(body))])
        self.assertEqual(rc, 1, out)
        self.assertIn("github.app", out)
        self.assertIn("github.token_env", out)

    def test_a_token_pasted_as_token_env_exits_1_and_is_never_printed(self):
        """A realistic token without a space, which a looser name pattern accepted and echoed back."""
        for pasted in ("ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
                       "github_pat_" + "11ABCDEFG0abcdefghij_klmnopqrstuvwxyz0123456789ABCDEFGHIJ"):
            with self.subTest(prefix=pasted[:6]):
                body = f"github: {{repos: [acme/api], token_env: '{pasted}'}}\nprofiles: {{coder: coder}}\n"
                rc, out = self.run_check(["--config", str(self.write(body))], {})
                self.assertEqual(rc, 1, out)
                self.assertIn("github.token_env", out)
                self.assertNotIn(pasted, out)
                self.assertNotIn(pasted[:10], out)

    def test_a_typo_in_trusted_actors_exits_1_citing_the_key(self):
        body = "github: {repos: [acme/api], trusted_actor: ['helper[bot]']}\nprofiles: {coder: coder}\n"
        rc, out = self.run_check(["--config", str(self.write(body))])
        self.assertEqual(rc, 1)
        self.assertIn("trusted_actor", out)

    def test_a_missing_file_exits_1_and_names_the_path(self):
        rc, out = self.run_check(["--config", str(Path(self.tmp) / "absent.yaml")])
        self.assertEqual(rc, 1)
        self.assertIn("absent.yaml", out)

    def test_with_no_flag_it_reads_hermesq_yaml_of_the_hermes_home(self):
        home = Path(tempfile.mkdtemp(dir=self.tmp))
        (home / "hermesq.yaml").write_text(self.text(), encoding="utf-8")
        with mock.patch.object(self.config, "hermes_home", return_value=home):
            rc, out = self.run_check([], {"HERMESQ_CONFIG": ""})
        self.assertEqual(rc, 0, out)
        self.assertIn(str(home / "hermesq.yaml"), out)


class ReadmePromises(unittest.TestCase):
    """The README is the install guide a stranger follows alone; these are the sentences it must not get wrong."""

    readme = (REPO_DIR / "README.md").read_text(encoding="utf-8")

    def test_the_install_is_pinned_to_a_full_commit(self):
        commands = re.findall(r"^hermes plugins install .*#hermes-plugin .*$", self.readme, re.MULTILINE)
        self.assertGreaterEqual(len(commands), 2, "install and update")
        for command in commands:
            self.assertRegex(command, r"--ref (<[a-z0-9-]*sha>|[0-9a-f]{40})(\s|$)", command)

    def test_it_asks_for_a_dedicated_read_only_token_and_never_a_personal_or_write_one(self):
        lowered = self.readme.lower()
        self.assertIn("read-only", lowered)
        self.assertIn("hermesq_github_token", lowered)
        for phrase in ("personal token or", "already use", "already act with"):
            self.assertNotIn(phrase, lowered)
        self.assertIn("never put in them a personal token", lowered.replace("\n", " "))

    def test_it_warns_that_an_installation_token_expires_in_one_hour_and_nothing_renews_it(self):
        lowered = self.readme.lower()
        self.assertRegex(lowered, r"1 hour|one hour")
        self.assertIn("renew", lowered)

    def test_it_says_when_the_token_goes_into_the_env_file(self):
        lowered = self.readme.lower()
        self.assertIn("profile create", lowered)
        self.assertIn(".env", lowered)

    def test_it_documents_the_guards_of_the_router(self):
        lowered = self.readme.lower()
        for phrase in ("no echo", "3 automatic replies", "500 characters", "trusted_actors"):
            self.assertIn(phrase, lowered)


if __name__ == "__main__":
    unittest.main()
