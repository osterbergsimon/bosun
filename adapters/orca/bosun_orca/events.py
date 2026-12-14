"""What `next_event` needs besides Orca's answers: which lanes are the caller's (from bosun's state:
Orca keeps no labels and no parents on a terminal), what each was last seen as (the seen file), and which
change is an event."""

from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import quote

from bosun.model import AgentStatus, Event
from bosun.state import StateStore

KINDS = {AgentStatus.DONE: "lane.reported", AgentStatus.BLOCKED: "lane.asked", AgentStatus.EXITED: "lane.exited"}
TELLS_NOTHING = (AgentStatus.IDLE, AgentStatus.UNKNOWN)  # no agent row, or a state bosun cannot read


def caller_lanes(store: StateStore | None, caller: str | None,
                 environment: str = "local") -> list[tuple[str, str]]:
    """(lane id, terminal handle) of the open lanes on this machine that are the caller's: opened by its
    terminal or by the owner (no parent), or in a project whose coordinator it is (its lanes keep the old
    handle as parent when the coordinator moves). With no caller terminal, every open lane.

    Only lanes of `environment` (the one this adapter instance drives): a terminal handle belongs to the
    server that issued it, so another environment's lanes are not this server's to report on. A lane
    recorded before the field was on the adapter's default, `local`."""
    if store is None or not store.root.is_dir():
        return []
    out = []
    for folder in sorted(store.root.iterdir()):
        if not (folder / "lanes").is_dir():
            continue
        coordinator = store.get_coordinator(folder.name)
        coordinates = coordinator is not None and coordinator.get("address") == caller
        for rec in store.list_lanes(folder.name):
            parent = rec.request.parent
            if rec.phase == "closed" or rec.handle is None or rec.handle.machine is not None:
                continue
            if (rec.environment or "local") != environment:
                continue
            if caller is None or coordinates or parent is None or parent.address == caller:
                out.append((rec.request.lane_id, rec.handle.address))
    return out


class Seen:
    """address -> {"status", "at" (the agent row's updatedAt), "sent" (a send since), "after" (the row's
    updatedAt just before that send)}: in <state root>/orca/seen-<caller terminal>.json, one per caller so no
    other consumes its events. An environment other than `local` has its own, `seen-<caller>@<environment>.json`:
    `diff` forgets every address that is not one of its lanes. With no caller terminal or no store, in this
    process only."""

    def __init__(self, store: StateStore | None, caller: str | None, environment: str = "local") -> None:
        self.path: Path | None = None
        if store is not None and caller:
            other = "" if environment == "local" else f"@{quote(environment, safe='')}"
            self.path = store.root / "orca" / f"seen-{quote(caller, safe='')}{other}.json"
        self.lanes: dict[str, dict] = {}

    @contextmanager
    def locked(self) -> Iterator[dict[str, dict]]:
        """Read the file under its lock, let the body change it, replace it atomically."""
        if self.path is None:
            yield self.lanes
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_name(self.path.name + ".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # released on close
            self._load()
            yield self.lanes
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
            try:
                with open(tmp, "w") as f:
                    f.write(json.dumps(self.lanes, sort_keys=True) + "\n")
                    f.flush()
                    os.fsync(f.fileno())  # never an empty file after a crash
                os.replace(tmp, self.path)
            finally:
                tmp.unlink(missing_ok=True)

    def _load(self) -> None:
        try:
            found = json.loads(self.path.read_text())
            self.lanes = {str(a): {"status": AgentStatus(v["status"]).value, "at": v.get("at"),
                                   "sent": v.get("sent") is True, "after": v.get("after")}
                          for a, v in found.items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.lanes = {}  # none yet, or unreadable: every lane is seen for the first time


def diff(seen: dict[str, dict], lanes: list[tuple[str, str]],
         snapshot: dict[str, tuple[AgentStatus, object]]) -> Event | None:
    """The first lane whose state is news, recorded in `seen` as taken; later lanes' news stays
    unrecorded for the next call. Everything else is recorded, every lane's first sight included. A
    terminal first seen done, exited or gone is not news; first seen blocked it is (someone is still
    needed). A done or blocked row unchanged since before a send belongs to the turn before it."""
    for address in set(seen) - {address for _, address in lanes}:
        del seen[address]
    event = None
    for lane_id, address in lanes:
        old = seen.get(address)
        was = None if old is None else AgentStatus(old["status"])
        if was is AgentStatus.EXITED:
            continue
        status, at = snapshot.get(address, (None, None))
        if status is None:  # gone
            if old is None:
                continue
            status = AgentStatus.EXITED
        elif status in TELLS_NOTHING:
            if old is None:
                seen[address] = {"status": status.value, "at": at, "sent": False}
            continue
        if old is None:
            news = status is AgentStatus.BLOCKED
        elif old["sent"] and status is not AgentStatus.EXITED and at is not None and at == old.get("after"):
            continue
        elif status is was:
            news = old["sent"] and at != old["at"] and status in KINDS  # a whole turn between two looks
            if old["sent"] and not news:
                continue  # the agent has not moved since the send
        else:
            news = status in KINDS
        if news and event is not None:
            if old is None:  # for the next call; recorded as working, so it stays news and an exit shows
                seen[address] = {"status": AgentStatus.WORKING.value, "at": None, "sent": False}
            continue
        seen[address] = {"status": status.value, "at": at, "sent": False}
        if news:
            event = Event(KINDS[status], lane_id, time.time(), {"address": address})
    return event
