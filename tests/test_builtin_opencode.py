import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.builtin import register_builtins  # noqa: E402
from bosun.builtin.git_worktree import GitWorktreeProvider  # noqa: E402
from bosun.builtin.opencode import OpencodeHarness  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import LaneRequest, Workspace  # noqa: E402
from bosun.pipeline import _place_files, delivery_of  # noqa: E402
from bosun.ports import Harness  # noqa: E402
from bosun.registry import Registry  # noqa: E402

TIERS = {"swift": "none", "standard": "claude:sonnet", "deep": "opencode:demo/big", "top": "opencode:big"}
ENV = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
CONFIG = ".bosun/lanes/D-1/opencode.json"


def git(cwd, *args):
    return subprocess.run(["git", *ENV, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def temp_dir(case) -> Path:
    path = Path(tempfile.mkdtemp(prefix="bosun-oc-")).resolve()
    case.addCleanup(shutil.rmtree, path, True)
    return path


def temp_repo(case) -> Path:
    path = temp_dir(case)
    git(path, "init", "-q", "-b", "main")
    return path


def req(tier="deep", brief=None, role="builder"):
    return LaneRequest("demo", "D-1", role, tier, "D-1", brief)


def session_of(spec):
    return spec.argv[spec.argv.index("--session") + 1]


class OpencodeTest(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(temp_repo(self), "b", "main")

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
        s = OpencodeHarness(TIERS).launch(req(), "", "do it", self.ws)
        self.assertEqual(s.argv[:3], ("opencode", "--standalone", "--session"))
        self.assertRegex(s.argv[3], r"^ses_bosun_[0-9a-f]{32}$")
        self.assertEqual(len(s.argv), 4)
        self.assertNotIn("mini", s.argv)
        self.assertNotIn("--model", s.argv)
        self.assertEqual(s.env, {"OPENCODE_CONFIG": CONFIG})
        self.assertEqual(json.loads(s.files[CONFIG]), {"model": "demo/big"})
        self.assertEqual((s.task, s.cwd, s.name), ("do it", self.ws.path, "D-1"))

    def test_persona_leads_the_first_message(self):
        s = OpencodeHarness(TIERS).launch(req(brief="/b.md"), "be good\n", "do it", self.ws)
        self.assertEqual(s.task, "be good\n\nRead /b.md and do what it says.")
        self.assertNotIn("be good\n", s.argv)

    def test_it_names_the_flag_that_takes_a_first_message(self):
        # The full TUI submits --prompt as the session opens; the orchestrator puts persona and task in argv
        # instead of waiting for a status and sending afterwards.
        s = OpencodeHarness(TIERS).launch(req(), "", "do it", self.ws)
        self.assertEqual(s.labels["bosun.prompt_flag"], "--prompt")

    def test_a_tier_without_a_provider_and_model_is_refused(self):
        for tier in ("top", "standard", "swift"):
            with self.subTest(tier=tier), self.assertRaisesRegex(PortError, f"opencode: tier '{tier}'"):
                OpencodeHarness(TIERS).launch(req(tier), "", "do it", self.ws)

    def test_model_override(self):
        h = OpencodeHarness(TIERS)
        r = LaneRequest("demo", "D-1", "builder", "swift", "D-1", model="opencode:demo/big")
        s = h.launch(r, "", "do it", self.ws)
        self.assertEqual(s.argv[:3], ("opencode", "--standalone", "--session"))
        self.assertEqual(s.env, {"OPENCODE_CONFIG": CONFIG})
        self.assertEqual(json.loads(s.files[CONFIG]), {"model": "demo/big"})
        for bad in ("opencode:big", "claude:opus"):
            with self.subTest(model=bad), self.assertRaises(PortError):
                h.launch(LaneRequest("demo", "D-1", "builder", "swift", "D-1", model=bad), "", "x", self.ws)

    def test_launch_leaves_the_users_config_content_alone(self):
        user = '{"permission": {"edit": "deny"}}'
        with mock.patch.dict(os.environ, {"OPENCODE_CONFIG_CONTENT": user}):
            s = OpencodeHarness(TIERS).launch(req(), "", "do it", self.ws)
        self.assertEqual(s.env, {"OPENCODE_CONFIG": CONFIG})
        self.assertNotIn("OPENCODE_CONFIG_CONTENT", s.env)
        self.assertEqual(json.loads(s.files[CONFIG]), {"model": "demo/big"})
        self.assertNotIn(user, " ".join((*s.argv, *s.env.values())))
        self.assertNotIn("permission", json.dumps(list(s.files.values())))

    def test_a_lane_without_a_worktree_gets_its_config_file_written(self):
        root = temp_repo(self)
        ws = Workspace(root, "", "main", mode="none")
        s = OpencodeHarness(TIERS).launch(req(), "", "do it", ws)
        self.assertEqual(s.files, {})
        self.assertEqual(s.env, {"OPENCODE_CONFIG": CONFIG})
        self.assertEqual(json.loads((root / CONFIG).read_text()), {"model": "demo/big"})

    def test_a_coordinator_gets_its_config_file_written(self):
        root = temp_repo(self)
        ws = Workspace(root, "main", "main")
        s = OpencodeHarness(TIERS).launch(req(role="coordinator"), "", "do it", ws)
        self.assertEqual(s.env, {"OPENCODE_CONFIG": CONFIG})
        self.assertEqual(json.loads(s.files[CONFIG]), {"model": "demo/big"})
        self.assertEqual(json.loads((root / CONFIG).read_text()), {"model": "demo/big"})


class OpencodeInboxTest(unittest.TestCase):
    PLUGIN = ".opencode/plugins/bosun-inbox-D-1.js"

    def setUp(self):
        self.ws = Workspace(temp_repo(self), "b", "main")

    def test_a_lane_in_a_worktree_reads_its_inbox(self):
        h = OpencodeHarness(TIERS)
        for ws in (self.ws, Workspace(self.ws.path, "", "main", mode="commit", commit="0" * 40)):
            with self.subTest(mode=ws.mode):
                self.assertEqual(delivery_of(h, req(), ws), "inbox")
                spec = h.launch(req(), "", "do it", ws)
                self.assertEqual(list(spec.files), [CONFIG, self.PLUGIN])
                self.assertIn(session_of(spec), spec.files[self.PLUGIN])
                self.assertEqual(spec.env, {"OPENCODE_CONFIG": CONFIG})
                self.assertEqual(json.loads(spec.files[CONFIG]), {"model": "demo/big"})

    def test_each_launch_has_its_own_session(self):
        h = OpencodeHarness(TIERS)
        first, second = (session_of(h.launch(req(), "", "do it", self.ws)) for _ in range(2))
        self.assertTrue(first.startswith("ses_"))
        self.assertNotEqual(first, second)

    def test_where_no_file_is_placed_there_is_no_inbox(self):
        h = OpencodeHarness(TIERS)
        cases = {"no worktree": (req(), Workspace(Path("/r"), "", "main", mode="none")),
                 "coordinator": (req(role="coordinator"), self.ws),
                 "another machine": (req(), Workspace(self.ws.path, "b", "main", machine="attic")),
                 "not a git checkout": (req(), Workspace(Path("/nowhere/D-1"), "b", "main"))}
        for what, (request, ws) in cases.items():
            with self.subTest(what):
                self.assertEqual(delivery_of(h, request, ws), "terminal")
                spec = h.launch(request, "", "do it", ws)
                expected_files = {} if what == "no worktree" else {CONFIG: json.dumps({"model": "demo/big"})}
                self.assertEqual((dict(spec.files), spec.argv), (expected_files, ("opencode", "--standalone")))
                self.assertEqual(spec.env, {"OPENCODE_CONFIG": CONFIG})

    def test_its_reader_queues_so_a_lane_waits_for_the_seen_marker(self):
        from bosun.pipeline import queues_inbox
        self.assertTrue(queues_inbox(OpencodeHarness(TIERS)))
        self.assertIn(".seen", OpencodeHarness(TIERS).launch(req(), "", "do it", self.ws).files[self.PLUGIN])

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_placed_plugin_claims_and_hands_over(self):
        tmp = temp_repo(self)
        spec = OpencodeHarness(TIERS).launch(req(), "", "do it", Workspace(tmp, "b", "main"))
        self.assertIn('"every": 1000', spec.files[self.PLUGIN])
        (tmp / "package.json").write_text('{"type": "module"}')
        self.assertIn('"patience": 30000', spec.files[self.PLUGIN])
        _place_files({k: v.replace('"every": 1000', '"every": 10').replace('"patience": 30000', '"patience": 100')
                      for k, v in spec.files.items()}, tmp)
        done = subprocess.run(
            ["node", "--test", str(Path(__file__).resolve().parent / "opencode_inbox.mjs")],
            env={**os.environ, "PLUGIN": str(tmp / self.PLUGIN), "SESSION": session_of(spec)},
            capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class OpencodePluginInGitTest(unittest.TestCase):
    """The placed plugin in a real worktree: git never sees it, whether or not OpenCode ever loads it."""

    def worktree(self, ignore=None):
        tmp = temp_dir(self)
        git(tmp, "init", "-q", "--bare", "-b", "main", "origin.git")
        git(tmp, "clone", "-q", "origin.git", "clone")
        clone = tmp / "clone"
        git(clone, "checkout", "-q", "-b", "main")
        (clone / "f").write_text("1")
        if ignore is not None:
            (clone / ".opencode/plugins").mkdir(parents=True)
            (clone / ".opencode/plugins/.gitignore").write_text(ignore)
        git(clone, "add", "-A")
        git(clone, "commit", "-q", "-m", "init")
        git(clone, "push", "-q", "origin", "main")
        provider = GitWorktreeProvider(clone, root=tmp / "wt")
        return clone, provider, provider.create(req())

    def open(self, ws):
        h = OpencodeHarness(TIERS)
        spec = h.launch(req(), "", "do it", ws)
        _place_files(spec.files, ws.path)
        return delivery_of(h, req(), ws), spec

    def test_git_never_sees_the_plugin_and_the_close_needs_no_force(self):
        for what, ignore in (("no .gitignore", None), ("the repo's own .gitignore", "node_modules\n")):
            with self.subTest(what):
                _, provider, ws = self.worktree(ignore)
                delivery, spec = self.open(ws)
                self.assertEqual((delivery, len(spec.files)), ("inbox", 2))
                self.assertEqual(git(ws.path, "status", "--porcelain", "--untracked-files=all"), "")
                git(ws.path, "add", "-A")
                self.assertEqual(git(ws.path, "diff", "--cached", "--name-only"), "")
                provider.remove(ws, force=False)
                self.assertFalse(ws.path.exists())

    def test_a_repo_whose_gitignore_shows_the_plugin_anyway_gets_no_inbox(self):
        _, provider, ws = self.worktree("!*.js\n")
        delivery, spec = self.open(ws)
        self.assertEqual((delivery, dict(spec.files), "--session" in spec.argv),
                         ("terminal", {CONFIG: json.dumps({"model": "demo/big"})}, False))
        provider.remove(ws, force=False)

    def test_the_exclude_line_is_added_once_and_keeps_what_is_there(self):
        clone, _, ws = self.worktree()
        exclude = clone / ".git/info/exclude"
        exclude.write_text("theirs")  # no newline at the end
        self.open(ws)
        self.open(ws)
        self.assertEqual(exclude.read_text(), "theirs\n.opencode/plugins/bosun-inbox-*.js\n"
                                             ".bosun/lanes/*/opencode.json\n")


if __name__ == "__main__":
    unittest.main()
