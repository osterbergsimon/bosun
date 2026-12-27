import json
import os
import subprocess
import sys
import tempfile
from dataclasses import replace
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.builtin import register_builtins  # noqa: E402
from bosun.builtin.claude import (  # noqa: E402
    SIMPLIFIER_LINE, ClaudeHarness, claude_config_path, folder_trusted, plugin_enabled,
)
from bosun.builtin.claude_team import ClaudeTeamHarness  # noqa: E402
from bosun.builtin.gates import CleanCheckout, LaneCap, MachineLaneCap  # noqa: E402
from bosun.builtin.ledger import Ledger  # noqa: E402
from bosun.config import ConfigError  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import Decision, Event, LaneRequest, Workspace  # noqa: E402
from bosun.ports import Gate, Harness, Hook  # noqa: E402
from bosun.registry import Registry  # noqa: E402
from bosun.state import LaneRecord, StateStore  # noqa: E402

TIERS = {"swift": "none", "standard": "claude:sonnet", "deep": "claude:opus", "top": "opencode:x"}


def req(tier="standard", brief=None, lane="D-1", role="builder"):
    return LaneRequest("demo", "D-1", role, tier, lane, brief)


WS = Workspace(Path("/w/D-1"), "b", "main")


def setUpModule():  # never the owner's own Claude Code settings (an enabled plugin changes the prompt) or profiles
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    patcher = unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home.name,
                                                    "BOSUN_MACHINE_TOML": str(Path(home.name) / "machine.toml")})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class ClaudeTrustTest(unittest.TestCase):
    """Folder trust is read from Claude Code's config, never written (docs/research/folder-trust.md)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bosun-trust-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        self.repo = self.tmp / "code" / "orchard"
        self.repo.mkdir(parents=True)
        self.config = self.tmp / "claude.json"

    def write(self, projects):
        self.config.write_text(json.dumps({"projects": projects, "oauthAccount": {"x": "secret"}}))

    def test_trusted_untrusted_unknown(self):
        self.assertIsNone(folder_trusted(self.repo, self.config))  # no config: unknown
        self.write({str(self.repo): {"hasTrustDialogAccepted": True}})
        self.assertTrue(folder_trusted(self.repo, self.config))
        self.write({str(self.repo): {"hasTrustDialogAccepted": False}})
        self.assertFalse(folder_trusted(self.repo, self.config))
        # A trusted parent folder does not cover a repository inside it.
        self.write({str(self.tmp / "code"): {"hasTrustDialogAccepted": True}})
        self.assertFalse(folder_trusted(self.repo, self.config))
        self.config.write_text("not json")
        self.assertIsNone(folder_trusted(self.repo, self.config))

    def test_trust_problem_names_the_owner_action(self):
        h = ClaudeHarness(TIERS, config=self.config)
        self.assertIsNone(h.trust_problem(self.repo))
        self.write({})
        problem = h.trust_problem(self.repo)
        self.assertIn(f"run `claude` in {self.repo}", problem)
        self.write({str(self.repo): {"hasTrustDialogAccepted": True}})
        self.assertIsNone(h.trust_problem(self.repo))

    def test_config_path_follows_claude_config_dir(self):
        with unittest.mock.patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(self.tmp)}):
            self.assertEqual(claude_config_path(), self.tmp / ".claude.json")


class ClaudeSimplifierTest(unittest.TestCase):
    """The code-simplifier plugin, read from the owner's Claude Code settings (made-up homes here), adds one
    line to the appended system prompt of the roles that do the pre-PR simplification pass."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bosun-simplifier-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        self.settings = self.tmp / "settings.json"
        patcher = unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tmp)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, plugins):
        self.settings.write_text(json.dumps({"enabledPlugins": plugins, "env": {"TOKEN": "secret"}}))

    def prompt(self, role="builder", persona="be good", ws=WS, harness=ClaudeHarness, tier="standard"):
        argv = harness({**TIERS, "team": "claude-team:opus"}).launch(
            req(tier, role=role), persona, "do it", ws).argv
        return argv[argv.index("--append-system-prompt") + 1] if "--append-system-prompt" in argv else None

    def test_enabled_disabled_missing_and_unreadable(self):
        self.assertIs(plugin_enabled("code-simplifier"), False)  # no settings file
        self.write({"code-simplifier@some-marketplace": True})
        self.assertIs(plugin_enabled("code-simplifier"), True)
        self.write({"code-simplifier@some-marketplace": False, "other@x": True})
        self.assertIs(plugin_enabled("code-simplifier"), False)
        self.settings.write_text(json.dumps({"env": {}}))
        self.assertIs(plugin_enabled("code-simplifier"), False)
        for bad in ("{not json", "[]", json.dumps({"enabledPlugins": ["code-simplifier"]})):
            self.settings.write_text(bad)
            self.assertIsNone(plugin_enabled("code-simplifier"))

    def test_without_claude_config_dir_reads_the_home_folder(self):
        home = self.tmp / "home"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {"code-simplifier@m": True}}))
        with unittest.mock.patch.dict(os.environ, {"HOME": str(home)}):
            os.environ.pop("CLAUDE_CONFIG_DIR")
            self.assertIs(plugin_enabled("code-simplifier"), True)

    def test_builder_roles_get_the_line_when_enabled(self):
        self.assertEqual(self.prompt(), "be good")
        self.write({"code-simplifier@m": True})
        self.assertEqual(self.prompt(), f"be good\n\n{SIMPLIFIER_LINE}")
        self.assertTrue(self.prompt("frontend-builder").endswith(SIMPLIFIER_LINE))
        self.assertTrue(self.prompt("team-lead", harness=ClaudeTeamHarness, tier="team").endswith(SIMPLIFIER_LINE))
        self.assertEqual(self.prompt(persona=""), SIMPLIFIER_LINE)  # a persona template: one line, alone
        self.assertNotIn("\n", SIMPLIFIER_LINE)

    def test_other_roles_and_other_machines_do_not(self):
        self.write({"code-simplifier@m": True})
        for role in ("reviewer", "scout", "debugger", "coordinator"):
            self.assertEqual(self.prompt(role), "be good")
        self.assertEqual(self.prompt(ws=Workspace(Path("/w/D-1"), "b", "main", machine="box1")), "be good")

    def test_simplifier_for_doctor(self):
        h = ClaudeHarness()
        self.assertEqual(h.simplifier(), "not enabled")
        self.write({"code-simplifier@m": True})
        self.assertEqual(h.simplifier(), "enabled")
        self.settings.write_text("{not json")
        self.assertTrue(h.simplifier().startswith("unknown"))


class ClaudeTest(unittest.TestCase):
    def test_tiers_and_protocol(self):
        h = ClaudeHarness(TIERS)
        self.assertIsInstance(h, Harness)
        self.assertEqual(h.tiers(), {"standard": "sonnet", "deep": "opus"})

    def test_launch(self):
        h = ClaudeHarness(TIERS, ["--foo"])
        s = h.launch(req(), "be good", "do it", WS)
        self.assertEqual(s.argv[:3], ("claude", "--model", "sonnet"))
        self.assertIn("--foo", s.argv)
        self.assertEqual(s.argv[-2:], ("--append-system-prompt", "be good"))
        self.assertEqual((s.cwd, s.name, s.task), (WS.path, "D-1", "do it"))
        for bad in ("-p", "--print", "--dangerously-skip-permissions"):
            self.assertNotIn(bad, s.argv)

    def test_brief_and_empty_persona(self):
        s = ClaudeHarness(TIERS).launch(req(brief=Path("/b.md")), "", "ignored", WS)
        self.assertEqual(s.task, "Read /b.md and do what it says.")
        self.assertNotIn("--append-system-prompt", s.argv)

    def test_bad_tier(self):
        for t in ("swift", "top"):
            with self.assertRaises(PortError):
                ClaudeHarness(TIERS).launch(req(t), "", "x", WS)

    def test_model_override(self):
        h = ClaudeHarness(TIERS)
        r = LaneRequest("demo", "D-1", "builder", "swift", "D-1", model="claude:opus")
        s = h.launch(r, "be good", "do it", WS)
        self.assertEqual(s.argv[:3], ("claude", "--model", "opus"))
        for bad in ("opencode:x", "claude", "claude:"):
            with self.subTest(model=bad), self.assertRaises(PortError):
                h.launch(LaneRequest("demo", "D-1", "builder", "swift", "D-1", model=bad), "", "x", WS)

    def test_resume_none(self):
        self.assertIsNone(ClaudeHarness(TIERS).resume(None))


class Fake:
    def __init__(self, dirty="", behind="0", fetch_rc=0):
        self.dirty, self.behind, self.fetch_rc, self.calls = dirty, behind, fetch_rc, []

    def __call__(self, argv, cwd):
        self.calls.append(list(argv))
        out = {"status": self.dirty, "rev-list": self.behind + "\n"}.get(argv[1], "")
        return subprocess.CompletedProcess(argv, self.fetch_rc if argv[1] == "fetch" else 0, out, "")


class GateTest(unittest.TestCase):
    def test_clean(self):
        g = CleanCheckout("/r", Fake())
        self.assertIsInstance(g, Gate)
        self.assertEqual(g.check(req()).decision, Decision.ALLOW)

    def test_dirty_and_behind(self):
        self.assertEqual(CleanCheckout("/r", Fake(dirty=" M a\n")).check(req()).decision, Decision.DENY)
        self.assertEqual(CleanCheckout("/r", Fake(behind="2")).check(req()).decision, Decision.DENY)

    def test_fetch_failure_tolerated(self):
        self.assertEqual(CleanCheckout("/r", Fake(fetch_rc=1)).check(req()).decision, Decision.ALLOW)

    def test_missing_git(self):
        def boom(argv, cwd):
            raise FileNotFoundError("git")
        self.assertEqual(CleanCheckout("/r", boom).check(req()).decision, Decision.DENY)

    def test_lane_cap(self):
        with tempfile.TemporaryDirectory() as d:
            store = StateStore(d)
            for i, phase in enumerate(["started", "reported", "merged", "requested", "started"]):
                store.write_lane(LaneRecord(req(lane=f"L{i}"), phase=phase))
            self.assertEqual(LaneCap(store, 4).check(req()).decision, Decision.ALLOW)
            v = LaneCap(store, 3).check(req())
            self.assertEqual((v.decision, v.retry_after), (Decision.DEFER, 300))
            self.assertEqual(LaneCap(store).check(LaneRequest("other", "x", "builder", "swift", "o")).decision,
                             Decision.ALLOW)

    def test_reviewer_opens_while_builder_cap_is_full(self):
        with tempfile.TemporaryDirectory() as d:
            store = StateStore(d)
            for i in range(3):
                store.write_lane(LaneRecord(req(lane=f"B{i}"), phase="reported"))
            for role in ("reviewer", "design-reviewer"):
                self.assertEqual(LaneCap(store, 3).check(req(role=role)).decision, Decision.ALLOW)

    def test_reviewer_cap(self):
        with tempfile.TemporaryDirectory() as d:
            store = StateStore(d)
            store.write_lane(LaneRecord(req(lane="R0", role="reviewer"), phase="started"))
            self.assertEqual(LaneCap(store).check(req(role="reviewer")).decision, Decision.ALLOW)
            store.write_lane(LaneRecord(req(lane="R1", role="design-reviewer"), phase="reported"))
            for role in ("reviewer", "design-reviewer"):
                v = LaneCap(store).check(req(role=role))
                self.assertEqual((v.decision, v.retry_after), (Decision.DEFER, 300))
                self.assertEqual(v.reason, "2 review lanes active in demo (reviewers cap 2)")
            self.assertEqual(LaneCap(store, reviewers=3).check(req(role="reviewer")).decision, Decision.ALLOW)

    def test_per_tier_cap_defers_only_the_tier_at_its_cap(self):
        with tempfile.TemporaryDirectory() as d:
            store = StateStore(d)
            store.write_lane(LaneRecord(req(lane="T", tier="top"), phase="reported"))
            store.write_lane(LaneRecord(req(lane="D", tier="deep"), phase="started"))
            store.write_lane(LaneRecord(req(lane="Done", tier="deep"), phase="merged"))
            store.write_lane(LaneRecord(req(lane="C", tier="deep", role="coordinator"), phase="started"))
            gate = LaneCap(store, 9, per_tier={"top": 1, "deep": 2})
            v = gate.check(req(tier="top"))
            self.assertEqual((v.decision, v.retry_after), (Decision.DEFER, 300))
            self.assertEqual(v.reason, "1 top lane active in demo (top cap 1)")
            self.assertEqual(gate.check(req(tier="deep")).decision, Decision.ALLOW)
            self.assertEqual(gate.check(req(tier="standard")).decision, Decision.ALLOW)  # no cap for it
            self.assertEqual(gate.check(LaneRequest("other", "x", "builder", "top", "o")).decision, Decision.ALLOW)

    def test_per_tier_cap_leaves_review_lanes_alone(self):
        with tempfile.TemporaryDirectory() as d:
            store = StateStore(d)
            store.write_lane(LaneRecord(req(lane="B", tier="top"), phase="reported"))
            gate = LaneCap(store, per_tier={"top": 1})
            self.assertEqual(gate.check(req(role="reviewer", tier="top")).decision, Decision.ALLOW)
            store.write_lane(LaneRecord(req(lane="R", tier="deep", role="reviewer"), phase="started"))
            gate = LaneCap(store, per_tier={"deep": 1})
            self.assertEqual(gate.check(req(tier="deep")).decision, Decision.ALLOW)

    def test_per_tier_cap_goes_by_the_model_a_lane_runs(self):
        tiers = {"standard": "claude:sonnet", "deep": "claude:opus", "top": "claude:opus", "swift": "none"}
        with tempfile.TemporaryDirectory() as d:
            store = StateStore(d)
            gate = LaneCap(store, 9, per_tier={"deep": 1}, tiers=tiers)
            # a lane on another tier with the capped tier's model counts, and is capped, as that tier
            store.write_lane(LaneRecord(replace(req(lane="S"), model="claude:opus"), phase="started"))
            v = gate.check(req(tier="deep"))
            self.assertEqual((v.decision, v.reason), (Decision.DEFER, "1 deep lane active in demo (deep cap 1)"))
            self.assertEqual(gate.check(replace(req(), model="claude:opus")).decision, Decision.DEFER)
            self.assertEqual(gate.check(req()).decision, Decision.ALLOW)
            self.assertEqual(gate.check(req(tier="swift")).decision, Decision.ALLOW)
            # a deep lane moved off the capped model still counts by its tier name
            self.assertEqual(gate.check(replace(req(tier="deep"), model="claude:sonnet")).decision, Decision.DEFER)
            self.assertEqual(gate.used("demo", False, "deep"), 1)

    def test_tiers_mapping_to_one_model_share_its_count(self):
        tiers = {"deep": "claude:opus", "top": "claude:opus"}
        with tempfile.TemporaryDirectory() as d:
            store = StateStore(d)
            store.write_lane(LaneRecord(req(lane="T", tier="top"), phase="started"))
            gate = LaneCap(store, 9, per_tier={"deep": 1}, tiers=tiers)
            self.assertEqual(gate.check(req(tier="deep")).decision, Decision.DEFER)
            self.assertEqual(gate.check(req(tier="top")).decision, Decision.DEFER)

    def profile(self, text):
        path = Path(os.environ["BOSUN_MACHINE_TOML"])
        path.write_text(text)
        self.addCleanup(path.unlink, missing_ok=True)

    def store_with(self, *tiers):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        store = StateStore(d.name)
        for i, tier in enumerate(tiers):
            store.write_lane(LaneRecord(req(lane=f"L{i}", tier=tier), phase="started"))
        return store

    def test_the_active_profile_sets_the_cap_at_each_check(self):
        gate = LaneCap(self.store_with("standard"), 3)
        self.assertEqual(gate.check(req()).decision, Decision.ALLOW)
        self.profile("[profiles.gaming]\nlanes_max = 1\n")
        v = gate.check(req())
        self.assertEqual((v.decision, v.retry_after), (Decision.DEFER, 300))
        self.assertEqual(v.reason, "profile gaming: 1 lane at most (1 active in demo)")
        self.assertEqual(gate.check(req(role="reviewer")).decision, Decision.ALLOW)  # `reviewers` is not the profile's
        self.profile("[profiles.day]\nslots = { lanes = 1 }\n")
        self.assertEqual(gate.check(req()).decision, Decision.ALLOW)

    def test_a_profile_caps_the_tiers_it_names_and_leaves_the_others(self):
        gate = LaneCap(self.store_with("deep", "top"), 9, per_tier={"deep": 2, "top": 1})
        self.profile("[profiles.gaming]\nlanes_per_tier = { deep = 1 }\n")
        self.assertEqual(gate.check(req(tier="deep")).reason, "profile gaming: 1 deep lane at most (1 active in demo)")
        self.assertEqual(gate.check(req(tier="top")).reason, "1 top lane active in demo (top cap 1)")
        self.assertEqual(gate.check(req()).decision, Decision.ALLOW)

    def test_a_profile_value_no_tighter_than_the_cap_is_without_effect(self):
        gate = LaneCap(self.store_with("deep"), 1, per_tier={"deep": 1})
        for most in (1, 2):
            self.profile(f"[profiles.night]\nlanes_max = {most}\nlanes_per_tier = {{ deep = {most} }}\n")
            with self.subTest(most):
                self.assertEqual(gate.check(req()).reason, "1 lanes active in demo (cap 1)")
                caps = gate.caps()
                self.assertEqual((caps.max, caps.per_tier, caps.by_profile), (1, {"deep": 1}, frozenset()))

    def test_the_machine_wide_cap_is_the_lower_of_the_profiles_and_max_lanes(self):
        store = self.store_with("deep")
        def check(max_lanes, role="builder"):
            return MachineLaneCap(store, max_lanes, ("demo", "other")).check(LaneRequest("other", "x", role, "deep", "o"))
        self.assertEqual(check(None).decision, Decision.ALLOW)
        self.profile("[profiles.gaming]\nlanes_max_machine = 1\n")
        for max_lanes in (None, 5):
            v = check(max_lanes)
            self.assertEqual((v.decision, v.retry_after), (Decision.DEFER, 300))
            self.assertEqual(v.reason, "profile gaming: 1 lane at most on this machine (1 active across 2 projects)")
        self.assertEqual(check(5, "reviewer").decision, Decision.ALLOW)
        self.profile("[profiles.night]\nlanes_max_machine = 9\n")
        self.assertEqual(check(1).reason, "1 lane active across 2 projects (machine cap 1)")
        self.assertEqual(check(2).decision, Decision.ALLOW)
        self.profile("[profiles.night]\nlanes_max_machine = -1\n")
        with self.assertRaisesRegex(ConfigError, "profiles.night.lanes_max_machine"):
            check(1)

    def test_a_bad_per_tier_cap_is_refused(self):
        for bad in ({"huge": 1}, {"top": -1}, {"top": "1"}, {"top": 1.5}, {"top": True}, 1, ["top"]):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                LaneCap(StateStore("unused"), per_tier=bad)

    def test_machine_wide_cap_counts_across_registered_projects(self):
        def at(project, lane, role="builder"):
            return LaneRequest(project, f"{project}-1", role, "standard", lane)
        with tempfile.TemporaryDirectory() as d:
            store = StateStore(d)
            store.write_lane(LaneRecord(at("alpha", "A"), phase="started"))
            store.write_lane(LaneRecord(at("beta", "R", "reviewer"), phase="reported"))
            store.write_lane(LaneRecord(at("alpha", "C", "coordinator"), phase="started"))
            store.write_lane(LaneRecord(at("alpha", "Done"), phase="merged"))
            store.write_lane(LaneRecord(at("gamma", "G"), phase="started"))  # unregistered
            registered = lambda: ("alpha", "beta")  # noqa: E731
            self.assertEqual(MachineLaneCap(store, 3, registered).check(at("beta", "new")).decision,
                             Decision.ALLOW)
            v = MachineLaneCap(store, 2, registered).check(at("beta", "new"))
            self.assertEqual((v.decision, v.retry_after), (Decision.DEFER, 300))
            self.assertEqual(v.reason, "2 lanes active across 2 projects (machine cap 2)")
            # Review lanes pass the machine cap (the per-project reviewer cap still applies).
            for role in ("reviewer", "design-reviewer"):
                self.assertEqual(MachineLaneCap(store, 2, registered).check(
                    at("beta", "new", role)).decision, Decision.ALLOW)

    def test_machine_cap_never_blocks_review_when_builders_await_review(self):
        def at(project, lane, role="builder"):
            return LaneRequest(project, f"{project}-1", role, "standard", lane)
        with tempfile.TemporaryDirectory() as d:
            store = StateStore(d)
            for i in range(2):
                store.write_lane(LaneRecord(at("alpha", f"B{i}"), phase="reported"))
            gate = MachineLaneCap(store, 2, ("alpha",))
            self.assertEqual(gate.check(at("alpha", "B2")).decision, Decision.DEFER)
            self.assertEqual(gate.check(at("alpha", "R", "reviewer")).decision, Decision.ALLOW)

    def test_review_and_coordinator_lanes_do_not_count_toward_max(self):
        with tempfile.TemporaryDirectory() as d:
            store = StateStore(d)
            for lane, role in [("R", "reviewer"), ("DR", "design-reviewer"), ("C", "coordinator"),
                               ("De", "debugger"), ("S", "scout")]:
                store.write_lane(LaneRecord(req(lane=lane, role=role), phase="started"))
            self.assertEqual(LaneCap(store, 3).check(req()).decision, Decision.ALLOW)
            v = LaneCap(store, 2).check(req())
            self.assertEqual(v.decision, Decision.DEFER)
            self.assertEqual(v.reason, "2 lanes active in demo (cap 2)")


class LedgerTest(unittest.TestCase):
    def test_writes_only_merged_and_closed(self):
        with tempfile.TemporaryDirectory() as d:
            h = Ledger(StateStore(d), "demo")
            self.assertIsInstance(h, Hook)
            h.on_event(Event("lane.started", "A", 1.0))
            h.on_event(Event("lane.merged", "A", 2.0, {"pr": 5}))
            h.on_event(Event("lane.closed", "B", 3.0))
            lines = (Path(d) / "demo" / "ledger.jsonl").read_text().splitlines()
            self.assertEqual([json.loads(x)["kind"] for x in lines], ["lane.merged", "lane.closed"])
            self.assertEqual(json.loads(lines[0])["data"], {"pr": 5})

    def test_adds_what_ran_the_lane_and_its_ratchet_rounds(self):
        with tempfile.TemporaryDirectory() as d:
            store = StateStore(d)
            ran = {"role": "builder", "tier": "deep", "model": "claude:opus", "persona_sha": "ab12"}
            store.append_event(Event("lane.started", "A", 1.0, {"project": "demo", "issue": "D-1", **ran}))
            store.append_event(Event("lane.started", "A", 1.5, {"project": "other", "role": "scout"}))
            for rounds, lane, project in ((1, "A", "demo"), (2, "A", "demo"), (7, "B", "demo"), (9, "A", "other")):
                store.append_event(Event("ratchet.cycle", None, 2.0,
                                         {"project": project, "lane": lane, "round": rounds}))
            Ledger(store).on_event(Event("lane.merged", "A", 3.0, {"project": "demo", "pr": 5}))
            line = json.loads((Path(d) / "demo" / "ledger.jsonl").read_text())
            self.assertEqual(line["data"], {"project": "demo", "pr": 5, **ran, "review_rounds": 2})

    def test_an_unreadable_event_log_still_leaves_a_line(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "events.jsonl").write_text("not json\n")
            Ledger(StateStore(d), "demo").on_event(Event("lane.closed", "A", 1.0, {"outcome": "kept"}))
            line = json.loads((Path(d) / "demo" / "ledger.jsonl").read_text())
            self.assertEqual(line["data"], {"outcome": "kept"})

    def test_never_raises(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "demo").write_text("a file, not a dir")
            Ledger(StateStore(d), "demo").on_event(Event("lane.merged", "A", 1.0))
            Ledger(StateStore(d), "../x").on_event(Event("lane.merged", "A", 1.0))


class RegistryTest(unittest.TestCase):
    def test_registered(self):
        r = Registry()
        register_builtins(r)
        self.assertEqual(r.names("Harness"), ["claude", "claude-team", "opencode"])
        self.assertEqual(r.names("Gate"), ["clean-checkout", "lane-cap"])
        self.assertEqual(r.names("Hook"), ["ledger"])
        r.create("Harness", "claude", tiers=TIERS)


if __name__ == "__main__":
    unittest.main()
