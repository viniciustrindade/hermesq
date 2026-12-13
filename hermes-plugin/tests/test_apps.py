"""Stdlib tests for the app flows of the init wizard: the GitHub manifest flow (a loopback page, the
one-time code exchange, the installation id), the Slack manifest and the guided Linear check.
The GitHub server is exercised over real loopback HTTP; GitHub, Slack and Linear are fakes behind
injected functions."""

import http.client
import io
import json
import os
import sys
import unittest
import urllib.parse
from email.message import Message

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _plugin_pkg import load  # noqa: E402

apps = load("apps")
cr = load("credentials")

PEM = "\n".join(("-----BEGIN RSA " + "PRIVATE KEY-----", "MIIEowIBAAKCAQEAxxxxSECRETxxxx", "-----END RSA " + "PRIVATE KEY-----")) + "\n"
ALLOWED_PERMISSIONS = {"contents", "pull_requests", "issues", "checks", "statuses", "metadata"}


class FakeStore:
    def __init__(self, existing=()):
        self.values = dict.fromkeys(existing, "already")
        self.puts = []

    def has(self, name):
        return name in self.values

    def put(self, name, value):
        self.puts.append(name)
        self.values[name] = value


class ManifestTest(unittest.TestCase):
    def manifest(self, kind):
        return apps.github_manifest(kind, name=f"octo-{kind}", owner="octo", redirect_url="http://127.0.0.1:9/callback",
                                    setup_url="http://127.0.0.1:9/installed/n0nce")

    def test_the_author_writes_code_and_the_reviewer_cannot(self):
        author, reviewer = self.manifest("author")["default_permissions"], self.manifest("reviewer")["default_permissions"]
        self.assertEqual(author["contents"], "write")
        self.assertEqual(reviewer["contents"], "read")
        for perms in (author, reviewer):
            self.assertEqual(perms["pull_requests"], "write")
            self.assertEqual(perms["metadata"], "read")

    def test_permissions_are_least_privilege_and_never_admin_or_workflows(self):
        for kind in ("author", "reviewer"):
            perms = self.manifest(kind)["default_permissions"]
            self.assertLessEqual(set(perms), ALLOWED_PERMISSIONS, kind)
            self.assertNotIn("admin", perms.values())
            for banned in ("workflows", "actions", "administration", "secrets", "members", "organization_administration"):
                self.assertNotIn(banned, perms)

    def test_no_webhook_no_events_and_private(self):
        m = self.manifest("author")
        self.assertEqual(m["hook_attributes"]["active"], False)
        self.assertEqual(m["default_events"], [])
        self.assertIs(m["public"], False)

    def test_redirect_and_setup_urls_and_name(self):
        m = self.manifest("reviewer")
        self.assertEqual(m["redirect_url"], "http://127.0.0.1:9/callback")
        self.assertEqual(m["setup_url"], "http://127.0.0.1:9/installed/n0nce")
        self.assertEqual(m["name"], "octo-reviewer")
        self.assertEqual(m["url"], "https://github.com/octo")
        self.assertTrue(m["description"])

    def test_a_change_of_the_repository_selection_brings_the_owner_back_to_be_checked(self):
        self.assertIs(self.manifest("author")["setup_on_update"], True)

    def test_unknown_kind_is_refused(self):
        with self.assertRaises(apps.AppError):
            apps.github_manifest("admin", name="x", owner="o", redirect_url="r", setup_url="s")

    def test_create_url_for_an_org_and_for_a_user(self):
        self.assertEqual(apps.github_create_url("octo", "org", "st4te"),
                         "https://github.com/organizations/octo/settings/apps/new?state=st4te")
        self.assertEqual(apps.github_create_url("octo", "user", "st4te"), "https://github.com/settings/apps/new?state=st4te")
        with self.assertRaises(apps.AppError):
            apps.github_create_url("octo", "team", "st4te")

    def test_names_are_validated(self):
        for bad in ("Octo", "a b", "-x", "x" * 30, ""):
            with self.assertRaises(apps.AppError, msg=bad):
                apps.check_app_prefix(bad)
        self.assertEqual(apps.check_app_prefix("octo-team"), "octo-team")

    def test_env_names_per_kind(self):
        self.assertEqual(apps.github_env_names("author"), (
            "HERMESQ_GITHUB_AUTHOR_APP_ID", "HERMESQ_GITHUB_AUTHOR_APP_PEM_B64", "HERMESQ_GITHUB_AUTHOR_INSTALLATION_ID"))


class SlackTest(unittest.TestCase):
    def test_manifest_is_socket_mode_with_minimal_bot_scopes(self):
        m = apps.slack_manifest("Octo team")
        self.assertIs(m["settings"]["socket_mode_enabled"], True)
        self.assertEqual(m["oauth_config"]["scopes"].keys(), {"bot"})
        scopes = set(m["oauth_config"]["scopes"]["bot"])
        self.assertEqual(scopes, {"app_mentions:read", "chat:write", "im:history", "im:read", "im:write"})
        self.assertNotIn("chat:write.customize", scopes)  # nothing in the plugin or the Slack adapter uses it
        self.assertEqual(m["display_information"]["name"], "Octo team")
        self.assertNotIn("request_url", json.dumps(m))

    def test_create_url_carries_the_manifest(self):
        m = apps.slack_manifest("Octo team")
        url = apps.slack_create_url(m)
        parsed = urllib.parse.urlparse(url)
        self.assertEqual((parsed.scheme, parsed.netloc, parsed.path), ("https", "api.slack.com", "/apps"))
        query = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(query["new_app"], ["1"])
        self.assertEqual(json.loads(query["manifest_json"][0]), m)

    def test_token_shapes(self):
        self.assertTrue(apps.looks_like_slack_bot_token("xoxb-123-456-abcdef"))
        self.assertFalse(apps.looks_like_slack_bot_token("xa" + "pp-1-A-2-abc"))
        self.assertTrue(apps.looks_like_slack_app_token("xa" + "pp-1-A0123-456-abcdef"))
        self.assertFalse(apps.looks_like_slack_app_token("xoxb-123"))
        self.assertTrue(apps.looks_like_slack_user_id("U012ABCDE"))
        self.assertFalse(apps.looks_like_slack_user_id("alice"))

    def test_auth_check_reports_the_workspace_and_never_the_token(self):
        calls = []

        def post(url, headers, data):
            calls.append((url, headers))
            return 200, {"ok": True, "team": "Octo", "user": "octo-bot"}

        res = apps.check_slack("xoxb-123-456-secret", post)
        self.assertTrue(res.ok)
        self.assertIn("Octo", res.message)
        self.assertNotIn("secret", res.message)
        self.assertEqual(calls[0][0], "https://slack.com/api/auth.test")
        self.assertEqual(calls[0][1]["Authorization"], "Bearer xoxb-123-456-secret")

    def test_auth_check_failure_gives_slacks_reason(self):
        res = apps.check_slack("xoxb-1-2-x", lambda url, headers, data: (200, {"ok": False, "error": "invalid_auth"}))
        self.assertFalse(res.ok)
        self.assertIn("invalid_auth", res.message)

    def test_auth_check_survives_a_network_error(self):
        def post(url, headers, data):
            raise OSError("no route")
        res = apps.check_slack("xoxb-1-2-x", post)
        self.assertFalse(res.ok)
        self.assertIn("could not reach", res.message)


class LinearTest(unittest.TestCase):
    def test_guide_lists_what_to_paste_and_where(self):
        guide = apps.linear_guide("Octo team")
        self.assertEqual(guide.url, "https://linear.app/settings/api/applications/new")
        text = "\n".join(f"{k}: {v}" for k, v in guide.fields)
        for expected in ("Octo team", "client credentials", "read", "write", "app:assignable", "app:mentionable"):
            self.assertIn(expected.lower(), text.lower())

    def test_check_exchanges_client_credentials_and_hides_the_token(self):
        seen = {}

        def post(url, headers, data):
            seen.update(url=url, data=dict(urllib.parse.parse_qsl(data)))
            return 200, {"access_token": "lin_api_TOKEN123", "token_type": "Bearer", "expires_in": 2592000}

        res = apps.check_linear("cid", "csecret", post)
        self.assertTrue(res.ok)
        self.assertNotIn("TOKEN123", res.message)
        self.assertEqual(seen["url"], "https://api.linear.app/oauth/token")
        self.assertEqual(seen["data"], {"grant_type": "client_credentials", "scope": "read", "client_id": "cid",
                                        "client_secret": "csecret"})

    def test_check_failure_says_why_and_never_echoes_the_secret(self):
        def post(url, headers, data):
            return 400, {"error": "invalid_client", "error_description": "bad secret csecret"}

        res = apps.check_linear("cid", "csecret", post)
        self.assertFalse(res.ok)
        self.assertIn("invalid_client", res.message)
        self.assertNotIn("csecret", res.message)

    def test_check_hint_when_client_credentials_are_off(self):
        res = apps.check_linear("cid", "cs", lambda u, h, d: (400, {"error": "unsupported_grant_type",
                                                                     "error_description": "Client does not support the client_credentials grant type"}))
        self.assertFalse(res.ok)
        self.assertIn("client credentials", res.message.lower())

    def test_check_with_no_token_in_the_answer_fails(self):
        res = apps.check_linear("cid", "cs", lambda u, h, d: (200, {}))
        self.assertFalse(res.ok)


class NetworkTest(unittest.TestCase):
    class Answer:
        def __init__(self, status, body):
            self.status, self._body = status, body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def test_convert_posts_the_code_to_the_conversions_endpoint(self):
        seen = {}

        def opener(request, timeout):
            seen.update(url=request.full_url, method=request.get_method(), timeout=timeout)
            return self.Answer(201, b'{"id": 7, "slug": "octo-author", "pem": "x"}')

        self.assertEqual(apps.github_convert("abc123", opener)["id"], 7)
        self.assertEqual(seen["url"], "https://api.github.com/app-manifests/abc123/conversions")
        self.assertEqual(seen["method"], "POST")
        self.assertLessEqual(seen["timeout"], 30)

    def test_convert_quotes_the_code_into_the_path(self):
        urls = []

        def opener(request, timeout):
            urls.append(request.full_url)
            return self.Answer(201, b"{}")

        apps.github_convert("a/../b?x", opener)
        self.assertNotIn("/../", urls[0])

    def test_convert_failure_does_not_echo_the_code(self):
        import urllib.error

        def refused(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", Message(), None)

        with self.assertRaises(apps.AppError) as ctx:
            apps.github_convert("SECRETCODE", refused)
        self.assertIn("404", str(ctx.exception))
        self.assertNotIn("SECRETCODE", str(ctx.exception))

        def broken(request, timeout):
            raise OSError("down")

        with self.assertRaises(apps.AppError):
            apps.github_convert("SECRETCODE", broken)

    def test_http_post_returns_status_and_json_and_survives_errors(self):
        import urllib.error
        self.assertEqual(apps.http_post("https://x", {}, "a=1", lambda r, timeout: self.Answer(200, b'{"ok": true}')), (200, {"ok": True}))
        self.assertEqual(apps.http_post("https://x", {}, "", lambda r, timeout: self.Answer(200, b"not json")), (200, {}))
        self.assertEqual(apps.http_post("https://x", {}, "", lambda r, timeout: self.Answer(200, b"[1]")), (200, {}))

        class Err(urllib.error.HTTPError):
            def __init__(self, url):
                super().__init__(url, 400, "Bad", Message(), io.BytesIO(b'{"error": "invalid_client"}'))

        def refused(request, timeout):
            raise Err(request.full_url)

        self.assertEqual(apps.http_post("https://x", {}, "", refused), (400, {"error": "invalid_client"}))


class VerifyInstallationTest(unittest.TestCase):
    """GET /app/installations/{id} with the App's own JWT: the id from the redirect is only trusted once GitHub
    says it belongs to this App and covers selected repositories only."""

    def verify(self, answer, status=200, minted=None, **kw):
        calls = []

        def get(url, headers):
            calls.append((url, headers))
            return status, answer

        def mint(app_id, pem):
            if minted is not None:
                raise minted
            return "JWT-VALUE"

        result = apps.verify_installation(4242, PEM, "99", get=get, mint=mint, **kw)
        return result, calls

    def test_an_installation_of_this_app_on_selected_repositories_is_accepted(self):
        result, calls = self.verify({"id": 99, "app_id": 4242, "repository_selection": "selected"})
        self.assertTrue(result.ok, result.message)
        (url, headers), = calls
        self.assertEqual(url, "https://api.github.com/app/installations/99")
        self.assertEqual(headers["Authorization"], "Bearer JWT-VALUE")

    def test_all_repositories_is_refused_and_the_message_says_how_to_fix_it(self):
        result, _ = self.verify({"id": 99, "app_id": 4242, "repository_selection": "all"})
        self.assertFalse(result.ok)
        self.assertIn("all repositories", result.message)
        self.assertIn("Only select repositories", result.message)

    def test_an_installation_of_another_app_is_refused(self):
        result, _ = self.verify({"id": 99, "app_id": 1, "repository_selection": "selected"})
        self.assertFalse(result.ok)
        self.assertIn("another app", result.message)

    def test_an_unexpected_or_missing_selection_is_refused(self):
        for answer in ({"id": 99, "app_id": 4242}, {"id": 99, "app_id": 4242, "repository_selection": "everything"},
                       {"id": 98, "app_id": 4242, "repository_selection": "selected"}, [], {}):
            self.assertFalse(self.verify(answer)[0].ok, answer)

    def test_a_refusal_from_github_is_a_refusal_with_its_status(self):
        result, _ = self.verify({"message": "Not Found"}, status=404)
        self.assertFalse(result.ok)
        self.assertIn("404", result.message)

    def test_a_key_that_cannot_sign_is_a_refusal_that_never_quotes_the_key(self):
        result, calls = self.verify({}, minted=ValueError("bad key " + PEM))
        self.assertFalse(result.ok)
        self.assertEqual(calls, [])
        self.assertNotIn("MIIEow", result.message)
        self.assertNotIn("JWT-VALUE", result.message)

    def test_the_token_never_appears_in_any_message(self):
        for answer, status in (({"app_id": 4242, "repository_selection": "all"}, 200), ({"message": "Bad credentials"}, 401)):
            self.assertNotIn("JWT-VALUE", self.verify(answer, status=status)[0].message)

    def test_the_default_signer_makes_a_short_lived_rs256_jwt_for_the_app(self):
        try:
            import jwt  # PyJWT ships with Hermes; the stdlib tests only run this where it exists
            from cryptography.hazmat.primitives.asymmetric import rsa
            from cryptography.hazmat.primitives import serialization
        except ImportError:
            self.skipTest("PyJWT with cryptography is only in the Hermes interpreter")
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                serialization.NoEncryption()).decode()
        token = apps.github_app_jwt(4242, pem, now=1_000_000)
        claims = jwt.decode(token, key.public_key(), algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
        self.assertEqual(claims["iss"], "4242")
        self.assertLessEqual(claims["exp"] - claims["iat"], 600)


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.out = io.StringIO()
        self.console = cr.Console(self.out)
        self.converted = []
        self.verified = []
        self.flow = self.make()
        self.addCleanup(self.flow.close)
        self.port = self.flow.port

    def make(self, kinds=("author", "reviewer"), convert=None, store=None, verify=None, **kw):
        def default_convert(code):
            self.converted.append(code)
            kind = "author" if len(self.converted) == 1 else "reviewer"
            return {"id": 4242, "slug": f"octo-{kind}", "pem": PEM, "client_secret": "CLIENT-SECRET-XYZ",
                    "webhook_secret": "WEBHOOK-SECRET-XYZ"}

        def default_verify(app_id, pem, installation_id):
            self.verified.append((app_id, installation_id))
            return apps.Check(True, "installation checked")

        return apps.ManifestFlow(kinds, owner="octo", owner_type="org", app_prefix="octo", store=store or self.store,
                                 console=self.console, convert=convert or default_convert,
                                 verify=verify or default_verify, **kw)

    def request(self, path, host=None, method="GET"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, headers={"Host": host or f"127.0.0.1:{self.port}"})
        resp = conn.getresponse()
        body = resp.read().decode()
        headers = dict(resp.getheaders())
        conn.close()
        return resp.status, body, headers

    def state_and_nonce(self, kind):
        return self.flow._state[kind], self.flow._nonce[kind]

    # -- the pages ----------------------------------------------------------------------------------

    def test_bound_to_loopback_and_urls_use_the_real_port(self):
        self.assertEqual(self.flow.host, "127.0.0.1")
        self.assertGreater(self.port, 0)
        self.assertEqual(self.flow.base_url, f"http://127.0.0.1:{self.port}")

    def test_non_loopback_bind_is_refused(self):
        for host in ("0.0.0.0", "192.168.1.5", "example.com", ""):
            with self.assertRaisesRegex(apps.AppError, "loopback", msg=host):
                self.make(host=host)

    def test_index_lists_each_app(self):
        status, body, _ = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("/app/author", body)
        self.assertIn("/app/reviewer", body)

    def test_app_page_posts_the_manifest_to_github_with_the_state(self):
        status, body, headers = self.request("/app/author")
        self.assertEqual(status, 200)
        state, nonce = self.state_and_nonce("author")
        self.assertIn(f"https://github.com/organizations/octo/settings/apps/new?state={state}", body)
        self.assertIn("octo-author", body)
        self.assertIn(f"/installed/{nonce}", body.replace("&#x2F;", "/"))
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertIn("form-action https://github.com", headers["Content-Security-Policy"])
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")

    def test_unknown_page_is_404(self):
        self.assertEqual(self.request("/app/admin")[0], 404)
        self.assertEqual(self.request("/nope")[0], 404)

    def test_post_is_refused(self):
        self.assertEqual(self.request("/app/author", method="POST")[0], 501)

    def test_a_foreign_host_header_is_refused(self):
        for host in ("evil.example", f"localhost.evil.example:{self.port}", "127.0.0.1:1"):
            self.assertEqual(self.request("/app/author", host=host)[0], 421, host)
        self.assertEqual(self.request("/app/author", host=f"localhost:{self.port}")[0], 200)

    # -- the callback -------------------------------------------------------------------------------

    def callback(self, kind="author", code="the-one-time-code"):
        state, _ = self.state_and_nonce(kind)
        return self.request(f"/callback?code={code}&state={state}")

    def test_callback_exchanges_the_code_and_stores_only_what_is_needed(self):
        status, body, _ = self.callback()
        self.assertEqual(status, 200)
        self.assertEqual(self.converted, ["the-one-time-code"])
        self.assertEqual(sorted(self.store.puts), ["HERMESQ_GITHUB_AUTHOR_APP_ID", "HERMESQ_GITHUB_AUTHOR_APP_PEM_B64"])
        self.assertEqual(self.store.values["HERMESQ_GITHUB_AUTHOR_APP_ID"], "4242")
        self.assertEqual(cr.b64(PEM), self.store.values["HERMESQ_GITHUB_AUTHOR_APP_PEM_B64"])
        self.assertIn("https://github.com/apps/octo-author/installations/new", body)

    def test_the_other_secrets_of_the_conversion_are_dropped(self):
        self.callback()
        flat = json.dumps(self.store.values) + self.out.getvalue()
        for dropped in ("CLIENT-SECRET-XYZ", "WEBHOOK-SECRET-XYZ"):
            self.assertNotIn(dropped, flat)

    def test_the_state_works_once(self):
        state, _ = self.state_and_nonce("author")
        self.assertEqual(self.request(f"/callback?code=c1&state={state}")[0], 200)
        self.assertEqual(self.request(f"/callback?code=c2&state={state}")[0], 400)
        self.assertEqual(self.converted, ["c1"])

    def test_unknown_or_missing_state_or_code_never_reaches_github(self):
        for query in ("code=c&state=guess", "code=c", "state=x", "", "code=&state=x"):
            self.assertEqual(self.request(f"/callback?{query}")[0], 400, query)
        state, _ = self.state_and_nonce("author")
        self.assertEqual(self.request(f"/callback?state={state}")[0], 400)
        self.assertEqual(self.converted, [])

    def test_a_failed_exchange_stores_nothing_and_leaks_nothing(self):
        def boom(code):
            raise apps.AppError(f"GitHub answered 404 for {code}")

        flow = self.make(convert=boom)
        self.addCleanup(flow.close)
        state, _ = (flow._state["author"], flow._nonce["author"])
        conn = http.client.HTTPConnection("127.0.0.1", flow.port, timeout=5)
        conn.request("GET", f"/callback?code=SECRETCODE&state={state}", headers={"Host": f"127.0.0.1:{flow.port}"})
        resp = conn.getresponse()
        body = resp.read().decode()
        self.assertEqual(resp.status, 502)
        self.assertNotIn("SECRETCODE", body)
        self.assertEqual(self.store.puts, [])

    def test_a_malformed_conversion_is_a_clean_failure(self):
        for bad in ({}, {"id": 1}, {"id": "x", "pem": PEM, "slug": "s"}, {"id": 1, "pem": "", "slug": "s"},
                    {"id": 1, "pem": PEM, "slug": "Not A Slug"}):
            self.store.puts.clear()
            flow = self.make(convert=lambda code, bad=bad: bad)
            self.addCleanup(flow.close)
            state, _ = (flow._state["author"], flow._nonce["author"])
            conn = http.client.HTTPConnection("127.0.0.1", flow.port, timeout=5)
            conn.request("GET", f"/callback?code=c&state={state}", headers={"Host": f"127.0.0.1:{flow.port}"})
            self.assertEqual(conn.getresponse().status, 502, bad)
            self.assertEqual(self.store.puts, [], bad)

    def test_a_store_failure_is_reported_without_the_value(self):
        class Broken(FakeStore):
            def put(self, name, value):
                raise cr.CredentialError("cannot write the credential store")

        flow = self.make(store=Broken())
        self.addCleanup(flow.close)
        state, _ = (flow._state["author"], flow._nonce["author"])
        conn = http.client.HTTPConnection("127.0.0.1", flow.port, timeout=5)
        conn.request("GET", f"/callback?code=c&state={state}", headers={"Host": f"127.0.0.1:{flow.port}"})
        resp = conn.getresponse()
        body = resp.read().decode()
        self.assertEqual(resp.status, 500)
        self.assertNotIn("MIIEow", body)

    # -- the installation ---------------------------------------------------------------------------

    def test_installation_id_is_recorded_after_the_app_exists(self):
        self.callback()
        _, nonce = self.state_and_nonce("author")
        status, body, _ = self.request(f"/installed/{nonce}?installation_id=987654&setup_action=install")
        self.assertEqual(status, 200)
        self.assertEqual(self.store.values["HERMESQ_GITHUB_AUTHOR_INSTALLATION_ID"], "987654")

    def test_installation_before_creation_or_with_a_bad_nonce_or_id_is_refused(self):
        _, nonce = self.state_and_nonce("author")
        self.assertEqual(self.request(f"/installed/{nonce}?installation_id=1")[0], 409)
        self.callback()
        for path in ("/installed/guess?installation_id=1", f"/installed/{nonce}?installation_id=abc",
                     f"/installed/{nonce}?installation_id=", f"/installed/{nonce}", f"/installed/{nonce}?installation_id=1;2",
                     f"/installed/{nonce}?installation_id={'9' * 20}"):
            self.assertEqual(self.request(path)[0], 400, path)
        self.assertNotIn("HERMESQ_GITHUB_AUTHOR_INSTALLATION_ID", self.store.values)

    def test_installation_is_recorded_once(self):
        self.callback()
        _, nonce = self.state_and_nonce("author")
        self.assertEqual(self.request(f"/installed/{nonce}?installation_id=11")[0], 200)
        self.assertEqual(self.request(f"/installed/{nonce}?installation_id=22")[0], 409)
        self.assertEqual(self.store.values["HERMESQ_GITHUB_AUTHOR_INSTALLATION_ID"], "11")

    # -- the installation is checked against GitHub before it is stored (Review of #19) --------

    def test_the_installation_is_verified_for_the_app_that_was_just_created(self):
        self.callback()
        _, nonce = self.state_and_nonce("author")
        self.assertEqual(self.request(f"/installed/{nonce}?installation_id=987654")[0], 200)
        self.assertEqual(self.verified, [(4242, "987654")])

    def test_an_installation_that_fails_the_check_is_refused_and_not_stored(self):
        refuse = lambda app_id, pem, installation_id: apps.Check(False, "this installation belongs to another app")  # noqa: E731
        flow = self.make(verify=refuse)
        self.addCleanup(flow.close)
        self.flow, self.port = flow, flow.port
        self.callback()
        _, nonce = self.state_and_nonce("author")
        status, body, _ = self.request(f"/installed/{nonce}?installation_id=555")
        self.assertEqual(status, 400)
        self.assertIn("belongs to another app", body)
        self.assertNotIn("HERMESQ_GITHUB_AUTHOR_INSTALLATION_ID", self.store.values)
        self.assertEqual(flow.status()["author"], "created")
        self.assertNotIn("MIIEow", body)

    def test_after_a_refusal_the_right_installation_is_accepted(self):
        answers = [apps.Check(False, "covers all repositories"), apps.Check(True, "ok")]
        flow = self.make(verify=lambda *a: answers.pop(0))
        self.addCleanup(flow.close)
        self.flow, self.port = flow, flow.port
        self.callback()
        _, nonce = self.state_and_nonce("author")
        self.assertEqual(self.request(f"/installed/{nonce}?installation_id=1")[0], 400)
        self.assertEqual(self.request(f"/installed/{nonce}?installation_id=2")[0], 200)
        self.assertEqual(self.store.values["HERMESQ_GITHUB_AUTHOR_INSTALLATION_ID"], "2")

    def test_a_check_that_blows_up_is_a_refusal_not_a_crash_and_leaks_nothing(self):
        def boom(app_id, pem, installation_id):
            raise RuntimeError("token ghs_SECRETTOKEN in the message")

        flow = self.make(verify=boom)
        self.addCleanup(flow.close)
        self.flow, self.port = flow, flow.port
        self.callback()
        _, nonce = self.state_and_nonce("author")
        status, body, _ = self.request(f"/installed/{nonce}?installation_id=3")
        self.assertEqual(status, 400)
        self.assertNotIn("ghs_SECRETTOKEN", body + self.out.getvalue())
        self.assertNotIn("HERMESQ_GITHUB_AUTHOR_INSTALLATION_ID", self.store.values)

    def test_the_key_is_not_kept_in_memory_once_the_app_is_installed(self):
        self.callback()
        _, nonce = self.state_and_nonce("author")
        self.request(f"/installed/{nonce}?installation_id=9")
        self.assertNotIn(PEM, repr(vars(self.flow)))

    def test_the_slugs_are_known_for_the_bot_logins(self):
        self.callback("author")
        self.callback("reviewer")
        self.assertEqual(self.flow.slugs(), {"author": "octo-author", "reviewer": "octo-reviewer"})

    # -- completion, logging, existing credentials --------------------------------------------------

    def test_done_only_when_every_app_is_created_and_installed(self):
        self.assertFalse(self.flow.wait(0.05))
        for kind in ("author", "reviewer"):
            self.callback(kind)
            _, nonce = self.state_and_nonce(kind)
            self.assertFalse(self.flow.wait(0.05) and kind == "author")
            self.request(f"/installed/{nonce}?installation_id=5")
        self.assertTrue(self.flow.wait(1))
        self.assertEqual(self.flow.status(), {"author": "installed", "reviewer": "installed"})

    def test_status_reports_progress(self):
        self.assertEqual(self.flow.status(), {"author": "pending", "reviewer": "pending"})
        self.callback("author")
        self.assertEqual(self.flow.status()["author"], "created")

    def test_requests_are_not_logged_so_the_code_never_reaches_stderr(self):
        old, sys.stderr = sys.stderr, io.StringIO()
        try:
            self.callback(code="LOGGED-CODE-123")
            logged = sys.stderr.getvalue()
        finally:
            sys.stderr = old
        self.assertNotIn("LOGGED-CODE-123", logged)
        self.assertNotIn("callback", logged)

    def test_the_console_never_shows_the_pem(self):
        self.callback()
        shown = self.out.getvalue()
        self.assertNotIn("MIIEow", shown)
        self.assertNotIn(cr.b64(PEM), shown)

    def test_close_frees_the_port(self):
        self.flow.close()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=1)
        with self.assertRaises(OSError):
            conn.request("GET", "/")
            conn.getresponse()


if __name__ == "__main__":
    unittest.main()
