"""Harness for opencode: an interactive session (`opencode mini`), never `run`, never `--auto`. That does
not make it ask: opencode's own permission config applies, and its default runs shell commands unprompted.

`mini` is the interactive interface that takes a model on the command line. `--standalone` gives the
session its own server: with the shared background service the agent's commands would run outside the
lane's terminal, without its environment or any wrapper.

There is no default model: it comes only from a tier's "opencode:<provider>/<model>". There is no
system prompt flag, so a persona leads the first message."""

from __future__ import annotations

from typing import Mapping, Sequence

from ..errors import PortError
from ..model import LaneHandle, LaneRequest, LaunchSpec, Workspace


class OpencodeHarness:
    def __init__(self, tiers: Mapping[str, str] | None = None, extra_args: Sequence[str] = ()) -> None:
        self._table = dict(tiers or {})
        self._extra = tuple(extra_args)

    def requires(self) -> list[str]:
        """Optional: the programs `bosun doctor` checks for."""
        return ["opencode"]

    def tiers(self) -> dict[str, str]:
        out = {}
        for tier, entry in self._table.items():
            harness, _, model = entry.partition(":")
            if harness == "opencode" and model:
                out[tier] = model
        return out

    def launch(self, request: LaneRequest, persona: str, task: str, workspace: Workspace) -> LaunchSpec:
        entry = self._table.get(request.tier, "none")
        model = self.tiers().get(request.tier)
        if model is None:
            raise PortError(f"opencode: tier {request.tier!r} is mapped to {entry!r}, not an opencode model")
        provider, _, name = model.partition("/")
        if not (provider and name):
            raise PortError(f"opencode: tier {request.tier!r} is mapped to {entry!r}; "
                            f'name the model as "opencode:<provider>/<model>"')
        first = f"Read {request.brief} and do what it says." if request.brief else task
        if persona.strip():
            first = f"{persona.rstrip()}\n\n{first}"
        argv = ("opencode", "mini", "--standalone", "--model", model, *self._extra)
        return LaunchSpec(argv=argv, cwd=workspace.path, name=request.lane_id,
                          machine=workspace.machine, task=first, parent=request.parent)

    def resume(self, handle: LaneHandle) -> LaunchSpec | None:
        # Not supported: `--session` needs the opencode session id, which bosun does not record.
        return None
