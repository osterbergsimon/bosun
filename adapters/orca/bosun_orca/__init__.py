"""Orca adapter: the Orchestrator port over `orca-ide` (Orca IDE's CLI)."""

from __future__ import annotations

from .orchestrator import OrcaOrchestrator, OrcaResult, subprocess_runner

API = {"Orchestrator": 1}

__all__ = ["API", "OrcaOrchestrator", "OrcaResult", "register", "subprocess_runner"]


def register(registry) -> None:
    registry.add("Orchestrator", "orca", OrcaOrchestrator)
