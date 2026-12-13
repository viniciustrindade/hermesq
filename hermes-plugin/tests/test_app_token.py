"""Stdlib tests for the GitHub App token minting: the installation lookup, the narrowed ``access_tokens`` request, the
renewal rules and what the log may say. GitHub is a fake behind the injected ``get`` / ``post``; the JWT is signed by
an injected function so the tests need no PyJWT (the one test of its absence blocks the import)."""

import json
import os
import sys
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _plugin_pkg import load  # noqa: E402

at = load("app_token")
cr = load("credentials")

T0 = datetime(2026, 1, 10, 12, 0, 0, tzinfo=UTC)
PEM = "\n".join(("-----BEGIN RSA " + "PRIVATE KEY-----", "MIIEowIBAAKCAQEAxxxxSECRETxxxx", "-----END RSA " + "PRIVATE KEY-----")) + "\n"
JWT = "eyJhbGciOiJSUzI1NiJ9.signed-app-jwt.sig"


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class FakeGitHub:
    """``GET /repos/{o}/{r}/installation`` and ``POST /app/installations/{id}/access_tokens``, recording both."""

    def __init__(self, clock):
        self.clock, self.calls, self.minted = clock, [], 0
        self.installations = {"acme": 11, "other": 22}
        # what the installation holds: more than the plugin asks for, `write` included (read is then allowed)
        self.held = {"metadata": "read", "pull_requests": "write", "issues": "write", "checks": "write",
                     "statuses": "read", "contents": "write", "actions": "write"}
        self.lookup_status = 200
        self.mint_status = 201
        self.lifetime = 3600

    def get(self, url, headers):
        self.calls.append(("GET", url, dict(headers), None))
        owner = url.split("/")[4]
        if self.lookup_status != 200 or owner not in self.installations:
            return self.lookup_status if self.lookup_status != 200 else 404, {"message": "Not Found"}
        return 200, {"id": self.installations[owner], "permissions": dict(self.held)}

    def post(self, url, headers, data):
        self.calls.append(("POST", url, dict(headers), json.loads(data)))
        if self.mint_status != 201:
            return self.mint_status, {"message": "Validation Failed"}
        self.minted += 1
        return 201, {"token": f"ghs_minted_{self.minted}", "expires_at": iso(self.clock() + timedelta(seconds=self.lifetime))}


REPOS = ("acme/api", "acme/web", "other/tool")


class Minting(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.api = FakeGitHub(self.clock)
        self.tokens = at.AppTokens(4242, PEM, REPOS, get=self.api.get, post=self.api.post, clock=self.clock,
                                   sign=lambda app_id, pem: JWT)

    def test_the_installation_comes_from_a_repository_of_the_owner_and_the_request_is_narrowed(self):
        self.assertEqual(self.tokens.token("acme"), "ghs_minted_1")
        lookup, mint = self.api.calls
        self.assertEqual(lookup[:2], ("GET", "https://api.github.com/repos/acme/api/installation"))
        self.assertEqual(mint[:2], ("POST", "https://api.github.com/app/installations/11/access_tokens"))
        for _, _, headers, _ in self.api.calls:
            self.assertEqual(headers["Authorization"], f"Bearer {JWT}")
        self.assertEqual(mint[3], {
            "permissions": {"metadata": "read", "pull_requests": "read", "issues": "read", "checks": "read",
                            "statuses": "read"},
            "repositories": ["api", "web"],
        })

    def test_a_permission_the_installation_does_not_hold_is_left_out_and_named_in_one_log_line(self):
        del self.api.held["statuses"]  # GitHub answers 422 to a permission the installation lacks
        with self.assertLogs(at.logger, level="WARNING") as logs:
            self.tokens.token("acme")
        self.assertEqual(self.api.calls[1][3]["permissions"], {"metadata": "read", "pull_requests": "read",
                                                                "issues": "read", "checks": "read"})
        self.assertEqual(len(logs.output), 1)
        self.assertIn("statuses", logs.output[0])
        self.assertIn("acme", logs.output[0])

    def test_without_pull_requests_or_metadata_there_is_nothing_to_read_so_no_token_is_asked_for(self):
        for missing in at.REQUIRED:
            with self.subTest(missing=missing):
                self.api.held = {k: v for k, v in self.api.held.items() if k != missing}
                self.tokens.invalidate()
                with self.assertRaises(at.AppTokenError) as caught:
                    self.tokens.token("acme")
                self.assertIn("permissions", str(caught.exception))
                self.assertNotIn("POST", [call[0] for call in self.api.calls])

    def test_the_permissions_are_read_only_and_exactly_those_the_source_needs(self):
        self.assertEqual(set(at.PERMISSIONS), {"metadata", "pull_requests", "issues", "checks", "statuses"})
        self.assertEqual(set(at.PERMISSIONS.values()), {"read"})

    def test_one_token_per_owner(self):
        self.assertEqual(self.tokens.token("acme"), "ghs_minted_1")
        self.assertEqual(self.tokens.token("other"), "ghs_minted_2")
        posts = [call for call in self.api.calls if call[0] == "POST"]
        self.assertEqual([p[1] for p in posts], [
            "https://api.github.com/app/installations/11/access_tokens",
            "https://api.github.com/app/installations/22/access_tokens"])
        self.assertEqual(posts[1][3]["repositories"], ["tool"])

    def test_a_valid_token_is_reused(self):
        self.tokens.token("acme")
        self.clock.advance(3600 - 601)  # 10 min and 1 s left
        self.assertEqual(self.tokens.token("acme"), "ghs_minted_1")
        self.assertEqual(len(self.api.calls), 2)

    def test_with_less_than_ten_minutes_left_it_is_renewed_without_asking_for_the_installation_again(self):
        self.tokens.token("acme")
        self.clock.advance(3600 - 599)  # 9 min 59 s left
        self.assertEqual(self.tokens.token("acme"), "ghs_minted_2")
        self.assertEqual([call[0] for call in self.api.calls], ["GET", "POST", "POST"])

    def test_invalidate_drops_the_tokens_and_the_installation_ids(self):
        self.tokens.token("acme")
        self.tokens.invalidate()
        self.assertEqual(self.tokens.token("acme"), "ghs_minted_2")
        self.assertEqual([call[0] for call in self.api.calls], ["GET", "POST", "GET", "POST"])

    def test_an_owner_without_repositories_is_an_error(self):
        with self.assertRaises(at.AppTokenError):
            self.tokens.token("nobody")

    def test_a_refused_lookup_or_mint_says_the_status_and_nothing_else(self):
        for field, status in (("lookup_status", 404), ("mint_status", 422)):
            with self.subTest(field=field):
                setattr(self.api, field, status)
                self.tokens.invalidate()
                with self.assertRaises(at.AppTokenError) as caught:
                    self.tokens.token("acme")
                self.assertIn(f"HTTP {status}", str(caught.exception))
                self.assertNotIn(JWT, str(caught.exception))
                setattr(self.api, field, 200 if field == "lookup_status" else 201)

    def test_a_lookup_that_names_no_installation_is_an_error(self):
        for answer in ({}, {"id": "x"}, {"id": True}):
            with self.subTest(answer=answer):
                tokens = at.AppTokens(1, PEM, REPOS, get=lambda u, h: (200, answer), post=self.api.post,
                                      clock=self.clock, sign=lambda a, p: JWT)
                with self.assertRaises(at.AppTokenError):
                    tokens.token("acme")

    def test_an_answer_without_a_token_or_expiry_is_an_error(self):
        for answer in ({}, {"token": "ghs_x"}, {"token": "", "expires_at": iso(T0)}, {"token": "ghs_x", "expires_at": "soon"}):
            with self.subTest(answer=answer):
                tokens = at.AppTokens(1, PEM, REPOS, get=self.api.get, post=lambda u, h, d: (201, answer),
                                      clock=self.clock, sign=lambda a, p: JWT)
                with self.assertRaises(at.AppTokenError) as caught:
                    tokens.token("acme")
                self.assertNotIn("ghs_x", str(caught.exception))

    def test_a_network_failure_is_an_error_of_the_mint_not_an_oserror(self):
        def down(url, headers):
            raise OSError("connection reset")

        tokens = at.AppTokens(1, PEM, REPOS, get=down, post=self.api.post, clock=self.clock, sign=lambda a, p: JWT)
        with self.assertRaises(at.AppTokenError):
            tokens.token("acme")

    def test_a_signing_failure_never_carries_the_key(self):
        def boom(app_id, pem):
            raise ValueError("could not parse " + pem)

        tokens = at.AppTokens(1, PEM, REPOS, get=self.api.get, post=self.api.post, clock=self.clock, sign=boom)
        with self.assertRaises(at.AppTokenError) as caught:
            tokens.token("acme")
        self.assertNotIn("SECRET", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)


class Build(unittest.TestCase):
    ENV = {at.APP_ID_ENV: "4242", at.APP_KEY_ENV: cr.b64(PEM)}

    def build(self, env=None, **kw):
        env = self.ENV if env is None else env
        kw.setdefault("sign", lambda app_id, pem: JWT)
        return at.build(env.get, at.APP_ID_ENV, at.APP_KEY_ENV, REPOS, **kw)

    def test_it_builds_from_the_two_variables(self):
        self.assertIsInstance(self.build(), at.AppTokens)

    def test_it_signs_once_so_a_bad_key_is_found_at_start_up(self):
        seen = []
        self.build(sign=lambda app_id, pem: seen.append((app_id, pem)) or JWT)
        self.assertEqual(seen, [(4242, PEM)])

    def test_a_missing_or_malformed_variable_turns_the_source_off_with_one_line_naming_the_variable(self):
        cases = (
            ({at.APP_KEY_ENV: self.ENV[at.APP_KEY_ENV]}, at.APP_ID_ENV),
            ({at.APP_ID_ENV: "4242"}, at.APP_KEY_ENV),
            ({**self.ENV, at.APP_ID_ENV: "not-a-number"}, at.APP_ID_ENV),
            ({**self.ENV, at.APP_ID_ENV: "0"}, at.APP_ID_ENV),
            ({**self.ENV, at.APP_KEY_ENV: "%%%not base64%%%"}, at.APP_KEY_ENV),
            ({**self.ENV, at.APP_KEY_ENV: cr.b64("just text")}, at.APP_KEY_ENV),
        )
        for env, name in cases:
            with self.subTest(name=name, env=sorted(env)), self.assertLogs(at.logger, level="INFO") as logs:
                self.assertIsNone(self.build(env))
            self.assertEqual(len(logs.output), 1)
            self.assertIn(name, logs.output[0])
            self.assertNotIn("not-a-number", logs.output[0])
            self.assertNotIn("SECRET", logs.output[0])

    def test_without_pyjwt_the_source_is_off_with_one_line_and_no_exception(self):
        with mock.patch.dict(sys.modules, {"jwt": None}), self.assertLogs(at.logger, level="INFO") as logs:
            self.assertIsNone(at.build(self.ENV.get, at.APP_ID_ENV, at.APP_KEY_ENV, REPOS))
        self.assertEqual(len(logs.output), 1)
        self.assertIn("PyJWT", logs.output[0])

    def test_an_invalid_key_is_off_with_one_line_that_never_quotes_it(self):
        def reject(app_id, pem):
            raise ValueError("Could not deserialize key data: " + pem + " " + cr.b64(pem))

        with self.assertLogs(at.logger, level="INFO") as logs:
            self.assertIsNone(self.build(sign=reject))
        self.assertEqual(len(logs.output), 1)
        for secret in ("SECRET", PEM, cr.b64(PEM), self.ENV[at.APP_KEY_ENV]):
            self.assertNotIn(secret, logs.output[0])


class LogsNeverCarryCredentials(unittest.TestCase):
    def test_a_full_mint_and_every_failure_leave_no_token_jwt_or_key_in_the_log(self):
        clock = Clock()
        api = FakeGitHub(clock)
        tokens = at.AppTokens(4242, PEM, REPOS, get=api.get, post=api.post, clock=clock, sign=lambda a, p: JWT)
        with self.assertLogs(at.logger, level="DEBUG") as logs:
            tokens.token("acme")
            api.mint_status = 403
            tokens.invalidate()
            with self.assertRaises(at.AppTokenError):
                tokens.token("acme")
        text = "\n".join(logs.output)
        for secret in (JWT, "ghs_minted_1", PEM, cr.b64(PEM), "SECRET"):
            self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()
