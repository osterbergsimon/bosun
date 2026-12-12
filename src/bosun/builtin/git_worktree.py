"""Workspace provider: one git worktree per lane, by the request's workspace mode.

branch: a new worktree on a new branch from origin/<base>. commit: a detached worktree at the commit
under review, no branch; removed only when it is still a detached checkout under the root with no
tracked changes (untracked files, such as build output, go with it).
none: the main checkout itself; nothing is created and nothing is ever removed."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from ..errors import PortError
from ..model import LaneRequest, Workspace

DEFAULT_ROOT = Path("~/.local/share/bosun/worktrees")


def _slug(text: str, limit: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit].strip("-")


def _safe(text: str) -> str:
    """A path/branch component: no separators, no leading dots or dashes."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).lstrip(".-")


def branch_name(request: LaneRequest) -> str:
    """The lane's branch: <lane>-<issue slug>, or the lane id alone when the slug says the same."""
    lane = _safe(request.lane_id)
    slug = _slug(request.issue)
    if not lane:
        raise PortError(f"lane id {request.lane_id!r} has no usable characters")
    return f"{lane}-{slug}" if slug and slug != lane.lower() else lane


class GitWorktreeProvider:
    def __init__(self, repo: str | Path, root: str | Path = DEFAULT_ROOT, base: str = "main") -> None:
        self._repo = Path(repo).expanduser()
        self._root = Path(root).expanduser()
        self._base = base

    def _git(self, *args: str, cwd: Path | None = None) -> str:
        try:
            p = subprocess.run(["git", *args], cwd=cwd or self._repo, capture_output=True, text=True, check=False)
        except FileNotFoundError:
            raise PortError("git: command not found") from None
        if p.returncode != 0:
            msg = " ".join((p.stderr or p.stdout).split())[:300]
            raise PortError(f"git {args[0]} failed: {msg}")
        return p.stdout

    def _lane_path(self, request: LaneRequest) -> Path:
        project = _safe(request.project)
        if not project:
            raise PortError(f"project {request.project!r} has no usable characters")
        lane = _safe(request.lane_id)
        if not lane:
            raise PortError(f"lane id {request.lane_id!r} has no usable characters")
        path = self._root / project / lane
        if path.exists():
            raise PortError(f"workspace path already exists: {path}")
        return path

    # -- Workspace port ----------------------------------------------------
    def create(self, request: LaneRequest) -> Workspace:
        if request.machine is not None:
            raise PortError(f"the git-worktree provider makes workspaces on this machine only, not on {request.machine}")
        if request.workspace == "none":
            return Workspace(path=self._repo, branch="", base=self._base, created=False, mode="none")
        if request.workspace == "commit":
            return self._create_detached(request)
        branch = branch_name(request)
        path = self._lane_path(request)
        base = request.base or self._base
        self._git("fetch", "origin", base)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._git("worktree", "add", str(path), "-b", branch, f"origin/{base}")
        return Workspace(path=path, branch=branch, base=base, created=True)

    def _create_detached(self, request: LaneRequest) -> Workspace:
        commit = request.commit or ""
        if not re.fullmatch(r"[0-9a-fA-F]{4,64}", commit):
            raise PortError(f"commit {commit!r} is not a commit sha")
        path = self._lane_path(request)
        self._git("fetch", "origin")
        try:
            sha = self._git("rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}").strip()
        except PortError:
            raise PortError(f"commit {commit} is not in {self._repo} or on origin; push it first") from None
        path.parent.mkdir(parents=True, exist_ok=True)
        self._git("worktree", "add", "--detach", str(path), sha)
        return Workspace(path=path, branch="", base=self._base, created=True, mode="commit", commit=sha)

    def _is_main_checkout(self, path: Path) -> bool:
        try:
            return path.resolve() == self._repo.resolve()
        except OSError:
            return False

    def remove(self, workspace: Workspace, force: bool = False) -> None:
        path = workspace.path
        if self._is_main_checkout(path):
            raise PortError(f"{path} is the main checkout; bosun never removes it")
        if workspace.mode == "none":
            raise PortError(f"workspace {path} is not one bosun created; nothing to remove")
        if workspace.mode == "commit":
            self._remove_detached(workspace)
            return
        # The merge step may already have deleted the local branch; a missing branch is done, not an error,
        # but only once the work it held is shown to be elsewhere (see _check_branchless).
        branch_exists = self._branch_exists(workspace.branch)
        unborn = False
        if not branch_exists and path.exists():
            unborn = not self._run_ok("rev-parse", "--verify", "--quiet", "HEAD", cwd=path)
        if not force:
            if not branch_exists:
                if path.exists():
                    self._check_branchless(workspace, unborn)
            else:
                if path.exists() and self._git("status", "--porcelain", cwd=path).strip():
                    raise PortError(f"workspace {path} has uncommitted changes; use force to discard")
                ahead = self._git("rev-list", "--count", f"origin/{workspace.base}..{workspace.branch}").strip()
                if ahead != "0":
                    raise PortError(
                        f"branch {workspace.branch} has {ahead} commit(s) not on origin/{workspace.base}; use force to discard"
                    )
        if path.exists():
            args = ["worktree", "remove", str(path)]
            if force or unborn:  # an unborn HEAD lists every file as staged; _check_branchless proved it is base
                args.insert(2, "--force")
            self._git(*args)
        else:
            self._git("worktree", "prune")
        if branch_exists:
            self._git("branch", "-D", workspace.branch)

    def _check_branchless(self, workspace: Workspace, unborn: bool) -> None:
        """Refuse a non-force remove of a worktree whose branch is gone unless its work is provably
        elsewhere. Unborn HEAD (the ref was deleted under it): the index must equal origin/<base>, with
        no unstaged or untracked files. Otherwise HEAD must be clean and every commit on some remote."""
        path, base = workspace.path, f"origin/{workspace.base}"
        dirty = f"workspace {path} has uncommitted changes and its branch {workspace.branch} is gone; use force to discard"
        if unborn:
            if not self._run_ok("diff", "--cached", "--quiet", base, "--", cwd=path):
                raise PortError(f"workspace {path} holds work not on {base} and its branch "
                                f"{workspace.branch} is gone; use force to discard")
            if not self._run_ok("diff", "--quiet", cwd=path) or self._git(
                    "ls-files", "--others", "--exclude-standard", cwd=path).strip():
                raise PortError(dirty)
            return
        if self._git("status", "--porcelain", cwd=path).strip():
            raise PortError(dirty)
        self._refresh_remotes(f"workspace {path}", f"its branch {workspace.branch} is gone; use force to discard")
        extra = self._git("rev-list", "--count", "HEAD", "--not", "--remotes", cwd=path).strip()
        if extra != "0":
            raise PortError(f"workspace {path} has {extra} commit(s) not pushed anywhere and its branch "
                            f"{workspace.branch} is gone; use force to discard")

    def _refresh_remotes(self, what: str, then: str) -> None:
        """Make refs/remotes/* match the remotes as they are now (fetch every remote, pruning deleted
        branches), so a stale remote-tracking ref never counts as "on a remote". Unreachable: refuse."""
        try:
            self._git("fetch", "--all", "--prune", "--quiet")
        except PortError as e:
            raise PortError(f"cannot check that the commits of {what} are on a remote ({e.reason}); {then}") from None

    def _branch_exists(self, branch: str) -> bool:
        """True when refs/heads/<branch> exists. Exit 1 from --quiet means no such ref; anything else raises."""
        try:
            p = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
                               cwd=self._repo, capture_output=True, text=True, check=False)
        except FileNotFoundError:
            raise PortError("git: command not found") from None
        if p.returncode == 0:
            return True
        if p.returncode == 1 and not p.stderr.strip():
            return False
        raise PortError(f"git rev-parse failed: {' '.join((p.stderr or p.stdout).split())[:300]}")

    def _remove_detached(self, workspace: Workspace) -> None:
        """Remove a review checkout. The caller's force never applies: a checkout that is on a branch,
        outside the root, holding tracked changes or commits found nowhere else is refused, with the
        reason. Untracked files are not work (a review changes no tracked files) and are deleted."""
        path = workspace.path
        try:
            inside = self._root.resolve() in path.resolve().parents
        except OSError:
            inside = False
        if not inside:
            raise PortError(f"{path} is not under {self._root}; bosun did not create it, so it stays")
        if not path.exists():
            self._git("worktree", "prune")
            return
        if self._git("rev-parse", "--show-toplevel", cwd=path).strip() != str(path.resolve()):
            raise PortError(f"{path} is not a worktree of its own; it stays")
        if self._run_ok("symbolic-ref", "-q", "HEAD", cwd=path):
            raise PortError(f"{path} is on a branch, not the detached review checkout; it stays")
        if self._git("status", "--porcelain", "--untracked-files=no", cwd=path).strip():
            raise PortError(f"review checkout {path} has uncommitted changes; it stays")
        # HEAD still at the commit under review holds nothing of its own: no remote needed to see that.
        if not workspace.commit or self._git("rev-list", "--count", "HEAD", "--not", workspace.commit,
                                             cwd=path).strip() != "0":
            self._refresh_remotes(f"review checkout {path}", "it stays")
        keep = ["--not", "--remotes"] + ([workspace.commit] if workspace.commit else [])
        extra = self._git("rev-list", "--count", "HEAD", *keep, cwd=path).strip()
        if extra != "0":
            raise PortError(f"review checkout {path} has {extra} commit(s) not pushed anywhere; it stays")
        self._git("worktree", "remove", "--force", str(path))  # git counts untracked files as dirty

    def _run_ok(self, *args: str, cwd: Path) -> bool:
        try:
            p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
        except FileNotFoundError:
            raise PortError("git: command not found") from None
        return p.returncode == 0

    def list(self) -> list[Workspace]:
        out = self._git("worktree", "list", "--porcelain")
        root = self._root.resolve()
        found: list[Workspace] = []
        for block in out.strip().split("\n\n"):
            fields = dict(line.split(" ", 1) if " " in line else (line, "") for line in block.splitlines())
            if "worktree" not in fields or not ("branch" in fields or "detached" in fields):
                continue
            path = Path(fields["worktree"])
            if root not in path.resolve().parents:
                continue
            if "detached" in fields:
                found.append(Workspace(path=path, branch="", base=self._base, mode="commit",
                                       commit=fields.get("HEAD")))
                continue
            branch = fields["branch"].removeprefix("refs/heads/")
            found.append(Workspace(path=path, branch=branch, base=self._base))
        return found
