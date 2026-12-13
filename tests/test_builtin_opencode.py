import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.builtin import register_builtins  # noqa: E402
from bosun.builtin.opencode import OpencodeHarness  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import LaneRequest, Workspace  # noqa: E402
from bosun.pipeline import _place_files, delivery_of  # noqa: E402
from bosun.ports import Harness  # noqa: E402
from bosun.registry import Registry  # noqa: E402

TIERS = {"swift": "none", "standard": "claude:sonnet", "deep": "opencode:demo/big", "top": "opencode:big"}
WS = Workspace(Path("/w/D-1"), "b", "main")


def req(tier="deep", brief=None, role="builder"):
    return LaneRequest("demo", "D-1", role, tier, "D-1", brief)


def session_of(spec):
    return spec.argv[spec.argv.index("--session") + 1]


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
        self.assertEqual(s.argv[:5], ("opencode", "mini", "--standalone", "--model", "demo/big"))
        self.assertEqual(s.argv[5:], ("--session", session_of(s)))
        self.assertEqual((s.task, s.cwd, s.name), ("do it", WS.path, "D-1"))

    def test_persona_leads_the_first_message(self):
        s = OpencodeHarness(TIERS).launch(req(brief="/b.md"), "be good\n", "do it", WS)
        self.assertEqual(s.task, "be good\n\nRead /b.md and do what it says.")
        self.assertNotIn("be good\n", s.argv)

    def test_a_tier_without_a_provider_and_model_is_refused(self):
        for tier in ("top", "standard", "swift"):
            with self.subTest(tier=tier), self.assertRaisesRegex(PortError, f"opencode: tier '{tier}'"):
                OpencodeHarness(TIERS).launch(req(tier), "", "do it", WS)


class OpencodeInboxTest(unittest.TestCase):
    PLUGIN = ".opencode/plugins/bosun-inbox-D-1.js"

    def test_a_lane_in_a_worktree_reads_its_inbox(self):
        h = OpencodeHarness(TIERS)
        for ws in (WS, Workspace(Path("/w/D-1"), "", "main", mode="commit", commit="0" * 40)):
            with self.subTest(mode=ws.mode):
                self.assertEqual(delivery_of(h, req(), ws), "inbox")
                spec = h.launch(req(), "", "do it", ws)
                self.assertEqual(list(spec.files), [self.PLUGIN])
                self.assertIn(session_of(spec), spec.files[self.PLUGIN])
                self.assertFalse(spec.env)  # a herdr persona template refuses env

    def test_each_launch_has_its_own_session(self):
        h = OpencodeHarness(TIERS)
        first, second = (session_of(h.launch(req(), "", "do it", WS)) for _ in range(2))
        self.assertTrue(first.startswith("ses_"))
        self.assertNotEqual(first, second)

    def test_where_no_file_is_placed_there_is_no_inbox(self):
        h = OpencodeHarness(TIERS)
        cases = {"no worktree": (req(), Workspace(Path("/r"), "", "main", mode="none")),
                 "coordinator": (req(role="coordinator"), Workspace(Path("/r"), "main", "main"))}
        for what, (request, ws) in cases.items():
            with self.subTest(what):
                self.assertEqual(delivery_of(h, request, ws), "terminal")
                spec = h.launch(request, "", "do it", ws)
                self.assertEqual((dict(spec.files), "--session" in spec.argv), ({}, False))

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_placed_plugin_claims_and_hands_over(self):
        tmp = Path(tempfile.mkdtemp(prefix="bosun-oc-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        spec = OpencodeHarness(TIERS).launch(req(), "", "do it", Workspace(tmp, "b", "main"))
        self.assertIn('"every": 1000', spec.files[self.PLUGIN])
        (tmp / "package.json").write_text('{"type": "module"}')
        _place_files({k: v.replace('"every": 1000', '"every": 10') for k, v in spec.files.items()}, tmp)
        done = subprocess.run(
            ["node", "--test", str(Path(__file__).resolve().parent / "opencode_inbox.mjs")],
            env={**os.environ, "PLUGIN": str(tmp / self.PLUGIN), "SESSION": session_of(spec)},
            capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
