"""The `orca-worktree` provider against real git and a fake Orca. No test here runs the real `orca-ide`."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "adapters" / "orca")]

from bosun import cli
from bosun.errors import PortError
from bosun.model import LaneHandle, LaneRequest, Workspace
from bosun.ports import WorkspaceProvider
from bosun_orca import OrcaResult, OrcaWorktreeProvider

REAL_RUN = subprocess.run


def guarded_run(argv, *args, **kwargs):
    if Path(argv[0]).name in ("orca-server", "orca-ide"):
        raise AssertionError(f"a test would run the real {Path(argv[0]).name}")
    return REAL_RUN(argv, *args, **kwargs)


def git(cwd, *args):
    return REAL_RUN(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class FakeOrca:
    """`orca-ide` for one repo, shaped after 1.4.308: it makes and removes real worktrees under `home`."""

    def __init__(self, repo: Path, home: Path):
        self.repo, self.home, self.calls, self.timeouts = repo, home, [], []
        self.program = "orca-ide"
        self.terminals = []
        self.fail = {}  # (command, subcommand) -> (code, message)
        self.suffix = ""  # Orca adds one to a taken name
        self.start = None  # cut from this instead of what was asked
        self.removed = True

    def __call__(self, argv, timeout):
        assert argv[0] == self.program and argv[-3:] == ["--environment", "local", "--json"], argv
        self.calls.append(argv[1:-3])
        self.timeouts.append(timeout)
        key = (argv[1], argv[2])
        if key in self.fail:
            code, message = self.fail[key]
            return OrcaResult(1, json.dumps({"ok": False, "error": {"code": code, "message": message}}))
        flags = dict(zip(argv[3:-3], argv[4:-3]))
        return OrcaResult(0, json.dumps({"ok": True, "result": getattr(self, "_".join(key))(flags, argv[3:-3])}))

    def repo_show(self, flags, argv):
        assert flags["--repo"] == f"path:{self.repo}"
        return {"repo": {"id": "repo-1", "path": str(self.repo)}}

    def terminal_list(self, flags, argv):
        return {"terminals": self.terminals, "truncated": False}

    def worktree_create(self, flags, argv):
        branch = flags["--branch"] + self.suffix
        path = self.home / self.repo.name / (flags["--name"] + self.suffix)
        git(self.repo, "worktree", "add", "-q", "--no-track", "-b", branch, str(path),
            self.start or flags["--base-branch"])
        return {"worktree": {"id": f"repo-1::{path}", "path": str(path), "branch": f"refs/heads/{branch}"}}

    def worktree_rm(self, flags, argv):
        path = flags["--worktree"].removeprefix("path:")
        if self.removed:
            git(self.repo, "worktree", "remove", *(["--force"] if "--force" in argv else []), path)
        return {"removed": self.removed}

    def worktree_list(self, flags, argv):
        out = git(self.repo, "worktree", "list", "--porcelain")
        found = [{"path": line.split(" ", 1)[1]} for line in out.splitlines() if line.startswith("worktree ")]
        return {"worktrees": found, "totalCount": len(found), "truncated": False}

    def commands(self, *command):
        return [c for c in self.calls if tuple(c[:len(command)]) == command]


def request(lane="hka-3", issue="bosun-hka.3", **kw):
    return LaneRequest(project="orchard", issue=issue, role=kw.pop("role", "builder"), tier="standard",
                       lane_id=lane, **kw)


class Case(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(subprocess, "run", guarded_run)
        patch.start()
        self.addCleanup(patch.stop)
        env = mock.patch.dict(os.environ, {"ORCA_PROGRAM": "orca-ide"})
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        origin, self.repo = self.tmp / "origin.git", self.tmp / "orchard"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        git(self.tmp, "clone", "-q", str(origin), str(self.repo))
        git(self.repo, "config", "user.name", "Demo")
        git(self.repo, "config", "user.email", "demo@example.invalid")
        self.first = self.commit(self.repo, "a.txt")
        git(self.repo, "push", "-q", "origin", "HEAD:main")
        self.orca = FakeOrca(self.repo, self.tmp / "orca-workspaces")
        self.provider = OrcaWorktreeProvider(self.repo, runner=self.orca)

    def commit(self, cwd, name):
        (cwd / name).write_text("x\n")
        git(cwd, "add", name)
        git(cwd, "commit", "-qm", name)
        return git(cwd, "rev-parse", "HEAD")

    def branches(self):
        return git(self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()

    def review(self, commit=None):
        return self.provider.create(request("hka-3-r1", role="reviewer", workspace="commit",
                                            commit=commit or self.first))


class CreateTest(Case):
    def test_registered_as_a_workspace_provider(self):
        reg = cli.adapter_registry()
        made = cli.create(reg, "Workspace", "orca-worktree",
                          {"repo": self.repo, "base": "main", "root": self.tmp, "project": "orchard"})
        self.assertIsInstance(made, WorkspaceProvider)

    def test_branch_worktree_made_by_orca(self):
        ws = self.provider.create(request())
        name = "hka-3-bosun-hka-3"
        self.assertEqual(ws, Workspace(path=self.tmp / "orca-workspaces" / "orchard" / name, branch=name,
                                       base="main", created=True))
        self.assertEqual(self.orca.commands("worktree", "create"),
                         [["worktree", "create", "--repo", f"path:{self.repo}", "--name", name, "--branch", name,
                           "--base-branch", "origin/main", "--setup", "run",
                           "--parent-worktree", f"path:{self.repo}"]])
        self.assertEqual(git(ws.path, "rev-parse", "HEAD"), self.first)
        self.assertEqual(git(ws.path, "status", "--porcelain"), "")
        self.assertEqual(self.orca.timeouts[-1], 600.0)

    def test_takes_the_newest_base_and_the_requested_one(self):
        other = self.tmp / "other"
        git(self.tmp, "clone", "-q", str(self.tmp / "origin.git"), str(other))
        git(other, "config", "user.name", "Demo")
        git(other, "config", "user.email", "demo@example.invalid")
        newer = self.commit(other, "b.txt")
        git(other, "push", "-q", "origin", "HEAD:main", "HEAD:away/2026-01-01")
        ws = self.provider.create(request(base="away/2026-01-01"))
        self.assertEqual((ws.base, git(ws.path, "rev-parse", "HEAD")), ("away/2026-01-01", newer))

    def test_nested_under_the_starters_worktree(self):
        self.orca.terminals = [{"handle": "term_1", "worktreeId": f"repo-1::{self.repo}"}]
        self.provider.create(request(parent=LaneHandle("orchard-coord", "term_1")))
        (call,) = self.orca.commands("worktree", "create")
        self.assertEqual(call[-2:], ["--parent-worktree", f"id:repo-1::{self.repo}"])

    def test_main_checkout_is_the_parent_when_orca_does_not_know_the_starter(self):
        for lane, fail in (("hka-3", {}), ("hka-4", {("terminal", "list"): ("runtime_timeout", "slow")})):
            self.orca.fail = fail
            self.provider.create(request(lane, parent=LaneHandle("orchard-coord", "term_gone")))
            call = self.orca.commands("worktree", "create")[-1]
            self.assertEqual(call[-2:], ["--parent-worktree", f"path:{self.repo}"])
            self.assertNotIn("--no-parent", call)

    def test_scout_gets_the_main_checkout(self):
        ws = self.provider.create(request(role="scout", workspace="none"))
        self.assertEqual(ws, Workspace(path=self.repo, branch="", base="main", mode="none"))
        self.assertEqual(self.orca.commands("worktree"), [])

    def test_reviewer_gets_a_detached_checkout_and_no_branch(self):
        ws = self.review(self.first[:10])
        self.assertEqual((ws.mode, ws.branch, ws.commit, ws.created), ("commit", "", self.first, True))
        self.assertEqual(git(ws.path, "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")
        self.assertEqual(self.branches(), ["main"])
        (call,) = self.orca.commands("worktree", "create")
        self.assertEqual(call[call.index("--base-branch") + 1], self.first)

    def test_a_commit_that_is_not_there(self):
        for commit, says in (("not-a-sha", "not a commit sha"), ("d" * 40, "push it first")):
            with self.assertRaisesRegex(PortError, says):
                self.review(commit)
        self.assertEqual(self.orca.commands("worktree"), [])

    def test_project_orca_does_not_have(self):
        self.orca.fail = {("repo", "show"): ("repo_not_found", "no such repo")}
        with self.assertRaisesRegex(PortError, f"orca-ide repo add --path {self.repo}"):
            self.provider.create(request())
        self.assertEqual(self.orca.commands("worktree"), [])

    def test_a_branch_that_exists_is_never_reused(self):
        git(self.repo, "branch", "hka-3-bosun-hka-3")
        with self.assertRaisesRegex(PortError, "already exists"):
            self.provider.create(request())
        self.assertEqual(self.orca.commands("worktree"), [])

    def test_a_suffixed_branch_is_removed_again(self):
        self.orca.suffix = "-2"
        for make, says in ((lambda: self.provider.create(request()), "not the branch hka-3-bosun-hka-3"),
                           (self.review, "made the branch")):
            with self.assertRaisesRegex(PortError, says):
                make()
            self.assertEqual(self.branches(), ["main"])
            self.assertEqual(self.provider.list(), [])
        self.assertEqual(len(self.orca.commands("worktree", "rm")), 2)

    def test_wrong_start_is_removed_again(self):
        git(self.repo, "checkout", "-qb", "side")
        side = self.commit(self.repo, "side.txt")
        git(self.repo, "checkout", "-q", "main")
        self.orca.start = side
        for make, says in ((lambda: self.provider.create(request()), "did not cut"),
                           (self.review, "did not check out")):
            with self.assertRaisesRegex(PortError, says):
                make()
            self.assertEqual(self.branches(), ["main", "side"])
            self.assertEqual(len(git(self.repo, "worktree", "list").splitlines()), 1)

    def test_a_path_that_is_not_a_new_worktree_is_left_alone(self):
        for where in (str(self.repo), str(self.tmp), None):
            with mock.patch.object(FakeOrca, "worktree_create", lambda s, f, a, w=where: {"worktree": {"path": w}}):
                with self.assertRaisesRegex(PortError, "no new worktree"):
                    self.provider.create(request())
        self.assertEqual(self.orca.commands("worktree", "rm"), [])

    def test_a_failed_cleanup_says_the_worktree_stays(self):
        self.orca.suffix = "-2"
        self.orca.removed = False
        with self.assertRaisesRegex(PortError, "not the branch.*the worktree .* stays: .*did not confirm"):
            self.provider.create(request())

    def test_another_machine_is_refused(self):
        with self.assertRaisesRegex(PortError, "this machine only"):
            self.provider.create(request(machine="box1"))
        self.assertEqual(self.orca.calls, [])

    def test_the_environment_is_passed_through(self):
        seen = []

        def runner(argv, timeout):
            seen.append(argv)
            raise PortError("stop")

        provider = OrcaWorktreeProvider(self.repo, runner=runner, environment="box")
        with self.assertRaises(PortError):
            provider.create(request())
        self.assertEqual(seen[0][:3], ["orca-ide", "repo", "show"])
        self.assertEqual(seen[0][-3:], ["--environment", "box", "--json"])

    def test_the_program_can_be_configured(self):
        self.orca.program = "orca-server"
        provider = OrcaWorktreeProvider(self.repo, runner=self.orca, program="orca-server")
        self.assertTrue(provider.create(request()).created)

    def test_a_program_named_orca_is_refused(self):
        for name in ("orca", "/usr/bin/orca"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(PortError, "refusing.*screen reader"):
                    OrcaWorktreeProvider(self.repo, runner=self.orca, program=name)


class RemoveTest(Case):
    def test_clean_branch_worktree_goes_with_its_branch(self):
        ws = self.provider.create(request())
        self.provider.remove(ws)
        self.assertFalse(ws.path.exists())
        self.assertEqual(self.branches(), ["main"])
        self.assertEqual(self.orca.commands("worktree", "rm"), [["worktree", "rm", "--worktree", f"path:{ws.path}"]])

    def test_work_is_kept_without_force(self):
        ws = self.provider.create(request())
        (ws.path / "new.txt").write_text("x\n")
        with self.assertRaisesRegex(PortError, "uncommitted changes"):
            self.provider.remove(ws)
        self.commit(ws.path, "new.txt")
        with self.assertRaisesRegex(PortError, "not on origin/main"):
            self.provider.remove(ws)
        self.assertEqual(self.orca.commands("worktree", "rm"), [])
        self.provider.remove(ws, force=True)
        self.assertEqual(self.orca.commands("worktree", "rm")[0][-1], "--force")
        self.assertEqual(self.branches(), ["main"])

    def test_orca_refusing_or_not_confirming_keeps_the_branch(self):
        ws = self.provider.create(request())
        self.orca.fail = {("worktree", "rm"): ("terminal_stop_live", "a terminal is running")}
        with self.assertRaisesRegex(PortError, "terminal_stop_live"):
            self.provider.remove(ws)
        self.orca.fail, self.orca.removed = {}, False
        with self.assertRaisesRegex(PortError, "did not confirm"):
            self.provider.remove(ws)
        self.assertIn(ws.branch, self.branches())

    def test_review_checkout(self):
        ws = self.review()
        (ws.path / "build.out").write_text("x\n")
        (ws.path / "a.txt").write_text("changed\n")
        with self.assertRaisesRegex(PortError, "uncommitted changes"):
            self.provider.remove(ws, force=True)
        git(ws.path, "checkout", "-q", "a.txt")
        self.provider.remove(ws)
        self.assertFalse(ws.path.exists())

    def test_only_what_bosun_made(self):
        theirs = self.tmp / "orca-workspaces" / "theirs"
        git(self.repo, "worktree", "add", "-q", "-b", "theirs", str(theirs), "main")
        mine = self.provider.create(request())
        for ws in (Workspace(path=theirs, branch="theirs", base="main"),
                   Workspace(path=theirs, branch="", base="main", mode="commit", commit=self.first),
                   Workspace(path=mine.path, branch="other", base="main")):
            with self.assertRaisesRegex(PortError, "not the Orca worktree bosun made"):
                self.provider.remove(ws, force=True)
        for ws, says in ((Workspace(path=self.repo, branch="main", base="main"), "main checkout"),
                         (Workspace(path=theirs, branch="", base="main", mode="none"), "nothing to remove")):
            with self.assertRaisesRegex(PortError, says):
                self.provider.remove(ws, force=True)
        self.assertEqual(self.orca.commands("worktree", "rm"), [])

    def test_a_checkout_already_gone(self):
        ws = self.provider.create(request())
        git(self.repo, "worktree", "remove", str(ws.path))
        self.provider.remove(ws)
        self.assertEqual(self.branches(), ["main"])
        self.assertEqual(self.orca.commands("worktree", "rm"), [])


class ListTest(Case):
    def test_lists_only_what_bosun_made(self):
        git(self.repo, "worktree", "add", "-q", "-b", "theirs", str(self.tmp / "theirs"), "main")
        built, review = self.provider.create(request()), self.review()
        self.assertEqual(self.provider.list(), [
            Workspace(path=built.path, branch=built.branch, base="main"),
            Workspace(path=review.path, branch="", base="main", mode="commit", commit=self.first)])

    def test_a_cut_list_is_an_error(self):
        with mock.patch.object(FakeOrca, "worktree_list", lambda s, f, a: {"worktrees": [], "truncated": True}):
            with self.assertRaisesRegex(PortError, "only part"):
                self.provider.list()


if __name__ == "__main__":
    unittest.main()
