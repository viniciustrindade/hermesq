"""Bridge tests against the real Hermes Kanban (kanban_db): the port translation
(create idempotent on thread_key, request_review, reopen_review, comments) and
the loop driving one scripted source end to end.

Needs a Hermes checkout and runs under Hermes' own interpreter, e.g.
    HERMES_AGENT_DIR=~/.hermes/hermes-agent <hermes venv>/bin/python -I \
        -m unittest discover -s hermes-plugin/tests -p 'test_kanban_bridge.py'
(`npm run test:plugin` does this). Import errors fail on purpose: no skip path.
The board lives in a throwaway HERMES_HOME; the process env is scrubbed of
HERMES_KANBAN_* so the real boards are never touched.
"""

import importlib
import os
import sys
import tempfile
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.expanduser(os.environ.get("HERMES_AGENT_DIR", "~/.hermes/hermes-agent")))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

HERMES_HOME = tempfile.mkdtemp(prefix="hermesq-bridge-home-")
os.environ["HERMES_HOME"] = HERMES_HOME
# A delegated child context (this test may run from inside one) fences Kanban
# mutations; scrub the markers so the throwaway home is writable.
for _key in [k for k in os.environ if k.startswith("HERMES_KANBAN_")]:
    del os.environ[_key]
os.environ.pop("HERMES_DELEGATED_CHILD_CONTEXT", None)
# The Kanban root is shared across profiles and resolves from the *real* home, not HERMES_HOME:
# without this the test board would land in (and read load from) the user's own boards.
os.environ["HERMES_KANBAN_HOME"] = HERMES_HOME

from _plugin_pkg import PACKAGE, load  # noqa: E402

kb = load("kanban_bridge")
events = load("events")
st = load("state")
RouterConfig = load("config").RouterConfig
from hermes_cli import kanban_db, kanban_db_boards, kanban_db_connect  # noqa: E402

BOARD = "bridge-test"
# A hermesq.yaml the strict loader accepts: one source and one login mapped to a profile.
VALID_YAML = "github:\n  repos: [acme/widgets]\nprofiles:\n  dev-a: agent-a\n"
CONFIG = RouterConfig.from_mapping({
    "owner_profile": "the-owner",
    "profiles": {"dev-a": "agent-a", "reviewer-c": "agent-c"},
})


class ScriptedSource:
    name = "github"

    def __init__(self, batches):
        self.batches = list(batches)
        self.cursors = []

    def poll(self, cursor):
        self.cursors.append(cursor)
        events_in, new_cursor = self.batches.pop(0) if self.batches else ([], cursor)
        return events_in, new_cursor


def opened_event():
    return events.Event(
        source="github", id="gh-7-review-1", thread_key="github:acme/widgets#7",
        kind="review_requested", actor="dev-a", mentions=(), reviewers=("reviewer-c",),
        url="https://github.com/acme/widgets/pull/7", excerpt="please review the parser", trusted=True,
    )


def changed_event():
    return events.Event(
        source="github", id="gh-7-changes-1", thread_key="github:acme/widgets#7",
        kind="changes_requested", actor="reviewer-c", mentions=(), reviewers=(),
        url="https://github.com/acme/widgets/pull/7#discussion-r9", excerpt="handle empty input", trusted=True,
    )


class HermesKanbanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        kanban_db_boards.create_board(BOARD)
        cls.kanban = kb.HermesKanban(BOARD)

    def _task(self, task_id):
        with closing(kanban_db_connect.connect(board=BOARD)) as conn:
            return kanban_db.get_task(conn, task_id)

    def test_create_is_idempotent_on_the_thread_key(self):
        first = self.kanban.create_card(
            title="github:acme/widgets#7 — review_requested", body="body",
            assignee="agent-a", thread_key="github:acme/bridge#1")
        again = self.kanban.create_card(
            title="github:acme/widgets#7 — review_requested", body="body",
            assignee="agent-a", thread_key="github:acme/bridge#1")
        self.assertEqual(first, again)
        task = self._task(first)
        self.assertIsNotNone(task)
        self.assertEqual(task.status, "ready")
        self.assertEqual(task.assignee, "agent-a")
        self.assertEqual(task.created_by, "hermesq")
        self.assertEqual(task.idempotency_key, "github:acme/bridge#1")
        self.assertEqual(task.workspace_kind, "scratch")

    def test_request_review_then_reopen_restores_the_implementer(self):
        task_id = self.kanban.create_card(
            title="github:acme/bridge#2 — review_requested", body="body",
            assignee="agent-a", thread_key="github:acme/bridge#2")
        self.assertTrue(self.kanban.request_review(task_id, reviewer="agent-c", summary="please"))
        self.assertEqual(self._task(task_id).status, "review")
        self.assertEqual(self._task(task_id).assignee, "agent-c")
        self.kanban.add_comment(task_id, "changes_requested on github:acme/bridge#2 by reviewer-c")
        self.assertTrue(self.kanban.reopen_review(task_id))
        task = self._task(task_id)
        self.assertIsNotNone(task)
        self.assertEqual(task.status, "ready")
        self.assertEqual(task.assignee, "agent-a")
        with closing(kanban_db_connect.connect(board=BOARD)) as conn:
            comments = kanban_db.list_comments(conn, task_id)
        self.assertTrue(any(c.author == "hermesq" for c in comments))

    def test_card_status_follows_the_task_and_none_for_missing(self):
        task_id = self.kanban.create_card(
            title="github:acme/bridge#3 — comment", body="body",
            assignee="agent-a", thread_key="github:acme/bridge#3")
        self.assertEqual(self.kanban.card_status(task_id), "ready")
        self.assertIsNone(self.kanban.card_status("t_nonexistent"))

    def test_load_counts_ready_and_running_cards_per_assignee_and_ignores_the_rest(self):
        ids = [self.kanban.create_card(title="x", body="", assignee="load-a", thread_key=f"github:acme/load#{n}")
               for n in (1, 2, 3, 4)]
        self.kanban.create_card(title="x", body="", assignee="load-b", thread_key="github:acme/load#5")
        with closing(kanban_db_connect.connect(board=BOARD)) as conn:
            self.assertIsNotNone(kanban_db.claim_task(conn, ids[1]))  # running
            kanban_db.complete_task(conn, ids[2], result="done")      # done: not load
            kanban_db.block_task(conn, ids[3], reason="waiting")      # blocked: not load
        load = self.kanban.load()
        self.assertEqual((load.get("load-a"), load.get("load-b")), (2, 1))

    def test_a_triage_card_has_no_assignee_and_waits_in_triage(self):
        task_id = self.kanban.create_card(
            title="triage me", body="body", assignee=None, thread_key="github:acme/bridge#4", triage=True)
        task = self._task(task_id)
        self.assertEqual((task.status, task.assignee), ("triage", None))

    def test_create_swarm_builds_the_native_graph_and_returns_the_synthesizer(self):
        task_id = self.kanban.create_swarm(
            goal="build the thing", workers=[("sw-1", "part 1/2"), ("sw-2", "part 2/2")],
            verifier="sw-qa", synthesizer="sw-lead", thread_key="github:acme/bridge#5")
        synthesizer = self._task(task_id)
        self.assertEqual(synthesizer.assignee, "sw-lead")
        self.assertEqual(synthesizer.status, "todo")  # waits on the verifier, which waits on the workers
        with closing(kanban_db_connect.connect(board=BOARD)) as conn:
            by_assignee = {t.assignee: t for t in kanban_db.list_tasks(conn) if (t.assignee or "").startswith("sw-")}
        self.assertEqual(by_assignee["sw-1"].status, "ready")
        self.assertEqual(by_assignee["sw-2"].status, "ready")
        self.assertEqual(by_assignee["sw-qa"].status, "todo")
        again = self.kanban.create_swarm(
            goal="build the thing", workers=[("sw-1", "part 1/2"), ("sw-2", "part 2/2")],
            verifier="sw-qa", synthesizer="sw-lead", thread_key="github:acme/bridge#5")
        self.assertEqual(again, task_id)


class BuildSourcesTests(unittest.TestCase):
    """Sources are modules exposing ``from_env(get, handles)`` (the Linear source's contract):
    ``handles`` are the mention-map keys of hermesq.yaml; None means "not configured"."""

    def _fake_module(self, name, result):
        calls = []
        module = types.ModuleType(f"{PACKAGE}.{name}")
        module.from_env = lambda get, handles: (calls.append((get("TOKEN"), handles)), result)[1]
        sys.modules[module.__name__] = module
        self.addCleanup(sys.modules.pop, module.__name__, None)
        return calls

    def test_a_configured_source_is_built_with_the_env_getter_and_the_mapped_handles(self):
        class Fake:
            name = "linear"

            def poll(self, cursor):
                return [], cursor

        fake = Fake()
        calls = self._fake_module("fake_source", fake)
        with mock.patch.object(kb, "SOURCE_MODULES", ("fake_source",)):
            sources = kb.build_sources(("dev-a", "reviewer-c"), get={"TOKEN": "t"}.get)
        self.assertEqual(sources, [fake])
        self.assertEqual(calls, [("t", ("dev-a", "reviewer-c"))])

    def test_a_source_with_from_config_gets_the_validated_yaml_mapping(self):
        seen = []

        class Fake:
            name = "github"

            def poll(self, cursor):
                return [], cursor

        module = types.ModuleType(f"{PACKAGE}.cfg_source")
        module.from_config = lambda get, handles, raw: (seen.append((handles, raw)), Fake())[1]
        module.from_env = lambda get, handles: self.fail("from_config wins over from_env")
        sys.modules[module.__name__] = module
        self.addCleanup(sys.modules.pop, module.__name__, None)
        raw = {"github": {"repos": ["acme/widgets"]}}
        with mock.patch.object(kb, "SOURCE_MODULES", ("cfg_source",)):
            sources = kb.build_sources(("dev-a",), get={}.get, raw=raw)
        self.assertEqual(len(sources), 1)
        self.assertEqual(seen, [(("dev-a",), raw)])

    def test_the_real_sources_are_built_from_hermesq_yaml(self):
        """The release built the GitHub source with the mention handles, so it was never active: this is the wiring
        the README depends on (github.repos, token_env, trusted_actors and linear.teams reach the sources)."""
        raw = {"github": {"repos": ["acme/widgets"], "token_env": "HERMESQ_GITHUB_TOKEN",
                          "trusted_actors": ["author-bot[bot]"]},
               "linear": {"teams": ["eng"]}}
        env = {"HERMESQ_GITHUB_TOKEN": "ghs_x", "LINEAR_CLIENT_ID": "id", "LINEAR_CLIENT_SECRET": "secret"}
        sources = kb.build_sources(("dev-a",), get=env.get, raw=raw)
        self.assertEqual([source.name for source in sources], ["linear", "github"])
        github = sources[1]
        self.assertEqual(github.trusted_actors, frozenset({"author-bot[bot]"}))
        self.assertEqual(sources[0].team_keys, ("ENG",))

    def test_without_the_token_a_listed_repository_stays_off(self):
        raw = {"github": {"repos": ["acme/widgets"], "token_env": "HERMESQ_GITHUB_TOKEN"}}
        self.assertEqual(kb.build_sources(("dev-a",), get={}.get, raw=raw), [])

    def test_unconfigured_and_missing_sources_are_skipped(self):
        self._fake_module("off_source", None)
        with mock.patch.object(kb, "SOURCE_MODULES", ("off_source", "no_such_source")):
            self.assertEqual(kb.build_sources(("dev-a",), get={}.get), [])

    def test_something_that_is_not_a_source_is_skipped(self):
        self._fake_module("bad_source", object())
        with mock.patch.object(kb, "SOURCE_MODULES", ("bad_source",)):
            self.assertEqual(kb.build_sources(("dev-a",), get={}.get), [])


class DispatchTickHookTests(unittest.TestCase):
    def setUp(self):
        fd, path = tempfile.mkstemp(suffix=".yaml", dir=HERMES_HOME)
        os.close(fd)
        self.config_file = Path(path)
        self.addCleanup(self.config_file.unlink, missing_ok=True)
        patcher = mock.patch.dict(os.environ, {"HERMESQ_CONFIG": str(self.config_file)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(setattr, kb, "_LOOP", None)
        self.addCleanup(setattr, kb, "_LAST_INVALID", None)
        kb._LOOP = None
        kb._LAST_INVALID = None

    def test_the_first_tick_with_a_configured_source_starts_one_loop_only(self):
        self.config_file.write_text(VALID_YAML)
        started = []

        class FakeLoop:
            def __init__(self, config, sources):
                self.config, self.sources = config, sources

            def start(self):
                started.append(self)

        with mock.patch.object(kb, "build_sources", return_value=["a-source"]) as build, \
                mock.patch.object(kb, "RouterLoop", FakeLoop):
            kb._on_dispatch_tick()
            kb._on_dispatch_tick()
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0].sources, ["a-source"])
        self.assertEqual(build.call_args.args[0], ("dev-a",))

    def test_the_loop_runs_on_the_router_part_of_the_strict_config_and_the_sources_get_the_yaml(self):
        self.config_file.write_text(VALID_YAML + "owner_profile: boss\nlinear:\n  teams: [ENG]\n")
        started = []

        class FakeLoop:
            def __init__(self, config, sources):
                started.append((config, sources))

            def start(self):
                pass

        with mock.patch.object(kb, "build_sources", return_value=["a-source"]) as build, \
                mock.patch.object(kb, "RouterLoop", FakeLoop):
            kb._on_dispatch_tick()
        config, _sources = started[0]
        self.assertIsInstance(config, RouterConfig)
        self.assertEqual(config.owner_profile, "boss")
        self.assertEqual(build.call_args.kwargs["raw"]["linear"], {"teams": ["ENG"]})

    def test_an_invalid_file_keeps_the_router_off_and_says_why_once(self):
        """A typo (`trusted_actor`) is not silently ignored: nothing polls until the file is fixed."""
        self.config_file.write_text(VALID_YAML.replace("repos:", "trusted_actor: [x]\n  repos:"))
        with mock.patch.object(kb, "RouterLoop") as loop, \
                mock.patch.object(kb, "build_sources") as build, \
                self.assertLogs(kb.logger, level="ERROR") as logs:
            kb._on_dispatch_tick()
            kb._on_dispatch_tick()
        loop.assert_not_called()
        build.assert_not_called()
        self.assertEqual(len(logs.records), 1)
        self.assertIn("trusted_actor", logs.output[0])

    def test_without_hermesq_yaml_or_without_a_source_no_loop_starts(self):
        self.config_file.unlink()
        with mock.patch.object(kb, "RouterLoop") as loop:
            kb._on_dispatch_tick()
            self.config_file.write_text(VALID_YAML)
            with mock.patch.object(kb, "build_sources", return_value=[]):
                kb._on_dispatch_tick()
        loop.assert_not_called()
        self.assertIsNone(kb._LOOP)


class RouterLoopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        kanban_db_boards.create_board(BOARD)
        cls.kanban = kb.HermesKanban(BOARD)

    def test_poll_all_routes_a_real_thread_card(self):
        fd, path = tempfile.mkstemp(suffix=".sqlite3", dir=HERMES_HOME)
        os.close(fd)
        state = st.RouterState(Path(path))
        self.addCleanup(lambda: (state.close(), os.unlink(path)))
        loop = kb.RouterLoop(CONFIG, [ScriptedSource([([opened_event()], "c1")])],
                             kanban=self.kanban, state=state, clock=lambda: 1_800_000)
        self.assertEqual(loop.poll_all(), 1)
        task_id = state.thread_task("github:acme/widgets#7")
        self.assertEqual(state.cursor("github"), "c1")
        with closing(kanban_db_connect.connect(board=BOARD)) as conn:
            task = kanban_db.get_task(conn, task_id)
        self.assertIsNotNone(task)
        self.assertEqual(task.status, "review")
        self.assertEqual(task.assignee, "agent-c")
        self.assertEqual(task.title, "github:acme/widgets#7 — review_requested")
        self.assertIn("<<<hermesq-untrusted", task.body)

        # The reviewer's changes come back as a comment plus a reopen.
        loop._router = importlib.import_module(f"{PACKAGE}.router").Router(
            CONFIG, state, self.kanban, clock=lambda: 1_800_100)
        loop._sources = [ScriptedSource([([changed_event()], "c2")])]
        self.assertEqual(loop.poll_all(), 1)
        with closing(kanban_db_connect.connect(board=BOARD)) as conn:
            task = kanban_db.get_task(conn, task_id)
        self.assertIsNotNone(task)
        self.assertEqual(task.status, "ready")
        self.assertEqual(task.assignee, "agent-a")


class DistributionOnRealKanbanTests(unittest.TestCase):
    """The distribution against the native board: pool placement by real load, then parking."""

    @classmethod
    def setUpClass(cls):
        kanban_db_boards.create_board(BOARD)
        cls.kanban = kb.HermesKanban(BOARD)

    def test_work_spreads_over_the_pool_and_the_third_waits_for_a_slot(self):
        config = RouterConfig.from_mapping({
            "profiles": {"team-bot": "role:dev"},
            "distribution": {"max_per_profile": 1, "roles": {"dev": ["pool-1", "pool-2"], "qa": ["pool-qa"],
                                                              "tech-lead": ["pool-lead"]}},
        })
        fd, path = tempfile.mkstemp(suffix=".sqlite3", dir=HERMES_HOME)
        os.close(fd)
        state = st.RouterState(Path(path))
        self.addCleanup(lambda: (state.close(), os.unlink(path)))
        batch = [events.Event(source="github", id=f"a{n}", thread_key=f"github:acme/pool#{n}", kind="assigned",
                              actor="someone", mentions=("team-bot",), trusted=True) for n in (1, 2, 3)]
        loop = kb.RouterLoop(config, [ScriptedSource([(batch, "c1")])], kanban=self.kanban, state=state,
                             clock=lambda: 1_800_000)
        self.assertEqual(loop.poll_all(), 2)
        assigned = []
        for n in (1, 2):
            with closing(kanban_db_connect.connect(board=BOARD)) as conn:
                assigned.append(kanban_db.get_task(conn, state.thread_task(f"github:acme/pool#{n}")).assignee)
        self.assertEqual(assigned, ["pool-1", "pool-2"])
        self.assertEqual([p["thread_key"] for p in state.pending()], ["github:acme/pool#3"])

        with closing(kanban_db_connect.connect(board=BOARD)) as conn:
            kanban_db.complete_task(conn, state.thread_task("github:acme/pool#1"), result="done")
        self.assertEqual(loop.poll_all(), 1)
        with closing(kanban_db_connect.connect(board=BOARD)) as conn:
            third = kanban_db.get_task(conn, state.thread_task("github:acme/pool#3"))
        self.assertEqual((third.assignee, third.status), ("pool-1", "ready"))


if __name__ == "__main__":
    unittest.main()
