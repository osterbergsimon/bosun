"""The lane policy in the claude harnesses (bosun-ero.58.3): Claude Code permission rules in the one
`--settings` JSON, the domain deny hook for a non-empty `web_deny`, and the write scope hook for a readonly
role (bosun-ero.58.4). claude itself never runs."""

import dataclasses
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))

from bosun.builtin.claude import DOMAIN_HOOK, HOOK_SCRIPT, ClaudeHarness, policy_permissions  # noqa: E402
from bosun.builtin.claude_team import ClaudeTeamHarness  # noqa: E402
from bosun.config import _apply_policy, _builtin_policy_states, _policy_from_state  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import NET_COMMAND_DENIES, LaneRequest, Policy, Workspace  # noqa: E402
from support import settings_of  # noqa: E402

TIERS = {"deep": "claude:opus", "team": "claude-team:opus+sonnet"}
WS = Workspace(Path("/w/orchard"), "b", "main")
TOKENS = {"{workspace}": "/w/orchard", "{lane}": "/w/orchard/.bosun/lanes/abc-1", "{tmp}": "/tmp"}
HOOK_REL = ".bosun/lanes/abc-1/domain_deny_hook.py"


def builtin(role):
    return _policy_from_state(_builtin_policy_states()[role])


def req(policy=Policy(), role="builder", tier="deep"):
    return LaneRequest("orchard", "orchard-abc.1", role, tier, "abc-1", policy=policy)


def launch(policy=Policy(), role="builder", ws=WS, harness=ClaudeHarness, tier="deep"):
    with mock.patch("bosun.builtin.claude.tempfile.gettempdir", return_value="/tmp"):
        return harness(TIERS).launch(req(policy, role, tier), "persona", "task", ws)


class PolicyOffTest(unittest.TestCase):
    def test_the_empty_policy_adds_nothing(self):
        self.assertEqual(policy_permissions(Policy(), TOKENS), {})
        spec = launch()
        self.assertNotIn("permissions", settings_of(spec))
        self.assertNotIn(HOOK_REL, spec.files)
        self.assertNotIn("domain_deny_hook", json.dumps(settings_of(spec)))

    def test_launch_with_policy_off_is_the_launch_without_a_policy_field(self):
        plain = ClaudeHarness(TIERS).launch(LaneRequest("orchard", "orchard-abc.1", "builder", "deep", "abc-1"),
                                            "persona", "task", WS)
        self.assertEqual(launch(), plain)


class PermissionsTest(unittest.TestCase):
    def test_builder_defaults(self):
        p = policy_permissions(builtin("builder"), TOKENS)
        self.assertEqual(p["allow"], ["Edit(//w/orchard/**)", "Edit(//tmp/**)"])
        for rule in ("Read(~/.ssh/**)", "Edit(~/.ssh/**)", "Read(~/.claude.json)", "Bash(gh pr merge *)",
                     "Bash(git push --force *)", "Bash(sudo *)"):
            self.assertIn(rule, p["deny"])
        self.assertNotIn("Bash(curl *)", p["deny"])  # builders keep network commands
        self.assertIs(p["denyInsteadOfPrompting"], True)
        self.assertIs(p["blockWritesOutsideWorkingDirectories"], True)
        self.assertEqual(p["additionalDirectories"], ["/tmp"])
        self.assertNotIn("ask", p)
        self.assertNotIn("defaultMode", p)

    def test_reviewer_writes_only_its_lane_folder_and_denies_network_commands(self):
        p = policy_permissions(builtin("reviewer"), TOKENS)
        self.assertEqual(p["allow"], ["Edit(//w/orchard/.bosun/lanes/abc-1/**)"])
        self.assertNotIn("additionalDirectories", p)
        for command in (*NET_COMMAND_DENIES, "git push *", "gh pr view *--comments*"):
            self.assertIn(f"Bash({command})", p["deny"])

    def test_coordinator_may_merge(self):
        p = policy_permissions(builtin("coordinator"), TOKENS)
        self.assertNotIn("Bash(gh pr merge *)", p["deny"])
        self.assertIn("Bash(git push *)", p["deny"])
        self.assertEqual(p["allow"], ["Edit(//w/orchard/.bosun/**)", "Edit(//tmp/**)"])

    def test_net_command_denies_come_from_config_so_an_explicit_removal_holds(self):
        p = policy_permissions(Policy(net_commands=False, bash_deny=("wget *",)), TOKENS)
        self.assertEqual(p["deny"], ["Bash(wget *)"])  # the harness adds none of its own
        state = _builtin_policy_states()["reviewer"]
        _apply_policy(state, {"bash_deny": ["-curl *"]}, "reviewer", Path("config.toml"))
        deny = policy_permissions(_policy_from_state(state), TOKENS)["deny"]
        self.assertNotIn("Bash(curl *)", deny)
        self.assertIn("Bash(wget *)", deny)

    def test_bash_allow_and_deny(self):
        p = policy_permissions(Policy(bash_allow=("npm test *",), bash_deny=("npm publish *",)), TOKENS)
        self.assertEqual(p["allow"], ["Bash(npm test *)"])
        self.assertEqual(p["deny"], ["Bash(npm publish *)"])
        self.assertNotIn("blockWritesOutsideWorkingDirectories", p)  # no write scope, no write rules

    def test_web(self):
        self.assertEqual(policy_permissions(Policy(web="none"), TOKENS)["deny"], ["WebFetch", "WebSearch"])

    def test_a_web_domain_list_is_refused_since_nothing_would_deny_the_rest(self):
        for web in (("docs.example.com",), ()):
            with self.subTest(web=web), self.assertRaisesRegex(PortError, "not enforced"):
                policy_permissions(Policy(web=web), TOKENS)
        with self.assertRaises(PortError):
            launch(Policy(web=("docs.example.com",)))

    def test_web_deny_covers_a_domain_and_its_subdomains_and_leaves_urls_to_the_hook(self):
        p = policy_permissions(Policy(web_deny=("Example.com", "*.example.org", "example.net/private",
                                                "https://Example.edu/", "example.io/")), TOKENS)
        self.assertEqual(p["deny"], [f"WebFetch(domain:{d})" for host in ("example.com", "example.org",
                                                                          "example.edu", "example.io")
                                     for d in (host, f"*.{host}")])

    def test_a_web_deny_entry_neither_rules_nor_hook_can_read_is_refused(self):
        for bad in ("*", ".", "a.com) ,Bash(*", "example.com:8443", "ftp://example.com", ""):
            with self.subTest(entry=bad), self.assertRaisesRegex(PortError, "web_deny"):
                policy_permissions(Policy(web_deny=("example.org", bad)), TOKENS)
            with self.subTest(entry=bad, launch=True), self.assertRaises(PortError):
                launch(Policy(web_deny=(bad,)))

    def test_paths(self):
        p = policy_permissions(Policy(read_deny=("/srv/secrets/**", "notes/*.key"), write=("{tmp}/x/",)), TOKENS)
        self.assertEqual(p["deny"], ["Read(//srv/secrets/**)", "Edit(//srv/secrets/**)",
                                     "Read(notes/*.key)", "Edit(notes/*.key)"])
        self.assertEqual(p["allow"], ["Edit(//tmp/x/**)"])
        self.assertEqual(p["additionalDirectories"], ["/tmp/x"])


class LaunchTest(unittest.TestCase):
    def test_permissions_ride_in_the_one_settings_json(self):
        spec = launch(builtin("builder"))
        self.assertEqual(list(spec.argv).count("--settings"), 1)
        settings = settings_of(spec)
        self.assertEqual(settings["permissions"], policy_permissions(builtin("builder"), TOKENS))
        self.assertIn("PostToolUse", settings["hooks"])  # the inbox hooks stay

    def test_web_deny_places_the_hook_with_the_list_on_its_argv(self):
        spec = launch(dataclasses.replace(builtin("builder"), web_deny=("example.com", "*.example.org")))
        self.assertEqual(spec.files[HOOK_REL], DOMAIN_HOOK.read_text())
        groups = [g for g in settings_of(spec)["hooks"]["PreToolUse"] if g["matcher"] == "Bash|WebFetch"]
        self.assertEqual(len(groups), 1)
        self.assertEqual(shlex.split(groups[0]["hooks"][0]["command"]),
                         ["python3", f"/w/orchard/{HOOK_REL}", "example.com", "*.example.org"])

    def test_the_placed_hook_is_denied_to_the_file_tools_though_its_folder_is_allowed(self):
        policy = dataclasses.replace(builtin("reviewer"), web_deny=("example.com",))
        permissions = settings_of(launch(policy, "reviewer"))["permissions"]
        self.assertIn("Edit(//w/orchard/.bosun/lanes/abc-1/**)", permissions["allow"])
        self.assertIn(f"Edit(//w/orchard/{HOOK_REL})", permissions["deny"])
        url_only = settings_of(launch(Policy(web_deny=("example.net/private",))))["permissions"]
        self.assertEqual(url_only["deny"], [f"Edit(//w/orchard/{HOOK_REL})"])
        own_copy = settings_of(launch(policy, "coordinator"))["permissions"]  # bosun's copy, not the lane's
        self.assertFalse([rule for rule in own_copy["deny"] if DOMAIN_HOOK.name in rule])

    def test_no_files_placed_runs_bosuns_own_copy_or_refuses_on_another_machine(self):
        policy = Policy(web_deny=("example.com",))
        for role, ws in (("builder", dataclasses.replace(WS, mode="none")), ("coordinator", WS)):
            spec = launch(policy, role, ws)
            self.assertNotIn(HOOK_REL, spec.files)
            self.assertIn(str(DOMAIN_HOOK), json.dumps(settings_of(spec)["hooks"]))
        with self.assertRaises(PortError):
            launch(policy, ws=dataclasses.replace(WS, mode="none", machine="box"))

    def test_tmp_on_another_machine(self):
        spec = launch(Policy(write=("{tmp}",)), ws=dataclasses.replace(WS, machine="box"))
        self.assertEqual(settings_of(spec)["permissions"]["allow"], ["Edit(//tmp/**)"])

    def test_team_lane_keeps_its_guard_and_teammate_settings_and_sets_no_mode(self):
        policy = dataclasses.replace(builtin("team-lead"), web_deny=("example.com",))
        spec = launch(policy, "team-lead", harness=ClaudeTeamHarness, tier="team")
        settings = settings_of(spec)
        self.assertEqual(settings["teammateMode"], "in-process")
        commands = json.dumps(settings["hooks"]["PreToolUse"])
        self.assertIn("claude_team_guard.py", commands)
        self.assertIn("domain_deny_hook.py", commands)
        self.assertIn("Bash(gh pr merge *)", settings["permissions"]["deny"])
        self.assertNotIn("defaultMode", settings["permissions"])
        self.assertNotIn("--permission-mode", spec.argv)


SCOPE_REL = ".bosun/lanes/abc-1/claude_inbox_hook.py"


def scope_groups(spec):
    return [g for g in settings_of(spec).get("hooks", {}).get("PreToolUse", [])
            if g["matcher"] == "Edit|Write|NotebookEdit"]


class WriteScopeHookTest(unittest.TestCase):
    """`claude_inbox_hook.py scope <lane> <glob>...` run as Claude Code runs it: hook JSON on stdin."""

    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.root)], check=True))
        self.lane = self.root / ".bosun" / "lanes" / "abc-1"
        self.lane.mkdir(parents=True)

    def run_hook(self, tool, path, *globs, key="file_path", cwd=None):
        data = {"tool_name": tool, "tool_input": {key: path}, "cwd": str(cwd or self.root)}
        done = subprocess.run(["python3", str(HOOK_SCRIPT), "scope", str(self.lane), *(globs or [str(self.lane)])],
                              input=json.dumps(data), capture_output=True, text=True, check=True)
        return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout else None

    def log(self):
        path = self.lane / "denied.log"
        return path.read_text().splitlines() if path.exists() else []

    def test_an_edit_in_src_is_denied_with_a_reason_and_logged(self):
        out = self.run_hook("Edit", str(self.root / "src" / "app.py"))
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn(f"{self.root}/src/app.py is outside this lane's write scope", out["permissionDecisionReason"])
        self.assertEqual(len(self.log()), 1)
        self.assertTrue(self.log()[0].endswith(f" Edit {self.root}/src/app.py"))

    def test_a_write_in_the_lane_folder_is_allowed(self):
        self.assertIsNone(self.run_hook("Write", str(self.lane / "report.md")))
        self.assertIsNone(self.run_hook("Edit", ".bosun/lanes/abc-1/notes.md"))  # relative to the cwd
        self.assertEqual(self.log(), [])

    def test_paths_that_leave_the_scope_are_denied(self):
        for path in (str(self.lane / ".." / "abc-2" / "x.md"), str(self.root / ".bosun" / "lanes" / "abc-10"),
                     "src/app.py"):
            self.assertEqual(self.run_hook("Write", path)["permissionDecision"], "deny", path)
        (self.lane / "out").symlink_to(self.root)
        self.assertEqual(self.run_hook("Write", str(self.lane / "out" / "x.py"))["permissionDecision"], "deny")
        self.assertEqual(self.run_hook("NotebookEdit", str(self.root / "n.ipynb"), key="notebook_path")
                         ["permissionDecision"], "deny")
        self.assertEqual(len(self.log()), 5)

    def test_globs_and_several_roots(self):
        globs = (str(self.lane), f"{self.root}/docs/**", str(self.root / "tmp"))
        for path in ("docs/a/b.md", str(self.root / "tmp" / "x")):
            self.assertIsNone(self.run_hook("Write", path, *globs), path)
        self.assertEqual(self.run_hook("Write", "README.md", *globs)["permissionDecision"], "deny")

    def test_bad_input_is_allowed(self):
        for raw in ("", "not json", json.dumps({"tool_name": "Edit", "tool_input": {}}), "[]"):
            done = subprocess.run(["python3", str(HOOK_SCRIPT), "scope", str(self.lane), str(self.lane)],
                                  input=raw, capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stdout), (0, ""), raw)


class WriteScopeLaunchTest(unittest.TestCase):
    def test_a_readonly_role_gets_the_hook_with_its_scope_on_argv(self):
        for role in ("reviewer", "design-reviewer", "scout"):
            spec = launch(builtin(role), role)
            groups = scope_groups(spec)
            self.assertEqual(len(groups), 1, role)
            self.assertEqual(shlex.split(groups[0]["hooks"][0]["command"]),
                             ["python3", f"/w/orchard/{SCOPE_REL}", "scope", TOKENS["{lane}"], TOKENS["{lane}"]])
            self.assertEqual(spec.files[SCOPE_REL], HOOK_SCRIPT.read_text())
            self.assertIn(f"Edit(//w/orchard/{SCOPE_REL})", settings_of(spec)["permissions"]["deny"])

    def test_a_scope_covering_the_workspace_adds_no_hook(self):
        for policy, role in ((builtin("builder"), "builder"), (builtin("team-lead"), "team-lead"),
                             (Policy(write=("{workspace}/**",)), "reviewer"), (Policy(write=("/w",)), "scout"),
                             (Policy(bash_deny=("sudo *",)), "reviewer"), (builtin("coordinator"), "coordinator")):
            spec = launch(policy, role)
            self.assertEqual(scope_groups(spec), [], role)
            self.assertNotIn(SCOPE_REL, json.dumps(settings_of(spec).get("permissions", {})), role)
        self.assertEqual(scope_groups(launch()), [])

    def test_a_scout_in_the_main_checkout_runs_bosuns_own_copy_or_is_refused_on_another_machine(self):
        spec = launch(builtin("scout"), "scout", dataclasses.replace(WS, mode="none"))
        self.assertNotIn(SCOPE_REL, spec.files)
        self.assertEqual(shlex.split(scope_groups(spec)[0]["hooks"][0]["command"])[1], str(HOOK_SCRIPT))
        with self.assertRaises(PortError):
            launch(builtin("scout"), "scout", dataclasses.replace(WS, mode="none", machine="box"))

    def test_a_team_lane_with_a_narrow_scope_keeps_its_guard(self):
        spec = launch(Policy(write=("{lane}",)), "team-lead", harness=ClaudeTeamHarness, tier="team")
        commands = json.dumps(settings_of(spec)["hooks"]["PreToolUse"])
        self.assertIn("claude_team_guard.py", commands)
        self.assertEqual(len(scope_groups(spec)), 1)


class UnattendedTest(unittest.TestCase):
    """bosun-7qc.58: the ratchet's agents refuse instead of stopping at a permission prompt, policy on or off."""

    def unattended(self, policy=Policy(), role="builder", harness=ClaudeHarness, tier="deep"):
        with mock.patch("bosun.builtin.claude.tempfile.gettempdir", return_value="/tmp"):
            return harness(TIERS).unattended().launch(req(policy, role, tier), "persona", "task", WS)

    def test_policy_off_carries_only_deny_instead_of_prompting(self):
        for role in ("builder", "coordinator"):
            self.assertEqual(settings_of(self.unattended(role=role))["permissions"],
                             {"denyInsteadOfPrompting": True}, role)

    def test_with_policy_on_the_rules_stay_as_they_were(self):
        policy = builtin("builder")
        self.assertEqual(settings_of(self.unattended(policy))["permissions"],
                         settings_of(launch(policy))["permissions"])

    def test_the_harness_it_came_from_is_unchanged(self):
        harness = ClaudeHarness(TIERS)
        harness.unattended()
        self.assertEqual(harness.launch(req(), "persona", "task", WS), launch())
        self.assertNotIn("permissions", settings_of(launch()))

    def test_a_team_lane_keeps_its_harness_and_guard(self):
        harness = ClaudeTeamHarness(TIERS)
        self.assertIsInstance(harness.unattended(), ClaudeTeamHarness)
        spec = self.unattended(role="team-lead", harness=ClaudeTeamHarness, tier="team")
        self.assertTrue(settings_of(spec)["permissions"]["denyInsteadOfPrompting"])
        self.assertIn("claude_team_guard.py", json.dumps(settings_of(spec)["hooks"]["PreToolUse"]))


if __name__ == "__main__":
    unittest.main()
