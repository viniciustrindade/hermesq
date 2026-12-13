"""`hermes hermesq init` is reachable from the plugin's own CLI hook (`register_cli`, which `register` calls), next to
`check`, and a dry run through it prints the plan and the config without touching anything."""

import argparse
import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _plugin_pkg import load  # noqa: E402


def parse(cli, *argv):
    parser = argparse.ArgumentParser(prog="hermes hermesq")
    cli.setup(parser)
    return parser.parse_args(argv)


class InitCommandTest(unittest.TestCase):
    def run_dry(self, cli):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp, "hermesq.yaml")
            args = parse(cli, "init", "--team", "dev=2,qa=1", "--repo", "octo/app", "--yes", "--dry-run", "--config", str(target))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = args.func(args)
            self.assertFalse(target.exists())
        return code, out.getvalue()

    def test_registered_as_a_package(self):
        code, out = self.run_dry(load("cli"))
        self.assertEqual(code, 0)
        self.assertIn("dev-1", out)
        self.assertIn("distribution:", out)

    def test_register_cli_hands_hermes_the_hermesq_command_with_init_and_check(self):
        cli = load("cli")
        seen = {}

        class Ctx:
            def register_cli_command(self, **kw):
                seen.update(kw)

        cli.register_cli(Ctx())
        self.assertEqual(seen["name"], "hermesq")
        parser = argparse.ArgumentParser(prog="hermes hermesq")
        seen["setup_fn"](parser)
        self.assertEqual(parser.parse_args(["init", "--yes"]).hermesq_command, "init")
        self.assertEqual(parser.parse_args(["check"]).hermesq_command, "check")

    def test_check_is_still_there(self):
        self.assertEqual(parse(load("cli"), "check").hermesq_command, "check")

    def test_init_without_flags_and_without_a_terminal_fails_naming_the_flag(self):
        cli = load("cli")
        args = parse(cli, "init", "--yes")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = args.func(args)
        self.assertEqual(code, 2)
        self.assertIn("--team", err.getvalue())

    def test_init_help_names_the_main_flags(self):
        cli = load("cli")
        parser = argparse.ArgumentParser(prog="hermes hermesq")
        cli.setup(parser)
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        text = sub.choices["init"].format_help()
        for flag in ("--team", "--repo", "--adopt", "--dry-run", "--secret-ref", "--prove"):
            self.assertIn(flag, text)


if __name__ == "__main__":
    unittest.main()
