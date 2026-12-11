import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.builtin.git_worktree import GitWorktreeProvider  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import LaneRequest  # noqa: E402
from bosun.ports import WorkspaceProvider  # noqa: E402

ENV = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]


def git(cwd, *args):
    return subprocess.run(["git", *ENV, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class WorktreeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = Path(tmp.name).resolve()
        git(t, "init", "-q", "--bare", "-b", "main", "origin.git")
        git(t, "clone", "-q", "origin.git", "clone")
        self.clone = t / "clone"
        git(self.clone, "checkout", "-q", "-b", "main")
        (self.clone / "f").write_text("1")
        git(self.clone, "add", "f")
        git(self.clone, "commit", "-q", "-m", "init")
        git(self.clone, "push", "-q", "origin", "main")
        self.root = t / "wt"
        self.p = GitWorktreeProvider(self.clone, root=self.root)
        self.req = LaneRequest("proj", "My Issue: fix/it!", "builder", "standard", "lane-1")

    def test_is_provider(self):
        self.assertIsInstance(self.p, WorkspaceProvider)

    def test_create(self):
        ws = self.p.create(self.req)
        self.assertTrue(ws.created)
        self.assertEqual(ws.path, self.root / "proj" / "lane-1")
        self.assertEqual(ws.branch, "lane-1-my-issue-fix-it")
        self.assertEqual(git(ws.path, "rev-parse", "--abbrev-ref", "HEAD").strip(), ws.branch)

    def test_create_refuses_existing(self):
        self.p.create(self.req)
        with self.assertRaises(PortError):
            self.p.create(self.req)

    def test_remove_clean(self):
        ws = self.p.create(self.req)
        self.p.remove(ws)
        self.assertFalse(ws.path.exists())
        self.assertEqual(git(self.clone, "branch", "--list", ws.branch).strip(), "")

    def test_remove_refuses_unpushed_commits(self):
        ws = self.p.create(self.req)
        (ws.path / "g").write_text("x")
        git(ws.path, "add", "g")
        git(ws.path, "commit", "-q", "-m", "work")
        with self.assertRaises(PortError) as cm:
            self.p.remove(ws)
        self.assertIn("not on origin/main", cm.exception.reason)
        self.assertTrue(ws.path.exists())
        self.p.remove(ws, force=True)
        self.assertFalse(ws.path.exists())

    def test_remove_refuses_dirty(self):
        ws = self.p.create(self.req)
        (ws.path / "f").write_text("changed")
        with self.assertRaises(PortError) as cm:
            self.p.remove(ws)
        self.assertIn("uncommitted", cm.exception.reason)
        self.p.remove(ws, force=True)
        self.assertFalse(ws.path.exists())

    def test_list_limited_to_root(self):
        self.assertEqual(self.p.list(), [])
        a = self.p.create(self.req)
        b = self.p.create(replace(self.req, lane_id="lane-2", issue="other"))
        self.assertEqual({w.path for w in self.p.list()}, {a.path, b.path})
        self.assertEqual({w.branch for w in self.p.list()}, {a.branch, b.branch})


if __name__ == "__main__":
    unittest.main()
