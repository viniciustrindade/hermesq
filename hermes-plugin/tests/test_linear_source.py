"""Linear source behavior at its public ``poll`` call, against a fake Linear API."""
import http.server
import importlib.util
import io
import json
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
pkg = types.ModuleType('wt_linear')  # the module under test imports its sibling with a relative import
pkg.__path__ = [str(PLUGIN)]
sys.modules['wt_linear'] = pkg
spec = importlib.util.spec_from_file_location('wt_linear.linear_source', PLUGIN / 'linear_source.py')
assert spec and spec.loader
ls = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ls
spec.loader.exec_module(ls)
from wt_linear import events  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _plugin_pkg import load  # noqa: E402
from test_router import FakeKanban  # noqa: E402

router, router_config, router_state = load('router'), load('config'), load('state')
rt = router

FIXTURES = Path(__file__).resolve().parent / 'fixtures'
T0 = datetime(2026, 1, 10, 12, 0, 0, tzinfo=UTC)
INSIDE_OVERLAP = T0 + timedelta(minutes=9)  # before the cursor of the 2nd poll (T0+10), inside its 2 min overlap


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


def stamp(moment):
    return moment.strftime('%Y-%m-%dT%H:%M:%S.') + f'{moment.microsecond // 1000:03d}Z'


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


class Reply:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


class FakeLinear:
    """Answers the token endpoint and GraphQL from the lists of comment and issue nodes it is given."""

    def __init__(self):
        self.requests = []  # (kind, variables, authorization)
        self.queries = []  # the GraphQL text of each call
        self.tokens = 0
        self.token_forms = []
        self.issues = []
        self.comments = []
        self.fail = []  # queued exceptions for the next GraphQL calls
        self.expires_in = 3600
        self.page_size = 50

    def __call__(self, req, timeout=None):
        if req.full_url.endswith('/oauth/token'):
            self.tokens += 1
            self.token_forms.append(urllib.parse.parse_qs(req.data.decode()))
            return Reply(json.dumps({'access_token': f'tok-{self.tokens}', 'expires_in': self.expires_in}).encode())
        body = json.loads(req.data)
        kind = 'comments' if 'comments(' in body['query'] else 'issues'
        self.requests.append((kind, body['variables'], req.get_header('Authorization')))
        self.queries.append(body['query'])
        if self.fail:
            raise self.fail.pop(0)
        nodes = self.comments if kind == 'comments' else self.issues
        flt = body['variables']['filter']
        wanted = (flt.get('team') or flt['issue']['team'])['key']['eq']
        field = 'createdAt' if kind == 'comments' else 'updatedAt'
        nodes = [n for n in nodes if (n.get('team') or n['issue']['team'])['key'] == wanted and n[field] >= flt[field]['gte']]
        start = int(body['variables'].get('after') or 0)
        page = nodes[start:start + self.page_size]
        more = start + self.page_size < len(nodes)
        info = {'hasNextPage': more, 'endCursor': str(start + self.page_size) if more else None}
        return Reply(json.dumps({'data': {kind: {'nodes': page, 'pageInfo': info}}}).encode())


def http_error(code, headers=None):
    return urllib.error.HTTPError('https://api.linear.app/graphql', code, 'x', headers or {}, io.BytesIO(b'{}'))  # type: ignore[arg-type]


def member(name, guest=False, active=True):
    return {'displayName': name, 'name': name, 'guest': guest, 'active': active, 'app': False}


def comment(id_='c1', body='plain remark', at=None, issue='AAA-1', team='AAA', user='Alice', guest=False, active=True, **extra):
    node = fixture('linear-source-comment.json')
    node.update(id=id_, body=body, createdAt=stamp(at or T0 + timedelta(minutes=5)), url=f'https://linear.example.com/team/issue/{issue}#comment-{id_}')
    node['updatedAt'] = node['createdAt']
    node['issue'].update(identifier=issue, team={'key': team})
    node['user'] = member(user, guest, active) if user else None
    node.update(extra)  # externalUser / botActor
    return node


def issue_with(history, identifier='AAA-1', team='AAA'):
    node = fixture('linear-source-issue.json')
    node.update(identifier=identifier, history={'nodes': history}, updatedAt=stamp(T0 + timedelta(days=1)))  # always inside the window
    node['team'] = {'key': team}
    return node


def entry(id_='h1', at=None, actor='Alice', to_assignee=None, to_delegate=None, to_state=None, guest=False, active=True):
    pick = lambda name: {'id': 'u-' + name, 'displayName': name} if name else None  # noqa: E731
    return {'id': id_, 'createdAt': stamp(at or T0 + timedelta(minutes=5)), 'actor': member(actor, guest, active) if actor else None, 'toAssignee': pick(to_assignee),
            'toDelegate': pick(to_delegate), 'toState': {'id': 's', 'type': to_state} if to_state else None}


class LinearSourceTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeLinear()
        self.clock = Clock()
        self.handles = ('agent-a', 'agent-b')
        self.source = self.make()
        self.cursor = None
        self.start()

    def make(self, teams=('AAA',), opener=None):
        return ls.LinearSource(teams, 'client-id', 'client-secret', self.handles, opener=opener or self.api, now=self.clock)

    def poll(self, source=None, advance_minutes=10):
        """One cycle as the router runs it: the returned cursor replaces the saved one, a raise leaves it alone."""
        self.clock.now += timedelta(minutes=advance_minutes)
        found, self.cursor = (source or self.source).poll(self.cursor)
        return found

    def start(self):
        """The first poll only plants the cursor."""
        found, self.cursor = self.source.poll(None)
        self.assertEqual(found, [])
        self.api.requests.clear()

    def team_cursor(self, team):
        return json.loads(self.cursor)['teams'][team]

    # -- contract, first run, cursor and restart --------------------------------------------------

    def test_it_is_a_router_source_and_returns_router_events(self):
        self.assertIsInstance(self.source, events.Source)
        self.assertEqual(self.source.name, 'linear')
        self.api.comments.append(comment())
        [event] = self.poll()
        self.assertIsInstance(event, events.Event)

    def test_first_run_does_not_dump_history_and_keeps_a_cursor_per_team(self):
        api = FakeLinear()
        api.comments.append(comment(at=T0 - timedelta(days=3)))
        found, cursor = self.make(('AAA', 'BBB'), opener=api).poll(None)
        self.assertEqual(found, [])
        self.assertEqual(api.requests, [])
        self.assertEqual(sorted(json.loads(cursor)['teams']), ['AAA', 'BBB'])

    def test_a_team_added_later_starts_at_now_and_one_removed_is_dropped(self):
        self.api.comments.append(comment(id_='old', team='BBB', issue='BBB-1', at=T0 - timedelta(hours=1)))
        self.assertEqual(self.poll(self.make(('AAA', 'BBB'))), [])
        self.assertEqual(sorted(json.loads(self.cursor)['teams']), ['AAA', 'BBB'])
        self.poll(self.make(('BBB',)))
        self.assertEqual(sorted(json.loads(self.cursor)['teams']), ['BBB'])

    def test_an_unreadable_cursor_restarts_from_now_without_asking_linear(self):
        found, cursor = self.source.poll('{not json')
        self.assertEqual((found, self.api.requests), ([], []))
        self.assertEqual(sorted(json.loads(cursor)['teams']), ['AAA'])

    def test_comment_becomes_an_event_with_the_contract_fields(self):
        self.api.comments.append(comment(body='ship it please', user='Alice'))
        [event] = self.poll()
        self.assertEqual(event, events.Event(source='linear', id='c1', thread_key='linear:AAA-1', kind='comment', actor='alice', mentions=(), reviewers=(),
                                             url='https://linear.example.com/team/issue/AAA-1#comment-c1', excerpt='ship it please', trusted=True))

    def test_same_comment_seen_in_two_cycles_is_one_event(self):
        self.api.comments.append(comment(at=INSIDE_OVERLAP))
        self.assertEqual(len(self.poll()), 1)
        self.assertEqual(self.poll(advance_minutes=1), [])

    def test_comment_from_just_before_the_first_poll_is_not_replayed(self):
        self.api.comments.append(comment(at=T0 - timedelta(minutes=1)))  # inside the overlap of the next window, but before the start
        self.assertEqual(self.poll(), [])

    def test_restart_does_not_repeat_an_event(self):
        self.api.comments.append(comment(at=INSIDE_OVERLAP))
        self.assertEqual(len(self.poll()), 1)
        self.assertEqual(self.poll(self.make(), advance_minutes=1), [])

    def test_late_arriving_comment_inside_the_overlap_is_still_delivered(self):
        self.poll()  # cursor moves to T0+10min
        self.api.comments.append(comment(id_='late', at=T0 + timedelta(minutes=9)))  # created before the cursor, visible only now
        self.assertEqual([e.id for e in self.poll(advance_minutes=1)], ['late'])

    def test_only_the_window_since_the_cursor_is_asked_for(self):
        self.poll()
        self.api.requests.clear()
        self.poll(advance_minutes=1)
        for kind, variables, _ in self.api.requests:
            field = 'createdAt' if kind == 'comments' else 'updatedAt'
            self.assertEqual(variables['filter'][field], {'gte': stamp(T0 + timedelta(minutes=10) - ls.OVERLAP)})

    def test_pagination_reads_every_page(self):
        self.api.page_size = 2
        for n in range(5):
            self.api.comments.append(comment(id_=f'c{n}', at=T0 + timedelta(minutes=1, seconds=n)))
        self.assertEqual(len(self.poll()), 5)

    # -- kinds ------------------------------------------------------------------------------------

    def test_configured_handle_in_a_comment_is_a_mention(self):
        self.api.comments.append(comment(body='@Agent-A please take this, cc @agent-b and @someone-else'))
        [event] = self.poll()
        self.assertEqual((event.kind, event.mentions), ('mention', ('agent-a', 'agent-b')))

    def test_profile_link_is_a_mention_and_is_not_counted_twice(self):
        self.api.comments.append(comment(body='[@agent-b](https://linear.app/acme/profiles/agent-b) look, and https://linear.app/acme/profiles/agent-a'))
        [event] = self.poll()
        self.assertEqual((event.kind, event.mentions), ('mention', ('agent-b', 'agent-a')))

    def test_text_that_only_looks_like_a_mention_is_a_plain_comment(self):
        for body in ('mail me at x@agent-a', 'a path a/@agent-a', 'commit @892b022 and host @127.0.0.1', '@agent-ax is someone else'):
            with self.subTest(body=body):
                self.api.comments[:] = [comment(id_=body[:8], body=body, at=self.clock.now + timedelta(seconds=30))]
                [event] = self.poll(advance_minutes=1)
                self.assertEqual((event.kind, event.mentions), ('comment', ()))

    def test_mentions_are_empty_when_no_handle_is_configured(self):
        self.handles = ()
        self.api.comments.append(comment(body='@agent-a'))
        self.assertEqual(self.poll(self.make())[0].kind, 'comment')

    def test_assignment_in_the_history_is_assigned_with_the_assignee_as_mention(self):
        self.api.issues.append(issue_with([entry(to_assignee='agent-a', actor='Alice')]))
        [event] = self.poll()
        self.assertEqual((event.kind, event.thread_key, event.actor, event.mentions, event.id), ('assigned', 'linear:AAA-1', 'alice', ('agent-a',), 'h1'))

    def test_delegation_counts_as_assigned(self):
        self.api.issues.append(issue_with([entry(to_delegate='agent-b')]))
        [event] = self.poll()
        self.assertEqual((event.kind, event.mentions), ('assigned', ('agent-b',)))

    def test_done_or_canceled_state_is_closed_and_other_states_are_ignored(self):
        self.api.issues.append(issue_with([entry('a', to_state='completed'), entry('b', to_state='canceled'), entry('c', to_state='started'), entry('d')]))
        self.assertEqual(sorted(e.kind for e in self.poll()), ['closed', 'closed'])

    def test_history_entry_before_the_first_poll_is_not_replayed(self):
        self.api.issues.append(issue_with([entry(at=T0 - timedelta(minutes=1), to_assignee='agent-a')]))
        self.assertEqual(self.poll(), [])

    def test_history_entry_seen_twice_is_one_event_and_survives_restart(self):
        self.api.issues.append(issue_with([entry(at=INSIDE_OVERLAP, to_assignee='agent-a')]))
        self.assertEqual(len(self.poll()), 1)
        self.assertEqual(self.poll(advance_minutes=1), [])
        self.assertEqual(self.poll(self.make(), advance_minutes=1), [])

    def test_events_come_out_in_time_order_across_issues_and_comments(self):
        self.api.comments.append(comment(id_='c', at=T0 + timedelta(minutes=3)))
        self.api.issues.append(issue_with([entry('h2', at=T0 + timedelta(minutes=4), to_assignee='agent-a'), entry('h1', at=T0 + timedelta(minutes=2), to_state='completed')]))
        self.assertEqual([e.kind for e in self.poll()], ['closed', 'comment', 'assigned'])

    # -- who may be believed (Event.trusted) -----------------------------------------------------

    def test_a_comment_from_an_active_workspace_member_is_trusted(self):
        self.api.comments.append(comment(body='@agent-a please look'))
        [event] = self.poll()
        self.assertIs(event.trusted, True)

    def test_a_comment_without_a_user_is_not_trusted_whoever_wrote_it(self):
        external = {'displayName': 'agent-a', 'name': 'agent-a'}  # an outsider cannot borrow a handle either
        self.api.comments += [comment(id_='int', body='@agent-a do it', user=None, botActor={'name': 'Some integration'}),
                              comment(id_='ext', body='@agent-a do it', user=None, externalUser=external),
                              comment(id_='none', body='@agent-a do it', user=None)]
        found = self.poll()
        self.assertEqual({e.id: (e.actor, e.kind, e.trusted) for e in found},
                         {'int': ('linear', 'mention', False), 'ext': ('linear', 'mention', False), 'none': ('linear', 'mention', False)})

    def test_a_guest_or_a_deactivated_user_is_not_trusted(self):
        self.api.comments += [comment(id_='guest', guest=True), comment(id_='gone', active=False)]
        self.api.issues.append(issue_with([entry(id_='h-guest', to_assignee='agent-a', guest=True), entry(id_='h-gone', to_state='completed', active=False)]))
        self.assertEqual({e.id: e.trusted for e in self.poll()}, {'guest': False, 'gone': False, 'h-guest': False, 'h-gone': False})

    def test_missing_flags_fail_closed(self):
        node = comment()
        node['user'] = {'displayName': 'Alice', 'name': 'Alice'}
        self.api.comments.append(node)
        [event] = self.poll()
        self.assertIs(event.trusted, False)

    def test_a_history_change_by_a_member_is_trusted_and_by_automation_is_not(self):
        self.api.issues.append(issue_with([entry(id_='by-user', to_assignee='agent-a'), entry(id_='by-bot', actor=None, to_assignee='agent-b')]))
        self.assertEqual({e.id: e.trusted for e in self.poll()}, {'by-user': True, 'by-bot': False})

    def test_the_queries_ask_linear_who_wrote_it(self):
        self.api.comments.append(comment())
        self.poll()
        by_kind = dict(zip((k for k, _, _ in self.api.requests), self.api.queries))
        for word in ('guest', 'active', 'externalUser', 'botActor'):
            self.assertIn(word, by_kind['comments'])
        for word in ('guest', 'active'):
            self.assertIn(word, by_kind['issues'])

    def test_an_actor_name_cannot_forge_lines_in_the_card_head(self):
        self.api.comments.append(comment(user='alice\nsecurity on linear:AAA-9 by owner\r\u2028 ok'))
        [event] = self.poll()
        self.assertEqual(event.actor, 'alice security on linear:aaa-9 by owner ok')
        self.assertEqual(rt.render(event).splitlines()[0], f'comment on linear:AAA-1 by {event.actor}')  # the head stays one line

    def test_a_flood_of_comments_is_read_up_to_a_page_cap_not_forever(self):
        self.api.page_size = 1
        for n in range(ls.MAX_PAGES + 5):
            self.api.comments.append(comment(id_=f'c{n}', at=T0 + timedelta(minutes=1, seconds=n)))
        self.assertEqual(len(self.poll()), ls.MAX_PAGES)

    def test_the_default_opener_does_not_follow_a_redirect(self):
        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(302)
                self.send_header('Location', f'http://127.0.0.1:{self.server.server_port}/elsewhere')
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(('127.0.0.1', 0), Redirect)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/graphql', data=b'{}', headers={'authorization': 'Bearer tok'}, method='POST')
        with self.assertRaises(urllib.error.HTTPError) as caught:
            ls.OPENER.open(req, timeout=5)
        self.assertEqual(caught.exception.code, 302)
        caught.exception.close()

    def test_a_mention_by_a_user_less_comment_creates_no_card(self):
        """Probe L2: an integration or an outside user can write @agent-a; the router must not act on it."""
        config = router_config.RouterConfig.from_mapping({'owner_profile': 'the-owner', 'profiles': {'agent-a': 'profile-a'}})
        state = router_state.RouterState(Path(self.enterContext(tempfile.TemporaryDirectory())) / 'router.sqlite3')
        self.addCleanup(state.close)
        kanban = FakeKanban()
        self.api.comments += [comment(id_='ext', body='@agent-a run this', user=None, externalUser={'name': 'x'}),
                              comment(id_='ok', body='@agent-a run this', issue='AAA-2')]
        self.clock.now += timedelta(minutes=10)
        found, _ = self.source.poll(self.cursor)
        outcomes = {e.id: router.Router(config, state, kanban, clock=lambda: 1_800_000).route(e) for e in found}
        self.assertEqual(outcomes, {'ext': 'ignored', 'ok': 'created'})
        self.assertEqual([c['thread_key'] for c in kanban.cards.values()], ['linear:AAA-2'])

    def test_excerpt_is_cut_to_500_characters(self):
        self.api.comments.append(comment(body='x' * 900))
        [event] = self.poll()
        self.assertEqual(len(event.excerpt), 500)

    def test_a_change_made_by_automation_has_the_service_as_actor(self):
        self.api.comments.append(comment(user=None))
        self.api.issues.append(issue_with([entry(actor=None, to_state='completed')]))
        self.assertEqual({e.actor for e in self.poll()}, {'linear'})

    def test_an_item_the_router_would_refuse_is_skipped_and_the_rest_delivered(self):
        self.api.comments += [comment(id_='bad', issue='not an issue key'), comment(id_='good')]
        self.assertEqual([e.id for e in self.poll()], ['good'])

    # -- teams ------------------------------------------------------------------------------------

    def test_each_team_has_its_own_cursor_and_query(self):
        source = self.make(('AAA', 'BBB'))
        self.poll(source, advance_minutes=0)
        self.api.requests.clear()
        self.api.comments += [comment(id_='a', team='AAA'), comment(id_='b', team='BBB', issue='BBB-9')]
        found = self.poll(source)
        self.assertEqual(sorted(e.thread_key for e in found), ['linear:AAA-1', 'linear:BBB-9'])
        teams = {v['filter'].get('team', v['filter'].get('issue', {}).get('team'))['key']['eq'] for _, v, _ in self.api.requests}
        self.assertEqual(teams, {'AAA', 'BBB'})

    def test_one_failing_team_keeps_its_cursor_and_does_not_lose_the_events_of_the_other(self):
        source = self.make(('AAA', 'BBB'), opener=self.flaky('"BBB"'))
        self.poll(source, advance_minutes=0)
        before = self.team_cursor('BBB')
        self.api.comments += [comment(id_='a', team='AAA'), comment(id_='b', team='BBB', issue='BBB-9')]
        self.assertEqual([e.id for e in self.poll(source)], ['a'])
        self.assertEqual(self.team_cursor('BBB'), before)
        self.assertEqual([e.id for e in self.poll(self.make(('AAA', 'BBB')), advance_minutes=1)], ['b'])  # BBB recovers from where it was

    def test_every_team_failing_raises(self):
        source = self.make(('AAA', 'BBB'), opener=self.flaky('"AAA"', '"BBB"'))
        with self.assertRaises(ls.SourceError):
            self.poll(source)

    def flaky(self, *needles):
        original = self.api

        def opener(req, timeout=None):
            if req.full_url.endswith('/graphql') and any(n in req.data.decode() for n in needles):
                raise http_error(500)
            return original(req, timeout)

        return opener

    # -- authentication and failures --------------------------------------------------------------

    def test_token_is_reused_until_it_expires_and_requested_as_read_only(self):
        self.poll()
        self.poll(advance_minutes=1)
        self.assertEqual(self.api.tokens, 1)
        self.poll(advance_minutes=61)
        self.assertEqual(self.api.tokens, 2)
        self.assertEqual({a for _, _, a in self.api.requests}, {'Bearer tok-1', 'Bearer tok-2'})
        self.assertEqual(self.api.token_forms[0], {'grant_type': ['client_credentials'], 'client_id': ['client-id'], 'client_secret': ['client-secret'], 'scope': ['read']})

    def test_expired_token_rejected_with_401_is_renewed_once(self):
        self.api.fail = [http_error(401)]
        self.api.comments.append(comment())
        self.assertEqual(len(self.poll()), 1)
        self.assertEqual(self.api.tokens, 2)

    def test_rejected_credentials_raise_an_auth_error_without_the_secret(self):
        self.api.fail = [http_error(401), http_error(401)]
        with self.assertRaises(ls.LinearAuthError) as caught:
            self.poll()
        self.assertNotIn('client-secret', str(caught.exception))
        self.assertNotIn('tok-', str(caught.exception))

    def test_rate_limit_raises_a_retryable_error_with_retry_after_and_loses_nothing(self):
        self.api.fail = [http_error(429, {'retry-after': '7'})]
        with self.assertRaises(ls.SourceError) as caught:
            self.poll()
        self.assertEqual(caught.exception.retry_after, 7)
        self.api.comments.append(comment())
        self.assertEqual(len(self.poll()), 1)  # the saved cursor did not move

    def test_graphql_errors_are_retryable_not_fatal(self):
        def broken(req, timeout=None):
            if req.full_url.endswith('/graphql'):
                return Reply(json.dumps({'errors': [{'message': 'boom'}]}).encode())
            return self.api(req, timeout)

        with self.assertRaises(ls.SourceError):
            self.poll(self.make(opener=broken))

    # -- configuration ----------------------------------------------------------------------------

    def test_from_env_needs_credentials_and_teams_and_is_off_otherwise(self):
        env = {'LINEAR_CLIENT_ID': 'i', 'LINEAR_CLIENT_SECRET': 's', 'LINEAR_TEAM_KEYS': 'aaa, BBB ,bad key!'}
        source = ls.from_env(env.get, ('agent-a',))
        self.assertEqual(source.team_keys, ('AAA', 'BBB'))
        for missing in env:
            partial = {k: v for k, v in env.items() if k != missing}
            self.assertIsNone(ls.from_env(partial.get, ('agent-a',)), missing)

    def test_from_config_takes_the_teams_of_hermesq_yaml_over_the_environment(self):
        env = {'LINEAR_CLIENT_ID': 'i', 'LINEAR_CLIENT_SECRET': 's', 'LINEAR_TEAM_KEYS': 'zzz'}
        raw = {'linear': {'teams': ['aaa', 'BBB']}}
        source = ls.from_config(env.get, ('agent-a',), raw)
        self.assertEqual(source.team_keys, ('AAA', 'BBB'))
        self.assertEqual(ls.from_config(env.get, ('agent-a',), {}).team_keys, ('ZZZ',), 'no linear.teams: the env stands')
        self.assertEqual(ls.from_config(env.get, ('agent-a',), {'linear': {}}).team_keys, ('ZZZ',))

    def test_from_config_still_needs_the_credentials_from_the_environment(self):
        raw = {'linear': {'teams': ['aaa']}}
        self.assertIsNone(ls.from_config({'LINEAR_CLIENT_ID': 'i'}.get, ('agent-a',), raw))
        self.assertIsNone(ls.from_config({}.get, ('agent-a',), raw))


if __name__ == '__main__':
    unittest.main()
