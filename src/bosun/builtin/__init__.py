"""Implementations that ship with the core."""

from __future__ import annotations

from .beads import BeadsTracker
from .git_worktree import GitWorktreeProvider
from .claude import ClaudeHarness
from .claude_team import ClaudeTeamHarness
from .gates import CleanCheckout, LaneCap
from .headless import HeadlessOrchestrator
from .ledger import Ledger
from .opencode import OpencodeHarness

# The machine's default harness when its config names none. Its optional default_tiers() fill the tiers
# a project does not set.
DEFAULT_HARNESS = "claude"


def register_builtins(registry) -> None:
    registry.add("Orchestrator", "headless", HeadlessOrchestrator)
    registry.add("Tracker", "beads", BeadsTracker)
    registry.add("Workspace", "git-worktree", GitWorktreeProvider)
    registry.add("Harness", "claude", ClaudeHarness)
    registry.add("Harness", "claude-team", ClaudeTeamHarness)
    registry.add("Harness", "opencode", OpencodeHarness)
    registry.add_gate("clean-checkout", CleanCheckout)
    registry.add_gate("lane-cap", LaneCap)
    registry.add_hook("ledger", Ledger)
