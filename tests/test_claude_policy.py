"""The lane policy in the claude harnesses (bosun-ero.58.3): Claude Code permission rules in the one
`--settings` JSON, and the domain deny hook for a non-empty `web_deny`. claude itself never runs."""

import dataclasses
import json
import shlex
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))

from bosun.builtin.claude import DOMAIN_HOOK, ClaudeHarness, policy_permissions  # noqa: E402
from bosun.builtin.claude_team import ClaudeTeamHarness  # noqa: E402
from bosun.config import _apply_policy, _builtin_policy_states, _policy_from_state  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import NET_COMMAND_DENIES, LaneRequest, Policy, Workspace  # noqa: E402

TIERS = {"deep": "claude:opus", "team": "claude-team:opus+sonnet"}
WS = Workspace(Path("/w/orchard"), "b", "main")
TOKENS = {"{workspace}": "/w/orchard", "{lane}": "/w/orchard/.bosun/lanes/abc-1", "{tmp}": "/tmp"}
HOOK_REL = ".bosun/lanes/abc-1/domain_deny_hook.py"


def builtin(role):
    return _policy_from_state(_builtin_policy_states()[role])


def req(policy=Policy(), role="builder", tier="deep"):
    return LaneRequest("orchard", "orchard-abc.1", role, tier, "abc-1", policy=policy)


def settings_of(spec):
    argv = list(spec.argv)
    return json.loads(argv[argv.index("--settings") + 1])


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


if __name__ == "__main__":
    unittest.main()
