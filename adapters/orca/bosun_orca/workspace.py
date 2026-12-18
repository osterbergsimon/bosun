"""Workspace provider `orca-worktree`: lanes in worktrees Orca makes, so Orca can run terminals in them.

The modes and removal rules are git-worktree's, whose checks are reused; only making and removing the
checkout goes through the Orca CLI (`orca-server` on a box, `orca-ide` on a desktop). branch: `worktree
create` on the lane's branch from origin/<base>.
commit: `worktree create` at the commit under review, then detached with git (Orca always makes a
branch) and that branch deleted. none: the main checkout; nothing is created or removed.

A worktree bosun made carries a marker file in its git dir. bosun removes and lists only those: Orca
keeps them beside the owner's own, under no folder of bosun's."""

from __future__ import annotations

import json
import re
from pathlib import Path

from bosun.builtin.git_worktree import GitWorktreeProvider, branch_name
from bosun.errors import PortError
from bosun.model import LaneRequest, Workspace
from bosun.state import StateStore

from .orchestrator import LIMIT, TIMEOUT, OrcaError, Runner, program_name, rows, run_orca, subprocess_runner
from .setup import HOLD, MARKER, warn
from .sidebar import Sidebar

CREATE_TIMEOUT = 600.0  # a fetch and a checkout
REMOVE_TIMEOUT = 300.0


class _Checks(GitWorktreeProvider):
    """git-worktree's removal rules, with `git worktree remove` done by Orca."""

    def __init__(self, repo: Path, root: Path, base: str, remove_checkout) -> None:
        super().__init__(repo, root, base)
        self._remove_checkout = remove_checkout

    def _git(self, *args: str, cwd: Path | None = None) -> str:
        if args[:2] == ("worktree", "remove"):
            self._remove_checkout(Path(args[-1]), "--force" in args)
            return ""
        return super()._git(*args, cwd=cwd)


class OrcaWorktreeProvider:
    def __init__(self, repo: str | Path, base: str = "main", runner: Runner | None = None,
                 store: StateStore | None = None, environment: str = "", program: str = "") -> None:
        self._repo = Path(repo).expanduser()
        self._base = base
        self._runner = runner or subprocess_runner
        self._environment = environment or "local"
        self._program = program_name(program)  # reject a bad configured name before any call
        self._local = GitWorktreeProvider(self._repo, base=base)  # for its git helpers
        self._sidebar = Sidebar(store, self._orca, self._environment)

    # -- Workspace port ----------------------------------------------------
    def create(self, request: LaneRequest) -> Workspace:
        if request.machine is not None:
            raise PortError(f"the orca-worktree provider makes workspaces on this machine only, not on {request.machine}")
        self._require_repo()
        if request.workspace == "none":
            return Workspace(path=self._repo, branch="", base=self._base, created=False, mode="none")
        branch = branch_name(request)
        if self._local._branch_exists(branch):
            raise PortError(f"branch {branch} already exists")
        if request.workspace == "commit":
            return self._create_detached(request, branch)
        base = request.base or self._base
        self._git("fetch", "origin", base)
        tip = self._git("rev-parse", "--verify", f"origin/{base}^{{commit}}").strip()

        def check(path: Path) -> None:
            got = self._branch_of(path)
            if got != branch:
                raise PortError(f"Orca made {got or 'a detached checkout'}, not the branch {branch} "
                                f"(is that name taken on a remote?)")
            if not (self._local._run_ok("merge-base", "--is-ancestor", tip, "HEAD", cwd=path)
                    and self._local._run_ok("merge-base", "--is-ancestor", "HEAD", f"origin/{base}", cwd=path)):
                raise PortError(f"Orca did not cut {branch} from origin/{base}")
            self._mark(path, mode="branch", branch=branch, base=base)

        path = self._make(request, branch, f"origin/{base}", check)
        return Workspace(path=path, branch=branch, base=base, created=True)

    def remove(self, workspace: Workspace, force: bool = False) -> None:
        path = workspace.path
        checks = _Checks(self._repo, path.parent, self._base, self._orca_remove)
        # git-worktree refuses the main checkout and a lane without a worktree itself.
        if workspace.mode != "none" and path.exists() and not self._local._is_main_checkout(path):
            marker = self._marker(path)
            if marker is None or (marker.get("mode"), marker.get("branch")) != (workspace.mode, workspace.branch):
                raise PortError(f"{path} is not the Orca worktree bosun made for this lane; it stays")
            if not force and (self._git_dir(path) / HOLD).exists():
                raise PortError(f"{path} stays for you to look at: its setup did not succeed")
        checks.remove(workspace, force=force)

    def list(self) -> list[Workspace]:
        result = self._orca(["worktree", "list", "--repo", f"path:{self._repo}", "--limit", str(LIMIT)])
        listed = rows(result, "worktrees")
        if result.get("truncated"):
            raise PortError(f"orca: `worktree list` gave only part of the worktrees (limit {LIMIT})")
        found: list[Workspace] = []
        for row in listed:
            path = Path(str(row.get("path") or ""))
            if not row.get("path") or not path.is_dir() or self._local._is_main_checkout(path):
                continue
            marker = self._marker(path)
            if marker is None:
                continue
            base = str(marker.get("base") or self._base)
            if marker.get("mode") == "commit":
                head = self._git("rev-parse", "HEAD", cwd=path).strip()
                found.append(Workspace(path=path, branch="", base=base, mode="commit", commit=head))
            else:
                found.append(Workspace(path=path, branch=str(marker.get("branch") or ""), base=base))
        return found

    # -- internals ---------------------------------------------------------
    def _git(self, *args: str, cwd: Path | None = None) -> str:
        return self._local._git(*args, cwd=cwd)

    def _orca(self, argv: list[str], timeout: float = TIMEOUT) -> dict:
        return run_orca(self._runner, argv, timeout, environment=self._environment, program=self._program)

    def _require_repo(self) -> None:
        try:
            self._orca(["repo", "show", "--repo", f"path:{self._repo}"])
        except OrcaError as e:
            raise PortError(f"{e.reason}; if Orca does not have this project yet, add it with "
                            f"`{self._program} repo add --path {self._repo}`") from None

    def _create_detached(self, request: LaneRequest, branch: str) -> Workspace:
        commit = request.commit or ""
        if not re.fullmatch(r"[0-9a-fA-F]{4,64}", commit):
            raise PortError(f"commit {commit!r} is not a commit sha")
        self._git("fetch", "origin")
        try:
            sha = self._git("rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}").strip()
        except PortError:
            raise PortError(f"commit {commit} is not in {self._repo} or on origin; push it first") from None

        def check(path: Path) -> None:
            if self._git("rev-parse", "HEAD", cwd=path).strip() != sha:
                raise PortError(f"Orca did not check out {sha}")
            made = self._branch_of(path)
            if made not in ("", branch):
                raise PortError(f"Orca made the branch {made}, not {branch}")
            self._git("checkout", "--quiet", "--detach", sha, cwd=path)
            if made:  # new, ours and at the commit under review: nothing on it to lose
                self._git("branch", "-D", made)
            self._mark(path, mode="commit", branch="", base=self._base)

        path = self._make(request, branch, sha, check)
        return Workspace(path=path, branch="", base=self._base, created=True, mode="commit", commit=sha)

    def _make(self, request: LaneRequest, branch: str, start: str, check) -> Path:
        """`worktree create`, then `check(path)`. What Orca made is removed again when the check fails; else
        the sidebar is told."""
        branches, worktrees = self._branches(), self._worktrees()
        parent = self._parent(request)
        result = self._orca(["worktree", "create", "--repo", f"path:{self._repo}", "--name", branch,
                             "--branch", branch, "--base-branch", start, "--setup", "run",
                             "--parent-worktree", parent],
                            CREATE_TIMEOUT)
        if result.get("warning"):  # e.g. Orca could not write or start the setup
            warn(f"Orca: {result['warning']}")
        made = result.get("worktree")
        where = made.get("path") if isinstance(made, dict) else None
        path = Path(str(where or ""))
        # Only a checkout of this repo that was not there before is ours to use, or to remove.
        if not where or path.resolve() in worktrees or path.resolve() not in self._worktrees():
            raise PortError(f"orca: `worktree create` gave no new worktree of {self._repo} "
                            f"(got {where or 'no path'}); check `{self._program} worktree list`")
        try:
            check(path)
        except PortError as e:
            raise PortError(f"{e.reason}{self._discard(path, branches)}") from None
        self._sidebar.opened(request, path)
        return path

    def _discard(self, path: Path, branches: set[str]) -> str:
        """Remove a worktree just made, with its branch if that is new too; "" or why it stayed."""
        try:
            branch = self._branch_of(path)
            self._orca_remove(path, True)
            if branch and branch not in branches and self._local._branch_exists(branch):
                self._git("branch", "-D", branch)
        except PortError as e:
            return f"; the worktree {path} stays: {e.reason}"
        return ""

    def _orca_remove(self, path: Path, force: bool) -> None:
        """`worktree rm`. It keeps the branch: bosun deletes that itself, under git-worktree's rules."""
        result = self._orca(["worktree", "rm", "--worktree", f"path:{path}", *(["--force"] if force else [])],
                            REMOVE_TIMEOUT)
        if result.get("removed") is not True:
            raise PortError(f"orca: `worktree rm` did not confirm that {path} was removed")

    def _parent(self, request: LaneRequest) -> str:
        """Selector of the Orca worktree the lane nests under: the starter's terminal's (the coordinator's),
        if Orca knows it, else the project's main checkout, where the coordinator runs. Orca looks it up in
        the lane's own environment, as it does `--repo`. Only nesting in Orca's sidebar depends on it, so
        no failure here stops a lane."""
        main = f"path:{self._repo}"
        if request.parent is None:
            return main
        try:
            terminals = rows(self._orca(["terminal", "list", "--limit", str(LIMIT)]), "terminals")
        except PortError:
            return main
        found = next((str(t["worktreeId"]) for t in terminals
                      if t.get("handle") == request.parent.address and t.get("worktreeId")), None)
        return f"id:{found}" if found else main

    def _branches(self) -> set[str]:
        return set(self._git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").split())

    def _worktrees(self) -> set[Path]:
        lines = self._git("worktree", "list", "--porcelain").splitlines()
        return {Path(line.removeprefix("worktree ")).resolve() for line in lines if line.startswith("worktree ")}

    def _branch_of(self, path: Path) -> str:
        """The branch checked out at `path`; "" when detached."""
        if not self._local._run_ok("symbolic-ref", "-q", "HEAD", cwd=path):
            return ""
        return self._git("symbolic-ref", "HEAD", cwd=path).strip().removeprefix("refs/heads/")

    def _git_dir(self, path: Path) -> Path:
        return Path(self._git("rev-parse", "--absolute-git-dir", cwd=path).strip())

    def _mark(self, path: Path, **what: str) -> None:
        try:
            (self._git_dir(path) / MARKER).write_text(json.dumps(what) + "\n")
        except OSError as e:
            raise PortError(f"could not mark {path} as bosun's: {e}") from None

    def _marker(self, path: Path) -> dict | None:
        try:
            found = json.loads((self._git_dir(path) / MARKER).read_text())
        except (OSError, ValueError, PortError):
            return None
        return found if isinstance(found, dict) else None
