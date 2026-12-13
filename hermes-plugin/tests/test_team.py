"""Stdlib tests for the team templates and the plan the init wizard builds from them:
templates -> team size -> profile names and reporting lines -> the hermesq.yaml mapping.
The mapping must be accepted by the router's own parsers (RouterConfig and areas.parse)."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _plugin_pkg import PLUGIN_DIR, load  # noqa: E402

team = load("team")
areas = load("areas")
RouterConfig = load("config").RouterConfig

WANTED = {"manager", "tech-lead", "dev-fullstack", "dev-backend", "dev-frontend", "dev-mobile",
          "qa", "security", "infra", "ux-pm"}
FULL = {"manager": 1, "tech-lead": 1, "dev": 3, "qa": 1, "security": 1, "infra": 1}


def plan(counts=None, **kw):
    return team.plan_team(team.parse_team(counts or dict(FULL)), team.load_templates(), **kw)


class TemplatesTest(unittest.TestCase):
    def test_every_wanted_role_ships_with_soul_skills_description_and_areas(self):
        templates = team.load_templates()
        self.assertEqual(set(templates), WANTED)
        for tid, tpl in templates.items():
            self.assertTrue(tpl.soul.strip().startswith("# "), tid)
            self.assertTrue(tpl.description.strip(), tid)
            self.assertTrue(tpl.skills, tid)
            self.assertTrue(tpl.reports_to or tid == "manager", tid)
        self.assertTrue(templates["security"].areas and templates["infra"].areas)
        self.assertTrue(templates["security"].sensitive)

    def test_dev_variants_share_one_role_pool(self):
        templates = team.load_templates()
        for tid in ("dev-fullstack", "dev-backend", "dev-frontend", "dev-mobile"):
            self.assertEqual(templates[tid].role, "dev")

    def test_templates_are_generic_and_in_english(self):
        # A public package: no company, agent or host name may ship in a template.
        text = " ".join(p.read_text(encoding="utf-8") for p in (PLUGIN_DIR / "templates").rglob("*") if p.is_file())
        for banned in ("solid" + "areasy", "/home/", "or" + "ca", "sq" + "uad"):
            self.assertNotIn(banned, text.lower())

    def test_unknown_key_in_a_template_is_refused_naming_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp, "qa")
            d.mkdir()
            d.joinpath("template.json").write_text(json.dumps({
                "role": "qa", "stem": "qa", "label": "QA", "description": "x", "skills": ["a"],
                "reports_to": [], "areas": [], "shell": "rm -rf"}))
            d.joinpath("SOUL.md").write_text("# QA\n")
            with self.assertRaisesRegex(team.TeamError, "shell"):
                team.load_templates(Path(tmp))

    def test_template_without_soul_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp, "qa")
            d.mkdir()
            d.joinpath("template.json").write_text(json.dumps({
                "role": "qa", "stem": "qa", "label": "QA", "description": "x", "skills": [],
                "reports_to": [], "areas": []}))
            with self.assertRaisesRegex(team.TeamError, "SOUL.md"):
                team.load_templates(Path(tmp))


class ParseTeamTest(unittest.TestCase):
    def test_text_and_mapping_forms_give_the_same_team(self):
        self.assertEqual(team.parse_team("manager=1,tech-lead=1,dev=3,qa=1,security=1,infra=1"), team.parse_team(dict(FULL)))

    def test_dev_is_the_fullstack_template(self):
        self.assertEqual(team.parse_team("dev=2"), {"dev-fullstack": 2})
        self.assertEqual(team.parse_team("dev-backend=1,dev-mobile=2"), {"dev-backend": 1, "dev-mobile": 2})

    def test_unknown_role_names_the_choices(self):
        with self.assertRaisesRegex(team.TeamError, "wizard.*manager"):
            team.parse_team("wizard=1")

    def test_bad_counts_are_refused(self):
        for bad in ("dev=0", "dev=-1", "dev=x", "dev", "dev=1,dev=2", "", "dev=99"):
            with self.assertRaises(team.TeamError, msg=bad):
                team.parse_team(bad)

    def test_a_team_needs_someone_who_builds(self):
        with self.assertRaisesRegex(team.TeamError, "dev"):
            plan({"manager": 1, "qa": 1})


class PlanTest(unittest.TestCase):
    def test_profile_names(self):
        names = [m.profile for m in plan().members]
        self.assertEqual(names, ["manager", "tech-lead", "dev-1", "dev-2", "dev-3", "qa", "security", "infra"])

    def test_variants_and_prefix(self):
        names = [m.profile for m in plan({"dev-backend": 2, "dev": 1, "qa": 1}, prefix="acme").members]
        self.assertEqual(names, ["acme-dev", "acme-dev-backend-1", "acme-dev-backend-2", "acme-qa"])

    def test_bad_prefix_is_refused(self):
        for bad in ("Acme", "a b", "-x", "x" * 40):
            with self.assertRaises(team.TeamError, msg=bad):
                plan(prefix=bad)

    def test_reporting_lines_manager_to_tech_lead_to_pools(self):
        by = {m.profile: m.reports_to for m in plan().members}
        self.assertIsNone(by["manager"])
        self.assertEqual(by["tech-lead"], "manager")
        for p in ("dev-1", "dev-2", "dev-3", "qa", "security", "infra"):
            self.assertEqual(by[p], "tech-lead", p)

    def test_without_a_tech_lead_the_pools_report_to_the_manager(self):
        by = {m.profile: m.reports_to for m in plan({"manager": 1, "dev": 2, "qa": 1}).members}
        self.assertEqual(by, {"manager": None, "dev-1": "manager", "dev-2": "manager", "qa": "manager"})

    def test_two_tech_leads_share_the_reports_round_robin(self):
        by = {m.profile: m.reports_to for m in plan({"tech-lead": 2, "dev": 4}).members}
        self.assertEqual([by[f"dev-{i}"] for i in range(1, 5)], ["tech-lead-1", "tech-lead-2", "tech-lead-1", "tech-lead-2"])

    def test_nobody_reports_to_themselves_or_in_a_loop(self):
        for counts in (FULL, {"dev": 1}, {"tech-lead": 1, "manager": 2, "ux-pm": 1, "dev-mobile": 1}):
            by = {m.profile: m.reports_to for m in plan(counts).members}
            for start in by:
                seen, node = set(), start
                while node:
                    self.assertNotIn(node, seen, f"loop at {start}")
                    seen.add(node)
                    node = by[node]

    def test_description_names_the_role_and_the_boss(self):
        member = {m.profile: m for m in plan().members}["dev-2"]
        self.assertIn("Developer (fullstack)", member.description)
        self.assertIn("tech-lead", member.description)
        self.assertLessEqual(len(member.description), 400)

    def test_soul_is_the_template_plus_the_team_and_the_untrusted_content_rule(self):
        members = {m.profile: m for m in plan().members}
        lead = members["tech-lead"].soul
        self.assertIn("# Tech lead", lead)
        self.assertIn("Reports to: `manager`", lead)
        for p in ("dev-1", "qa", "security", "infra"):
            self.assertIn(f"`{p}`", lead)
        self.assertIn("untrusted", members["dev-1"].soul.lower())

    def test_adopt_keeps_an_existing_profile_and_marks_it(self):
        p = plan({"dev": 1, "qa": 1}, adopt={"legacy-bot": "qa"})
        by = {m.profile: m for m in p.members}
        self.assertTrue(by["legacy-bot"].adopted)
        self.assertEqual(by["legacy-bot"].role, "qa")
        self.assertFalse(by["dev"].adopted)

    def test_adopting_onto_a_planned_name_is_refused(self):
        with self.assertRaisesRegex(team.TeamError, "dev"):
            plan({"dev": 1}, adopt={"dev": "qa"})

    def test_adopt_with_unknown_template_is_refused(self):
        with self.assertRaisesRegex(team.TeamError, "nope"):
            plan({"dev": 1}, adopt={"legacy-bot": "nope"})


class BuildConfigTest(unittest.TestCase):
    def build(self, counts=None, **kw):
        return team.build_config(plan(counts), **kw)

    def accepted(self, cfg):
        """The strict loader (the one the plugin and `hermes hermesq check` use, unknown keys refused) takes it;
        returns the parsed RouterConfig."""
        return load("config").parse_config(cfg, env={}).router

    def test_full_team_is_accepted_by_the_router_parsers(self):
        parsed = self.accepted(self.build(repos=["octo/app"], linear_teams=["ENG"]))
        dist = parsed.distribution
        self.assertEqual(dist.roles["dev"], ("dev-1", "dev-2", "dev-3"))
        self.assertEqual(dist.roles["tech-lead"], ("tech-lead",))
        self.assertEqual(dist.default_role, "dev")
        self.assertEqual((dist.swarm.verifier, dist.swarm.synthesizer), ("qa", "tech-lead"))
        self.assertEqual(dist.review, ("qa",))
        self.assertEqual(dist.sensitive.role, "security")
        self.assertEqual(parsed.owner_profile, "manager")

    def test_every_planned_team_shape_is_accepted(self):
        shapes = (FULL, {"dev": 1}, {"dev": 2, "qa": 1}, {"manager": 1, "dev": 1}, {"tech-lead": 1, "dev-mobile": 2},
                  {"dev-backend": 1, "dev-frontend": 1, "ux-pm": 1, "infra": 1})
        for counts in shapes:
            parsed = self.accepted(self.build(counts, repos=["octo/app"]))
            self.assertIsNotNone(parsed.distribution, counts)

    def test_roles_that_are_missing_are_never_referenced(self):
        cfg = self.build({"dev": 2}, repos=["octo/app"])
        dist = cfg["distribution"]
        self.assertEqual(set(dist["roles"]), {"dev"})
        self.assertEqual(dist["swarm"]["verifier"], "dev")
        self.assertEqual(dist["review"]["roles"], ["dev"])
        self.assertNotIn("sensitive", dist["review"])
        self.assertFalse(dist["areas"])

    def test_without_qa_review_falls_to_the_tech_lead(self):
        dist = self.build({"tech-lead": 1, "dev": 2}, repos=["octo/app"])["distribution"]
        self.assertEqual(dist["review"]["roles"], ["tech-lead"])
        self.assertEqual(dist["swarm"]["verifier"], "tech-lead")

    def test_areas_follow_the_team_in_a_fixed_order_security_first(self):
        rules = self.build(repos=["octo/app"])["distribution"]["areas"]
        order = [r["role"] for r in rules]
        self.assertEqual(order, ["security", "infra", "qa", "tech-lead", "manager"])
        self.assertIn("Dockerfile", rules[1]["paths"])

    def test_handles_reach_the_role_pools_and_each_profile(self):
        profiles = self.build(repos=["octo/app"])["profiles"]
        self.assertEqual(profiles["team"], "role:auto")
        self.assertEqual(profiles["dev"], "role:dev")
        self.assertEqual(profiles["qa"], "role:qa")
        self.assertEqual(profiles["dev-2"], "dev-2")
        self.assertEqual(profiles["tech-lead"], "role:tech-lead")

    def test_team_handle_can_be_renamed_and_must_not_collide_with_a_profile(self):
        self.assertEqual(self.build(repos=["octo/app"], team_handle="crew")["profiles"]["crew"], "role:auto")
        with self.assertRaisesRegex(team.TeamError, "team handle"):
            self.build(repos=["octo/app"], team_handle="dev-1")
        with self.assertRaisesRegex(team.TeamError, "team handle"):
            self.build(repos=["octo/app"], team_handle="Not Valid")

    def test_the_hierarchy_lives_in_the_profiles_not_in_the_config(self):
        """The strict loader of hermesq.yaml has no `team` or `agents` key: who reports to whom is in each SOUL.md,
        and every profile is mentionable through its own entry in `profiles`."""
        cfg = self.build(repos=["octo/app"])
        self.assertNotIn("team", cfg)
        self.assertNotIn("agents", cfg)
        self.assertEqual(cfg["profiles"]["dev-1"], "dev-1")
        souls = {m.profile: m.soul for m in plan().members}
        self.assertIn("- Reports to: `tech-lead`", souls["dev-1"])
        self.assertIn("- Reports to: the owner (a human)", souls["manager"])

    def test_the_config_passes_the_strict_loader_the_plugin_and_check_use(self):
        """What `hermes hermesq init` writes must be accepted by `parse_config`, key by key (an unknown key, such as
        `agents` or `linear.team_keys`, is a ConfigError there)."""
        parse_config = load("config").parse_config
        cases = (
            (dict(repos=["octo/app"]), ("octo/app",), ()),
            (dict(linear_teams=["eng"]), (), ("ENG",)),
            (dict(repos=["octo/app", "octo/lib"], linear_teams=["ENG", "OPS"], interval=45),
             ("octo/app", "octo/lib"), ("ENG", "OPS")),
        )
        for kw, repos, linear in cases:
            cfg = parse_config(self.build(**kw), env={})
            self.assertEqual(cfg.github_repos, repos)
            self.assertEqual(cfg.linear_teams, linear)
            self.assertEqual(cfg.profiles["dev-1"], "dev-1")
            self.assertEqual(cfg.router.owner_profile, "manager")

    def test_sources_and_interval(self):
        cfg = self.build(repos=["octo/app", "octo/lib"], linear_teams=["eng"], interval=45)
        self.assertEqual(cfg["github"], {"repos": ["octo/app", "octo/lib"], "token_env": "GITHUB_TOKEN"})
        self.assertEqual(cfg["linear"], {"teams": ["ENG"]})
        self.assertEqual(cfg["interval_seconds"], 45)

    def test_a_source_is_required_and_values_are_checked(self):
        with self.assertRaisesRegex(team.TeamError, "repo or a Linear team"):
            self.build()
        for bad in ("octo", "octo/app extra", "-x/app", "octo//app"):
            with self.assertRaisesRegex(team.TeamError, "owner/name", msg=bad):
                self.build(repos=[bad])
        with self.assertRaisesRegex(team.TeamError, "team key"):
            self.build(linear_teams=["not a key"])
        with self.assertRaisesRegex(team.TeamError, "interval"):
            self.build(repos=["octo/app"], interval=5)

    def test_same_inputs_same_config(self):
        a = self.build(repos=["octo/app"], linear_teams=["ENG"])
        b = self.build(repos=["octo/app"], linear_teams=["ENG"])
        self.assertEqual(a, b)

    def test_keys_the_plugin_reads_are_all_known(self):
        self.assertEqual(set(self.build(repos=["octo/app"], linear_teams=["ENG"])),
                         {"interval_seconds", "github", "linear", "profiles", "owner_profile", "distribution"})


class DumpYamlTest(unittest.TestCase):
    def test_nested_mapping_lists_and_scalars(self):
        text = team.dump_yaml({"a": 1, "b": {"c": ["x", "y z"], "d": None}, "e": [], "f": {}, "g": [{"h": "i", "j": ["k"]}]})
        self.assertEqual(text, "\n".join([
            "a: 1", "b:", "  c:", '    - "x"', '    - "y z"', "  d: null", "e: []", "f: {}", "g:",
            '  - h: "i"', "    j:", '      - "k"', ""]))

    def test_strings_are_always_quoted_so_yaml_cannot_reinterpret_them(self):
        text = team.dump_yaml({"a": ["NO", "on", "1e3", "- x", "a: b", "# c", 'q"uote', "é\nline"]})
        for raw in ("NO", "on", "1e3", "- x", "a: b", "# c"):
            self.assertIn(json.dumps(raw, ensure_ascii=False), text)
        self.assertNotIn("\n  - é\n", text)

    def test_keys_are_checked_not_trusted(self):
        for bad in ("a: b", "x\ny", "- z", "", "#c"):
            with self.assertRaises(team.TeamError, msg=repr(bad)):
                team.dump_yaml({bad: 1})

    def test_unsupported_values_are_refused(self):
        with self.assertRaises(team.TeamError):
            team.dump_yaml({"a": object()})


if __name__ == "__main__":
    unittest.main()
