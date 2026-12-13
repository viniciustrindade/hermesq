"""The workspace hook, against a double of the Hermes side it talks to.

The folder comes from `HERMES_KANBAN_WORKSPACE` (the card's real folder, always set by the dispatcher), never from
`HERMES_KANBAN_WORKSPACES_ROOT` (a per-board root that is not the card's parent folder on the real worker; the suite
sets it to somewhere else on purpose).

There is no Hermes in this suite. `tools.terminal_tool` is replaced by a double that records what
`register_task_env_overrides` receives, and `FakeMountPolicy` restates, from Hermes' terminal tool, the rules that decide
whether a registered folder is bind-mounted (a `cwd` string that is an existing directory outside /workspace and /root,
and a `cwd_source` other than "process"). What the double cannot prove (that the real container mounts the folder) is
proven on a real profile, not here.

Run from the repository root:
    python3 -I -m unittest discover -s hermes-workspace-plugin/tests
Stdlib only.
"""

import importlib.util
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parent.parent
CARD = "t_0123abcd"
OTHER_CARD = "t_deadbeef"


class FakeTerminalTool(types.ModuleType):
    """`tools.terminal_tool` as far as the hook uses it: one function that records its calls."""

    def __init__(self):
        super().__init__("tools.terminal_tool")
        self.calls = []
        self.fail_with = None

    def register_task_env_overrides(self, task_id, overrides):
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append((task_id, dict(overrides)))


class FakeMountPolicy:
    """What Hermes' `_session_workspace_mount_source` does with an override (restated, not imported)."""

    @staticmethod
    def mount_source(overrides):
        candidate = overrides.get("cwd")
        if overrides.get("cwd_source") == "process" or not isinstance(candidate, str) or not candidate.strip():
            return None
        candidate = os.path.abspath(os.path.expanduser(candidate))
        if not os.path.isdir(candidate) or any(
                candidate == root or candidate.startswith(root + "/") for root in ("/workspace", "/root")):
            return None
        return candidate


class WorkspaceCase(unittest.TestCase):
    """Loads the plugin the way an install leaves it (copied without tests) and gives each test a throwaway root."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="hermesq-workspace-test-")
        cls.installed = Path(cls.tmp) / "plugins" / "hermesq-workspace"
        shutil.copytree(PLUGIN_DIR, cls.installed, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        spec = importlib.util.spec_from_file_location(
            "hermesq_workspace_installed", cls.installed / "__init__.py",
            submodule_search_locations=[str(cls.installed)])
        assert spec and spec.loader
        cls.package = importlib.util.module_from_spec(spec)
        sys.modules["hermesq_workspace_installed"] = cls.package
        spec.loader.exec_module(cls.package)
        cls.workspace = sys.modules["hermesq_workspace_installed.workspace"]

    @classmethod
    def tearDownClass(cls):
        for name in [n for n in sys.modules if n.startswith("hermesq_workspace_installed")]:
            del sys.modules[name]
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=self.tmp)).resolve()
        self.card_dir = self.root / CARD
        self.card_dir.mkdir()
        self.unrelated_root = Path(tempfile.mkdtemp(dir=self.tmp)).resolve()  # the board's root, not the card's parent
        self.terminal = FakeTerminalTool()
        tools = types.ModuleType("tools")
        tools.terminal_tool = self.terminal
        patcher = mock.patch.dict(sys.modules, {"tools": tools, "tools.terminal_tool": self.terminal})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.set_env(workspace=str(self.card_dir), card=CARD)
        self.workspace._reset()

    def set_env(self, workspace=None, card=None, root=None):
        """A clean HERMES_KANBAN_* environment. `root` (WORKSPACES_ROOT) defaults to a folder that is NOT the card's
        parent, as on the real worker, so no test passes by reading it."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_KANBAN_")}
        env["HERMES_KANBAN_WORKSPACES_ROOT"] = root if root is not None else str(self.unrelated_root)
        if workspace is not None:
            env["HERMES_KANBAN_WORKSPACE"] = workspace
        if card is not None:
            env["HERMES_KANBAN_TASK"] = card
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def expected(self):
        return {"cwd": str(self.card_dir), "cwd_source": "session"}


class RegistersTheCardFolder(WorkspaceCase):
    def test_the_environment_root_is_not_the_cards_parent_and_the_folder_is_registered_anyway(self):
        # The real worker: WORKSPACES_ROOT=<hermes home>/kanban/boards/<board>/workspaces, the card lives elsewhere.
        self.assertNotEqual(Path(os.environ["HERMES_KANBAN_WORKSPACES_ROOT"]), self.card_dir.parent)
        self.assertFalse((self.unrelated_root / CARD).exists())
        self.package.on_session_start(session_id="sess-1")
        self.assertEqual(self.terminal.calls, [("sess-1", self.expected())])

    def test_the_root_variable_is_not_needed_at_all(self):
        os.environ.pop("HERMES_KANBAN_WORKSPACES_ROOT")
        self.package.on_session_start(session_id="sess-1")
        self.assertEqual(self.terminal.calls, [("sess-1", self.expected())])

    def test_a_root_that_holds_another_folder_of_the_same_name_cannot_redirect_the_registration(self):
        (self.unrelated_root / CARD).mkdir()
        self.package.on_session_start(session_id="sess-1")
        self.assertEqual(self.terminal.calls, [("sess-1", self.expected())])

    def test_session_start_registers_the_folder_under_the_session_id(self):
        self.package.on_session_start(session_id="sess-1", model="m", platform="cli")
        self.assertEqual(self.terminal.calls, [("sess-1", self.expected())])

    def test_the_registered_override_is_a_mount_source_for_hermes(self):
        self.package.on_session_start(session_id="sess-1")
        (_, overrides), = self.terminal.calls
        self.assertEqual(FakeMountPolicy.mount_source(overrides), str(self.card_dir))

    def test_pre_llm_call_registers_under_the_task_id_the_terminal_will_use_and_under_the_session_id(self):
        # Hermes names the container after the turn's task id, which is not the session id.
        self.package.pre_llm_call(session_id="sess-1", task_id="task-uuid-1", user_message="hi", is_first_turn=True)
        self.assertEqual(
            sorted(self.terminal.calls), [("sess-1", self.expected()), ("task-uuid-1", self.expected())])

    def test_pre_tool_call_registers_the_task_id_before_the_tool_runs(self):
        self.package.pre_tool_call(tool_name="terminal", args={"command": "ls"}, task_id="task-uuid-2",
                                   session_id="sess-1", tool_call_id="c1")
        self.assertIn(("task-uuid-2", self.expected()), self.terminal.calls)

    def test_each_key_is_registered_once_per_process(self):
        self.package.on_session_start(session_id="sess-1")
        self.package.pre_llm_call(session_id="sess-1", task_id="task-1")
        self.package.pre_tool_call(tool_name="terminal", args={}, task_id="task-1", session_id="sess-1")
        self.package.pre_tool_call(tool_name="read_file", args={}, task_id="task-1", session_id="sess-1")
        self.assertEqual(sorted(k for k, _ in self.terminal.calls), ["sess-1", "task-1"])

    def test_a_new_task_id_in_the_same_session_is_registered_too(self):
        self.package.pre_llm_call(session_id="sess-1", task_id="task-1")
        self.package.pre_llm_call(session_id="sess-1", task_id="task-2")
        self.assertEqual(sorted(k for k, _ in self.terminal.calls), ["sess-1", "task-1", "task-2"])

    def test_every_hook_returns_none_so_hermes_reads_no_directive(self):
        # pre_tool_call would block or rewrite the call on a dict, pre_llm_call would inject a string.
        self.assertIsNone(self.package.on_session_start(session_id="s"))
        self.assertIsNone(self.package.pre_llm_call(session_id="s", task_id="t"))
        self.assertIsNone(self.package.pre_tool_call(tool_name="terminal", args={}, task_id="t"))

    def test_the_hooks_accept_arguments_hermes_may_add_later(self):
        self.package.on_session_start(session_id="s", model="m", platform="p", brand_new_kwarg=1)
        self.package.pre_llm_call(session_id="s", task_id="t", conversation_history=[], brand_new_kwarg=1)
        self.package.pre_tool_call(tool_name="x", args={}, task_id="t", brand_new_kwarg=1)

    def test_the_folder_is_read_when_the_hook_fires_not_when_the_plugin_loads(self):
        shutil.rmtree(self.card_dir)
        self.package.on_session_start(session_id="sess-1")
        self.assertEqual(self.terminal.calls, [])
        self.card_dir.mkdir()
        self.package.on_session_start(session_id="sess-1")
        self.assertEqual(self.terminal.calls, [("sess-1", self.expected())])


class RefusesWhatIsNotTheOwnCardFolder(WorkspaceCase):
    """Anything else: no registration, no exception, and the next hook may try again."""

    def assertNothingRegistered(self):
        self.package.on_session_start(session_id="sess-1")
        self.package.pre_llm_call(session_id="sess-1", task_id="task-1")
        self.package.pre_tool_call(tool_name="terminal", args={}, task_id="task-1")
        self.assertEqual(self.terminal.calls, [])

    def test_no_card_in_the_environment(self):
        os.environ.pop("HERMES_KANBAN_TASK", None)
        self.assertNothingRegistered()

    def test_no_workspace_in_the_environment(self):
        os.environ.pop("HERMES_KANBAN_WORKSPACE", None)
        self.assertNothingRegistered()

    def test_a_workspaces_root_alone_is_not_enough(self):
        # The old source of the path: the card folder sits right under it, and it is still refused without WORKSPACE.
        os.environ.pop("HERMES_KANBAN_WORKSPACE", None)
        os.environ["HERMES_KANBAN_WORKSPACES_ROOT"] = str(self.root)
        self.assertNothingRegistered()

    def test_empty_values(self):
        for name in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE"):
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: ""}):
                self.assertNothingRegistered()

    def test_the_workspace_basename_is_another_card_than_the_workers(self):
        other = self.root / OTHER_CARD
        other.mkdir()
        os.environ["HERMES_KANBAN_WORKSPACE"] = str(other)  # a real folder, but not the one HERMES_KANBAN_TASK names
        self.assertNothingRegistered()

    def test_the_workspace_basename_is_not_a_card_id_at_all(self):
        folder = self.root / "scratch"
        folder.mkdir()
        os.environ["HERMES_KANBAN_WORKSPACE"] = str(folder)
        self.assertNothingRegistered()

    def test_the_workspace_is_the_cards_parent_folder(self):
        os.environ["HERMES_KANBAN_WORKSPACE"] = str(self.root)
        self.assertNothingRegistered()

    def test_the_workspace_is_a_folder_inside_the_card_folder(self):
        (self.card_dir / "sub").mkdir()
        os.environ["HERMES_KANBAN_WORKSPACE"] = str(self.card_dir / "sub")
        self.assertNothingRegistered()

    def test_card_names_that_are_not_eight_lowercase_hex_digits_after_t_underscore(self):
        for bad in ("t_0123ABCD", "t_0123abc", "t_0123abcde", "t_0123abcg", "T_0123abcd", "0123abcd",
                    "t_0123abcd\n", " t_0123abcd", "t_0123abcd ", "t_0123abcd/", "t_0123abcd/../t_deadbeef",
                    "../t_0123abcd", "t_٠١٢٣٤٥٦٧", "default", "task"):
            with self.subTest(card=bad):
                self.workspace._reset()
                # The folder is there under that very name, so only the name check can refuse it.
                folder = self.root / bad
                if "/" not in bad and bad.strip("."):
                    folder.mkdir(exist_ok=True)
                with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": bad, "HERMES_KANBAN_WORKSPACE": str(folder)}):
                    self.assertNothingRegistered()

    def test_the_folder_does_not_exist(self):
        shutil.rmtree(self.card_dir)
        (self.root / OTHER_CARD).mkdir()  # another card's folder is no substitute
        self.assertNothingRegistered()

    def test_the_card_path_is_a_file(self):
        shutil.rmtree(self.card_dir)
        self.card_dir.write_text("not a directory")
        self.assertNothingRegistered()

    def test_the_card_folder_is_a_symlink_even_to_a_real_directory(self):
        shutil.rmtree(self.card_dir)
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.card_dir.symlink_to(elsewhere, target_is_directory=True)
        self.assertNothingRegistered()

    def test_the_card_folder_is_a_symlink_to_another_cards_folder(self):
        shutil.rmtree(self.card_dir)
        (self.root / OTHER_CARD).mkdir()
        self.card_dir.symlink_to(self.root / OTHER_CARD, target_is_directory=True)
        self.assertNothingRegistered()

    def test_a_dangling_symlink(self):
        shutil.rmtree(self.card_dir)
        self.card_dir.symlink_to(self.root / "gone", target_is_directory=True)
        self.assertNothingRegistered()

    def test_a_parent_of_the_workspace_is_a_symlink(self):
        link = Path(tempfile.mkdtemp(dir=self.tmp)).resolve() / "via-link"
        link.symlink_to(self.root, target_is_directory=True)
        os.environ["HERMES_KANBAN_WORKSPACE"] = str(link / CARD)  # lstat says directory, realpath says otherwise
        self.assertNothingRegistered()

    def test_a_relative_workspace_is_refused_even_when_it_resolves_from_the_working_directory(self):
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        self.assertTrue(Path(CARD).is_dir())
        for relative in (CARD, "./" + CARD, "../" + self.root.name + "/" + CARD):
            with self.subTest(workspace=relative), mock.patch.dict(os.environ, {"HERMES_KANBAN_WORKSPACE": relative}):
                self.workspace._reset()
                self.assertNothingRegistered()

    def test_a_dotted_or_unclean_workspace(self):
        card = str(self.card_dir)
        for bad in (".", "", "/", card + "/", card + "/.", str(self.root) + "/../" + self.root.name + "/" + CARD,
                    str(self.root) + "/./" + CARD, card.replace("/", "//", 1), str(self.root) + "//" + CARD,
                    "~/" + CARD, "/" + CARD):
            with self.subTest(workspace=bad), mock.patch.dict(os.environ, {"HERMES_KANBAN_WORKSPACE": bad}):
                self.workspace._reset()
                self.assertNothingRegistered()

    def test_the_workspace_or_the_card_is_not_text(self):
        card = str(self.card_dir)
        self.assertIsNone(self.workspace.card_folder({"HERMES_KANBAN_WORKSPACE": card + "\0", "HERMES_KANBAN_TASK": CARD}))
        self.assertIsNone(self.workspace.card_folder({"HERMES_KANBAN_WORKSPACE": 5, "HERMES_KANBAN_TASK": CARD}))
        self.assertIsNone(self.workspace.card_folder({"HERMES_KANBAN_WORKSPACE": card, "HERMES_KANBAN_TASK": None}))
        self.assertEqual(self.workspace.card_folder({"HERMES_KANBAN_WORKSPACE": card, "HERMES_KANBAN_TASK": CARD}), card)

    def test_no_keys_to_register_under(self):
        self.package.on_session_start(session_id="")
        self.package.on_session_start()
        self.package.pre_llm_call(session_id="", task_id="")
        self.package.pre_tool_call(tool_name="terminal", args={}, task_id="", session_id="")
        self.package.pre_tool_call(tool_name="terminal", args={}, task_id=None, session_id=None)
        self.assertEqual(self.terminal.calls, [])

    def test_a_key_that_is_not_text(self):
        self.package.on_session_start(session_id=12345)
        self.package.pre_llm_call(session_id=["x"], task_id={"a": 1})
        self.assertEqual(self.terminal.calls, [])


class NeverRaisesAndRetries(WorkspaceCase):
    def test_hermes_failing_to_register_does_not_reach_the_session_and_is_retried_by_the_next_hook(self):
        self.terminal.fail_with = RuntimeError("boom")
        self.package.on_session_start(session_id="sess-1")
        self.package.pre_llm_call(session_id="sess-1", task_id="task-1")
        self.package.pre_tool_call(tool_name="terminal", args={}, task_id="task-1")
        self.assertEqual(self.terminal.calls, [])
        self.terminal.fail_with = None
        self.package.pre_tool_call(tool_name="terminal", args={}, task_id="task-1", session_id="sess-1")
        self.assertEqual(sorted(k for k, _ in self.terminal.calls), ["sess-1", "task-1"])

    def test_a_base_exception_that_is_not_an_error_still_propagates(self):
        # Ctrl-C and SystemExit are the process's, not ours to swallow.
        self.terminal.fail_with = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.package.on_session_start(session_id="sess-1")

    def test_a_hermes_without_the_function_is_a_no_op(self):
        bare = types.ModuleType("tools.terminal_tool")
        tools = types.ModuleType("tools")
        tools.terminal_tool = bare
        with mock.patch.dict(sys.modules, {"tools": tools, "tools.terminal_tool": bare}):
            self.package.on_session_start(session_id="sess-1")
            self.package.pre_llm_call(session_id="sess-1", task_id="task-1")

    def test_a_hermes_that_cannot_import_the_terminal_tool_is_a_no_op(self):
        with mock.patch.dict(sys.modules, {"tools": None, "tools.terminal_tool": None}):
            self.package.on_session_start(session_id="sess-1")
            self.package.pre_tool_call(tool_name="terminal", args={}, task_id="task-1")

    def test_a_failure_is_logged_once_not_on_every_tool_call(self):
        self.terminal.fail_with = RuntimeError("boom")
        with self.assertLogs(self.workspace.LOG, level="WARNING") as logs:
            for _ in range(5):
                self.package.pre_tool_call(tool_name="terminal", args={}, task_id="task-1")
        self.assertEqual(len(logs.records), 1)
        self.assertNotIn(str(self.root), logs.output[0])  # paths stay out of the log; the card id does not need to

    def test_a_refusal_is_silent(self):
        shutil.rmtree(self.card_dir)
        with self.assertNoLogs(self.workspace.LOG, level="WARNING"):
            self.package.on_session_start(session_id="sess-1")


class WhatTheOperatorGets(unittest.TestCase):
    def read(self, name):
        return (PLUGIN_DIR / name).read_text(encoding="utf-8")

    def test_register_wires_exactly_the_three_hooks(self):
        spec = importlib.util.spec_from_file_location(
            "hermesq_workspace_register", PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
        assert spec and spec.loader
        package = importlib.util.module_from_spec(spec)
        sys.modules["hermesq_workspace_register"] = package
        self.addCleanup(lambda: [sys.modules.pop(n) for n in list(sys.modules) if n.startswith("hermesq_workspace_register")])
        spec.loader.exec_module(package)
        registered = []

        class Ctx:
            def register_hook(self, name, callback, **_kw):
                registered.append((name, callback))

            def __getattr__(self, name):  # any other registration (cli, tool, platform) fails the test
                raise AssertionError(f"register touched ctx.{name}")

        package.register(Ctx())
        self.assertEqual([n for n, _ in registered], ["on_session_start", "pre_llm_call", "pre_tool_call"])
        self.assertTrue(all(callable(cb) for _, cb in registered))

    def test_the_manifest_names_the_sibling_and_carries_no_adapter_and_no_secret(self):
        manifest = self.read("plugin.yaml")
        self.assertRegex(manifest, r"(?m)^name: hermesq-workspace$")
        self.assertRegex(manifest, r"(?m)^kind: standalone$")
        for forbidden in ("HERMESQ_URL", "HERMESQ_SECRET", "password: true", "requires_env", "optional_env",
                          "kind: platform"):
            self.assertNotIn(forbidden, manifest)

    def test_the_package_pulls_nothing_from_the_platform_plugin(self):
        for path in PLUGIN_DIR.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            for forbidden in ("hermes-plugin", "from hermesq", "import hermesq", "adapter", "HERMESQ_"):
                self.assertNotIn(forbidden, text, f"{path.name} mentions {forbidden}")

    def test_the_readme_covers_install_rollback_and_the_proof_to_run_on_a_real_profile(self):
        readme = self.read("README.md")
        for needle in ("install", "rollback", "plugins.enabled", "docker_mount_cwd_to_workspace",
                       "HERMES_KANBAN_WORKSPACE", "HERMES_KANBAN_TASK", "hermes-task-id"):
            self.assertIn(needle, readme)

    def test_the_readme_says_the_workspaces_root_is_not_the_source(self):
        readme = self.read("README.md")
        self.assertIn("HERMES_KANBAN_WORKSPACES_ROOT", readme)  # named, to say it is not used
        self.assertNotIn("<HERMES_KANBAN_WORKSPACES_ROOT>/<HERMES_KANBAN_TASK>", readme)


if __name__ == "__main__":
    unittest.main()
