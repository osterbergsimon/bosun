import sys
import tempfile
import textwrap
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.errors import ApiMismatch  # noqa: E402
from bosun.model import LaneRequest, LaunchSpec, Verdict, Decision, Workspace  # noqa: E402
from bosun.ports import Wrapper, Gate  # noqa: E402
from bosun.registry import Registry  # noqa: E402


def request(**kw):
    base = dict(project="demo", issue="bosun-1", role="builder", tier="standard", lane_id="DEMO-1")
    base.update(kw)
    return LaneRequest(**base)


class ModelTest(unittest.TestCase):
    def test_unknown_role_and_tier_are_refused(self):
        with self.assertRaises(ValueError):
            request(role="wizard")
        with self.assertRaises(ValueError):
            request(tier="huge")

    def test_verdicts(self):
        self.assertEqual(Verdict.allow().decision, Decision.ALLOW)
        self.assertEqual(Verdict.defer("busy", 60).retry_after, 60)
        self.assertEqual(Verdict.deny("no").reason, "no")


SANDBOX_EXTENSION = textwrap.dedent('''
    from dataclasses import replace
    API = {"Wrapper": 1}

    class Sandbox:
        def __init__(self, launcher="fake-sandbox"):
            self.launcher = launcher
        def prepare(self, request, workspace):
            pass
        def wrap(self, spec, request, workspace):
            return replace(spec, argv=(self.launcher, "--root", str(workspace.path), "--", *spec.argv))
        def teardown(self, lane_id):
            pass

    def register(registry):
        registry.add_wrapper("fake-sandbox", Sandbox)
''')


class ExtensionTest(unittest.TestCase):
    """A sandbox is a Wrapper: it is loaded from outside the core and changes only the LaunchSpec."""

    def test_sandbox_extension_wraps_the_launch(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "fake_sandbox_ext.py").write_text(SANDBOX_EXTENSION)
            reg = Registry()
            reg.load_extension("fake_sandbox_ext", path=d)
            wrapper = reg.create("Wrapper", "fake-sandbox")
            self.assertIsInstance(wrapper, Wrapper)
            ws = Workspace(path=Path("/w/demo-1"), branch="demo-1", base="main")
            spec = LaunchSpec(argv=("claude",), cwd=ws.path, name="DEMO-1")
            wrapped = wrapper.wrap(spec, request(), ws)
            self.assertEqual(wrapped.argv, ("fake-sandbox", "--root", "/w/demo-1", "--", "claude"))
            self.assertEqual(spec.argv, ("claude",), "the original spec is unchanged")

    def test_api_version_mismatch_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "future_ext.py").write_text('API = {"Wrapper": 99}\ndef register(r): pass\n')
            with self.assertRaises(ApiMismatch):
                Registry().load_extension("future_ext", path=d)

    def test_an_object_missing_port_methods_is_refused(self):
        reg = Registry()
        reg.add_gate("broken", lambda: object())
        with self.assertRaises(TypeError):
            reg.create("Gate", "broken")

    def test_a_gate(self):
        class Cap:
            def check(self, req):
                return Verdict.defer("3 lanes running", 300)
        reg = Registry()
        reg.add_gate("cap", Cap)
        gate = reg.create("Gate", "cap")
        self.assertIsInstance(gate, Gate)
        self.assertEqual(gate.check(request()).decision, Decision.DEFER)


if __name__ == "__main__":
    unittest.main()
