"""Stdlib tests for the distribution policy (``areas.py``): which role a piece of work
belongs to, which profile of that role's pool gets it, when it becomes a swarm and which
roles review it. Pure functions over a parsed config and a ``{profile: load}`` snapshot."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _plugin_pkg import load  # noqa: E402

areas = load("areas")

RAW = {
    "max_per_profile": 2,
    "roles": {
        "dev": ["dev-1", "dev-2", "dev-3"],
        "qa": ["qa-1", "qa-2"],
        "security": ["sec-1"],
        "infra": ["ops-1"],
        "tech-lead": ["lead-1"],
    },
    "areas": [
        {"role": "security", "labels": ["security"], "keywords": ["CVE"]},
        {"role": "infra", "paths": ["deploy/", "Dockerfile"]},
    ],
    "default_role": "dev",
    "swarm": {"label": "swarm", "min_estimate": "L", "workers": 3, "verifier": "qa",
              "synthesizer": "tech-lead"},
    "review": {"roles": ["qa"],
               "sensitive": {"role": "security", "paths": ["auth/", "secrets/", "deploy/"],
                             "labels": ["security"], "keywords": ["password"]}},
}


def dist(**overrides):
    raw = {**RAW, **overrides}
    return areas.Distribution.from_mapping(raw)


class RoleForTests(unittest.TestCase):
    def test_label_selects_the_role(self):
        self.assertEqual(dist().role_for(labels=("Security",), paths=(), text=""), "security")

    def test_path_prefix_and_exact_file_select_the_role(self):
        d = dist()
        self.assertEqual(d.role_for((), ("deploy/prod/app.yaml",), ""), "infra")
        self.assertEqual(d.role_for((), ("services/api/Dockerfile",), ""), "infra")
        self.assertEqual(d.role_for((), ("src/deployment.py",), ""), "dev")  # not a prefix match
        self.assertEqual(d.role_for((), ("src/Dockerfile.bak",), ""), "dev")  # not the same file
        self.assertEqual(d.role_for((), ("src/redeploy/run.py",), ""), "dev")  # not at a directory boundary
        self.assertEqual(d.role_for((), ("ops/deploy/run.py",), ""), "infra")  # the directory at any depth

    def test_keyword_matches_whole_words_only(self):
        d = dist()
        self.assertEqual(d.role_for((), (), "fixes cve in the parser"), "security")
        self.assertEqual(d.role_for((), (), "see the cvedetails page"), "dev")

    def test_first_matching_rule_wins(self):
        self.assertEqual(dist().role_for(("security",), ("deploy/x",), ""), "security")

    def test_no_match_falls_to_default_role_or_none(self):
        self.assertEqual(dist().role_for((), ("README.md",), "nothing special"), "dev")
        self.assertIsNone(dist(default_role="").role_for((), ("README.md",), ""))


class PickTests(unittest.TestCase):
    def test_least_loaded_profile_wins(self):
        load_ = {"dev-1": 2, "dev-2": 0, "dev-3": 1}
        self.assertEqual(dist(max_per_profile=3).pick("dev", load_), "dev-2")

    def test_ties_go_to_the_earlier_profile_in_the_pool(self):
        self.assertEqual(dist().pick("dev", {"dev-1": 1, "dev-2": 1, "dev-3": 1}), "dev-1")
        self.assertEqual(dist().pick("dev", {}), "dev-1")

    def test_full_pool_returns_none_and_never_falls_to_another_role(self):
        full = {"dev-1": 2, "dev-2": 2, "dev-3": 2, "qa-1": 0}
        self.assertIsNone(dist().pick("dev", full))

    def test_a_profile_at_the_max_is_skipped(self):
        self.assertEqual(dist().pick("dev", {"dev-1": 2, "dev-2": 2, "dev-3": 1}), "dev-3")

    def test_exclude_and_respect_max_false(self):
        d = dist()
        self.assertEqual(d.pick("dev", {}, exclude=("dev-1",)), "dev-2")
        self.assertEqual(d.pick("qa", {"qa-1": 5, "qa-2": 9}, respect_max=False), "qa-1")

    def test_pick_many_is_distinct_least_loaded_and_capped(self):
        d = dist()
        self.assertEqual(d.pick_many("dev", {"dev-1": 1, "dev-2": 0, "dev-3": 2}, 3), ["dev-2", "dev-1"])
        self.assertEqual(d.pick_many("dev", {}, 2), ["dev-1", "dev-2"])
        self.assertEqual(d.pick_many("dev", {"dev-1": 2, "dev-2": 2, "dev-3": 2}, 3), [])


class SwarmTests(unittest.TestCase):
    def test_label_or_large_estimate_makes_a_swarm(self):
        d = dist()
        self.assertTrue(d.is_swarm(("swarm",), ""))
        self.assertTrue(d.is_swarm((), "L"))
        self.assertTrue(d.is_swarm((), "xl"))
        self.assertFalse(d.is_swarm((), "M"))
        self.assertFalse(d.is_swarm((), ""))
        self.assertFalse(d.is_swarm(("bug",), "S"))

    def test_threshold_and_label_come_from_config(self):
        d = dist(swarm={"label": "fanout", "min_estimate": "M"})
        self.assertTrue(d.is_swarm((), "M"))
        self.assertTrue(d.is_swarm(("fanout",), ""))
        self.assertFalse(d.is_swarm(("swarm",), "S"))

    def test_verifier_and_synthesizer_roles_are_configured(self):
        d = dist()
        self.assertEqual((d.swarm.verifier, d.swarm.synthesizer, d.swarm.workers), ("qa", "tech-lead", 3))


class ReviewTests(unittest.TestCase):
    def test_default_review_goes_to_qa(self):
        self.assertEqual(dist().review_roles((), ("src/app.py",), "", author_roles=("dev",)), ["qa"])

    def test_sensitive_diff_adds_security(self):
        d = dist()
        self.assertEqual(d.review_roles((), ("src/auth/session.py",), "", ()), ["qa", "security"])
        self.assertEqual(d.review_roles(("security",), (), "", ()), ["qa", "security"])
        self.assertEqual(d.review_roles((), (), "rotates the password hash", ()), ["qa", "security"])
        self.assertEqual(d.review_roles((), ("deploy/app.yaml",), "", ()), ["qa", "security"])

    def test_unknown_files_count_as_sensitive_while_a_sensitive_role_is_configured(self):
        self.assertEqual(dist().review_roles((), (), "", ()), ["qa", "security"])
        self.assertEqual(dist().review_roles((), (), "", ("security",)), ["qa"])  # the author's role still never reviews
        without = {**RAW["review"]}
        del without["sensitive"]
        self.assertEqual(dist(review=without).review_roles((), (), "", ()), ["qa"])

    def test_the_authors_own_role_never_reviews(self):
        d = dist()
        self.assertEqual(d.review_roles((), ("src/a.py",), "", author_roles=("qa",)), [])
        self.assertEqual(d.review_roles((), ("auth/a.py",), "", author_roles=("qa",)), ["security"])

    def test_roles_of_a_profile(self):
        self.assertEqual(dist().roles_of("qa-2"), ("qa",))
        self.assertEqual(dist().roles_of("someone-else"), ())


class ParseTests(unittest.TestCase):
    def test_absent_section_means_no_distribution(self):
        self.assertIsNone(areas.parse({"profiles": {}}))
        self.assertIsNone(areas.parse(None))

    def test_parse_reads_the_distribution_key(self):
        self.assertEqual(areas.parse({"distribution": RAW}).roles["qa"], ("qa-1", "qa-2"))

    def test_rejects_bad_configs_naming_the_key(self):
        bad = [
            ({"roles": {}}, "roles"),
            ({"roles": {"dev": []}}, "roles.dev"),
            ({"roles": {"auto": ["x"]}}, "auto"),
            ({"default_role": "nope"}, "default_role"),
            ({"areas": [{"role": "nope", "labels": ["x"]}]}, "areas[0]"),
            ({"areas": [{"role": "dev"}]}, "areas[0]"),
            ({"max_per_profile": 0}, "max_per_profile"),
            ({"max_per_profile": True}, "max_per_profile"),
            ({"swarm": {"min_estimate": "huge"}}, "min_estimate"),
            ({"swarm": {"verifier": "nope"}}, "swarm.verifier"),
            ({"swarm": {"workers": 0}}, "swarm.workers"),
            ({"review": {"roles": ["nope"]}}, "review.roles"),
            ({"review": {"sensitive": {"role": "nope", "paths": ["a/"]}}}, "review.sensitive"),
            ({"surprise": 1}, "surprise"),
        ]
        for override, needle in bad:
            with self.subTest(override=override):
                with self.assertRaises(ValueError) as caught:
                    dist(**override)
                self.assertIn(needle, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
