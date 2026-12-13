"""The plugin as Hermes loads it: what `register` wires, and what Hermes does with the secrets its manifest declares.

Needs a Hermes checkout and runs under Hermes' own interpreter, e.g.
    HERMES_AGENT_DIR=~/.hermes/hermes-agent <hermes venv>/bin/python -I \
        -m unittest discover -s hermes-plugin/tests -p 'test_plugin_hermes.py'
(`npm run test:plugin` does this). Import errors fail on purpose: no skip path.

The secret test runs Hermes' real sanitizer, the one that builds the environment of the agents' terminal tools, with
the plugin installed in a throwaway HERMES_HOME. It is the proof that `kind: platform` is what keeps the read-only
tokens and the Linear secret away from the agents, and that `kind: standalone` would not.
"""

import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.expanduser(os.environ.get("HERMES_AGENT_DIR", "~/.hermes/hermes-agent")))

HOME = tempfile.mkdtemp(prefix="hermesq-plugin-home-")
os.environ["HERMES_HOME"] = HOME
PLUGIN_DIR = Path(__file__).resolve().parent.parent

import yaml  # noqa: E402
from tools.environments.local import _sanitize_subprocess_env  # noqa: E402

SECRETS = {
    "GITHUB_TOKEN": "ghs_core_cut",
    "GH_TOKEN": "ghs_core_cut_too",
    "HERMESQ_GITHUB_TOKEN": "ghs_declared_secret",
    "HERMESQ_GITHUB_APP_ID": "123456",
    "HERMESQ_GITHUB_APP_PEM_B64": "LS0tLS1CRUdJTiBmYWtlLS0tLS0=",
    "LINEAR_CLIENT_SECRET": "lin_secret_value",
}
NOT_SECRET = {"LINEAR_CLIENT_ID": "client-id-is-public", "LINEAR_TEAM_KEYS": "ENG", "UNRELATED_SETTING": "x"}


def install(manifest_text: str) -> Path:
    target = Path(HOME) / "plugins" / "hermesq"
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(PLUGIN_DIR, target, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    (target / "plugin.yaml").write_text(manifest_text, encoding="utf-8")
    return target


def tools_environment() -> dict:
    return _sanitize_subprocess_env({**SECRETS, **NOT_SECRET, "PATH": os.environ.get("PATH", "")})


class Registration(unittest.TestCase):
    def test_register_wires_the_command_and_the_router_to_the_dispatch_tick(self):
        target = install((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
        spec = importlib.util.spec_from_file_location(
            "hermesq_installed_pkg", target / "__init__.py", submodule_search_locations=[str(target)])
        assert spec and spec.loader
        package = importlib.util.module_from_spec(spec)
        sys.modules["hermesq_installed_pkg"] = package
        self.addCleanup(sys.modules.pop, "hermesq_installed_pkg", None)
        spec.loader.exec_module(package)
        commands, hooks = {}, []

        class Ctx:
            def register_cli_command(self, **kw):
                commands.update(kw)

            def register_hook(self, name, callback, **_kw):
                hooks.append((name, callback))

        package.register(Ctx())
        self.assertEqual(commands["name"], "hermesq")
        self.assertTrue(callable(commands["setup_fn"]))
        self.assertEqual([name for name, _ in hooks], ["on_kanban_dispatch_tick"])
        bridge = sys.modules["hermesq_installed_pkg.kanban_bridge"]
        self.assertIs(hooks[0][1], bridge._on_dispatch_tick)

    def test_the_package_has_no_worker_facing_adapter_left(self):
        self.assertFalse((PLUGIN_DIR / "adapter.py").exists())


class SecretsStayAwayFromTheAgentsTools(unittest.TestCase):
    """`kind: standalone` would turn `password: true` into decoration: Hermes cuts declared secrets only for
    platform manifests."""

    manifest = (PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8")

    def test_the_manifest_is_a_platform_manifest_and_declares_every_secret(self):
        data = yaml.safe_load(self.manifest)
        self.assertEqual(data["kind"], "platform")
        self.assertNotIn("requires_env", data, "install must not prompt for anything")
        declared = {entry["name"]: entry for entry in data["optional_env"]}
        for name in ("HERMESQ_GITHUB_TOKEN", "GITHUB_TOKEN", "LINEAR_CLIENT_SECRET", "HERMESQ_GITHUB_APP_ID",
                     "HERMESQ_GITHUB_APP_PEM_B64"):
            self.assertIs(declared[name].get("password"), True, name)
        for name in ("LINEAR_CLIENT_ID", "LINEAR_TEAM_KEYS", "HERMESQ_CONFIG"):
            self.assertIsNot(declared[name].get("password"), True, name)

    def test_with_the_shipped_manifest_no_secret_reaches_the_tools_environment(self):
        install(self.manifest)
        env = tools_environment()
        for name in SECRETS:
            self.assertNotIn(name, env, f"{name} leaks into the agents' tools")
        for name, value in NOT_SECRET.items():
            self.assertEqual(env.get(name), value)

    def test_every_allowed_token_env_name_is_cut(self):
        sys.path.insert(0, str(PLUGIN_DIR.parent))
        spec = importlib.util.spec_from_file_location(
            "hermesq_cfg_pkg", PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
        assert spec and spec.loader
        package = importlib.util.module_from_spec(spec)
        sys.modules["hermesq_cfg_pkg"] = package
        self.addCleanup(sys.modules.pop, "hermesq_cfg_pkg", None)
        spec.loader.exec_module(package)
        allowed = sys.modules["hermesq_cfg_pkg.config"].ALLOWED_TOKEN_ENVS
        install(self.manifest)
        env = _sanitize_subprocess_env({name: "ghs_x" for name in allowed})
        self.assertEqual({name for name in allowed if name in env}, set(), "token_env allows a name the tools can read")

    def test_the_app_variable_names_hermesq_yaml_accepts_are_cut(self):
        sys.path.insert(0, str(PLUGIN_DIR.parent))
        spec = importlib.util.spec_from_file_location(
            "hermesq_app_pkg", PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
        assert spec and spec.loader
        package = importlib.util.module_from_spec(spec)
        sys.modules["hermesq_app_pkg"] = package
        self.addCleanup(sys.modules.pop, "hermesq_app_pkg", None)
        spec.loader.exec_module(package)
        config = sys.modules["hermesq_app_pkg.config"]
        names = (config.APP_ID_ENV, config.APP_KEY_ENV)
        install(self.manifest)
        env = _sanitize_subprocess_env({name: "x" for name in names})
        self.assertEqual({name for name in names if name in env}, set(), "github.app names a variable the tools can read")

    def test_the_same_manifest_as_standalone_would_leak_the_declared_secrets(self):
        """The reason `kind: platform` stays: the mirror of the test above, so the proof can fail."""
        install(self.manifest.replace("kind: platform", "kind: standalone"))
        env = tools_environment()
        self.assertEqual(env.get("LINEAR_CLIENT_SECRET"), SECRETS["LINEAR_CLIENT_SECRET"])
        self.assertEqual(env.get("HERMESQ_GITHUB_TOKEN"), SECRETS["HERMESQ_GITHUB_TOKEN"])
        for name in ("HERMESQ_GITHUB_APP_ID", "HERMESQ_GITHUB_APP_PEM_B64"):
            self.assertEqual(env.get(name), SECRETS[name])
        self.assertNotIn("GITHUB_TOKEN", env, "Hermes cuts this one on its own, whatever the manifest")


if __name__ == "__main__":
    unittest.main()
