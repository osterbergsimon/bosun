"""Implementations that ship with the core."""

from __future__ import annotations

from .beads import BeadsTracker
from .git_worktree import GitWorktreeProvider
from .claude import ClaudeHarness
from .gates import CleanCheckout, LaneCap
from .headless import HeadlessOrchestrator
from .ledger import Ledger


def register_builtins(registry) -> None:
    registry.add("Orchestrator", "headless", HeadlessOrchestrator)
    registry.add("Tracker", "beads", BeadsTracker)
    registry.add("Workspace", "git-worktree", GitWorktreeProvider)
    registry.add("Harness", "claude", ClaudeHarness)
    registry.add_gate("clean-checkout", CleanCheckout)
    registry.add_gate("lane-cap", LaneCap)
    registry.add_hook("ledger", Ledger)
