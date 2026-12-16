"""Harness for Claude Code: an interactive session, never print mode, never a permission bypass."""

from __future__ import annotations

import json
import os
import shlex
import shutil
from pathlib import Path
from typing import Mapping, Sequence

from ..errors import PortError
from ..model import LaneHandle, LaneRequest, LaunchSpec, Workspace
from ..pipeline import LANE_DIR, inbox_dir


HOOK_SCRIPT = Path(__file__).with_name("claude_inbox_hook.py")  # placed in the lane folder by spec.files
WAIT_TIMEOUT = 3600  # seconds Claude Code lets the Stop waiter run; the script stops itself before


def inbox_settings(script: Path, inbox: Path) -> dict:
    """The `--settings` hooks that make Claude Code read a lane's inbox with the hook script at `script`
    (both paths as seen where the lane runs). They add to the owner's own hooks, never replace them."""
    def cmd(*args: str) -> str:
        return shlex.join(["python3", str(script), *args])
    drain = lambda event: {"type": "command", "command": cmd("drain", event, str(inbox)), "timeout": 30}  # noqa: E731
    return {"hooks": {
        "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": cmd("mark", str(inbox)),
                                                   "timeout": 30}]}],
        "PostToolUse": [{"matcher": "*", "hooks": [drain("PostToolUse")]}],
        "UserPromptSubmit": [{"hooks": [drain("UserPromptSubmit")]}],
        "Stop": [{"hooks": [{"type": "command", "command": cmd("wait", str(inbox)), "asyncRewake": True,
                             "timeout": WAIT_TIMEOUT}]}],
    }}


def merge_hooks(a: dict, b: dict) -> dict:
    """Two `--settings` "hooks" tables as one: each event's matcher groups, a's first."""
    return {event: [*a.get(event, []), *b.get(event, [])] for event in dict.fromkeys([*a, *b])}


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
    name = "claude"  # the "harness" part of the tier entries and models this class launches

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
            if harness == self.name and model:
                out[tier] = model
        return out

    def inbox(self, request: LaneRequest, workspace: Workspace) -> bool:
        """Optional: the session reads its lane's inbox through hooks (`claude_inbox_hook.py`), placed
        with `spec.files`. Not for a lane in the main checkout, where the pipeline places no files, nor
        for the coordinator, whose start places none either, nor on this machine without python3 to run
        the script: their messages stay typed. On another machine python3 is not checked (see
        docs/architecture.md)."""
        if workspace.mode == "none" or request.role == "coordinator":
            return False
        if request.model is None and request.tier not in self.tiers():
            return False
        return workspace.machine is not None or shutil.which("python3") is not None

    def launch(self, request: LaneRequest, persona: str, task: str, workspace: Workspace) -> LaunchSpec:
        if request.model is not None:
            harness, _, model = request.model.partition(":")
            if harness != self.name or not model:
                raise PortError(f"{self.name}: {request.model!r} is not a {self.name} model")
        else:
            entry = self._table.get(request.tier, "none")
            model = self.tiers().get(request.tier)
            if model is None:
                raise PortError(f"{self.name}: tier {request.tier!r} is mapped to {entry!r}, "
                                f"not a {self.name} model")
        model, settings = self.model_settings(model)
        argv = ["claude", "--model", model, *self._extra]
        first = f"Read {request.brief} and do what it says." if request.brief else task
        files = {}
        if self.inbox(request, workspace):
            rel = LANE_DIR / request.lane_id / HOOK_SCRIPT.name
            files[str(rel)] = HOOK_SCRIPT.read_text()
            settings = {**settings, **inbox_settings(Path(workspace.path) / rel,
                                                     inbox_dir(workspace.path, request.lane_id))}
        more_files, hooks = self.lane_hooks(request, workspace)
        if hooks:
            files.update(more_files)
            settings = {**settings, "hooks": merge_hooks(settings.get("hooks", {}), hooks)}
        if settings:
            argv += ["--settings", json.dumps(settings, separators=(",", ":"))]
        if persona.strip():
            argv += ["--append-system-prompt", persona]
        return LaunchSpec(argv=tuple(argv), cwd=workspace.path, name=request.lane_id,
                          machine=workspace.machine, task=first, parent=request.parent, files=files)

    def model_settings(self, model: str) -> tuple[str, dict]:
        """For subclasses: the `--model` value for a model string, and the `--settings` keys it adds
        (besides the inbox hooks). Raises PortError for a string this harness cannot run."""
        return model, {}

    def lane_hooks(self, request: LaneRequest, workspace: Workspace) -> tuple[dict[str, str], dict]:
        """For subclasses: `spec.files` and `--settings` hooks the lane adds besides the inbox's."""
        return {}, {}

    def resume(self, handle: LaneHandle) -> LaunchSpec | None:
        # Not supported yet: `claude --resume` needs the Claude session id, which bosun does not
        # record (the handle is orchestrator-opaque). The core falls back to a fresh launch.
        return None
