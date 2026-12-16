"""Harness for a Claude Code agent team: the lane's agent is the team lead, with in-process teammates in the
lane's worktree (docs/research/agent-teams.md). Optional and off: a project gets it only by mapping a tier,
normally `team`, to `claude-team:<lead>+<teammates>`."""

from __future__ import annotations

import shlex
import shutil
from pathlib import Path

from ..errors import PortError
from ..model import LaneRequest, Workspace
from ..pipeline import LANE_DIR
from .claude import ClaudeHarness

TEAMS_ENV = "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"
TEAMMATE_MODEL_ENV = "CLAUDE_CODE_SUBAGENT_MODEL"
GUARD_SCRIPT = Path(__file__).with_name("claude_team_guard.py")  # placed in the lane folder by spec.files


def guard_hooks(script: Path) -> dict:
    """The `--settings` hooks that run the teammate guard (at `script`, as seen where the lane runs) before
    every tool call: it denies a teammate's git writes and passes the lead's calls untouched."""
    command = shlex.join(["python3", str(script)])
    return {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": command, "timeout": 30}]}]}


class ClaudeTeamHarness(ClaudeHarness):
    """Launches as `claude` does, plus agent teams on and teammates in-process, in the one `--settings`.

    `--settings` outranks a user-level `"0"` for the teams switch; the env var alone would not. In-process,
    never split panes: those start a terminal server of their own that closing the lane does not stop.
    The model is `<lead>` or `<lead>+<teammates>` (`opus+sonnet`); the second sets the teammates' model."""

    name = "claude-team"

    def default_tiers(self) -> dict[str, str]:
        return {**super().default_tiers(), "team": "none"}

    def requires(self) -> list[str]:
        return [*super().requires(), "python3"]

    def lane_hooks(self, request: LaneRequest, workspace: Workspace) -> tuple[dict[str, str], dict]:
        """The teammate guard (`claude_team_guard.py`), in every team lane: teammates share the lane's
        worktree, so only the lead may write git state. Placed in the lane folder like the inbox hook; in
        the main checkout, where no files are placed, run from bosun's own copy on this machine. A lane
        that cannot run the guard is refused rather than started without it."""
        if workspace.machine is None and shutil.which("python3") is None:
            raise PortError(f"{self.name}: the teammate guard needs python3 on this machine")
        if workspace.mode != "none":
            rel = LANE_DIR / request.lane_id / GUARD_SCRIPT.name
            return {str(rel): GUARD_SCRIPT.read_text()}, guard_hooks(Path(workspace.path) / rel)
        if workspace.machine is None:
            return {}, guard_hooks(GUARD_SCRIPT)
        raise PortError(f"{self.name}: a team lane on {workspace.machine} needs a worktree for its teammate guard")

    def model_settings(self, model: str) -> tuple[str, dict]:
        lead, plus, teammates = model.partition("+")
        if not lead or (plus and (not teammates or "+" in teammates)):
            raise PortError(f"{self.name}: {model!r} is not <lead> or <lead>+<teammates>")
        env = {TEAMS_ENV: "1"}
        if teammates:
            env[TEAMMATE_MODEL_ENV] = teammates
        return lead, {"env": env, "teammateMode": "in-process"}
