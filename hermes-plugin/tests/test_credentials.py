"""Stdlib tests for how the wizard handles credentials: a value is stored through one narrow port,
never printed, never in argv, never in a file the wizard writes, and a masked console enforces it."""

import io
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _plugin_pkg import load  # noqa: E402

cr = load("credentials")
runner = load("runner")

PEM = "\n".join(("-----BEGIN RSA " + "PRIVATE KEY-----", "MIIEowIBAAKCAQEAxxxxSECRETxxxx", "-----END RSA " + "PRIVATE KEY-----")) + "\n"


class FakeHermes:
    def __init__(self, code=0, out=""):
        self.calls, self.code, self.out = [], code, out

    def run(self, *args, **kw):
        self.calls.append(args)
        return runner.Result(self.code, self.out, "")


class ConsoleTest(unittest.TestCase):
    def console(self):
        buf = io.StringIO()
        return cr.Console(buf), buf

    def test_registered_values_are_masked_everywhere(self):
        console, buf = self.console()
        console.register("s3cr3t-value")
        console.say("token is s3cr3t-value, again s3cr3t-value")
        console.error("failed with s3cr3t-value")
        self.assertNotIn("s3cr3t-value", buf.getvalue())
        self.assertEqual(buf.getvalue().count("***"), 3)

    def test_each_line_of_a_multiline_secret_is_masked_on_its_own(self):
        console, buf = self.console()
        console.register(PEM)
        console.say("leak: MIIEowIBAAKCAQEAxxxxSECRETxxxx")
        self.assertNotIn("SECRET", buf.getvalue())

    def test_the_base64_form_is_masked_too(self):
        console, buf = self.console()
        encoded = cr.b64(PEM)
        console.register(PEM)
        console.say(f"stored {encoded}")
        self.assertNotIn(encoded, buf.getvalue())

    def test_longest_secret_wins_so_no_tail_is_left_visible(self):
        console, buf = self.console()
        console.register("abcdef")
        console.register("abcdefghij")
        console.say("x abcdefghij y")
        self.assertEqual(buf.getvalue(), "x *** y\n")

    def test_short_values_are_not_registered_so_ordinary_words_survive(self):
        console, buf = self.console()
        console.register("ab")
        console.say("about")
        self.assertEqual(buf.getvalue(), "about\n")

    def test_plain_text_passes_unchanged(self):
        console, buf = self.console()
        console.say("hello")
        self.assertEqual(buf.getvalue(), "hello\n")


class EncodeTest(unittest.TestCase):
    def test_b64_is_one_line_and_round_trips(self):
        import base64
        encoded = cr.b64(PEM)
        self.assertNotIn("\n", encoded)
        self.assertEqual(base64.b64decode(encoded).decode(), PEM)


class FakeSaver:
    def __init__(self):
        self.saved = {}

    def __call__(self, name, value):
        self.saved[name] = value


class StoreTest(unittest.TestCase):
    def store(self, env=None, saver=None, hermes=None):
        return cr.HermesCredentialStore(hermes or FakeHermes(), env=env if env is not None else {}, saver=saver or FakeSaver())

    def test_put_goes_to_the_saver_and_never_to_argv(self):
        saver, hermes = FakeSaver(), FakeHermes()
        self.store(saver=saver, hermes=hermes).put("SLACK_BOT_TOKEN", "xoxb-111-222-abc")
        self.assertEqual(saver.saved, {"SLACK_BOT_TOKEN": "xoxb-111-222-abc"})
        self.assertEqual(hermes.calls, [])

    def test_has_reads_the_environment_and_ignores_blank_values(self):
        s = self.store(env={"A": "x", "B": "   ", "C": ""})
        self.assertTrue(s.has("A"))
        self.assertFalse(s.has("B"))
        self.assertFalse(s.has("C"))
        self.assertFalse(s.has("MISSING"))

    def test_bad_names_and_values_are_refused_before_saving(self):
        saver = FakeSaver()
        s = self.store(saver=saver)
        for name in ("lower", "A B", "A=B", "", "1A", "A\n"):
            with self.assertRaises(cr.CredentialError, msg=repr(name)):
                s.put(name, "value")
        for value in ("", "   ", "two\nlines", None):
            with self.assertRaises(cr.CredentialError, msg=repr(value)):
                s.put("GOOD_NAME", value)
        self.assertEqual(saver.saved, {})

    def test_the_error_never_carries_the_value(self):
        def boom(name, value):
            raise OSError(f"disk full while writing {value}")
        with self.assertRaises(cr.CredentialError) as ctx:
            self.store(saver=boom).put("GOOD_NAME", "very-secret-123")
        self.assertNotIn("very-secret-123", str(ctx.exception))

    def test_outside_hermes_there_is_no_saver_and_the_message_says_so(self):
        s = cr.HermesCredentialStore(FakeHermes(), env={})
        s._saver = None
        with self.assertRaisesRegex(cr.CredentialError, "inside Hermes"):
            s.put("GOOD_NAME", "value")

    def test_link_maps_the_variable_to_a_reference_with_the_native_command(self):
        hermes = FakeHermes()
        self.store(hermes=hermes).link("LINEAR_CLIENT_SECRET", "op://Team/Linear/secret")
        self.assertEqual(hermes.calls, [("secrets", "onepassword", "set", "LINEAR_CLIENT_SECRET", "op://Team/Linear/secret")])

    def test_link_refuses_anything_that_is_not_a_reference(self):
        hermes = FakeHermes()
        s = self.store(hermes=hermes)
        for ref in ("xoxb-real-token", "https://example.com", "", "op://a\nb"):
            with self.assertRaisesRegex(cr.CredentialError, "reference", msg=ref):
                s.link("SLACK_BOT_TOKEN", ref)
        self.assertEqual(hermes.calls, [])

    def test_link_failure_is_reported_with_the_native_message(self):
        with self.assertRaisesRegex(cr.CredentialError, "op not found"):
            self.store(hermes=FakeHermes(1, "op not found")).link("SLACK_BOT_TOKEN", "op://a/b/c")


class RunnerTest(unittest.TestCase):
    def test_missing_hermes_binary_is_a_clear_error(self):
        h = runner.Hermes(which=lambda name: None)
        with self.assertRaisesRegex(runner.HermesNotFound, "hermes"):
            h.run("profile", "list")

    def test_run_passes_arguments_as_a_list_and_returns_code_and_output(self):
        seen = {}

        def fake_run(argv, **kw):
            seen["argv"], seen["kw"] = argv, kw

            class Done:
                returncode, stdout, stderr = 3, "out", "err"
            return Done()

        h = runner.Hermes(which=lambda name: "/bin/hermes", run=fake_run)
        res = h.run("profile", "create", "a b; and c", "--description", "x")
        self.assertEqual(seen["argv"], ["/bin/hermes", "profile", "create", "a b; and c", "--description", "x"])
        self.assertFalse(seen["kw"].get("shell"))
        self.assertEqual((res.code, res.stdout, res.stderr), (3, "out", "err"))
        self.assertEqual(res.text, "out\nerr")

    def test_timeout_becomes_a_failed_result_not_a_crash(self):
        import subprocess

        def slow(argv, **kw):
            raise subprocess.TimeoutExpired(argv, 1)

        res = runner.Hermes(which=lambda n: "/bin/hermes", run=slow).run("gateway", "restart")
        self.assertEqual(res.code, 124)
        self.assertIn("timed out", res.stderr)


if __name__ == "__main__":
    unittest.main()
