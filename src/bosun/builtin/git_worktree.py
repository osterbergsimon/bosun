"""Workspace provider: one git worktree per lane, branched from origin/<base>."""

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

    def _branch_name(self, request: LaneRequest) -> str:
        lane = _safe(request.lane_id)
        slug = _slug(request.issue)
        if not lane:
            raise PortError(f"lane id {request.lane_id!r} has no usable characters")
        return f"{lane}-{slug}" if slug and slug != lane.lower() else lane

    # -- Workspace port ----------------------------------------------------
    def create(self, request: LaneRequest) -> Workspace:
        branch = self._branch_name(request)
        project = _safe(request.project)
        if not project:
            raise PortError(f"project {request.project!r} has no usable characters")
        path = self._root / project / _safe(request.lane_id)
        if path.exists():
            raise PortError(f"workspace path already exists: {path}")
        self._git("fetch", "origin", self._base)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._git("worktree", "add", str(path), "-b", branch, f"origin/{self._base}")
        return Workspace(path=path, branch=branch, base=self._base, created=True)

    def remove(self, workspace: Workspace, force: bool = False) -> None:
        path = workspace.path
        if not force:
            if path.exists():
                if self._git("status", "--porcelain", cwd=path).strip():
                    raise PortError(f"workspace {path} has uncommitted changes; use force to discard")
            ahead = self._git("rev-list", "--count", f"origin/{workspace.base}..{workspace.branch}").strip()
            if ahead != "0":
                raise PortError(
                    f"branch {workspace.branch} has {ahead} commit(s) not on origin/{workspace.base}; use force to discard"
                )
        if path.exists():
            args = ["worktree", "remove", str(path)]
            if force:
                args.insert(2, "--force")
            self._git(*args)
        else:
            self._git("worktree", "prune")
        self._git("branch", "-D", workspace.branch)

    def list(self) -> list[Workspace]:
        out = self._git("worktree", "list", "--porcelain")
        root = self._root.resolve()
        found: list[Workspace] = []
        for block in out.strip().split("\n\n"):
            fields = dict(line.split(" ", 1) if " " in line else (line, "") for line in block.splitlines())
            if "worktree" not in fields or "branch" not in fields:
                continue
            path = Path(fields["worktree"])
            if root not in path.resolve().parents:
                continue
            branch = fields["branch"].removeprefix("refs/heads/")
            found.append(Workspace(path=path, branch=branch, base=self._base))
        return found
