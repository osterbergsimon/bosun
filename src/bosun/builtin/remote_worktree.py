"""Workspaces on another machine: a clone of origin there, and one worktree per lane in it.

Every command runs on the target through the orchestrator's optional `run_command` (no orchestrator is
named here). Origin is the only state the two machines share: the clone is made from the URL this
project's main checkout has for `origin`, and reused by later lanes of the project on that machine.

Layout on the target, under its home folder:
  .local/share/bosun/clones/<project>             the clone (no checkout of its own)
  .local/share/bosun/worktrees/<project>/<lane>   the lane's worktree, on a new branch from origin/<base>

Only `branch` workspaces (builder, debugger) can be placed there. Removing one follows the rules of the
git-worktree provider: without force, a worktree with uncommitted changes, or a branch with commits not on
origin/<base>, is refused; a worktree whose branch is gone must be clean with every commit on a remote."""

from __future__ import annotations

import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

from ..errors import PortError
from ..model import CommandResult, LaneRequest, Workspace
from .git_worktree import _safe, branch_name

CLONES = ".local/share/bosun/clones"
QUICK = 60.0  # seconds for a command that only reads or changes refs
LONG = 600.0  # seconds for a clone or a fetch; past it the open is refused with what to run by hand


def _said(res: CommandResult) -> str:
    return " ".join((res.stderr or res.stdout).split())[:300] or f"exit {res.returncode}"


class RemoteWorktreeProvider:
    """A Workspace provider for lanes whose request names a machine. `orchestrator` is the one that
    starts the lane: it reaches the machine."""

    def __init__(self, orchestrator: Any, repo: str | Path, project: str, base: str = "main") -> None:
        self._orch = orchestrator
        self._repo = Path(repo).expanduser()
        self._project = _safe(project)
        self._base = base

    def requires(self) -> list[str]:
        """Programs a workspace needs on the target machine."""
        return ["git"]

    # -- running there -----------------------------------------------------
    def _run(self, machine: str, argv: list[str], timeout: float = QUICK) -> CommandResult:
        run = getattr(self._orch, "run_command", None)
        if not callable(run):
            raise PortError(f"the orchestrator cannot run commands on {machine}")
        res = run(machine, argv, timeout)
        if res.returncode == 127:
            raise PortError(f"{argv[0]}: not found on {machine}'s PATH")
        return res

    def _git(self, machine: str, *args: str, timeout: float = QUICK) -> str:
        res = self._run(machine, ["git", *args], timeout)
        if res.returncode != 0:
            verb = next((a for a in args if not a.startswith("-") and "/" not in a), args[0])
            raise PortError(f"git {verb} on {machine} failed: {_said(res)}")
        return res.stdout

    def _ok(self, machine: str, *argv: str) -> bool:
        return self._run(machine, list(argv)).returncode == 0

    def _home(self, machine: str) -> PurePosixPath:
        res = self._run(machine, ["printenv", "HOME"])
        home = res.stdout.strip()
        if res.returncode != 0 or not home.startswith("/"):
            raise PortError(f"could not find the home folder on {machine}")
        return PurePosixPath(home)

    def _clone_path(self, machine: str) -> PurePosixPath:
        if not self._project:
            raise PortError("the project has no name usable as a folder")
        return self._home(machine) / CLONES / self._project

    def _origin(self) -> str:
        try:
            p = subprocess.run(["git", "remote", "get-url", "origin"], cwd=self._repo, capture_output=True,
                               text=True, check=False)
        except FileNotFoundError:
            raise PortError("git: command not found") from None
        url = p.stdout.strip()
        if p.returncode != 0 or not url:
            raise PortError(f"{self._repo} has no origin to clone on another machine")
        return url

    # -- Workspace port ----------------------------------------------------
    def create(self, request: LaneRequest) -> Workspace:
        machine = request.machine
        if machine is None:
            raise PortError("the remote worktree provider places workspaces on another machine only")
        if request.workspace != "branch":
            raise PortError(f"a {request.role} lane ({request.workspace} workspace) cannot run on another machine "
                            f"yet; only a lane on a new branch can")
        lane = _safe(request.lane_id)
        if not lane:
            raise PortError(f"lane id {request.lane_id!r} has no usable characters")
        branch = branch_name(request)
        url = self._origin()
        clone = self._clone_path(machine)
        path = clone.parent.parent / "worktrees" / self._project / lane
        if self._ok(machine, "test", "-e", str(path)):
            raise PortError(f"workspace path already exists on {machine}: {path}")
        self._ensure_clone(machine, clone, url, lane)
        base = request.base or self._base
        self._git(machine, "-C", str(clone), "fetch", "--quiet", "origin", base, timeout=LONG)
        self._git(machine, "-C", str(clone), "worktree", "add", "--quiet", str(path), "-b", branch,
                  f"origin/{base}")
        return Workspace(path=Path(str(path)), branch=branch, base=base, machine=machine, created=True)

    def _ensure_clone(self, machine: str, clone: PurePosixPath, url: str, lane: str) -> None:
        """Reuse the project's clone on `machine` when it is one of `url`; else clone it there. The first
        clone is made in a folder of this lane's own (`<clone>.tmp-<lane>`) and renamed into place, so two
        opens at once never touch each other's half-made clone; a failure removes only that folder. If
        another open put its clone in place meanwhile, that one is reused and this one removed."""
        if not self._ok(machine, "test", "-e", str(clone)):
            tmp = f"{clone}.tmp-{lane}"
            self._run(machine, ["rm", "-rf", tmp])  # left by an earlier open of this lane that was killed
            try:
                self._git(machine, "init", "--quiet", tmp)  # makes the folders; then fetch what is needed
                self._git(machine, "-C", tmp, "remote", "add", "origin", url)
                self._git(machine, "-C", tmp, "fetch", "--quiet", "origin", timeout=LONG)
            except PortError as e:
                self._run(machine, ["rm", "-rf", tmp])
                raise PortError(f"{e.reason}. If it ran out of time, clone it there once by hand "
                                f"(`git clone {url} {clone}`); later lanes reuse it") from None
            if self._ok(machine, "test", "-e", str(clone)) or not self._ok(machine, "mv", tmp, str(clone)):
                self._run(machine, ["rm", "-rf", tmp])  # another open got there first: use its clone
            # mv into a folder that appeared just before it puts ours inside that one: take it out again.
            self._run(machine, ["rm", "-rf", f"{clone}/{PurePosixPath(tmp).name}"])
        # The URL as configured: `remote get-url` shows it after url.<x>.insteadOf rewriting.
        got = self._run(machine, ["git", "-C", str(clone), "config", "--get", "remote.origin.url"])
        if got.returncode != 0:
            raise PortError(f"{clone} on {machine} is not a git clone; move it away or remove it")
        if got.stdout.strip() != url:
            raise PortError(f"{clone} on {machine} is a clone of {got.stdout.strip()}, not {url}; "
                            f"move it away or remove it")

    def remove(self, workspace: Workspace, force: bool = False) -> None:
        machine, path = workspace.machine, str(workspace.path)
        if machine is None:
            raise PortError(f"workspace {path} is on this machine, not another one")
        if workspace.mode != "branch":
            raise PortError(f"workspace {path} on {machine} is not a branch worktree; nothing to remove")
        clone = str(self._clone_path(machine))
        if not path.startswith(f"{PurePosixPath(clone).parent.parent}/worktrees/"):
            raise PortError(f"{path} on {machine} is not under bosun's worktrees there; bosun did not create it")
        exists = self._ok(machine, "test", "-d", path)
        branch_exists = self._ok(machine, "git", "-C", clone, "rev-parse", "--verify", "--quiet",
                                 f"refs/heads/{workspace.branch}")
        where = f"workspace {path} on {machine}"
        if not force:
            if exists and self._git(machine, "-C", path, "status", "--porcelain").strip():
                raise PortError(f"{where} has uncommitted changes; use force to discard")
            if branch_exists:
                ahead = self._git(machine, "-C", clone, "rev-list", "--count",
                                  f"origin/{workspace.base}..{workspace.branch}").strip()
                if ahead != "0":
                    raise PortError(f"branch {workspace.branch} on {machine} has {ahead} commit(s) not on "
                                    f"origin/{workspace.base}; use force to discard")
            elif exists:  # the branch is gone (deleted by a merge): its work must be on a remote
                try:
                    self._git(machine, "-C", path, "fetch", "--all", "--prune", "--quiet", timeout=LONG)
                except PortError as e:
                    raise PortError(f"cannot check that the commits of {where} are on a remote ({e.reason}); "
                                    f"its branch {workspace.branch} is gone; use force to discard") from None
                extra = self._git(machine, "-C", path, "rev-list", "--count", "HEAD", "--not", "--remotes").strip()
                if extra != "0":
                    raise PortError(f"{where} has {extra} commit(s) not pushed anywhere and its branch "
                                    f"{workspace.branch} is gone; use force to discard")
        if exists:
            self._git(machine, "-C", clone, "worktree", "remove", *(["--force"] if force else []), path)
        else:
            self._git(machine, "-C", clone, "worktree", "prune")
        if branch_exists:
            self._git(machine, "-C", clone, "branch", "-D", workspace.branch)

    def list(self) -> list[Workspace]:
        return []  # workspaces on other machines are known from the lane records only


class MachineWorkspaces:
    """Routes each workspace by machine: a request or workspace that names one goes to `remote`, the
    rest to `local` (the configured provider)."""

    def __init__(self, local: Any, remote: Any) -> None:
        self.local, self.remote = local, remote

    def requires(self) -> list[str]:
        return list(self.remote.requires())

    def create(self, request: LaneRequest) -> Workspace:
        return (self.local if request.machine is None else self.remote).create(request)

    def remove(self, workspace: Workspace, force: bool = False) -> None:
        (self.local if workspace.machine is None else self.remote).remove(workspace, force=force)

    def list(self) -> list[Workspace]:
        return self.local.list()
