"""Harness for Claude Code: an interactive session, never print mode, never a permission bypass."""

from __future__ import annotations

from typing import Mapping, Sequence

from ..errors import PortError
from ..model import LaneHandle, LaneRequest, LaunchSpec, Workspace


class ClaudeHarness:
    def __init__(self, tiers: Mapping[str, str] | None = None, extra_args: Sequence[str] = ()) -> None:
        self._table = dict(tiers or {})
        self._extra = tuple(extra_args)

    def tiers(self) -> dict[str, str]:
        out = {}
        for tier, entry in self._table.items():
            harness, _, model = entry.partition(":")
            if harness == "claude" and model:
                out[tier] = model
        return out

    def launch(self, request: LaneRequest, persona: str, task: str, workspace: Workspace) -> LaunchSpec:
        entry = self._table.get(request.tier, "none")
        model = self.tiers().get(request.tier)
        if model is None:
            raise PortError(f"claude: tier {request.tier!r} is mapped to {entry!r}, not a claude model")
        argv = ["claude", "--model", model, *self._extra]
        first = f"Read {request.brief} and do what it says." if request.brief else task
        if persona.strip():
            argv += ["--append-system-prompt", persona]
        return LaunchSpec(argv=tuple(argv), cwd=workspace.path, name=request.lane_id,
                          machine=workspace.machine, task=first, parent=request.parent)

    def resume(self, handle: LaneHandle) -> LaunchSpec | None:
        # Not supported yet: `claude --resume` needs the Claude session id, which bosun does not
        # record (the handle is orchestrator-opaque). The core falls back to a fresh launch.
        return None
