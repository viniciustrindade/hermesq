"""Tests for `hermesq.yaml`: the router's keys (login -> profile map, interval, owner profile, board) and the strict
loader the plugin and `hermes hermesq check` use (unknown keys, token_env, trusted_actors, one login -> profile map).

YAML parsing is a seam for the router tests (they run on the standard library alone); the strict loader reads the file
with Hermes' `hermes_yaml`, ruamel or PyYAML, whichever is installed (PyYAML is enough)."""

import json
import os
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _plugin_pkg import load  # noqa: E402

cfg = load("config")


class FromMappingTests(unittest.TestCase):
    def test_defaults(self):
        c = cfg.RouterConfig.from_mapping({})
        self.assertEqual(c.interval_seconds, 60)
        self.assertEqual(c.owner_profile, "")
        self.assertEqual(c.profiles, {})
        self.assertEqual(c.board, "")

    def test_full_mapping(self):
        c = cfg.RouterConfig.from_mapping({
            "interval_seconds": 45,
            "owner_profile": "the-owner",
            "board": "team",
            "profiles": {"dev-a[bot]": "agent-a", "dev-b": "agent-b"},
        })
        self.assertEqual(c.interval_seconds, 45)
        self.assertEqual(c.owner_profile, "the-owner")
        self.assertEqual(c.board, "team")
        self.assertEqual(c.profile_of("dev-a[bot]"), "agent-a")
        self.assertEqual(c.profile_of("dev-b"), "agent-b")
        self.assertIsNone(c.profile_of("stranger"))

    def test_lookup_is_case_insensitive(self):
        c = cfg.RouterConfig.from_mapping({"profiles": {"Dev-A[bot]": "agent-a"}})
        self.assertEqual(c.profile_of("dev-a[bot]"), "agent-a")
        self.assertEqual(c.profile_of("DEV-A[BOT]"), "agent-a")

    def test_interval_clamps_into_the_polling_band(self):
        self.assertEqual(cfg.RouterConfig.from_mapping({"interval_seconds": 5}).interval_seconds, 15)
        self.assertEqual(cfg.RouterConfig.from_mapping({"interval_seconds": 99999}).interval_seconds, 3600)
        self.assertEqual(cfg.RouterConfig.from_mapping({"interval_seconds": "30"}).interval_seconds, 30)

    def test_bad_types_are_rejected(self):
        for bad in ({"interval_seconds": "soon"}, {"profiles": ["a"]},
                    {"profiles": {"a": ""}}, {"owner_profile": 7}, {"board": 7}):
            with self.assertRaises(ValueError):
                cfg.RouterConfig.from_mapping(bad)

    def test_unknown_sections_are_kept_for_the_sources(self):
        # repos and linear teams belong to the sources, not the router.
        c = cfg.RouterConfig.from_mapping({"github": {"repos": ["acme/widgets"]}, "linear": {"teams": ["ENG"]}})
        self.assertEqual(c.interval_seconds, 60)


class LoadTests(unittest.TestCase):
    def test_load_reads_the_file_through_the_parse_seam(self):
        fd, path = tempfile.mkstemp(suffix=".yaml")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump({"owner_profile": "the-owner", "profiles": {"dev-b": "agent-b"}}, fh)
            c = cfg.RouterConfig.load(Path(path), parse=json.loads)
            self.assertEqual(c.owner_profile, "the-owner")
            self.assertEqual(c.profile_of("dev-b"), "agent-b")
        finally:
            os.unlink(path)

    def test_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            cfg.RouterConfig.load(Path("/nonexistent/hermesq.yaml"), parse=json.loads)


FULL = """
interval_seconds: 45
owner_profile: the-owner
board: team
github:
  repos: [acme/api, acme/web]
  token_env: HERMESQ_GITHUB_TOKEN
  trusted_actors: ["Review-Bot[bot]", "ci-helper[bot]", "review-bot[bot]"]
linear:
  teams: [eng, Ops]
profiles:
  "coder-bot[bot]": coder
  Coder: coder
  "reviewer-bot[bot]": "role:qa"
distribution:
  roles:
    dev: [coder]
    qa: [qa-1]
    tech-lead: [lead-1]
"""

# What a source needs and a profile needs, nothing more: the smallest valid file.
MINIMAL = """
github: {repos: [acme/api]}
profiles: {"coder-bot[bot]": coder}
"""


class StrictLoaderBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hermesq-config-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def write(self, text: str) -> Path:
        path = Path(tempfile.mkdtemp(dir=self.tmp)) / "hermesq.yaml"
        path.write_text(textwrap.dedent(text))
        return path

    def load(self, text: str, env=None):
        return cfg.load_config(self.write(text), env={} if env is None else env)

    def assert_rejected(self, text: str, *fragments: str, env=None):
        with self.assertRaises(cfg.ConfigError) as caught:
            self.load(text, env)
        for fragment in fragments:
            self.assertIn(fragment, str(caught.exception))
        return str(caught.exception)


class StrictLoader(StrictLoaderBase):
    def test_full_config_loads_with_the_routers_keys_in_the_same_pass(self):
        c = self.load(FULL)
        self.assertEqual(c.interval_seconds, 45)
        self.assertEqual(c.router.owner_profile, "the-owner")
        self.assertEqual(c.router.board, "team")
        self.assertEqual(c.github_repos, ("acme/api", "acme/web"))
        self.assertEqual(c.github_token_env, "HERMESQ_GITHUB_TOKEN")
        self.assertEqual(c.linear_teams, ("ENG", "OPS"))
        self.assertEqual(c.profile_for("CODER-BOT[BOT]"), "coder")
        self.assertEqual(c.profile_for("coder"), "coder")
        self.assertEqual(c.profile_for("reviewer-bot[bot]"), "role:qa")
        self.assertIn("qa", c.router.distribution.roles)

    def test_there_is_one_login_to_profile_map_and_it_is_the_routers(self):
        c = self.load(FULL)
        self.assertEqual(dict(c.profiles), dict(c.router.profiles))
        self.assertEqual(tuple(c.profiles), ("coder-bot[bot]", "coder", "reviewer-bot[bot]"))
        # the retired `agents` map is not a second way to say the same thing
        self.assert_rejected(MINIMAL + "agents: {coder: {github: coder-bot}}\n", "agents")

    def test_defaults(self):
        c = self.load(MINIMAL)
        self.assertEqual(c.interval_seconds, 60)
        self.assertEqual(c.github_token_env, "GITHUB_TOKEN")
        self.assertEqual(c.github_trusted_actors, ())
        self.assertEqual(c.linear_teams, ())
        self.assertEqual(c.router.owner_profile, "")

    def test_one_source_is_enough(self):
        c = self.load("linear: {teams: [ENG]}\nprofiles: {coder: coder}\n")
        self.assertEqual(c.github_repos, ())
        self.assertEqual(c.linear_teams, ("ENG",))

    def test_linear_teams_may_come_from_the_environment(self):
        c = self.load("profiles: {coder: coder}\n", env={"LINEAR_TEAM_KEYS": "eng, OPS"})
        self.assertEqual(c.linear_teams, ("ENG", "OPS"))

    def test_missing_file_names_the_path_and_the_example(self):
        missing = Path(self.tmp) / "nope" / "hermesq.yaml"
        with self.assertRaises(cfg.ConfigError) as caught:
            cfg.load_config(missing)
        self.assertIn(str(missing), str(caught.exception))
        self.assertIn("hermesq.example.yaml", str(caught.exception))

    def test_invalid_yaml_is_a_config_error_not_a_traceback(self):
        self.assert_rejected("profiles: [unclosed", "not valid YAML")

    def test_top_level_must_be_a_mapping(self):
        self.assert_rejected("- just\n- a list\n", "mapping")

    def test_unknown_keys_are_refused_at_every_level(self):
        self.assert_rejected(MINIMAL + "intervall_seconds: 60\n", "intervall_seconds")
        self.assert_rejected("github: {repos: [acme/api], org: acme}\nprofiles: {coder: coder}\n", "org")
        self.assert_rejected("github: {repos: [acme/api]}\nlinear: {team_keys: [ENG]}\nprofiles: {coder: coder}\n",
                             "team_keys")

    def test_needs_a_source(self):
        self.assert_rejected("profiles: {coder: coder}\n", "github.repos", "linear.teams")
        self.assert_rejected("github: {repos: []}\nprofiles: {coder: coder}\n", "github.repos")

    def test_needs_a_profile_map(self):
        self.assert_rejected("github: {repos: [acme/api]}\n", "profiles")
        self.assert_rejected("github: {repos: [acme/api]}\nprofiles: {}\n", "profiles")

    def test_repo_must_be_owner_slash_name(self):
        for repo in ("api", "acme/", "/api", "acme/api/x", "acme/a pi", "acme/*"):
            with self.subTest(repo=repo):
                self.assert_rejected(f"github: {{repos: ['{repo}']}}\nprofiles: {{coder: coder}}\n", "owner/name")

    def test_the_example_placeholder_repository_is_refused(self):
        self.assert_rejected("github: {repos: [example-org/example-repo]}\nprofiles: {coder: coder}\n",
                             "github.repos", "placeholder")

    def test_team_key_shape(self):
        for key in ("1ENG", "E-NG", "TOOLONGKEY12", ""):
            with self.subTest(key=key):
                self.assert_rejected(f"linear: {{teams: ['{key}']}}\nprofiles: {{coder: coder}}\n", "team key")

    def test_interval_bounds_and_type(self):
        for value in ("14", "3601", "'60'", "true", "1.5"):
            with self.subTest(value=value):
                self.assert_rejected(MINIMAL + f"interval_seconds: {value}\n", "interval_seconds")
        self.assertEqual(self.load(MINIMAL + "interval_seconds: 15\n").interval_seconds, 15)
        self.assertEqual(self.load(MINIMAL + "interval_seconds: 3600\n").interval_seconds, 3600)

    def test_profile_shapes(self):
        self.assert_rejected("github: {repos: [acme/api]}\nprofiles: {coder: 'Bad Name'}\n", "profiles")
        self.assert_rejected("github: {repos: [acme/api]}\nprofiles: {coder: 7}\n", "profiles")
        self.assert_rejected("github: {repos: [acme/api]}\nprofiles: {coder: ''}\n", "profiles")

    def test_a_login_with_a_leading_at_would_never_match_so_it_is_refused(self):
        self.assert_rejected("github: {repos: [acme/api]}\nprofiles: {'@coder': coder}\n", "profiles", "@")

    def test_a_role_handle_needs_its_role_in_the_distribution(self):
        self.assert_rejected("github: {repos: [acme/api]}\nprofiles: {bot: 'role:qa'}\n", "role")

    def test_owner_profile_shape(self):
        self.assert_rejected(MINIMAL + "owner_profile: Not A Profile\n", "owner_profile")
        self.assert_rejected(MINIMAL + "owner_profile: 7\n", "owner_profile")

    def test_a_bad_distribution_is_a_config_error_naming_its_key(self):
        self.assert_rejected(MINIMAL + "distribution: {roles: {dev: [a], qa: [b], tech-lead: [c]}, areaz: []}\n", "areaz")
        # the default swarm needs the roles qa and tech-lead: a pool without them is refused, naming the key
        self.assert_rejected(MINIMAL + "distribution: {roles: {dev: [a]}}\n", "distribution.swarm")

    def test_an_unquoted_no_is_explained(self):
        self.assert_rejected("linear: {teams: [NO]}\nprofiles: {coder: coder}\n", "quote")


class TrustedActors(StrictLoaderBase):
    """`github.trusted_actors` is what the GitHub source reads: logins lower-case with `[bot]` kept."""

    def test_the_example_with_trusted_actors_passes_and_keeps_the_bot_suffix(self):
        c = self.load(MINIMAL.replace("{repos: [acme/api]}", "{repos: [acme/api], trusted_actors: ['Helper[bot]', 'ci-helper[bot]']}"))
        self.assertEqual(c.github_trusted_actors, ("helper[bot]", "ci-helper[bot]"))

    def test_it_is_deduplicated_ignoring_case(self):
        self.assertEqual(self.load(FULL).github_trusted_actors, ("review-bot[bot]", "ci-helper[bot]"))

    def test_a_typo_in_the_key_fails_citing_it(self):
        self.assert_rejected(MINIMAL.replace("{repos: [acme/api]}", "{repos: [acme/api], trusted_actor: ['helper[bot]']}"),
                             "trusted_actor")

    def test_invalid_entries_fail_citing_the_key_and_never_the_value(self):
        for entry in ("'not a login!'", "'@helper'", "'helper[bot'", "''", "7", "[nested]"):
            with self.subTest(entry=entry):
                message = self.assert_rejected(
                    MINIMAL.replace("{repos: [acme/api]}", f"{{repos: [acme/api], trusted_actors: [{entry}]}}"),
                    "github.trusted_actors")
                self.assertNotIn("not a login", message)

    def test_it_must_be_a_list(self):
        self.assert_rejected(MINIMAL.replace("{repos: [acme/api]}", "{repos: [acme/api], trusted_actors: helper}"),
                             "github.trusted_actors")

    def test_what_the_loader_accepts_is_what_the_github_source_trusts(self):
        """One definition of a login: the loader's result is exactly what GitHubSourceConfig keeps."""
        github_source = load("github_source")
        section = self.load(FULL).raw["github"]
        self.assertEqual(github_source.GitHubSourceConfig.from_mapping(section).trusted_actors,
                         self.load(FULL).github_trusted_actors)


class TokenEnv(StrictLoaderBase):
    """`github.token_env` names a variable; a pasted token must be refused without being shown."""

    def attempt(self, value: str) -> str:
        return self.assert_rejected(
            f"github: {{repos: [acme/api], token_env: '{value}'}}\nprofiles: {{coder: coder}}\n", "github.token_env")

    def test_the_allowed_names_pass(self):
        for name in cfg.ALLOWED_TOKEN_ENVS:
            with self.subTest(name=name):
                c = self.load(f"github: {{repos: [acme/api], token_env: {name}}}\nprofiles: {{coder: coder}}\n")
                self.assertEqual(c.github_token_env, name)

    def test_the_allowed_names_are_the_ones_hermes_cuts_from_the_tools(self):
        self.assertEqual(set(cfg.ALLOWED_TOKEN_ENVS), {"GITHUB_TOKEN", "GH_TOKEN", "HERMESQ_GITHUB_TOKEN"})

    def test_realistic_pasted_tokens_are_refused_and_never_echoed(self):
        pasted = (
            "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
            "github_pat_" + "11ABCDEFG0abcdefghij_klmnopqrstuvwxyz0123456789ABCDEFGHIJ",
            "ghs_" + "x" * 36,
            "lin_api_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0",
            "xoxb-" + "1234567890-abcdefghijklmnop",
            "sk-" + "A" * 40,
            "GHP_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q7R8",
            "LIN_API_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q7R8",
            "XOXB_" + "1234567890",
        )
        for value in pasted:
            with self.subTest(value=value[:8]):
                message = self.attempt(value)
                self.assertNotIn(value, message)
                self.assertNotIn(value[:8], message)

    def test_shapes_that_are_not_a_variable_name_are_refused(self):
        for value in ("ghp_abc 123", "my token", "lower_case", "1TOKEN", "A" * 65, "", "A-B"):
            with self.subTest(value=value):
                self.attempt(value)

    def test_a_variable_name_hermes_does_not_cut_is_refused_by_name(self):
        message = self.attempt("MY_GH_TOKEN")
        self.assertIn("HERMESQ_GITHUB_TOKEN", message)
        self.assertNotIn("MY_GH_TOKEN", message)

    def test_it_must_be_a_string(self):
        self.assert_rejected("github: {repos: [acme/api], token_env: 7}\nprofiles: {coder: coder}\n", "github.token_env")


class GithubApp(StrictLoaderBase):
    """`github.app` names the two variables of a GitHub App; the plugin mints its own read-only tokens from them."""

    ID, KEY = "HERMESQ_GITHUB_APP_ID", "HERMESQ_GITHUB_APP_PEM_B64"

    def text(self, app: str, extra: str = "") -> str:
        return f"github:\n  repos: [acme/api]\n  app: {app}\n{extra}profiles: {{coder: coder}}\n"

    def test_the_two_names_pass_and_select_app_auth(self):
        c = self.load(self.text(f"{{id_env: {self.ID}, key_env: {self.KEY}}}"))
        self.assertEqual(c.github_app, (self.ID, self.KEY))

    def test_without_the_section_there_is_no_app(self):
        self.assertIsNone(self.load("github: {repos: [acme/api]}\nprofiles: {coder: coder}\n").github_app)

    def test_an_empty_section_means_the_two_fixed_names(self):
        self.assertEqual(self.load(self.text("{}")).github_app, (self.ID, self.KEY))

    def test_app_together_with_token_env_is_refused_naming_the_keys(self):
        message = self.assert_rejected(self.text("{}", "  token_env: HERMESQ_GITHUB_TOKEN\n"), "github.app", "github.token_env")
        self.assertNotIn("HERMESQ_GITHUB_TOKEN", message)

    def test_a_name_outside_the_closed_list_is_refused_and_not_shown(self):
        for app in (f"{{id_env: MY_APP_ID, key_env: {self.KEY}}}", f"{{id_env: {self.ID}, key_env: MY_PEM}}",
                    f"{{id_env: {self.KEY}, key_env: {self.ID}}}"):
            with self.subTest(app=app):
                message = self.assert_rejected(self.text(app), "github.app")
                for shown in ("MY_APP_ID", "MY_PEM"):
                    self.assertNotIn(shown, message)

    def test_a_pasted_secret_is_refused_and_never_echoed(self):
        pasted = "ghs_" + "x" * 36
        message = self.assert_rejected(self.text(f"{{id_env: {self.ID}, key_env: '{pasted}'}}"), "github.app.key_env")
        self.assertNotIn(pasted, message)

    def test_it_must_be_a_mapping_with_known_keys(self):
        for app in ("7", "[a]", "{pem: x}"):
            with self.subTest(app=app):
                self.assert_rejected(self.text(app), "github.app")

    def test_the_names_are_the_ones_the_manifest_declares_as_secrets(self):
        self.assertEqual((cfg.APP_ID_ENV, cfg.APP_KEY_ENV), (self.ID, self.KEY))


class YamlBackend(StrictLoaderBase):
    """Hermes runs plugins in a Python that has its own `hermes_yaml`; PyYAML and ruamel are the fallbacks."""

    def stub(self, name="hermes_yaml"):
        import types

        import yaml

        stub = types.ModuleType(name)
        setattr(stub, "safe_load", yaml.safe_load)
        setattr(stub, "YAMLError", yaml.YAMLError)
        return stub

    def test_loads_with_hermes_yaml_when_pyyaml_is_absent(self):
        path = self.write(FULL)
        with mock.patch.dict(sys.modules, {"yaml": None, "ruamel.yaml": None, "hermes_yaml": self.stub()}):
            c = cfg.load_config(path, env={})
        self.assertEqual(c.github_repos, ("acme/api", "acme/web"))

    def test_loads_with_ruamel_when_it_is_all_there_is(self):
        """ruamel's `YAML(typ="safe").load`, stood in by PyYAML so the test needs no ruamel (CI has none)."""
        import types

        import yaml

        class FakeYAML:
            def __init__(self, typ=None):
                assert typ == "safe"

            def load(self, text):
                return yaml.safe_load(text)

        fake = types.ModuleType("ruamel.yaml")
        setattr(fake, "YAML", FakeYAML)
        setattr(fake, "YAMLError", yaml.YAMLError)
        path = self.write(FULL)
        with mock.patch.dict(sys.modules, {"yaml": None, "hermes_yaml": None, "ruamel.yaml": fake}):
            c = cfg.load_config(path, env={})
        self.assertEqual(c.github_trusted_actors, ("review-bot[bot]", "ci-helper[bot]"))

    def test_hermes_yaml_errors_are_config_errors_too(self):
        path = self.write("profiles: [unclosed")
        with mock.patch.dict(sys.modules, {"yaml": None, "ruamel.yaml": None, "hermes_yaml": self.stub()}):
            with self.assertRaises(cfg.ConfigError) as caught:
                cfg.load_config(path, env={})
        self.assertIn("not valid YAML", str(caught.exception))

    def test_no_yaml_at_all_says_so(self):
        path = self.write(FULL)
        with mock.patch.dict(sys.modules, {"yaml": None, "ruamel.yaml": None, "hermes_yaml": None}):
            with self.assertRaises(cfg.ConfigError) as caught:
                cfg.load_config(path, env={})
        self.assertIn("YAML", str(caught.exception))


class ProfileFor(StrictLoaderBase):
    def setUp(self):
        super().setUp()
        self.cfg = self.load(FULL)

    def test_a_login_is_compared_lower_case_and_exact(self):
        for handle in ("coder-bot[bot]", "CODER-BOT[BOT]", " coder-bot[bot] "):
            with self.subTest(handle=handle):
                self.assertEqual(self.cfg.profile_for(handle), "coder")
        # [bot] is part of the login: the bare name is another login
        self.assertIsNone(self.cfg.profile_for("coder-bot"))

    def test_unknown_or_empty_handle_is_none(self):
        for handle in ("someone-else", "", "   ", "@", "coder-bot-2"):
            with self.subTest(handle=handle):
                self.assertIsNone(self.cfg.profile_for(handle))


class ConfigPath(unittest.TestCase):
    def test_explicit_env_wins(self):
        self.assertEqual(cfg.config_path({"HERMESQ_CONFIG": "/x/custom.yaml"}), Path("/x/custom.yaml"))

    def test_default_is_hermesq_yaml_in_the_hermes_home(self):
        with mock.patch.object(cfg, "hermes_home", return_value=Path("/h/profile")):
            self.assertEqual(cfg.config_path({}), Path("/h/profile/hermesq.yaml"))

    def test_empty_value_counts_as_unset(self):
        with mock.patch.object(cfg, "hermes_home", return_value=Path("/h/profile")):
            self.assertEqual(cfg.config_path({"HERMESQ_CONFIG": " "}), Path("/h/profile/hermesq.yaml"))


if __name__ == "__main__":
    unittest.main()
