"""Harness for a Claude Code agent team: the lane's agent is the team lead, with in-process teammates in the
lane's worktree (docs/research/agent-teams.md). Optional and off: a project gets it only by mapping a tier,
normally `team`, to `claude-team:<lead>+<teammates>`."""

from __future__ import annotations

from ..errors import PortError
from .claude import ClaudeHarness

TEAMS_ENV = "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"
TEAMMATE_MODEL_ENV = "CLAUDE_CODE_SUBAGENT_MODEL"


class ClaudeTeamHarness(ClaudeHarness):
    """Launches as `claude` does, plus agent teams on and teammates in-process, in the one `--settings`.

    `--settings` outranks a user-level `"0"` for the teams switch; the env var alone would not. In-process,
    never split panes: those start a terminal server of their own that closing the lane does not stop.
    The model is `<lead>` or `<lead>+<teammates>` (`opus+sonnet`); the second sets the teammates' model."""

    name = "claude-team"

    def default_tiers(self) -> dict[str, str]:
        return {**super().default_tiers(), "team": "none"}

    def model_settings(self, model: str) -> tuple[str, dict]:
        lead, plus, teammates = model.partition("+")
        if not lead or (plus and (not teammates or "+" in teammates)):
            raise PortError(f"{self.name}: {model!r} is not <lead> or <lead>+<teammates>")
        env = {TEAMS_ENV: "1"}
        if teammates:
            env[TEAMMATE_MODEL_ENV] = teammates
        return lead, {"env": env, "teammateMode": "in-process"}
