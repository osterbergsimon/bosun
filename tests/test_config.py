import sys
import tempfile
import textwrap
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.config import ConfigError, accepted_homes, build_registry, load_config  # noqa: E402
from bosun.errors import ApiMismatch  # noqa: E402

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

    def test_cross_machine_opt_in_is_off_by_default(self):
        c = self.load()
        self.assertEqual((c.machine, c.accept_lanes_from), ("", ()))
        c = self.load(machine='machine = "box1"\naccept_lanes_from = ["hub", "box2"]')
        self.assertEqual((c.machine, c.accept_lanes_from), ("box1", ("hub", "box2")))
        with self.assertRaisesRegex(ConfigError, "accept_lanes_from must be a list of names"):
            self.load(machine='accept_lanes_from = "hub"')

    def test_accepted_homes_from_another_machines_config(self):
        self.assertEqual(accepted_homes('machine = "box1"\naccept_lanes_from = ["hub"]', "box1:cfg"), ("hub",))
        self.assertEqual(accepted_homes(MACHINE, "box1:cfg"), ())
        with self.assertRaisesRegex(ConfigError, "box1:cfg: invalid TOML"):
            accepted_homes("accept_lanes_from = [", "box1:cfg")
        with self.assertRaisesRegex(ConfigError, "box1:cfg: unknown key 'accept'"):
            accepted_homes('accept = ["hub"]', "box1:cfg")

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

    def test_unprefixed_entry(self):
        with self.assertRaisesRegex(ConfigError, "must be \\+name or -name"):
            self.load(project='hooks = ["ledger"]')

    def test_remove_unknown_name(self):
        with self.assertRaisesRegex(ConfigError, "'ghost' is not in the machine list"):
            self.load(project='hooks = ["-ghost"]')

    def test_unknown_project_key(self):
        with self.assertRaisesRegex(ConfigError, "unknown key 'extensions'"):
            self.load(project='[extensions]\nx = { module = "x" }')

    def test_tiers(self):
        c = self.load(project='tiers = { swift = "none", deep = "claude:opus" }')
        self.assertEqual(c.tiers, {"swift": "none", "deep": "claude:opus"})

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


if __name__ == "__main__":
    unittest.main()
