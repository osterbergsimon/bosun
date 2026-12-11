import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.builtin import register_builtins  # noqa: E402
from bosun.builtin.opencode import OpencodeHarness  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import LaneRequest, Workspace  # noqa: E402
from bosun.ports import Harness  # noqa: E402
from bosun.registry import Registry  # noqa: E402

TIERS = {"swift": "none", "standard": "claude:sonnet", "deep": "opencode:demo/big", "top": "opencode:big"}
WS = Workspace(Path("/w/D-1"), "b", "main")


def req(tier="deep", brief=None):
    return LaneRequest("demo", "D-1", "builder", tier, "D-1", brief)


class OpencodeTest(unittest.TestCase):
    def test_registered_with_its_own_tiers_only(self):
        reg = Registry()
        register_builtins(reg)
        self.assertIs(reg.factory("Harness", "opencode"), OpencodeHarness)
        h = OpencodeHarness(TIERS)
        self.assertIsInstance(h, Harness)
        self.assertEqual(h.tiers(), {"deep": "demo/big", "top": "big"})
        self.assertEqual(h.requires(), ["opencode"])
        self.assertFalse(hasattr(h, "default_tiers"))  # no default model

    def test_launch(self):
        s = OpencodeHarness(TIERS).launch(req(), "", "do it", WS)
        self.assertEqual(s.argv, ("opencode", "mini", "--standalone", "--model", "demo/big"))
        self.assertEqual((s.task, s.cwd, s.name), ("do it", WS.path, "D-1"))

    def test_persona_leads_the_first_message(self):
        s = OpencodeHarness(TIERS).launch(req(brief="/b.md"), "be good\n", "do it", WS)
        self.assertEqual(s.task, "be good\n\nRead /b.md and do what it says.")
        self.assertNotIn("be good\n", s.argv)

    def test_a_tier_without_a_provider_and_model_is_refused(self):
        for tier in ("top", "standard", "swift"):
            with self.subTest(tier=tier), self.assertRaisesRegex(PortError, f"opencode: tier '{tier}'"):
                OpencodeHarness(TIERS).launch(req(tier), "", "do it", WS)


if __name__ == "__main__":
    unittest.main()
