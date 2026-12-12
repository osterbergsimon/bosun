"""An in-memory Orchestrator for tests: no subprocesses, scripted events and statuses."""

from __future__ import annotations

import time
from collections import deque
from typing import Callable, Iterable

from ..errors import PortError
from ..model import AgentStatus, CommandResult, Event, LaneHandle, LaneStatus, LaunchSpec
from ..ports import CAPABILITIES, LABELS, PARENT_CHILD, PERSONA_TEMPLATES, REMOTE


class HeadlessOrchestrator:
    def __init__(self, capabilities: Iterable[str] | None = None) -> None:
        caps = CAPABILITIES if capabilities is None else frozenset(capabilities)
        unknown = caps - CAPABILITIES
        if unknown:
            raise ValueError(f"unknown capabilities: {', '.join(sorted(unknown))}")
        self._caps = frozenset(caps)
        self._count = 0
        self._specs: dict[str, LaunchSpec] = {}
        self._handles: dict[str, LaneHandle] = {}
        self._status: dict[str, AgentStatus] = {}
        self._parents: dict[str, str] = {}
        self._sent: dict[str, list[str]] = {}
        self._events: deque[Event] = deque()
        self.templates: dict[str, str] = {}  # name -> text, filled by install_persona
        self.refuse_first_message: str | None = None  # set: every spawn's first message is undelivered
        self._undelivered: dict[str, str] = {}
        self.machine_files: dict[tuple[str, str], str] = {}  # (machine, path under home) -> text, for read_file
        # For run_command: (machine, argv, timeout) -> CommandResult. None: no command runs on another machine.
        self.machine_runner: Callable[[str, list[str], float], CommandResult] | None = None

    # -- Orchestrator port -------------------------------------------------

    def capabilities(self) -> frozenset[str]:
        return self._caps

    def spawn(self, spec: LaunchSpec) -> LaneHandle:
        if spec.machine is not None and REMOTE not in self._caps:
            raise PortError(f"headless: machine {spec.machine!r} refused; the remote capability is off")
        self._count += 1
        address = f"h{self._count}"
        lane_id = spec.labels.get("bosun.lane") or spec.name
        handle = LaneHandle(lane_id=lane_id, address=address, machine=spec.machine)
        self._handles[address] = handle
        self._specs[address] = spec
        self._status[address] = AgentStatus.WORKING
        self._sent[address] = []
        if spec.parent is not None:
            self.set_parent(handle, spec.parent)
        if self.refuse_first_message:
            self._undelivered[address] = self.refuse_first_message
            self._status[address] = AgentStatus.BLOCKED
        return handle

    def undelivered(self, handle: LaneHandle) -> str | None:
        """Optional (not part of the port): why spawn's first message did not arrive, or None."""
        return self._undelivered.get(handle.address)

    def read_file(self, machine: str, path: str) -> str | None:
        """Optional (not part of the port): a file on another machine, from `machine_files`.
        Without the remote capability no other machine is reachable."""
        if REMOTE not in self._caps:
            raise PortError(f"headless: machine {machine!r} unreachable; the remote capability is off")
        return self.machine_files.get((machine, path))

    def run_command(self, machine: str, argv: list[str], timeout: float = 60.0) -> CommandResult:
        """Optional (not part of the port): a command on another machine, answered by `machine_runner`."""
        if REMOTE not in self._caps or self.machine_runner is None:
            raise PortError(f"headless: cannot run commands on {machine!r}")
        return self.machine_runner(machine, list(argv), timeout)

    def write_file(self, machine: str, path: str, text: str) -> None:
        """Optional (not part of the port): a file on another machine, kept in `machine_files`."""
        if REMOTE not in self._caps:
            raise PortError(f"headless: machine {machine!r} unreachable; the remote capability is off")
        self.machine_files[(machine, path)] = text

    def send(self, handle: LaneHandle, text: str) -> None:
        self._known(handle)
        self._sent[handle.address].append(text)

    def next_event(self, timeout: float | None = None) -> Event | None:
        # Single-threaded and in-memory: nothing can arrive while waiting, so never sleep.
        return self._events.popleft() if self._events else None

    def list(self) -> list[LaneStatus]:
        out = []
        for address, handle in self._handles.items():
            labels = dict(self._specs[address].labels) if LABELS in self._caps else {}
            parent = self._parents.get(address) if PARENT_CHILD in self._caps else None
            out.append(LaneStatus(handle, self._status[address], labels, parent))
        return out

    def stop(self, handle: LaneHandle) -> None:
        self._known(handle)
        self._status[handle.address] = AgentStatus.EXITED
        self.emit("lane.exited", handle.lane_id)

    def install_persona(self, role: str, tier: str, text: str, argv: Iterable[str]) -> str | None:
        if PERSONA_TEMPLATES not in self._caps:
            return None
        name = f"bosun-{role}-{tier}"
        self.templates[name] = text
        return name

    # -- test-facing API ---------------------------------------------------

    def emit(self, kind: str, lane_id: str | None = None, **data: object) -> Event:
        event = Event(kind, lane_id, time.time(), data)
        self._events.append(event)
        return event

    def set_status(self, handle: LaneHandle, status: AgentStatus) -> None:
        self._known(handle)
        self._status[handle.address] = status

    def set_parent(self, handle: LaneHandle, parent: LaneHandle) -> None:
        self._known(handle)
        self._parents[handle.address] = parent.address

    def sent(self, handle: LaneHandle) -> list[str]:
        self._known(handle)
        return list(self._sent[handle.address])

    def spec(self, handle: LaneHandle) -> LaunchSpec:
        self._known(handle)
        return self._specs[handle.address]

    def _known(self, handle: LaneHandle) -> None:
        if handle.address not in self._handles:
            raise PortError(f"headless: no lane at address {handle.address!r}")
