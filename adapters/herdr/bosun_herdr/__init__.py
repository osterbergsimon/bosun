"""Herdr adapter: the Orchestrator port over `hc` (herdr-core's CLI)."""

from __future__ import annotations

from .orchestrator import HcResult, HerdrOrchestrator, subprocess_runner

API = {"Orchestrator": 2}

__all__ = ["API", "HcResult", "HerdrOrchestrator", "register", "subprocess_runner"]


def register(registry) -> None:
    registry.add("Orchestrator", "herdr", HerdrOrchestrator)
