"""The claude-team harness (bosun-qcf.4): launches as claude does, plus agent teams on, in-process teammates,
the teammates' model and the teammate guard hook (bosun-qcf.5), in the one `--settings` JSON. claude itself
never runs."""

import json
import os
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))
sys.path.insert(0, str(TESTS))

from bosun.builtin import register_builtins  # noqa: E402
from bosun.builtin.claude import HOOK_SCRIPT, ClaudeHarness, inbox_settings, merge_hooks, pretool_hooks  # noqa: E402
from bosun.builtin.claude_team import GUARD_SCRIPT, ClaudeTeamHarness  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import LaneRequest, Workspace  # noqa: E402
from bosun.pipeline import Ports, inbox_dir, open_lane  # noqa: E402
from bosun.ports import Harness  # noqa: E402
from bosun.registry import Registry  # noqa: E402
from bosun.state import StateStore  # noqa: E402
from test_pipeline import Log, LoggedOrchestrator, Tracker, Workspaces  # noqa: E402

TIERS = {"standard": "claude:sonnet", "deep": "claude:opus", "team": "claude-team:opus+sonnet"}
WS = Workspace(Path("/w/abc-1"), "b", "main")
GUARD_REL = ".bosun/lanes/abc-1/claude_team_guard.py"


def setUpModule():  # never the owner's own Claude Code settings (an enabled plugin changes the prompt)
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    patcher = unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home.name})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def guard_hooks(script):  # the teammate guard before every tool call
    return pretool_hooks("*", script)


def req(tier="team", role="team-lead", lane="abc-1", model=None):
    return LaneRequest("orchard", "orchard-abc.1", role, tier, lane, model=model)


def settings_of(spec):
    argv = list(spec.argv)
    return json.loads(argv[argv.index("--settings") + 1])


class ClaudeTeamTest(unittest.TestCase):
    def test_registered_and_a_harness(self):
        r = Registry()
        register_builtins(r)
        h = r.create("Harness", "claude-team", tiers=TIERS)
        self.assertIsInstance(h, ClaudeTeamHarness)
        self.assertIsInstance(h, Harness)

    def test_tiers_are_its_own_only(self):
        self.assertEqual(ClaudeTeamHarness(TIERS).tiers(), {"team": "opus+sonnet"})
        self.assertEqual(ClaudeHarness(TIERS).tiers(), {"standard": "sonnet", "deep": "opus"})

    def test_default_tiers_leave_team_off(self):
        tiers = ClaudeTeamHarness().default_tiers()
        self.assertEqual(tiers["team"], "none")
        self.assertEqual({k: v for k, v in tiers.items() if k != "team"}, ClaudeHarness().default_tiers())

    def test_launch_settings_hold_teams_in_process_model_inbox_and_guard_hooks(self):
        h = ClaudeTeamHarness(TIERS, ["--foo"])
        spec = h.launch(req(), "lead well", "do it", WS)
        self.assertEqual(spec.argv[:3], ("claude", "--model", "opus"))
        self.assertIn("--foo", spec.argv)
        self.assertEqual(spec.argv.count("--settings"), 1)
        self.assertEqual(spec.argv[-2:], ("--append-system-prompt", "lead well"))
        for bad in ("-p", "--print", "--dangerously-skip-permissions", "--teammate-mode"):
            self.assertNotIn(bad, spec.argv)
        self.assertNotIn("\n", " ".join(spec.argv))
        rel = ".bosun/lanes/abc-1/claude_inbox_hook.py"
        self.assertEqual(dict(spec.files), {rel: HOOK_SCRIPT.read_text(), GUARD_REL: GUARD_SCRIPT.read_text()})
        expected_hooks = merge_hooks(inbox_settings(WS.path / rel, inbox_dir(WS.path, "abc-1"))["hooks"],
                                     guard_hooks(WS.path / GUARD_REL))
        self.assertEqual(len(expected_hooks["PreToolUse"]), 2)  # the inbox's mark, then the guard
        self.assertEqual(settings_of(spec), {
            "env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1", "CLAUDE_CODE_SUBAGENT_MODEL": "sonnet"},
            "teammateMode": "in-process",
            "hooks": expected_hooks,
        })

    def test_the_same_launch_as_claude_but_for_the_settings_and_the_guard(self):
        team = ClaudeTeamHarness(TIERS).launch(req(model="claude-team:opus+sonnet"), "p", "t", WS)
        plain = ClaudeHarness(TIERS).launch(req(model="claude:opus"), "p", "t", WS)
        def without_settings(argv):
            i = argv.index("--settings")
            return argv[:i] + argv[i + 2:]
        self.assertEqual(without_settings(team.argv), without_settings(plain.argv))
        self.assertEqual((team.cwd, team.name, team.task), (plain.cwd, plain.name, plain.task))
        self.assertEqual(dict(team.files), {**plain.files, GUARD_REL: GUARD_SCRIPT.read_text()})
        self.assertEqual(settings_of(team)["hooks"],
                         merge_hooks(settings_of(plain)["hooks"], guard_hooks(WS.path / GUARD_REL)))
        self.assertNotIn(GUARD_SCRIPT.name, " ".join(plain.argv))  # claude lanes get no guard
        self.assertNotIn(GUARD_REL, plain.files)
        self.assertNotIn("env", settings_of(plain))  # claude stays unchanged: never a team
        self.assertNotIn("teammateMode", settings_of(plain))

    def test_no_inbox_still_turns_teams_on_and_guards_from_bosuns_own_copy(self):
        spec = ClaudeTeamHarness(TIERS).launch(req(), "", "x", Workspace(Path("/r"), "", "main", mode="none"))
        self.assertEqual(dict(spec.files), {})  # nothing is placed in the main checkout
        settings = settings_of(spec)
        self.assertEqual(settings["hooks"], guard_hooks(GUARD_SCRIPT))
        self.assertEqual(settings["teammateMode"], "in-process")
        self.assertEqual(settings["env"]["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"], "1")

    def test_a_coordinator_in_a_branch_workspace_runs_bosuns_own_guard_and_places_nothing(self):
        # bosun-ero.58.12 m1: a coordinator start places no spec.files, so its guard runs from bosun's copy
        spec = ClaudeTeamHarness(TIERS).launch(req(role="coordinator"), "", "x", WS)
        self.assertEqual(dict(spec.files), {})
        self.assertEqual(settings_of(spec)["hooks"], guard_hooks(GUARD_SCRIPT))

    def test_a_remote_lane_without_a_worktree_is_refused_rather_than_unguarded(self):
        ws = Workspace(Path("/r"), "", "main", mode="none", machine="box")
        with self.assertRaises(PortError):
            ClaudeTeamHarness(TIERS).launch(req(), "", "x", ws)
        remote = ClaudeTeamHarness(TIERS).launch(req(), "", "x", Workspace(Path("/w/abc-1"), "b", "main",
                                                                           machine="box"))
        self.assertIn(GUARD_REL, remote.files)

    def test_requires_python3_for_the_guard(self):
        self.assertEqual(ClaudeTeamHarness().requires(), ["claude", "python3"])
        self.assertEqual(ClaudeHarness().requires(), ["claude"])

    def test_a_lead_alone_leaves_the_teammates_model_unset(self):
        spec = ClaudeTeamHarness(TIERS).launch(req(model="claude-team:opus"), "", "x", WS)
        self.assertEqual(spec.argv[:3], ("claude", "--model", "opus"))
        self.assertEqual(settings_of(spec)["env"], {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"})

    def test_a_model_not_claude_team_is_refused(self):
        h = ClaudeTeamHarness(TIERS)
        for bad in ("claude:opus", "opencode:x", "claude-team", "claude-team:", "claude-team:opus+",
                    "claude-team:+sonnet", "claude-team:opus+sonnet+haiku"):
            with self.subTest(model=bad), self.assertRaises(PortError):
                h.launch(req(model=bad), "", "x", WS)
        for tier in ("standard", "deep", "top"):  # tiers mapped to another harness, or not at all
            with self.subTest(tier=tier), self.assertRaises(PortError):
                h.launch(req(tier=tier), "", "x", WS)
        with self.assertRaises(PortError):  # and claude refuses a claude-team model
            ClaudeHarness(TIERS).launch(req(model="claude-team:opus+sonnet"), "", "x", WS)


class TeamOpenTest(unittest.TestCase):
    def test_open_on_the_headless_orchestrator(self):
        tmp = Path(tempfile.mkdtemp(prefix="bosun-claude-team-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        log, state = Log(), StateStore(tmp / "state")
        orch = LoggedOrchestrator(log)
        ports = Ports(tracker=Tracker(log), workspace=Workspaces(log, path=tmp / "ws"),
                      harness=ClaudeTeamHarness(TIERS), orchestrator=orch)
        result = open_lane(req(), ports, state, lambda role: "persona")
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(state.read_lane("orchard", "abc-1").delivery, "inbox")
        (spec,) = orch._specs.values()
        self.assertEqual(spec.argv[:3], ("claude", "--model", "opus"))
        settings = settings_of(spec)
        self.assertEqual(settings["teammateMode"], "in-process")
        self.assertEqual(settings["env"]["CLAUDE_CODE_SUBAGENT_MODEL"], "sonnet")
        self.assertIn("Stop", settings["hooks"])
        self.assertTrue((tmp / "ws" / ".bosun" / "lanes" / "abc-1" / "claude_inbox_hook.py").is_file())
        guard = tmp / "ws" / ".bosun" / "lanes" / "abc-1" / "claude_team_guard.py"
        self.assertEqual(guard.read_text(), GUARD_SCRIPT.read_text())
        self.assertIn(str(guard), json.dumps(settings["hooks"]["PreToolUse"]))


if __name__ == "__main__":
    unittest.main()
