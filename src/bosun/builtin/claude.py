"""Harness for Claude Code: an interactive session, never print mode, never a permission bypass."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Mapping, Sequence

from ..errors import PortError
from ..model import LaneHandle, LaneRequest, LaunchSpec, Workspace


def claude_config_path() -> Path:
    """Where Claude Code keeps its own state, including folder trust: `$CLAUDE_CONFIG_DIR/.claude.json`
    when that is set, else `~/.claude.json`."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(base).expanduser() / ".claude.json" if base else Path.home() / ".claude.json"


def folder_trusted(repo: Path, config: Path | None = None) -> bool | None:
    """Has the owner accepted Claude Code's folder-trust dialog for this main checkout? Read-only.

    Claude Code keys trust on the git repository root and uses the main checkout's root for a worktree,
    so trusting the main checkout once covers every lane worktree; trusting a parent folder does not
    cover a repository inside it (docs/research/folder-trust.md). Trust accepted in the home directory
    is never saved. None: unknown (no or unreadable config)."""
    path = config or claude_config_path()
    try:
        projects = json.loads(path.read_text()).get("projects")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(projects, dict):
        return None
    repo = Path(repo).expanduser()
    if repo.resolve() == Path.home().resolve():
        return False
    for key in dict.fromkeys((str(repo), str(repo.resolve()))):
        entry = projects.get(key)
        if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
            return True
    return False


class ClaudeHarness:
    def __init__(self, tiers: Mapping[str, str] | None = None, extra_args: Sequence[str] = (),
                 config: str | Path | None = None) -> None:
        self._table = dict(tiers or {})
        self._extra = tuple(extra_args)
        self._config = Path(config).expanduser() if config else None

    def trust_problem(self, repo: Path) -> str | None:
        """Optional (not part of the port): a one-line owner action when an interactive session in this
        main checkout (or any worktree of it) would stop at Claude Code's folder-trust prompt. bosun
        never accepts trust itself."""
        if folder_trusted(repo, self._config) is not False:
            return None
        if Path(repo).expanduser().resolve() == Path.home().resolve():
            return (f"Claude Code never saves trust for the home directory ({repo}); "
                    f"move the project into a subfolder")
        return (f"Claude Code has not trusted {repo}: every agent there and in its lane worktrees would stop "
                f"at the trust prompt. Once, run `claude` in {repo} and accept the dialog")

    def default_tiers(self) -> dict[str, str]:
        """Optional: the tiers a project gets when claude is the machine's default harness."""
        return {"swift": "none", "standard": "claude:sonnet", "deep": "claude:opus", "top": "claude:opus"}

    def requires(self) -> list[str]:
        """Optional: the programs `bosun doctor` checks for."""
        return ["claude"]

    def skill_dirs(self) -> list[Path]:
        """Optional: where Claude Code reads skills (`bosun install` links them there)."""
        return [Path.home() / ".claude" / "skills"]

    def tiers(self) -> dict[str, str]:
        out = {}
        for tier, entry in self._table.items():
            harness, _, model = entry.partition(":")
            if harness == "claude" and model:
                out[tier] = model
        return out

    def launch(self, request: LaneRequest, persona: str, task: str, workspace: Workspace) -> LaunchSpec:
        entry = self._table.get(request.tier, "none")
        model = self.tiers().get(request.tier)
        if model is None:
            raise PortError(f"claude: tier {request.tier!r} is mapped to {entry!r}, not a claude model")
        argv = ["claude", "--model", model, *self._extra]
        first = f"Read {request.brief} and do what it says." if request.brief else task
        if persona.strip():
            argv += ["--append-system-prompt", persona]
        return LaunchSpec(argv=tuple(argv), cwd=workspace.path, name=request.lane_id,
                          machine=workspace.machine, task=first, parent=request.parent)

    def resume(self, handle: LaneHandle) -> LaunchSpec | None:
        # Not supported yet: `claude --resume` needs the Claude session id, which bosun does not
        # record (the handle is orchestrator-opaque). The core falls back to a fresh launch.
        return None
