"""Implementations that ship with the core."""

from __future__ import annotations

from .headless import HeadlessOrchestrator


def register_builtins(registry) -> None:
    registry.add("Orchestrator", "headless", HeadlessOrchestrator)
