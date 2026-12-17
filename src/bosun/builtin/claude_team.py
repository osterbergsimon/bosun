"""Harness for a Claude Code agent team: the lane's agent is the team lead, with in-process teammates in the
lane's worktree (docs/research/agent-teams.md). Optional and off: a project gets it only by mapping a tier,
normally `team`, to `claude-team:<lead>+<teammates>`."""

from __future__ import annotations

from pathlib import Path

from ..errors import PortError
from ..model import LaneRequest, Workspace
from .claude import ClaudeHarness, pretool_hooks

TEAMS_ENV = "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"
TEAMMATE_MODEL_ENV = "CLAUDE_CODE_SUBAGENT_MODEL"
GUARD_SCRIPT = Path(__file__).with_name("claude_team_guard.py")  # placed in the lane folder by spec.files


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
        worktree, so only the lead may write git state. It denies a teammate's git writes and passes the
        lead's calls untouched; placed or refused by `placed_hook`."""
        files, script = self.placed_hook(GUARD_SCRIPT, "teammate guard", request, workspace)
        return files, pretool_hooks("*", script)

    def model_settings(self, model: str) -> tuple[str, dict]:
        lead, plus, teammates = model.partition("+")
        if not lead or (plus and (not teammates or "+" in teammates)):
            raise PortError(f"{self.name}: {model!r} is not <lead> or <lead>+<teammates>")
        env = {TEAMS_ENV: "1"}
        if teammates:
            env[TEAMMATE_MODEL_ENV] = teammates
        return lead, {"env": env, "teammateMode": "in-process"}
