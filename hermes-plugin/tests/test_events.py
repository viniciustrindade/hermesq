"""Stdlib tests for the router contract: the ``Event`` type and the ``Source`` interface.

The GitHub and Linear pollers implement against ``events.Source`` and produce
``events.Event`` objects; the router consumes them. This file pins that contract:
field shape, validation of ``thread_key`` and ``kind``, and protocol conformance.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _plugin_pkg import load  # noqa: E402

events = load("events")


def event(**overrides):
    base = dict(
        source="github",
        id="evt-1",
        thread_key="github:acme/widgets#7",
        kind="comment",
        actor="dev-a",
        mentions=["agent-b"],
        reviewers=["agent-c"],
        url="https://github.com/acme/widgets/pull/7",
        excerpt="please take a look at the second commit",
    )
    base.update(overrides)
    return events.Event(**base)


class EventContract(unittest.TestCase):
    def test_fields_and_defaults(self):
        e = events.Event(
            source="linear", id="c1", thread_key="linear:ENG-12", kind="mention", actor="dev-a",
        )
        self.assertEqual(e.source, "linear")
        self.assertEqual(e.id, "c1")
        self.assertEqual(e.thread_key, "linear:ENG-12")
        self.assertEqual(e.kind, "mention")
        self.assertEqual(e.actor, "dev-a")
        self.assertEqual(e.mentions, ())
        self.assertEqual(e.reviewers, ())
        self.assertEqual(e.url, "")
        self.assertEqual(e.excerpt, "")
        self.assertEqual((e.trusted, e.labels, e.paths), (False, (), ()))

    def test_every_kind_is_accepted(self):
        for kind in events.KINDS:
            self.assertEqual(event(kind=kind).kind, kind)

    def test_kind_set_is_the_contract(self):
        self.assertEqual(
            set(events.KINDS),
            {
                "review_requested", "changes_requested", "comment", "mention",
                "assigned", "ci_failed", "merged", "closed",
            },
        )

    def test_unknown_kind_is_rejected(self):
        with self.assertRaises(ValueError):
            event(kind="reopened")

    def test_list_fields_become_tuples(self):
        e = event(mentions=["b", "c"], reviewers=["d"])
        self.assertEqual(e.mentions, ("b", "c"))
        self.assertEqual(e.reviewers, ("d",))

    def test_trust_labels_and_paths(self):
        e = event(trusted=False, labels=["security", "infra"], paths=["auth/login.py"])
        self.assertEqual((e.trusted, e.labels, e.paths), (False, ("security", "infra"), ("auth/login.py",)))

    def test_trusted_must_be_a_bool(self):
        for value in ("false", 0, None):
            with self.assertRaises(ValueError):
                event(trusted=value)

    def test_frozen_and_hashable(self):
        e = event()
        with self.assertRaises(Exception):
            e.actor = "other"
        self.assertEqual(len({event(id="1"), event(id="1"), event(id="2")}), 2)

    def test_required_strings(self):
        for field in ("source", "id", "thread_key", "actor"):
            with self.assertRaises(ValueError):
                event(**{field: ""})


class RoutingHints(unittest.TestCase):
    """Optional, additive fields the distribution reads; sources that know nothing leave them empty."""

    def test_default_to_empty(self):
        e = event()
        self.assertEqual((e.labels, e.paths, e.estimate), ((), (), ""))

    def test_lists_become_tuples_and_estimate_is_trimmed(self):
        e = event(labels=["Security", "swarm"], paths=["src/auth/login.py"], estimate=" L ")
        self.assertEqual(e.labels, ("Security", "swarm"))
        self.assertEqual(e.paths, ("src/auth/login.py",))
        self.assertEqual(e.estimate, "L")

    def test_a_bare_string_is_not_a_list(self):
        for field in ("labels", "paths"):
            with self.assertRaises(ValueError):
                event(**{field: "security"})

    def test_estimate_must_be_text(self):
        with self.assertRaises(ValueError):
            event(estimate=3)


class ThreadKeyContract(unittest.TestCase):
    def test_github_shape(self):
        self.assertEqual(event(thread_key="github:acme/widgets#7").thread_key, "github:acme/widgets#7")

    def test_github_rejects_bad_shapes(self):
        for key in ("acme/widgets#7", "github:widgets#7", "github:acme/widgets#",
                    "github:acme/#7", "github:acme/widgets#seven"):
            with self.assertRaises(ValueError):
                event(thread_key=key)

    def test_linear_shape(self):
        self.assertEqual(event(source="linear", thread_key="linear:ENG-1259").thread_key,
                         "linear:ENG-1259")

    def test_linear_rejects_bad_shapes(self):
        for key in ("ENG-1259", "linear:ENG", "linear:eng_1259", "linear:1259"):
            with self.assertRaises(ValueError):
                event(source="linear", thread_key=key)

    def test_prefix_must_match_source(self):
        with self.assertRaises(ValueError):
            event(source="github", thread_key="linear:ENG-1")
        with self.assertRaises(ValueError):
            event(source="linear", thread_key="github:acme/widgets#7")


class SourceProtocol(unittest.TestCase):
    class FakeSource:
        name = "github"

        def poll(self, cursor):
            return [], cursor

    def test_conforming_source_satisfies_the_protocol(self):
        source = self.FakeSource()
        self.assertIsInstance(source, events.Source)
        events_seen, cursor = source.poll("cursor-1")
        self.assertEqual((events_seen, cursor), ([], "cursor-1"))

    def test_object_without_poll_is_not_a_source(self):
        class NotASource:
            name = "github"

        self.assertNotIsInstance(NotASource(), events.Source)


if __name__ == "__main__":
    unittest.main()
