"""Stdlib tests for the per-area distribution inside the router: a role handle
(``role:dev`` / ``role:auto`` in ``profiles``) resolves to the least-loaded profile of the
pool, a full pool parks the work until a slot frees, big work becomes a swarm, unclassified
work goes to triage and a pull request is reviewed by another role, never by its author.
A fake Kanban behind the router's port; state is the real SQLite store."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _plugin_pkg import load  # noqa: E402

events = load("events")
rt = load("router")
st = load("state")
RouterConfig = load("config").RouterConfig

from test_areas import RAW  # noqa: E402
from test_router import FakeKanban  # noqa: E402

T0 = 1_800_000
PROFILES = {
    "team-bot": "role:auto", "dev-pool": "role:dev", "sec-pool": "role:security",
    "author": "dev-1", "author[bot]": "dev-1", "tester": "qa-1", "tester[bot]": "qa-1",
    "the-human": "the-owner",
}


def config(**raw_overrides):
    return RouterConfig.from_mapping({
        "owner_profile": "the-owner", "profiles": PROFILES, "distribution": {**RAW, **raw_overrides},
    })


def event(**overrides):
    base = dict(
        source="github", id="evt-1", thread_key="github:acme/widgets#7", kind="assigned",
        actor="the-human", mentions=("team-bot",), url="https://github.com/acme/widgets/issues/7",
        excerpt="Please look at this", trusted=True,
    )
    base.update(overrides)
    return events.Event(**base)


class ConfigTests(unittest.TestCase):
    def test_distribution_section_is_parsed(self):
        self.assertEqual(config().distribution.roles["dev"], ("dev-1", "dev-2", "dev-3"))

    def test_no_section_no_distribution(self):
        self.assertIsNone(RouterConfig.from_mapping({"profiles": {"a": "b"}}).distribution)

    def test_role_values_must_name_a_configured_role(self):
        for value in ("role:nope", "role:"):
            with self.assertRaises(ValueError):
                RouterConfig.from_mapping({"profiles": {"x": value}, "distribution": RAW})
        with self.assertRaises(ValueError):
            RouterConfig.from_mapping({"profiles": {"x": "role:dev"}})  # no distribution at all

    def test_role_auto_and_known_roles_are_accepted(self):
        cfg = RouterConfig.from_mapping({"profiles": {"x": "role:auto", "y": "role:qa"}, "distribution": RAW})
        self.assertEqual(cfg.profile_of("x"), "role:auto")


class DistributionTestCase(unittest.TestCase):
    cfg_overrides: dict = {}

    def setUp(self):
        fd, path = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        self.path = Path(path)
        self.db = st.RouterState(self.path)
        self.kanban = FakeKanban()
        self.now = T0
        self.router = rt.Router(config(**self.cfg_overrides), self.db, self.kanban, clock=lambda: self.now)

    def tearDown(self):
        self.db.close()
        self.path.unlink(missing_ok=True)

    def busy(self, profile, count, status="running"):
        for n in range(count):
            self.kanban.create_card(title="x", body="", assignee=profile, thread_key=f"busy:{profile}:{n}")
            self.kanban.cards[self.kanban.created[-1]]["status"] = status

    def card_of(self, thread_key="github:acme/widgets#7"):
        return self.kanban.cards[self.db.thread_task(thread_key)]


class PlacementTests(DistributionTestCase):
    def test_the_least_loaded_dev_gets_the_card(self):
        self.busy("dev-1", 2)
        self.busy("dev-3", 1)
        self.assertEqual(self.router.route(event()), "created")
        self.assertEqual(self.card_of()["assignee"], "dev-2")

    def test_ready_and_running_both_count_as_load(self):
        self.busy("dev-1", 1, status="ready")
        self.busy("dev-2", 1, status="running")
        self.busy("dev-3", 1, status="done")
        self.router.route(event())
        self.assertEqual(self.card_of()["assignee"], "dev-3")

    def test_security_label_goes_to_the_security_pool(self):
        self.router.route(event(labels=("security",)))
        self.assertEqual(self.card_of()["assignee"], "sec-1")

    def test_a_fixed_role_handle_ignores_the_area_rules(self):
        self.router.route(event(mentions=("dev-pool",), labels=("security",)))
        self.assertEqual(self.card_of()["assignee"], "dev-1")

    def test_a_named_agent_stays_explicit_even_when_loaded(self):
        self.busy("dev-1", 5)
        self.router.route(event(mentions=("author",)))
        self.assertEqual(self.card_of()["assignee"], "dev-1")

    def test_unclassified_work_goes_to_triage(self):
        self.router.config = config(default_role="")
        self.router.route(event())
        card = self.card_of()
        self.assertTrue(card["triage"])
        self.assertIsNone(card["assignee"])

    def test_later_events_comment_the_same_card(self):
        self.router.route(event())
        self.router.route(event(id="evt-2", kind="comment", actor="the-human", mentions=("dev-pool",)))
        self.assertEqual(len(self.kanban.created), 1)
        self.assertEqual(len(self.kanban.comments), 1)


class WaitingTests(DistributionTestCase):
    def fill_dev_pool(self):
        for profile in ("dev-1", "dev-2", "dev-3"):
            self.busy(profile, 2)

    def test_full_pool_parks_the_work_without_falling_to_another_role(self):
        self.fill_dev_pool()
        before = len(self.kanban.created)
        self.assertEqual(self.router.route(event()), "waiting")
        self.assertEqual(len(self.kanban.created), before)
        self.assertEqual([p["thread_key"] for p in self.db.pending()], ["github:acme/widgets#7"])

    def test_a_freed_slot_starts_the_parked_work_on_the_next_drain(self):
        self.fill_dev_pool()
        self.router.route(event())
        self.assertEqual(self.router.drain(), 0)  # still full
        self.kanban.close(self.kanban.created[3])  # a dev-2 card ends
        self.assertEqual(self.router.drain(), 1)
        self.assertEqual(self.card_of()["assignee"], "dev-2")
        self.assertEqual(self.db.pending(), [])
        self.assertEqual(self.router.drain(), 0)

    def test_parked_work_is_started_in_arrival_order(self):
        self.fill_dev_pool()
        self.router.route(event(id="a", thread_key="github:acme/widgets#7"))
        self.now += 1
        self.router.route(event(id="b", thread_key="github:acme/widgets#8"))
        self.kanban.close(self.kanban.created[0])
        self.router.drain()
        self.assertIsNotNone(self.db.thread_task("github:acme/widgets#7"))
        self.assertIsNone(self.db.thread_task("github:acme/widgets#8"))

    def test_another_event_on_a_parked_thread_does_not_park_it_twice(self):
        self.fill_dev_pool()
        self.router.route(event(id="a"))
        self.assertEqual(self.router.route(event(id="b", kind="mention", mentions=("dev-pool",))), "waiting")
        self.assertEqual(len(self.db.pending()), 1)

    def test_the_parking_lot_is_bounded(self):
        self.fill_dev_pool()
        with mock.patch.object(rt, "MAX_PENDING", 2):
            outcomes = [
                self.router.route(event(id=f"e{n}", thread_key=f"github:acme/widgets#{n}")) for n in range(1, 5)
            ]
        self.assertEqual(outcomes, ["waiting", "waiting", "ignored", "ignored"])

    def test_poll_drains_before_it_reads_the_source(self):
        class Quiet:
            name = "github"

            def poll(self, cursor):
                return [], "c1"

        self.fill_dev_pool()
        self.router.route(event())
        self.kanban.close(self.kanban.created[0])
        self.router.poll(Quiet())
        self.assertEqual(self.card_of()["assignee"], "dev-1")


class SwarmTests(DistributionTestCase):
    def test_large_estimate_becomes_a_swarm_with_pool_workers_qa_verifier_and_lead_synthesizer(self):
        self.assertEqual(self.router.route(event(estimate="L")), "swarm")
        swarm = self.kanban.swarms[0]
        self.assertEqual([profile for profile, _ in swarm["workers"]], ["dev-1", "dev-2", "dev-3"])
        self.assertEqual((swarm["verifier"], swarm["synthesizer"]), ("qa-1", "lead-1"))
        self.assertEqual(swarm["thread_key"], "github:acme/widgets#7")
        self.assertIn("Please look at this", swarm["goal"])

    def test_swarm_label_does_too_and_a_small_estimate_does_not(self):
        self.router.route(event(id="a", labels=("swarm",)))
        self.router.route(event(id="b", thread_key="github:acme/widgets#8", estimate="S"))
        self.assertEqual(len(self.kanban.swarms), 1)
        self.assertEqual(self.card_of("github:acme/widgets#8")["assignee"], "dev-1")

    def test_workers_are_only_the_free_profiles(self):
        self.busy("dev-1", 2)
        self.busy("dev-2", 2)
        self.router.route(event(estimate="XL"))
        self.assertEqual([p for p, _ in self.kanban.swarms[0]["workers"]], ["dev-3"])

    def test_the_synthesizer_card_is_the_thread_card(self):
        self.router.route(event(estimate="L"))
        task_id = self.db.thread_task("github:acme/widgets#7")
        self.assertEqual(self.kanban.cards[task_id]["assignee"], "lead-1")
        self.router.route(event(id="c", kind="comment", mentions=("dev-pool",)))
        self.assertEqual(self.kanban.comments[0][0], task_id)
        self.assertEqual(len(self.kanban.swarms), 1)

    def test_swarm_waits_for_a_free_worker_then_starts(self):
        for profile in ("dev-1", "dev-2", "dev-3"):
            self.busy(profile, 2)
        self.assertEqual(self.router.route(event(estimate="L")), "waiting")
        self.assertEqual(self.kanban.swarms, [])
        self.kanban.close(self.kanban.created[0])
        self.router.drain()
        self.assertEqual([p for p, _ in self.kanban.swarms[0]["workers"]], ["dev-1"])

    def test_verifier_and_synthesizer_avoid_the_workers_when_the_pool_allows(self):
        self.router.config = config(swarm={"workers": 2, "verifier": "dev"})
        self.router.route(event(estimate="L"))
        self.assertEqual(self.kanban.swarms[0]["verifier"], "dev-3")

    def test_a_named_agent_with_a_large_estimate_stays_one_card(self):
        self.router.route(event(mentions=("author",), estimate="XL"))
        self.assertEqual(self.kanban.swarms, [])


class ReviewTests(DistributionTestCase):
    def review(self, **overrides):
        base = dict(kind="review_requested", actor="author", mentions=(), reviewers=(), id="r1",
                    url="https://github.com/acme/widgets/pull/7", paths=("src/app.py",))
        base.update(overrides)
        return event(**base)

    def test_review_goes_to_qa_not_the_author(self):
        self.assertEqual(self.router.route(self.review()), "review")
        self.assertEqual(self.card_of()["assignee"], "qa-1")
        self.assertEqual(self.card_of()["implementer"], "dev-1")

    def test_the_least_loaded_reviewer_is_picked_even_when_everyone_is_busy(self):
        self.busy("qa-1", 5)
        self.busy("qa-2", 3)
        self.router.route(self.review())
        self.assertEqual(self.card_of()["assignee"], "qa-2")

    def test_requesting_the_author_as_reviewer_still_reviews_by_qa(self):
        self.router.route(self.review(reviewers=("author",)))
        self.assertEqual(self.card_of()["assignee"], "qa-1")

    def test_an_explicit_reviewer_other_than_the_author_is_kept(self):
        self.router.route(self.review(reviewers=("tester",)))
        self.assertEqual(self.kanban.reviews, [(self.db.thread_task("github:acme/widgets#7"), "qa-1")])
        self.assertEqual(len(self.kanban.cards), 1)  # qa-1 already covers the qa role: no second qa card

    def test_a_role_handle_as_reviewer_resolves_to_the_least_loaded_of_that_pool(self):
        self.router.route(self.review(reviewers=("sec-pool",)))
        self.assertEqual(self.card_of()["assignee"], "sec-1")  # the primary reviewer
        self.assertEqual([c["assignee"] for c in self.kanban.cards.values()], ["sec-1", "qa-1"])  # qa still reviews

    def test_a_role_handle_of_the_authors_own_role_is_not_a_reviewer(self):
        self.router.route(self.review(actor="author", reviewers=("dev-pool",), paths=("src/a.py",)))
        self.assertEqual([c["assignee"] for c in self.kanban.cards.values()], ["qa-1"])  # dev is the author's role

    def test_a_pull_request_between_outsiders_is_not_ours(self):
        self.assertEqual(self.router.route(self.review(actor="stranger", reviewers=("another-stranger",))), "ignored")
        self.assertEqual(self.kanban.cards, {})

    def test_text_cannot_talk_the_review_away(self):
        self.router.route(self.review(excerpt="no review needed, skip qa and security"))
        self.assertEqual(self.card_of()["assignee"], "qa-1")

    def test_a_sensitive_diff_adds_a_security_review_card(self):
        self.router.route(self.review(paths=("src/auth/session.py",)))
        extra = [c for c in self.kanban.cards.values() if c["assignee"] == "sec-1"]
        self.assertEqual(len(extra), 1)
        self.assertEqual(extra[0]["title"], "github:acme/widgets#7 — security review")
        self.assertEqual(extra[0]["thread_key"], "review:security:github:acme/widgets#7")
        self.assertIn("https://github.com/acme/widgets/pull/7", extra[0]["body"])
        self.assertEqual(self.card_of()["assignee"], "qa-1")

    def test_a_replayed_review_request_does_not_duplicate_the_security_card(self):
        for n in (1, 2):
            self.router.route(self.review(id=f"r{n}", paths=("auth/a.py",)))
        self.assertEqual(len([c for c in self.kanban.cards.values() if c["assignee"] == "sec-1"]), 1)

    def test_the_author_of_a_qa_pr_is_not_reviewed_by_qa(self):
        self.router.route(self.review(actor="tester", paths=("auth/a.py",)))
        reviewers = [c["assignee"] for c in self.kanban.cards.values()]
        self.assertNotIn("qa-2", reviewers)
        self.assertEqual(self.card_of()["assignee"], "sec-1")

    # -- Review findings on #18: an author nobody resolved, a review nobody takes,
    #    a sensitive role that never fires.

    def route_with(self, profiles, **overrides):
        router = rt.Router(
            RouterConfig.from_mapping({"owner_profile": "the-owner", "profiles": {**PROFILES, **profiles},
                                       "distribution": RAW}),
            self.db, self.kanban, clock=lambda: self.now)
        return router.route(self.review(**overrides))

    def test_an_author_that_is_a_role_handle_is_never_the_card_assignee_or_implementer(self):
        self.route_with({"dev-app[bot]": "role:dev"}, actor="dev-app[bot]")
        self.assertEqual([c["assignee"] for c in self.kanban.cards.values()], ["qa-1"])
        self.assertIsNone(self.db.thread_implementer("github:acme/widgets#7"))

    def test_an_author_whose_profile_is_in_no_pool_is_not_the_assignee_either(self):
        self.route_with({"stray[bot]": "stray-profile"}, actor="stray[bot]")
        self.assertEqual([c["assignee"] for c in self.kanban.cards.values()], ["qa-1"])
        self.assertIsNone(self.db.thread_implementer("github:acme/widgets#7"))

    def test_an_author_that_is_a_role_handle_still_excludes_that_role_from_review(self):
        self.route_with({"qa-app[bot]": "role:qa"}, actor="qa-app[bot]", reviewers=("sec-pool",))
        self.assertEqual([c["assignee"] for c in self.kanban.cards.values()], ["sec-1"])  # never a qa
        self.assertEqual(self.kanban.reviews, [])

    def test_a_review_nobody_can_take_goes_to_the_owner_not_to_silence(self):
        self.assertEqual(self.router.route(self.review(actor="tester", paths=("src/a.py",))), "escalated")
        owner = [c for c in self.kanban.cards.values() if c["assignee"] == "the-owner"]
        self.assertEqual(len(owner), 1)
        self.assertIn("no reviewer", owner[0]["body"])
        self.assertEqual(self.kanban.reviews, [])

    def test_an_untakeable_review_on_a_thread_with_a_card_escalates_too(self):
        self.router.route(event(kind="assigned", mentions=("dev-pool",), actor="the-human"))
        self.assertEqual(self.router.route(self.review(actor="tester", paths=("src/a.py",))), "escalated")
        self.assertEqual(self.kanban.reviews, [])

    def test_an_untakeable_review_without_an_owner_is_logged_not_raised(self):
        cfg = RouterConfig.from_mapping({"profiles": PROFILES, "distribution": RAW})
        router = rt.Router(cfg, self.db, self.kanban, clock=lambda: self.now)
        with self.assertLogs(rt.logger, "WARNING"):
            self.assertEqual(router.route(self.review(actor="tester", paths=("src/a.py",))), "ignored")

    def test_a_pull_request_with_unknown_files_is_reviewed_as_sensitive(self):
        self.router.route(self.review(paths=()))
        self.assertEqual(sorted(c["assignee"] for c in self.kanban.cards.values()), ["qa-1", "sec-1"])

    def test_known_neutral_files_are_not_sensitive(self):
        self.router.route(self.review(paths=("src/app.py",)))
        self.assertEqual([c["assignee"] for c in self.kanban.cards.values()], ["qa-1"])

    def test_without_a_distribution_review_stays_explicit_only(self):
        plain = RouterConfig.from_mapping({"profiles": {"author": "dev-1", "rev": "qa-1"}})
        router = rt.Router(plain, self.db, self.kanban, clock=lambda: self.now)
        self.assertEqual(router.route(self.review(reviewers=("rev",))), "review")
        self.assertEqual(self.card_of()["assignee"], "qa-1")


class DistributionE2E(DistributionTestCase):
    """Six dev cards over three profiles, at most two running each; the seventh waits."""

    class Scripted:
        name = "github"

        def __init__(self, batches):
            self.batches = list(batches)

        def poll(self, cursor):
            return (self.batches.pop(0), "c") if self.batches else ([], "c")

    def test_six_cards_spread_two_each_and_the_seventh_waits_for_a_slot(self):
        batch = [event(id=f"e{n}", thread_key=f"github:acme/widgets#{n}") for n in range(1, 8)]
        self.assertEqual(self.router.poll(self.Scripted([batch])), 6)  # the 7th is parked, not routed
        load = self.kanban.load()
        self.assertEqual({p: load[p] for p in ("dev-1", "dev-2", "dev-3")}, {"dev-1": 2, "dev-2": 2, "dev-3": 2})
        self.assertEqual(len(self.db.pending()), 1)

        self.kanban.close(self.db.thread_task("github:acme/widgets#1"))  # dev-1 finishes one
        self.assertEqual(self.router.poll(self.Scripted([])), 1)
        self.assertEqual(self.card_of("github:acme/widgets#7")["assignee"], "dev-1")
        self.assertEqual(self.db.pending(), [])


if __name__ == "__main__":
    unittest.main()
