"""Stdlib tests for the router state: per-source cursors, event dedupe, the
thread-to-card registry, the hourly action window and the owner escalation card.
Everything must survive closing and reopening the database (a restart neither
loses nor repeats events)."""

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _plugin_pkg import load  # noqa: E402

st = load("state")

T0 = 1_000_000


class StateTestCase(unittest.TestCase):
    def setUp(self):
        fd, path = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        self.path = Path(path)
        self.db = st.RouterState(self.path)

    def tearDown(self):
        self.db.close()
        self.path.unlink(missing_ok=True)

    def reopen(self):
        self.db.close()
        self.db = st.RouterState(self.path)
        return self.db


class CursorTests(StateTestCase):
    def test_missing_cursor_is_none_and_roundtrips(self):
        self.assertIsNone(self.db.cursor("github"))
        self.db.set_cursor("github", "since=2000;etag=w/abc", T0)
        self.assertEqual(self.db.cursor("github"), "since=2000;etag=w/abc")

    def test_sources_are_independent_and_overwrites_win(self):
        self.db.set_cursor("github", "g1", T0)
        self.db.set_cursor("linear", "l1", T0)
        self.db.set_cursor("github", "g2", T0 + 5)
        self.assertEqual(self.db.cursor("github"), "g2")
        self.assertEqual(self.db.cursor("linear"), "l1")

    def test_cursor_survives_reopen(self):
        self.db.set_cursor("linear", "opaque-cursor", T0)
        self.reopen()
        self.assertEqual(self.db.cursor("linear"), "opaque-cursor")


class SeenTests(StateTestCase):
    def test_first_sighting_is_new_and_repeat_is_duplicate(self):
        self.assertTrue(self.db.mark_seen("github", "evt-1", T0))
        self.assertFalse(self.db.mark_seen("github", "evt-1", T0 + 1))
        self.assertTrue(self.db.mark_seen("github", "evt-2", T0))
        self.assertTrue(self.db.mark_seen("linear", "evt-1", T0))

    def test_seen_survives_reopen(self):
        self.db.mark_seen("github", "evt-1", T0)
        self.reopen()
        self.assertFalse(self.db.mark_seen("github", "evt-1", T0 + 60))

    def test_prune_drops_only_old_rows(self):
        self.db.mark_seen("github", "old", T0)
        self.db.mark_seen("github", "new", T0 + 10)
        self.db.prune_seen(now=T0 + 10, max_age_seconds=5)
        self.assertTrue(self.db.mark_seen("github", "old", T0 + 10))
        self.assertFalse(self.db.mark_seen("github", "new", T0 + 11))


class ThreadTests(StateTestCase):
    def test_state_is_usable_from_another_thread_than_the_one_that_opened_it(self):
        # RouterLoop builds the state on the dispatch-tick thread and polls on its own daemon thread.
        errors = []

        def use():
            try:
                self.db.set_thread_task("linear:ENG-1", "t_1", T0)
                self.assertEqual(self.db.thread_task("linear:ENG-1"), "t_1")
            except Exception as err:  # noqa: BLE001
                errors.append(err)

        worker = threading.Thread(target=use)
        worker.start()
        worker.join()
        self.assertEqual(errors, [])

    def test_implementer_roundtrips_and_survives_reopen(self):
        self.assertIsNone(self.db.thread_implementer("github:acme/widgets#7"))
        self.db.set_thread_task("github:acme/widgets#7", "t_1", T0)
        self.db.set_implementer("github:acme/widgets#7", "agent-a")
        self.reopen()
        self.assertEqual(self.db.thread_implementer("github:acme/widgets#7"), "agent-a")

    def test_registry_starts_empty_and_roundtrips(self):
        self.assertIsNone(self.db.thread_task("github:acme/widgets#7"))
        self.db.set_thread_task("github:acme/widgets#7", "t_1", T0)
        self.assertEqual(self.db.thread_task("github:acme/widgets#7"), "t_1")
        self.db.set_thread_task("github:acme/widgets#7", "t_2", T0 + 1)
        self.assertEqual(self.db.thread_task("github:acme/widgets#7"), "t_2")

    def test_registry_survives_reopen(self):
        self.db.set_thread_task("linear:ENG-1", "t_9", T0)
        self.reopen()
        self.assertEqual(self.db.thread_task("linear:ENG-1"), "t_9")


class WindowTests(StateTestCase):
    def test_count_follows_recorded_actions(self):
        self.assertEqual(self.db.actions_in_window("k", now=T0, window_seconds=3600), 0)
        self.db.record_action("k", "agent-b", T0)
        self.db.record_action("k", "agent-b", T0 + 1)
        self.db.record_action("k", "agent-a", T0 + 2)
        self.db.record_action("other", "agent-a", T0 + 3)
        self.assertEqual(self.db.actions_in_window("k", now=T0 + 10, window_seconds=3600), 3)

    def test_count_ignores_actions_older_than_the_window(self):
        self.db.record_action("k", "agent-b", T0)
        self.assertEqual(self.db.actions_in_window("k", now=T0 + 3601, window_seconds=3600), 0)

    def test_prune_drops_old_actions(self):
        self.db.record_action("k", "agent-b", T0)
        self.db.record_action("k", "agent-b", T0 + 100)
        self.db.prune_actions(now=T0 + 100, max_age_seconds=50)
        self.assertEqual(self.db.actions_in_window("k", now=T0 + 100, window_seconds=3600), 1)


class EscalationTests(StateTestCase):
    def test_escalation_card_registry(self):
        self.assertIsNone(self.db.escalation_task("k"))
        self.db.set_escalation("k", "t_owner", T0)
        self.assertEqual(self.db.escalation_task("k"), "t_owner")
        self.db.set_escalation("k", "t_owner2", T0 + 1)
        self.assertEqual(self.db.escalation_task("k"), "t_owner2")

    def test_escalation_survives_reopen(self):
        self.db.set_escalation("k", "t_owner", T0)
        self.reopen()
        self.assertEqual(self.db.escalation_task("k"), "t_owner")


if __name__ == "__main__":
    unittest.main()
