import sys
import tempfile
import textwrap
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.config import ConfigError, RoleKit, accepted_homes, build_registry, load_config, missing_checks  # noqa: E402
from bosun.errors import ApiMismatch  # noqa: E402
from bosun.model import NET_COMMAND_DENIES, ROLES, Policy  # noqa: E402

MACHINE = """
orchestrator = "herdr"
harness = "claude"
gates = ["clean-checkout", "lane-cap"]
wrappers = []
hooks = ["ledger"]
lessons = ""

[gate.lane-cap]
max = 3
required = true
"""


class ConfigCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def load(self, machine=MACHINE, project=None):
        mpath = self.dir / "machine.toml"
        mpath.write_text(textwrap.dedent(machine))
        repo = self.dir / "repo"
        repo.mkdir(exist_ok=True)
        if project is not None:
            (repo / ".bosun").mkdir(exist_ok=True)
            (repo / ".bosun" / "project.toml").write_text(textwrap.dedent(project))
        return load_config(repo=repo if project is not None else None, machine_path=mpath)


class LoadTest(ConfigCase):
    def test_machine_only(self):
        c = self.load()
        self.assertEqual((c.orchestrator, c.harness), ("herdr", "claude"))
        self.assertEqual(c.gates, ("clean-checkout", "lane-cap"))
        self.assertEqual(c.gate_options["lane-cap"], {"max": 3})
        self.assertEqual(c.required_gates, frozenset({"lane-cap"}))
        with self.assertRaises(FrozenInstanceError):
            c.harness = "x"

    def test_missing_machine_file_gives_defaults(self):
        c = load_config(machine_path=self.dir / "nope.toml")
        self.assertEqual((c.gates, c.orchestrator), ((), ""))

    def test_machine_file_without_gates_or_hooks_gets_their_defaults(self):
        defaults = {"gates": ["clean-checkout", "lane-cap"], "hooks": ["ledger"], "harness": "x"}
        mpath = self.dir / "m.toml"

        def load(text):
            mpath.write_text(text)
            return load_config(machine_path=mpath, defaults=defaults)
        c = load('orchestrator = "herdr"\n')
        self.assertEqual((c.gates, c.hooks, c.harness), (("clean-checkout", "lane-cap"), ("ledger",), ""))
        self.assertEqual(c.defaulted, frozenset({"gates", "hooks"}))
        c = load("[gate.lane-cap]\nmax = 5\n")  # an options table alone does not set gates
        self.assertEqual((c.gates, c.gate_options["lane-cap"]), (("clean-checkout", "lane-cap"), {"max": 5}))
        c = load("gates = []\nhooks = []\n")
        self.assertEqual((c.gates, c.hooks, c.defaulted), ((), (), frozenset()))
        c = load('gates = ["a"]\n')
        self.assertEqual((c.gates, c.hooks, c.defaulted), (("a",), ("ledger",), frozenset({"hooks"})))
        c = load_config(machine_path=self.dir / "nope.toml", defaults=defaults)
        self.assertEqual((c.gates, c.harness, c.defaulted), (("clean-checkout", "lane-cap"), "x",
                                                             frozenset({"gates", "hooks"})))

    def test_cross_machine_opt_in_is_off_by_default(self):
        c = self.load()
        self.assertEqual((c.machine, c.accept_lanes_from), ("", ()))
        c = self.load(machine='machine = "box1"\naccept_lanes_from = ["hub", "box2"]')
        self.assertEqual((c.machine, c.accept_lanes_from), ("box1", ("hub", "box2")))
        with self.assertRaisesRegex(ConfigError, "accept_lanes_from must be a list of names"):
            self.load(machine='accept_lanes_from = "hub"')

    def test_away_checks_is_a_project_list_unset_means_checks_and_empty_is_refused(self):
        c = self.load(project='checks = ["a -x"]\n')
        self.assertIsNone(c.away_checks)
        c = self.load(project='checks = ["a -x"]\naway_checks = ["b -y"]\n')
        self.assertEqual((c.checks, c.away_checks), ((("a", "-x"),), (("b", "-y"),)))
        with self.assertRaisesRegex(ConfigError, "away_checks must name at least one"):
            self.load(project="away_checks = []\n")
        with self.assertRaisesRegex(ConfigError, "away_checks must be a list of command lines"):
            self.load(project='away_checks = "b"\n')

    def test_away_ci_is_a_project_key_none_by_default(self):
        self.assertEqual(self.load().away_ci, "none")
        for mode in ("none", "delta", "full"):
            self.assertEqual(self.load(project=f'away_ci = "{mode}"\n').away_ci, mode)
        for bad in ('"all"', "true", '""'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "away_ci must be one of none, delta, full"):
                self.load(project=f"away_ci = {bad}\n")
        with self.assertRaisesRegex(ConfigError, "unknown key 'away_ci'"):
            self.load(machine='away_ci = "full"\n' + MACHINE)

    def test_merge_is_a_project_key_squash_by_default(self):
        self.assertEqual(self.load().merge, "squash")
        for method in ("squash", "merge"):
            self.assertEqual(self.load(project=f'merge = "{method}"\n').merge, method)
        for bad in ('"rebase"', "true", '""'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "merge must be one of squash, merge"):
                self.load(project=f"merge = {bad}\n")
        with self.assertRaisesRegex(ConfigError, "unknown key 'merge'"):
            self.load(machine='merge = "merge"\n' + MACHINE)

    def test_ci_is_a_project_key_true_by_default(self):
        self.assertIs(self.load().ci, True)
        self.assertIs(self.load(project="ci = false\n").ci, False)
        for bad in ('"false"', "0", '""'):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "ci must be true or false"):
                self.load(project=f"ci = {bad}\n")
        with self.assertRaisesRegex(ConfigError, "unknown key 'ci'"):
            self.load(machine="ci = false\n" + MACHINE)

    def test_shared_lessons_is_machine_only(self):
        c = self.load(machine='shared_lessons = "basic-memory:shared"\n' + MACHINE)
        self.assertEqual(c.shared_lessons, "basic-memory:shared")
        self.assertEqual(self.load().shared_lessons, "")
        with self.assertRaisesRegex(ConfigError, "unknown key 'shared_lessons'"):
            self.load(project='shared_lessons = "basic-memory:x"\n')

    def test_shared_lessons_names_are_checked_against_the_registry(self):
        c = self.load(machine='gates = []\nwrappers = []\nhooks = []\nshared_lessons = "basic-memory:shared"\n')
        with self.assertRaisesRegex(ConfigError, "no Lessons named 'basic-memory'"):
            build_registry(c, check=True)

    def test_shared_lessons_must_name_a_store_and_a_target(self):
        for bad in ("basic-memory", ":shared", "basic-memory:", "basic-memory: ", "basic-memory:   ",
                    " :shared", "  :shared"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, 'must be "<store>:<where>"'):
                self.load(machine=f'shared_lessons = "{bad}"\n' + MACHINE)
        self.assertEqual(self.load(machine='shared_lessons = " basic-memory : shared "\n' + MACHINE).shared_lessons,
                         "basic-memory:shared")

    def test_accepted_homes_from_another_machines_config(self):
        self.assertEqual(accepted_homes('machine = "box1"\naccept_lanes_from = ["hub"]', "box1:cfg"), ("hub",))
        self.assertEqual(accepted_homes(MACHINE, "box1:cfg"), ())
        with self.assertRaisesRegex(ConfigError, "box1:cfg: invalid TOML"):
            accepted_homes("accept_lanes_from = [", "box1:cfg")
        with self.assertRaisesRegex(ConfigError, "box1:cfg: unknown key 'accept'"):
            accepted_homes('accept = ["hub"]', "box1:cfg")

    def test_max_lanes_is_machine_only_and_off_by_default(self):
        self.assertIsNone(self.load().max_lanes)
        self.assertEqual(self.load(machine="max_lanes = 40\n" + MACHINE).max_lanes, 40)
        with self.assertRaisesRegex(ConfigError, "unknown key 'max_lanes'"):
            self.load(project='max_lanes = 4\n')
        for bad in ("0", "-1", '"4"', "true", "1.5"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "max_lanes must be a positive integer"):
                self.load(machine=f"max_lanes = {bad}\n" + MACHINE)
        with self.assertRaisesRegex(ConfigError, "max_lanes, projects cannot be set as gate options"):
            self.load(project='[gate.lane-cap]\nmax_lanes = 999\nprojects = []\n')
        with self.assertRaisesRegex(ConfigError, "max_lanes, projects cannot be set as gate options"):
            self.load(machine=MACHINE.replace("[gate.lane-cap]\nmax = 3",
                                               "[gate.lane-cap]\nmax = 3\nmax_lanes = 999\nprojects = []"))

    def test_environment_defaults_to_unset_and_a_project_overrides_it(self):
        self.assertEqual(self.load().environment, "")
        self.assertEqual(self.load(machine='environment = "box"\n' + MACHINE).environment, "box")
        self.assertEqual(self.load(machine='environment = "box"\n' + MACHINE,
                                   project='environment = "other"\n').environment, "other")
        self.assertEqual(self.load(machine='environment = "box"\n' + MACHINE, project='key = "BSN"\n').environment,
                         "box")
        # Another orchestrator does not inherit the machine's: the name means something only to its own.
        got = self.load(machine='environment = "box"\n' + MACHINE, project='orchestrator = "demo"\n')
        self.assertEqual((got.orchestrator, got.environment), ("demo", ""))
        with self.assertRaisesRegex(ConfigError, "environment must be a string"):
            self.load(machine='environment = 1\n')

    def test_unknown_machine_key(self):
        with self.assertRaisesRegex(ConfigError, "unknown key 'colour'"):
            self.load(machine='colour = "red"')

    def test_bad_toml(self):
        with self.assertRaisesRegex(ConfigError, "invalid TOML"):
            self.load(machine="gates = [")

    def test_required_gate_must_be_listed(self):
        with self.assertRaisesRegex(ConfigError, "required but is not in gates"):
            self.load(machine='gates = []\n[gate.x]\nrequired = true')


class ProjectMergeTest(ConfigCase):
    def test_add_and_remove(self):
        c = self.load(project='''
            key = "BSN"
            wrappers = ["+sandbox-srt"]
            hooks = ["-ledger", "+notify"]
            gates = ["-clean-checkout", "+budget"]
        ''')
        self.assertEqual(c.project_key, "BSN")
        self.assertEqual(c.wrappers, ("sandbox-srt",))
        self.assertEqual(c.hooks, ("notify",))
        self.assertEqual(c.gates, ("lane-cap", "budget"))

    def test_project_cannot_remove_required_gate(self):
        with self.assertRaisesRegex(ConfigError, "'lane-cap'.*required"):
            self.load(project='gates = ["-lane-cap"]')

    def test_project_cannot_set_required(self):
        with self.assertRaisesRegex(ConfigError, "only be set in the machine"):
            self.load(project='[gate.budget]\nrequired = true')

    def test_project_gate_options_merge(self):
        c = self.load(project='[gate.lane-cap]\nmax = 1')
        self.assertEqual(c.gate_options["lane-cap"], {"max": 1})
        self.assertIn("lane-cap", c.required_gates)

    def test_project_can_only_tighten_a_required_lane_cap(self):
        machine = MACHINE + "per_tier = { deep = 1 }\n"
        c = self.load(machine, project='[gate.lane-cap]\nmax = 2\nreviewers = 1\nper_tier = { deep = 0, top = 1 }')
        self.assertEqual(c.gate_options["lane-cap"], {"max": 2, "reviewers": 1, "per_tier": {"deep": 0, "top": 1}})
        for opts, name in (("max = 4", "max"), ("reviewers = 3", "reviewers"),  # reviewers unset: its default, 2
                           ('max = "1"', "max"), ("max = 1.5", "max"), ("reviewers = true", "reviewers"),
                           ("per_tier = { deep = 2 }", "per_tier.deep"), ("per_tier = { top = 1 }", "per_tier.deep"),
                           ("per_tier = { top = -1, deep = 1 }", "per_tier.top"), ("per_tier = 1", "per_tier")):
            with self.subTest(opts=opts), self.assertRaisesRegex(
                    ConfigError, f"gate.lane-cap: {name} .*machine config marks the gate required"):
                self.load(machine, project=f"[gate.lane-cap]\n{opts}")

    def test_a_required_lane_cap_needs_whole_numbers_in_the_machine_file(self):
        for opts, name in (('max = "x"', "max"), ("reviewers = 1.5", "reviewers"),
                           ("per_tier = { deep = true }", "per_tier.deep"), ("per_tier = 1", "per_tier")):
            with self.subTest(opts=opts), self.assertRaisesRegex(ConfigError, f"gate.lane-cap: {name} must be"):
                self.load(MACHINE.replace("max = 3\n", "") + opts + "\n")
        self.assertEqual(self.load(MACHINE + "per_tier = { deep = 0 }\n").gate_options["lane-cap"]["per_tier"], {"deep": 0})

    def test_project_may_loosen_a_lane_cap_that_is_not_required(self):
        c = self.load(MACHINE.replace("required = true", ""),
                      project="[gate.lane-cap]\nmax = 9\nreviewers = 9\nper_tier = { top = 3 }")
        self.assertEqual(c.gate_options["lane-cap"], {"max": 9, "reviewers": 9, "per_tier": {"top": 3}})

    def test_unprefixed_entry(self):
        with self.assertRaisesRegex(ConfigError, "must be \\+name or -name"):
            self.load(project='hooks = ["ledger"]')

    def test_remove_unknown_name(self):
        with self.assertRaisesRegex(ConfigError, "'ghost' is not in the machine list"):
            self.load(project='hooks = ["-ghost"]')

    def test_a_project_chooses_its_own_orchestrator_and_workspace(self):
        machine = 'workspace = "git-worktree"\n' + MACHINE
        c = self.load(machine, project='orchestrator = "orca"\n')
        # The machine's workspace goes with the machine's orchestrator: unset, it follows the project's.
        self.assertEqual((c.orchestrator, c.workspace), ("orca", ""))
        c = self.load(machine, project='orchestrator = "orca"\nworkspace = "orca-worktree"\n')
        self.assertEqual((c.orchestrator, c.workspace), ("orca", "orca-worktree"))
        c = self.load(machine, project='orchestrator = "herdr"\n')  # the machine's own: its workspace stays
        self.assertEqual((c.orchestrator, c.workspace), ("herdr", "git-worktree"))
        c = self.load(machine, project='workspace = "other"\n')
        self.assertEqual((c.orchestrator, c.workspace), ("herdr", "other"))
        c = self.load(machine, project='key = "BSN"\n')
        self.assertEqual((c.orchestrator, c.workspace), ("herdr", "git-worktree"))
        with self.assertRaisesRegex(ConfigError, "orchestrator must be a string"):
            self.load(machine, project='orchestrator = 1\n')

    def test_a_project_naming_the_machines_default_orchestrator_keeps_its_workspace(self):
        machine = 'workspace = "custom-ws"\n' + MACHINE.replace('orchestrator = "herdr"\n', "")
        project = 'orchestrator = "herdr"\n'
        mpath, repo = self.dir / "machine.toml", self.dir / "repo"
        self.load(machine, project)
        c = load_config(repo, mpath, default_orchestrator="herdr")  # the machine's PATH default is herdr
        self.assertEqual((c.orchestrator, c.workspace), ("", "custom-ws"))  # "": the machine's, resolved later
        c = load_config(repo, mpath, default_orchestrator="orca")
        self.assertEqual((c.orchestrator, c.workspace), ("herdr", ""))

    def test_unknown_project_key(self):
        with self.assertRaisesRegex(ConfigError, "unknown key 'extensions'"):
            self.load(project='[extensions]\nx = { module = "x" }')

    def test_tiers(self):
        c = self.load(project='tiers = { swift = "none", deep = "claude:opus", team = "claude-team:opus+sonnet" }')
        self.assertEqual(c.tiers, {"swift": "none", "deep": "claude:opus", "team": "claude-team:opus+sonnet"})

    def test_machine_tiers_win_over_the_project(self):
        c = self.load(machine=MACHINE + '\n[tiers]\ndeep = "claude:opus"\nstandard = "claude:sonnet"\n',
                      project='tiers = { deep = "opencode:demo/big", top = "claude:opus" }')
        self.assertEqual(c.tiers, {"deep": "claude:opus", "standard": "claude:sonnet", "top": "claude:opus"})
        self.assertEqual(c.machine_tiers, {"deep": "claude:opus", "standard": "claude:sonnet"})

    def test_machine_tiers_checked(self):
        with self.assertRaisesRegex(ConfigError, "unknown tier 'huge'"):
            self.load(machine=MACHINE + '\n[tiers]\nhuge = "none"\n')

    def test_bad_tier_name_and_value(self):
        with self.assertRaisesRegex(ConfigError, "unknown tier 'huge'"):
            self.load(project='tiers = { huge = "none" }')
        for bad in ("claude", "claude:", ":opus", "None"):
            with self.assertRaisesRegex(ConfigError, "harness:model"):
                self.load(project=f'tiers = {{ deep = "{bad}" }}')

    def test_unknown_names_against_registry(self):
        c = self.load(machine="gates = []", project='wrappers = ["+nope"]')
        build_registry(c)  # no check: fine
        with self.assertRaisesRegex(ConfigError, "no Wrapper named 'nope'"):
            build_registry(c, check=True)


class RolesTest(ConfigCase):
    """[roles.<role>] skills and tools: machine-wide, a project replaces or edits them (bosun-a8k.10)."""

    ROLES = MACHINE + """
    [roles.builder]
    skills = ["tidy", "lint-fix"]
    tools = ["browser"]
    """

    def test_machine_roles(self):
        c = self.load(self.ROLES)
        self.assertEqual(c.roles["builder"], RoleKit(("tidy", "lint-fix"), ("browser",)))
        self.assertNotIn("reviewer", c.roles)
        self.assertEqual(self.load().roles, {})

    def test_a_team_lead_role_table_is_accepted(self):
        c = self.load(self.ROLES, project='[roles.team-lead]\nskills = ["lanes"]\n')
        self.assertEqual(c.roles["team-lead"], RoleKit(("lanes",), ()))

    def test_a_project_list_replaces_the_machines(self):
        c = self.load(self.ROLES, project='[roles.builder]\nskills = ["house-style"]\n')
        self.assertEqual(c.roles["builder"], RoleKit(("house-style",), ("browser",)))

    def test_a_project_edits_with_plus_and_minus(self):
        c = self.load(self.ROLES, project='[roles.builder]\nskills = ["-tidy", "+house-style"]\n'
                                          '[roles.reviewer]\ntools = ["+browser"]\n')
        self.assertEqual(c.roles["builder"].skills, ("lint-fix", "house-style"))
        self.assertEqual(c.roles["reviewer"], RoleKit((), ("browser",)))

    def test_a_project_clears_a_role(self):
        c = self.load(self.ROLES, project='[roles.builder]\nskills = []\ntools = []\n')
        self.assertNotIn("builder", c.roles)

    def test_bad_role_tables(self):
        for text, msg in (('[roles.chef]\nskills = ["x"]', "unknown role 'chef'"),
                          ('[roles.coordinator]\nskills = ["x"]', "coordinator takes only policy"),
                          ('[roles.builder]\nmcp = ["x"]', "unknown key 'mcp'"),
                          ('[roles.builder]\nskills = "x"', "must be a list of names"),
                          ('roles = 1', r"\[roles\] must be a table")):
            with self.subTest(text=text), self.assertRaisesRegex(ConfigError, msg):
                self.load(text + "\n" + MACHINE if text.startswith("roles") else MACHINE + text)
        with self.assertRaisesRegex(ConfigError, "mixes"):
            self.load(self.ROLES, project='[roles.builder]\nskills = ["+a", "b"]\n')
        with self.assertRaisesRegex(ConfigError, "'ghost' is not in the machine list"):
            self.load(self.ROLES, project='[roles.builder]\nskills = ["-ghost"]\n')


EXT = '''
from dataclasses import replace
API = {"Wrapper": 1}
class W:
    def prepare(self, request, workspace): pass
    def wrap(self, spec, request, workspace): return spec
    def teardown(self, lane_id): pass
def register(registry):
    registry.add_wrapper("cfg-ext", W)
'''


class PolicyTest(ConfigCase):
    """Lane policy defaults and [roles.<role>.policy] layering (bosun-ero.58.2)."""

    def test_builtin_defaults_for_every_role_are_frozen(self):
        c = self.load()
        self.assertEqual(set(c.policies), set(ROLES))
        builder = c.policies["builder"]
        self.assertEqual(builder.write, ("{workspace}", "{tmp}"))
        self.assertEqual(builder.web, "*")
        self.assertEqual(builder.web_deny, ())
        self.assertTrue(builder.net_commands)
        for deny in ("gh pr merge *", "git push --force *", "git push -f *", "git push * main",
                     "sudo *", "rm -rf /*", "rm -rf ~*"):
            self.assertIn(deny, builder.bash_deny)
        for path in ("~/.ssh/**", "~/.gnupg/**", "~/.aws/**", "~/.config/gh/**",
                     "~/.claude/.credentials.json", "~/.claude.json", "~/.local/share/opencode/auth.json"):
            self.assertIn(path, builder.read_deny)
        self.assertNotIn("curl *", builder.bash_deny)
        for role in ("frontend-builder", "debugger", "team-lead"):
            self.assertEqual(c.policies[role], builder)
        reviewer = c.policies["reviewer"]
        self.assertEqual(reviewer.write, ("{lane}",))
        self.assertFalse(reviewer.net_commands)
        for deny in (*NET_COMMAND_DENIES, "gh pr merge *", "git commit *", "git push *", "gh pr create *",
                     "gh pr comment *", "gh pr review *", "bd create *", "gh pr view *--comments*"):
            self.assertIn(deny, reviewer.bash_deny)
        self.assertNotIn("gh api *", reviewer.bash_deny)
        design = c.policies["design-reviewer"]
        self.assertEqual(design.write, ("{lane}",))
        self.assertFalse(design.net_commands)
        for deny in ("gh pr merge *", "git commit *", "gh pr create *", "bd create *",
                     "gh pr view *--comments*"):
            self.assertIn(deny, design.bash_deny)
        self.assertNotIn("gh api *", design.bash_deny)
        scout = c.policies["scout"]
        self.assertEqual(scout.write, ("{lane}",))
        self.assertIn("gh pr merge *", scout.bash_deny)
        self.assertIn("bd update *", scout.bash_deny)
        self.assertNotIn("bd update *", reviewer.bash_deny)
        self.assertNotIn("gh pr view *--comments*", scout.bash_deny)
        coordinator = c.policies["coordinator"]
        self.assertEqual(coordinator.write, ("{workspace}/.bosun/**", "{tmp}"))
        self.assertFalse(coordinator.net_commands)
        self.assertIn("git commit *", coordinator.bash_deny)
        self.assertIn("git push *", coordinator.bash_deny)
        self.assertNotIn("gh pr merge *", coordinator.bash_deny)
        self.assertNotIn("bd create *", coordinator.bash_deny)
        with self.assertRaises(FrozenInstanceError):
            builder.write = ()
        self.assertIsInstance(Policy(), Policy)

    def test_policy_switch_is_machine_only_and_off_by_default(self):
        self.assertFalse(self.load().policy)
        self.assertTrue(self.load(machine="policy = true\n" + MACHINE).policy)
        with self.assertRaisesRegex(ConfigError, "unknown key 'policy'"):
            self.load(project='policy = true\n')
        for bad in ("1", '"true"', "[]"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "policy must be true or false"):
                self.load(machine=f"policy = {bad}\n" + MACHINE)

    def test_denies_union_across_layers_and_beat_allows(self):
        c = self.load(MACHINE + '''
            [roles.builder.policy]
            read_deny = ["+~/.kube/**"]
            bash_deny = ["+gh api *"]
        ''', project='''
            [roles.builder.policy]
            bash_allow = ["+gh pr merge *"]
            bash_deny = ["+bb *"]
        ''')
        p = c.policies["builder"]
        # Built-in, machine and project denies all stand, and an allow does not cancel one.
        for deny in ("gh pr merge *", "gh api *", "bb *"):
            self.assertIn(deny, p.bash_deny)
        self.assertIn("gh pr merge *", p.bash_allow)
        self.assertIn("~/.ssh/**", p.read_deny)
        self.assertIn("~/.kube/**", p.read_deny)

    def test_plain_deny_list_unions_and_only_minus_removes(self):
        c = self.load(MACHINE + '''
            [roles.reviewer.policy]
            bash_deny = ["+machine-only *"]
        ''', project='''
            [roles.reviewer.policy]
            bash_deny = []
        ''')
        p = c.policies["reviewer"]
        self.assertIn("gh pr view *--comments*", p.bash_deny)
        self.assertIn("machine-only *", p.bash_deny)
        c = self.load(MACHINE + '''
            [roles.builder.policy]
            bash_deny = ["-sudo *"]
        ''', project='''
            [roles.reviewer.policy]
            bash_deny = ["-gh pr view *--comments*"]
            read_deny = ["-~/.aws/**"]
        ''')
        builder = c.policies["builder"]
        self.assertNotIn("sudo *", builder.bash_deny)
        self.assertIn("gh pr merge *", builder.bash_deny)
        reviewer = c.policies["reviewer"]
        self.assertNotIn("gh pr view *--comments*", reviewer.bash_deny)
        self.assertIn("git commit *", reviewer.bash_deny)
        self.assertNotIn("~/.aws/**", reviewer.read_deny)
        self.assertIn("~/.ssh/**", reviewer.read_deny)
        with self.assertRaisesRegex(ConfigError, "ghost"):
            self.load(MACHINE, project='[roles.builder.policy]\nbash_deny = ["-ghost *"]\n')

    def test_allows_and_write_replace_or_edit_with_plus_minus(self):
        c = self.load(MACHINE + '''
            [roles.builder.policy]
            write = ["{workspace}"]
            bash_allow = ["git status *"]
        ''', project='''
            [roles.builder.policy]
            write = ["+{tmp}"]
            bash_allow = ["+git diff *"]
        ''')
        p = c.policies["builder"]
        self.assertEqual(p.write, ("{workspace}", "{tmp}"))
        self.assertEqual(p.bash_allow, ("git status *", "git diff *"))
        c = self.load(MACHINE + '''
            [roles.builder.policy]
            bash_allow = ["git status *"]
        ''', project='''
            [roles.builder.policy]
            bash_allow = ["git log *"]
        ''')
        self.assertEqual(c.policies["builder"].bash_allow, ("git log *",))

    def test_coordinator_slot_accepts_policy_only(self):
        c = self.load(MACHINE + '''
            [roles.coordinator.policy]
            write = ["{workspace}"]
            bash_deny = ["+git tag *"]
        ''', project='''
            [roles.coordinator.policy]
            bash_deny = ["-git push *"]
        ''')
        p = c.policies["coordinator"]
        self.assertEqual(p.write, ("{workspace}",))
        self.assertIn("git tag *", p.bash_deny)
        self.assertNotIn("git push *", p.bash_deny)
        self.assertIn("git commit *", p.bash_deny)
        self.assertNotIn("coordinator", c.roles)
        self.assertEqual(c.roles, {})
        with self.assertRaisesRegex(ConfigError, "coordinator takes only policy"):
            self.load(MACHINE, project='[roles.coordinator]\ntools = ["browser"]\n')

    def test_web_deny_layers_like_other_denies(self):
        machine = MACHINE + '''
            [roles.builder.policy]
            web_deny = ["example.com"]
        '''
        c = self.load(machine, project='''
            [roles.builder.policy]
            web_deny = ["+*.example.org"]
        ''')
        self.assertEqual(c.policies["builder"].web_deny, ("example.com", "*.example.org"))
        c = self.load(machine, project='''
            [roles.builder.policy]
            web_deny = ["-example.com"]
        ''')
        self.assertEqual(c.policies["builder"].web_deny, ())
        c = self.load(machine, project='''
            [roles.builder.policy]
            web_deny = ["blocked.test"]
        ''')
        self.assertEqual(c.policies["builder"].web_deny, ("example.com", "blocked.test"))
        with self.assertRaisesRegex(ConfigError, "ghost.test"):
            self.load(MACHINE, project='[roles.builder.policy]\nweb_deny = ["-ghost.test"]\n')

    def test_web_deny_entry_the_hook_would_refuse_fails_at_load(self):
        for bad in ("*", "exa mple.com", "example.com:8080", "foo)", "+*"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "web_deny.*not a host name"):
                self.load(MACHINE, project=f'[roles.builder.policy]\nweb_deny = ["{bad}"]\n')
        c = self.load(MACHINE, project='[roles.builder.policy]\nweb_deny = ["https://Example.com/x", "*.example.org"]\n')
        self.assertEqual(c.policies["builder"].web_deny, ("https://Example.com/x", "*.example.org"))

    def test_web_and_net_commands_layer(self):
        c = self.load(MACHINE + '''
            [roles.builder.policy]
            web = ["example.test", "docs.test"]
        ''', project='''
            [roles.builder.policy]
            web = ["+third.test"]
            net_commands = false
        ''')
        p = c.policies["builder"]
        self.assertEqual(p.web, ("example.test", "docs.test", "third.test"))
        self.assertFalse(p.net_commands)
        for deny in NET_COMMAND_DENIES:
            self.assertIn(deny, p.bash_deny)
        c = self.load(MACHINE, project='''
            [roles.reviewer.policy]
            web = "none"
            net_commands = true
        ''')
        reviewer = c.policies["reviewer"]
        self.assertEqual(reviewer.web, "none")
        self.assertTrue(reviewer.net_commands)
        for deny in NET_COMMAND_DENIES:
            self.assertNotIn(deny, reviewer.bash_deny)
        self.assertIn("git commit *", reviewer.bash_deny)
        c = self.load(MACHINE, project='[roles.reviewer.policy]\nbash_deny = ["-curl *"]\n')
        self.assertNotIn("curl *", c.policies["reviewer"].bash_deny)
        self.assertIn("wget *", c.policies["reviewer"].bash_deny)

    def test_bad_policy_tables(self):
        cases = [
            ('[roles.builder]\npolicy = 1\n', "roles.builder.policy must be a table"),
            ('[roles.builder.policy]\nperm = []\n', "unknown key 'perm'"),
            ('[roles.builder.policy]\nwrite = "x"\n', "must be a list of globs"),
            ('[roles.builder.policy]\nweb_deny = "example.com"\n', "must be a list of globs"),
            ('[roles.builder.policy]\nweb = "example.test"\n', r'must be "\*", "none" or a list'),
            ('[roles.builder.policy]\nnet_commands = 1\n', "must be true or false"),
            ('[roles.builder.policy]\nbash_deny = ["+a", "b"]\n', "mixes"),
            ('[roles.builder.policy]\nweb = ["+example.test"]\n', "domain list"),
        ]
        for text, msg in cases:
            with self.subTest(text=text), self.assertRaisesRegex(ConfigError, msg):
                self.load(MACHINE + text)


class MachineRoleEditTest(ConfigCase):
    def test_a_plus_or_minus_entry_in_the_machine_file_is_refused(self):
        for entry in ("-ui-kit", "+house-style"):
            with self.subTest(entry=entry), self.assertRaisesRegex(ConfigError, "only a project"):
                self.load(f'[roles.builder]\nskills = ["{entry}"]\n')


class ExtensionLoadTest(ConfigCase):
    def machine(self, module, name="x"):
        return f'wrappers = []\n[extensions]\n{name} = {{ module = "{module}", path = "{self.dir}" }}'

    def test_loads_configured_extension(self):
        (self.dir / "cfg_ext_ok.py").write_text(EXT)
        c = self.load(machine=self.machine("cfg_ext_ok"), project='wrappers = ["+cfg-ext"]')
        reg = build_registry(c, check=True)
        self.assertEqual(reg.names("Wrapper"), ["cfg-ext"])

    def test_api_mismatch(self):
        (self.dir / "cfg_ext_old.py").write_text('API = {"Wrapper": 99}\ndef register(r): pass\n')
        with self.assertRaises(ApiMismatch):
            build_registry(self.load(machine=self.machine("cfg_ext_old")))

    def test_missing_module(self):
        with self.assertRaisesRegex(ConfigError, "cannot import 'cfg_ext_missing'"):
            build_registry(self.load(machine=self.machine("cfg_ext_missing")))

    def test_extension_needs_module(self):
        with self.assertRaisesRegex(ConfigError, "needs a module"):
            self.load(machine='[extensions]\nx = { path = "/p" }')


class MissingChecksTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name)

    def script(self, name, mode):
        path = self.repo / name
        path.write_text("#!/bin/sh\n")
        path.chmod(mode)
        return name

    def test_a_path_without_the_execute_bit_is_missing(self):
        self.script("check.sh", 0o644)
        self.assertEqual(missing_checks((("./check.sh", "--x"),), self.repo), ["./check.sh --x"])

    def test_an_executable_path_is_found(self):
        self.script("check.sh", 0o755)
        self.assertEqual(missing_checks((("./check.sh",),), self.repo), [])

    def test_a_path_that_does_not_exist_is_missing(self):
        self.assertEqual(missing_checks((("./nope.sh",),), self.repo), ["./nope.sh"])

    def test_a_folder_on_a_path_is_missing(self):
        (self.repo / "tools").mkdir()
        self.assertEqual(missing_checks((("./tools",),), self.repo), ["./tools"])

    def test_a_bare_word_is_looked_up_on_path(self):
        self.assertEqual(missing_checks((("sh",), ("no-such-tool-ub7",)), self.repo), ["no-such-tool-ub7"])


if __name__ == "__main__":
    unittest.main()
