import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.builtin.git_worktree import GitWorktreeProvider  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import LaneRequest, Workspace  # noqa: E402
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

    def test_remove_when_branch_already_deleted(self):
        # `gh pr merge --delete-branch` removes the local branch before bosun closes the lane.
        for force in (False, True):
            with self.subTest(force=force):
                req = replace(self.req, lane_id=f"gone-{force}")
                ws = self.p.create(req)
                git(ws.path, "checkout", "-q", "--detach")
                git(self.clone, "branch", "-D", ws.branch)
                self.p.remove(ws, force=force)
                self.assertFalse(ws.path.exists())

    def test_remove_when_branch_ref_deleted_under_the_worktree(self):
        # The ref is gone while the worktree still sits on it (unborn HEAD): every file reads as added.
        for force in (False, True):
            with self.subTest(force=force):
                ws = self.p.create(replace(self.req, lane_id=f"unborn-{force}"))
                git(self.clone, "update-ref", "-d", f"refs/heads/{ws.branch}")
                self.p.remove(ws, force=force)
                self.assertFalse(ws.path.exists())

    def assertRefused(self, ws):
        with self.assertRaises(PortError):
            self.p.remove(ws)
        self.assertTrue(ws.path.exists())

    def test_remove_unborn_head_still_refuses_real_uncommitted_work(self):
        ws = self.p.create(self.req)
        git(self.clone, "update-ref", "-d", f"refs/heads/{ws.branch}")
        (ws.path / "new").write_text("x")
        self.assertRefused(ws)
        git(ws.path, "add", "new")  # staged under an unborn HEAD it reads "A  new", like the base files
        self.assertRefused(ws)

    def test_remove_unborn_head_refuses_committed_unpushed_work(self):
        ws = self.p.create(self.req)
        (ws.path / "work.py").write_text("x")
        git(ws.path, "add", "work.py")
        git(ws.path, "commit", "-q", "-m", "w")
        git(self.clone, "update-ref", "-d", f"refs/heads/{ws.branch}")
        self.assertRefused(ws)

    def test_remove_unborn_head_refuses_staged_edit_to_tracked_file(self):
        ws = self.p.create(self.req)
        git(self.clone, "update-ref", "-d", f"refs/heads/{ws.branch}")
        (ws.path / "f").write_text("2")
        git(ws.path, "add", "f")
        self.assertRefused(ws)

    def test_remove_unborn_head_refuses_unstaged_edit(self):
        ws = self.p.create(self.req)
        git(self.clone, "update-ref", "-d", f"refs/heads/{ws.branch}")
        (ws.path / "f").write_text("2")
        self.assertRefused(ws)

    def test_remove_detached_branch_gone_refuses_staged_file(self):
        ws = self.p.create(self.req)
        git(ws.path, "checkout", "-q", "--detach")
        git(self.clone, "branch", "-D", ws.branch)
        (ws.path / "new.py").write_text("x")
        git(ws.path, "add", "new.py")
        self.assertRefused(ws)

    def test_remove_detached_branch_gone_refuses_unpushed_commits(self):
        ws = self.p.create(self.req)
        (ws.path / "work.py").write_text("x")
        git(ws.path, "add", "work.py")
        git(ws.path, "commit", "-q", "-m", "w")
        git(ws.path, "checkout", "-q", "--detach")
        git(self.clone, "branch", "-D", ws.branch)
        self.assertRefused(ws)
        self.p.remove(ws, force=True)  # force still discards, as asked
        self.assertFalse(ws.path.exists())

    def test_remove_detached_branch_gone_allows_pushed_commits(self):
        ws = self.p.create(self.req)
        (ws.path / "work.py").write_text("x")
        git(ws.path, "add", "work.py")
        git(ws.path, "commit", "-q", "-m", "w")
        git(ws.path, "push", "-q", "origin", f"HEAD:refs/heads/{ws.branch}")
        git(ws.path, "checkout", "-q", "--detach")
        git(self.clone, "branch", "-D", ws.branch)
        self.p.remove(ws)
        self.assertFalse(ws.path.exists())

    def delete_on_origin(self, branch):
        git(self.clone.parent / "origin.git", "update-ref", "-d", f"refs/heads/{branch}")

    def test_remove_detached_branch_gone_refuses_commits_only_on_a_stale_remote_ref(self):
        # The PR was closed unmerged and its branch deleted on origin; origin/<branch> here is stale.
        ws = self.p.create(self.req)
        (ws.path / "w.py").write_text("x")
        git(ws.path, "add", "w.py")
        git(ws.path, "commit", "-q", "-m", "w")
        git(ws.path, "push", "-q", "origin", f"HEAD:refs/heads/{ws.branch}")
        self.delete_on_origin(ws.branch)
        git(ws.path, "checkout", "-q", "--detach")
        git(self.clone, "branch", "-D", ws.branch)
        self.assertIn(f"origin/{ws.branch}", git(self.clone, "branch", "-r"))
        with self.assertRaises(PortError) as cm:
            self.p.remove(ws)
        self.assertIn("not pushed", cm.exception.reason)
        self.assertTrue(ws.path.exists())

    def test_remove_detached_branch_gone_refuses_when_the_remote_is_unreachable(self):
        ws = self.p.create(self.req)
        (ws.path / "w.py").write_text("x")
        git(ws.path, "add", "w.py")
        git(ws.path, "commit", "-q", "-m", "w")
        git(ws.path, "push", "-q", "origin", f"HEAD:refs/heads/{ws.branch}")
        git(ws.path, "checkout", "-q", "--detach")
        git(self.clone, "branch", "-D", ws.branch)
        git(self.clone, "remote", "set-url", "origin", str(self.clone.parent / "gone.git"))
        with self.assertRaises(PortError) as cm:
            self.p.remove(ws)
        self.assertIn("cannot check", cm.exception.reason)
        self.assertTrue(ws.path.exists())

    def test_remove_still_reports_other_branch_failures(self):
        ws = self.p.create(self.req)
        (ws.path / "dirty").write_text("x")
        with self.assertRaises(PortError):
            self.p.remove(ws)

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

    # -- review checkouts (workspace: commit) and lanes without a worktree (workspace: none) --------
    def review(self, sha, lane="lane-r1"):
        return LaneRequest("proj", "My Issue", "reviewer", "standard", lane, workspace="commit", commit=sha)

    def pushed_commit(self):
        """A commit on a pushed branch that the main checkout has not fetched yet: the PR under review."""
        other = self.clone.parent / "other"
        git(self.clone.parent, "clone", "-q", "origin.git", "other")
        git(other, "checkout", "-q", "-b", "feature")
        (other / "g").write_text("2")
        git(other, "add", "g")
        git(other, "commit", "-q", "-m", "feature")
        git(other, "push", "-q", "origin", "feature")
        return git(other, "rev-parse", "HEAD").strip()

    def test_create_review_checkout_is_detached_at_the_commit(self):
        sha = self.pushed_commit()
        ws = self.p.create(self.review(sha[:12]))
        self.assertEqual((ws.mode, ws.commit, ws.branch, ws.created), ("commit", sha, "", True))
        self.assertEqual(ws.path, self.root / "proj" / "lane-r1")
        self.assertEqual(git(ws.path, "rev-parse", "HEAD").strip(), sha)
        r = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=ws.path)
        self.assertNotEqual(r.returncode, 0)  # detached
        branches = git(self.clone, "branch", "--list").split()
        self.assertEqual(branches, ["*", "main"])  # no branch was made

    def test_create_review_checkout_refuses_an_unknown_commit(self):
        with self.assertRaises(PortError) as cm:
            self.p.create(self.review("0" * 40))
        self.assertIn("push it first", cm.exception.reason)
        self.assertFalse((self.root / "proj" / "lane-r1").exists())
        with self.assertRaises(PortError):
            self.p.create(self.review("main; rm -rf /"))

    def test_remove_review_checkout(self):
        ws = self.p.create(self.review(self.pushed_commit()))
        (ws.path / ".bosun").mkdir()  # an ignored lane folder (brief, report) does not block removal
        (ws.path / ".bosun" / ".gitignore").write_text("*\n")
        self.p.remove(ws)
        self.assertFalse(ws.path.exists())
        self.assertNotIn(str(ws.path), git(self.clone, "worktree", "list"))

    def test_review_checkout_with_untracked_build_output_is_removed(self):
        # A review changes no tracked files, so what its build left behind is not work (owner, eny.20).
        # An abandoned close removes with force, a merged one without.
        sha = self.pushed_commit()
        for force in (True, False):
            with self.subTest(force=force):
                ws = self.p.create(self.review(sha, lane=f"built-{force}"))
                (ws.path / "build.out").write_text("x")
                (ws.path / "dist").mkdir()
                (ws.path / "dist" / "app").write_text("x")
                self.p.remove(ws, force=force)
                self.assertFalse(ws.path.exists())
                self.assertNotIn(str(ws.path), git(self.clone, "worktree", "list"))

    def test_review_checkout_with_a_staged_new_file_stays(self):
        ws = self.p.create(self.review(self.pushed_commit()))
        (ws.path / "new.py").write_text("x")
        git(ws.path, "add", "new.py")
        with self.assertRaises(PortError) as cm:
            self.p.remove(ws, force=True)
        self.assertIn("uncommitted", cm.exception.reason)
        self.assertTrue((ws.path / "new.py").exists())

    def test_review_checkout_with_uncommitted_changes_stays_even_with_force(self):
        ws = self.p.create(self.review(self.pushed_commit()))
        (ws.path / "f").write_text("changed")
        with self.assertRaises(PortError) as cm:
            self.p.remove(ws, force=True)
        self.assertIn("uncommitted", cm.exception.reason)
        self.assertTrue((ws.path / "f").exists())

    def test_review_checkout_with_unpushed_commits_stays_even_with_force(self):
        ws = self.p.create(self.review(self.pushed_commit()))
        (ws.path / "h").write_text("x")
        git(ws.path, "add", "h")
        git(ws.path, "commit", "-q", "-m", "local only")
        with self.assertRaises(PortError) as cm:
            self.p.remove(ws, force=True)
        self.assertIn("not pushed", cm.exception.reason)
        self.assertTrue(ws.path.exists())

    def test_review_checkout_with_commits_only_on_a_stale_remote_ref_stays(self):
        ws = self.p.create(self.review(self.pushed_commit()))
        (ws.path / "h").write_text("x")
        git(ws.path, "add", "h")
        git(ws.path, "commit", "-q", "-m", "pushed, then deleted on origin")
        git(ws.path, "push", "-q", "origin", "HEAD:refs/heads/scratch")
        self.delete_on_origin("scratch")
        self.assertIn("origin/scratch", git(self.clone, "branch", "-r"))
        with self.assertRaises(PortError) as cm:
            self.p.remove(ws)
        self.assertIn("not pushed", cm.exception.reason)
        self.assertTrue(ws.path.exists())

    def test_review_checkout_stays_when_the_remote_is_unreachable(self):
        ws = self.p.create(self.review(self.pushed_commit()))
        (ws.path / "h").write_text("x")
        git(ws.path, "add", "h")
        git(ws.path, "commit", "-q", "-m", "pushed")
        git(ws.path, "push", "-q", "origin", "HEAD:refs/heads/scratch")
        git(self.clone, "remote", "set-url", "origin", str(self.clone.parent / "gone.git"))
        with self.assertRaises(PortError) as cm:
            self.p.remove(ws)
        self.assertIn("cannot check", cm.exception.reason)
        self.assertTrue(ws.path.exists())

    def test_untouched_review_checkout_is_removed_without_reaching_the_remote(self):
        ws = self.p.create(self.review(self.pushed_commit()))
        git(self.clone, "remote", "set-url", "origin", str(self.clone.parent / "gone.git"))
        self.p.remove(ws)
        self.assertFalse(ws.path.exists())

    def test_review_checkout_moved_onto_a_branch_stays(self):
        ws = self.p.create(self.review(self.pushed_commit()))
        git(ws.path, "checkout", "-q", "-b", "someones-work")
        with self.assertRaises(PortError) as cm:
            self.p.remove(ws, force=True)
        self.assertIn("on a branch", cm.exception.reason)
        self.assertTrue(ws.path.exists())

    def test_branch_worktree_recorded_as_review_checkout_stays(self):
        built = self.p.create(self.req)
        with self.assertRaises(PortError) as cm:
            self.p.remove(replace(built, mode="commit", commit=None), force=True)
        self.assertIn("on a branch", cm.exception.reason)
        self.assertTrue(built.path.exists())
        self.assertIn(built.branch, git(self.clone, "branch", "--list"))

    def test_main_checkout_is_never_removed(self):
        head = git(self.clone, "rev-parse", "HEAD").strip()
        for ws in (Workspace(self.clone, "", "main", mode="commit", commit=head),
                   Workspace(self.clone, "main", "main"),
                   Workspace(self.clone, "", "main", mode="none")):
            with self.subTest(mode=ws.mode), self.assertRaises(PortError) as cm:
                self.p.remove(ws, force=True)
            self.assertIn("main checkout", cm.exception.reason)
            self.assertTrue((self.clone / "f").exists())

    def test_review_checkout_outside_the_root_stays(self):
        sha = self.pushed_commit()
        elsewhere = self.clone.parent / "elsewhere"
        git(self.clone, "fetch", "-q", "origin")
        git(self.clone, "worktree", "add", "-q", "--detach", str(elsewhere), sha)
        with self.assertRaises(PortError) as cm:
            self.p.remove(Workspace(elsewhere, "", "main", mode="commit", commit=sha))
        self.assertIn("did not create", cm.exception.reason)
        self.assertTrue(elsewhere.exists())

    def test_no_worktree_is_the_main_checkout(self):
        req = LaneRequest("proj", "x", "scout", "deep", "lane-s", workspace="none")
        ws = self.p.create(req)
        self.assertEqual((ws.path, ws.mode, ws.branch, ws.created), (self.clone, "none", "", False))
        self.assertFalse(self.root.exists())
        with self.assertRaises(PortError):
            self.p.remove(ws)

    def test_list_includes_review_checkouts(self):
        sha = self.pushed_commit()
        a = self.p.create(self.req)
        b = self.p.create(self.review(sha))
        found = {w.path: w for w in self.p.list()}
        self.assertEqual(set(found), {a.path, b.path})
        self.assertEqual((found[b.path].mode, found[b.path].commit), ("commit", sha))

    def test_list_limited_to_root(self):
        self.assertEqual(self.p.list(), [])
        a = self.p.create(self.req)
        b = self.p.create(replace(self.req, lane_id="lane-2", issue="other"))
        self.assertEqual({w.path for w in self.p.list()}, {a.path, b.path})
        self.assertEqual({w.branch for w in self.p.list()}, {a.branch, b.branch})


if __name__ == "__main__":
    unittest.main()
