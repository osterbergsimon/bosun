"""Orca adapter: the Orchestrator and Workspace ports over Orca's CLI (`orca-server` on a box,
`orca-ide` on a desktop)."""

from __future__ import annotations

from .orchestrator import OrcaOrchestrator, OrcaResult, subprocess_runner
from .workspace import OrcaWorktreeProvider

API = {"Orchestrator": 1, "Workspace": 1}

__all__ = ["API", "OrcaOrchestrator", "OrcaResult", "OrcaWorktreeProvider", "register", "subprocess_runner"]


def register(registry) -> None:
    registry.add("Orchestrator", "orca", OrcaOrchestrator)
    registry.add("Workspace", "orca-worktree", OrcaWorktreeProvider)
