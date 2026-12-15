"""Durable state: lane records, ratchet state and the event log. Standard library only.

Layout under the root (default $XDG_STATE_HOME/bosun, else ~/.local/state/bosun):
    events.jsonl
    <project>/lanes/<lane_id>.json
    <project>/coordinator.json
    <project>/ratchet.json
"""

from __future__ import annotations

import errno
import json
import os
import re
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

try:
    import fcntl
except ImportError:  # not POSIX: no lock, the old last-writer-wins
    fcntl = None  # type: ignore[assignment]

from .model import Event, LaneHandle, LaneRequest, Workspace

PHASES = ("requested", "started", "reported", "merged", "closed", "failed")
DELIVERIES = ("terminal", "inbox")

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def default_root() -> Path:
    base = os.environ.get("XDG_STATE_HOME")
    return (Path(base) if base else Path.home() / ".local" / "state") / "bosun"


def check_name(kind: str, name: str) -> str:
    """Refuse names that could leave the state directory (separators, '..', hidden, empty)."""
    if not isinstance(name, str) or not _NAME.match(name) or ".." in name:
        raise ValueError(f"invalid {kind} name {name!r}")
    return name


@dataclass(frozen=True)
class LaneRecord:
    request: LaneRequest
    workspace: Workspace | None = None
    handle: LaneHandle | None = None
    phase: str = "requested"
    times: Mapping[str, float] = field(default_factory=dict)  # phase -> when entered; "sent" -> last `lane send`; "delivered" -> when the last `lane send` to an inbox lane reached it (claimed, or typed); "idle" -> first time `status` saw the agent not working after a report (written by `status`); "pending" -> a lane on another machine whose report read there is not done yet (written by `lane wait`)
    outcome: str | None = None  # how a closed lane was closed (merged, abandoned, kept); None until closed
    # A lane on another machine: the last report `lane wait` read there, {"digest": sha256 of its text,
    # "result": its `## Result` lines}, taken at times["reported"]. None: none read yet (or a local lane).
    remote_report: Mapping[str, Any] | None = None
    # A local lane: sha256 of the `## Result` last taken (of the file's bytes when it had none), taken at
    # times["reported"]. "": no report taken yet.
    report_digest: str = ""
    # How `lane send` reaches the lane: "inbox" (its harness reads .bosun/lanes/<lane>/inbox/) or "terminal"
    # (typed through the orchestrator). A lane recorded before this field is "terminal".
    delivery: str = "terminal"
    # An "inbox" lane whose reader queues: a claimed message counts as delivered only once the reader marks
    # it seen (`inbox/delivered/.<name>.seen`). False for a reader that hands it over at once, and for a lane
    # recorded before this field.
    seen_marker: bool = False
    # The orchestrator and workspace provider the lane was opened with (registry names). Every later command
    # on the lane uses these, so a project that changes its settings never strands an open lane. "": a lane
    # recorded before these fields, which means the machine's.
    orchestrator: str = ""
    workspace_provider: str = ""
    # The environment the lane's terminal and worktree were made on (the orchestrator adapter's own name,
    # e.g. which server issued its terminal handles). Every later call on the lane uses it, so a change
    # of setting never points an open lane at the wrong server. "" means unset (the adapter's default).
    environment: str = ""

    def __post_init__(self) -> None:
        if self.phase not in PHASES:
            raise ValueError(f"unknown phase {self.phase!r}; one of {', '.join(PHASES)}")
        if self.delivery not in DELIVERIES:
            raise ValueError(f"unknown delivery {self.delivery!r}; one of {', '.join(DELIVERIES)}")


def _handle_to(h: LaneHandle | None) -> dict | None:
    return None if h is None else {"lane_id": h.lane_id, "address": h.address, "machine": h.machine}


def _handle_from(d: dict | None) -> LaneHandle | None:
    return None if d is None else LaneHandle(d["lane_id"], d["address"], d.get("machine"))


def record_to_dict(r: LaneRecord) -> dict:
    q = r.request
    w = r.workspace
    return {
        "request": {
            "project": q.project, "issue": q.issue, "role": q.role, "tier": q.tier,
            "lane_id": q.lane_id, "brief": None if q.brief is None else str(q.brief),
            "parent": _handle_to(q.parent), "workspace": q.workspace, "commit": q.commit,
            "machine": q.machine, "base": q.base, "model": q.model,
        },
        "workspace": None if w is None else {
            "path": str(w.path), "branch": w.branch, "base": w.base,
            "machine": w.machine, "created": w.created, "mode": w.mode, "commit": w.commit,
        },
        "handle": _handle_to(r.handle),
        "phase": r.phase,
        "times": dict(r.times),
        "outcome": r.outcome,
        "remote_report": None if r.remote_report is None else {
            "digest": r.remote_report.get("digest"), "result": dict(r.remote_report.get("result") or {})},
        "report_digest": r.report_digest,
        "delivery": r.delivery,
        "seen_marker": r.seen_marker,
        "orchestrator": r.orchestrator,
        "workspace_provider": r.workspace_provider,
        "environment": r.environment,
    }


def record_from_dict(d: dict) -> LaneRecord:
    q = d["request"]
    w = d.get("workspace")
    return LaneRecord(
        request=LaneRequest(
            project=q["project"], issue=q["issue"], role=q["role"], tier=q["tier"],
            lane_id=q["lane_id"],
            brief=None if q.get("brief") is None else Path(q["brief"]),
            parent=_handle_from(q.get("parent")),
            workspace=q.get("workspace", "branch"), commit=q.get("commit"), machine=q.get("machine"),
            base=q.get("base"), model=q.get("model"),
        ),
        workspace=None if w is None else Workspace(
            Path(w["path"]), w["branch"], w["base"], w.get("machine"), w.get("created", False),
            w.get("mode", "branch"), w.get("commit"),
        ),
        handle=_handle_from(d.get("handle")),
        phase=d["phase"],
        times=dict(d.get("times", {})),
        outcome=d.get("outcome"),
        remote_report=d.get("remote_report"),
        report_digest=str(d.get("report_digest") or ""),
        delivery=d.get("delivery", "terminal"),
        seen_marker=d.get("seen_marker", False) is True,
        orchestrator=str(d.get("orchestrator") or ""),
        workspace_provider=str(d.get("workspace_provider") or ""),
        environment=str(d.get("environment") or ""),
    )


def event_to_line(e: Event) -> bytes:
    obj = {"kind": e.kind, "lane_id": e.lane_id, "at": e.at, "data": dict(e.data)}
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode()


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


_NO_FLOCK = {errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOSYS}
DELETE = object()  # from an update_ratchet change: remove the file


@contextmanager
def _locked(path: Path, waiting: str | None = None) -> Iterator[None]:
    """An exclusive flock on a hidden lock file beside `path` (not *.json, so listings never see it).
    `waiting`: a line for stderr when another process holds it."""
    fd = os.open(path.with_name("." + path.name + ".lock"), os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        if fcntl is not None:
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    if waiting:
                        print(waiting, file=sys.stderr)
                    fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError as e:
                if e.errno not in _NO_FLOCK:
                    raise
                # A mount without flock: go on unlocked (last writer wins), as without fcntl.
        yield
    finally:
        os.close(fd)  # drops the lock


class StateStore:
    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root is not None else default_root()

    # -- lanes
    def _lane_path(self, project: str, lane_id: str) -> Path:
        return self.root / check_name("project", project) / "lanes" / (check_name("lane", lane_id) + ".json")

    def write_lane(self, record: LaneRecord) -> None:
        q = record.request
        _atomic_write(self._lane_path(q.project, q.lane_id),
                      json.dumps(record_to_dict(record), indent=2, sort_keys=True) + "\n")

    def read_lane(self, project: str, lane_id: str) -> LaneRecord:
        """Raises FileNotFoundError when there is no such lane."""
        return record_from_dict(json.loads(self._lane_path(project, lane_id).read_text()))

    def list_lanes(self, project: str) -> list[LaneRecord]:
        d = self.root / check_name("project", project) / "lanes"
        if not d.is_dir():
            return []
        return [record_from_dict(json.loads(p.read_text())) for p in sorted(d.glob("*.json"))]

    def update_lane(self, project: str, lane_id: str,
                    change: Callable[[LaneRecord], LaneRecord | None]) -> tuple[LaneRecord, bool]:
        """Read, change and write the lane record under an exclusive lock, so two bosun processes never
        lose each other's change. `change` gets the record as it is now and returns the new one, or None to
        leave it alone. Gives (record as it stands, whether it was written). Raises FileNotFoundError when
        there is no such lane. Only writers that go through here are ordered; `write_lane` is not."""
        path = self._lane_path(project, lane_id)
        if not path.exists():
            raise FileNotFoundError(path)  # before the lock file and its folders are made
        with _locked(path):
            old = self.read_lane(project, lane_id)
            new = change(old)
            if new is None:
                return old, False
            self.write_lane(new)
            return new, True

    def update_phase(self, project: str, lane_id: str, phase: str, at: float | None = None,
                     outcome: str | None = None) -> LaneRecord:
        def change(old: LaneRecord) -> LaneRecord:
            times = dict(old.times)
            times[phase] = time.time() if at is None else at
            return replace(old, phase=phase, times=times,  # validates phase
                           outcome=old.outcome if outcome is None else outcome)
        return self.update_lane(project, lane_id, change)[0]

    # -- coordinator (one per project; not a lane, so the lane cap never counts it)
    def _coordinator_path(self, project: str) -> Path:
        return self.root / check_name("project", project) / "coordinator.json"

    def get_coordinator(self, project: str) -> dict[str, Any] | None:
        try:
            return json.loads(self._coordinator_path(project).read_text())
        except FileNotFoundError:
            return None

    @contextmanager
    def coordinator_lock(self, project: str) -> Iterator[None]:
        """An exclusive lock on the project's coordinator record, held across a start's live check, spawn
        and record, so two starts at once never make two coordinators."""
        path = self._coordinator_path(project)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _locked(path, f"bosun: waiting for {project}'s coordinator lock (another coordinator start holds it)"):
            yield

    def put_coordinator(self, project: str, data: Mapping[str, Any] | None) -> None:
        """Record the project's coordinator; None forgets it."""
        path = self._coordinator_path(project)
        if data is None:
            path.unlink(missing_ok=True)
        else:
            _atomic_write(path, json.dumps(dict(data), indent=2, sort_keys=True) + "\n")

    # -- ratchet
    def _ratchet_path(self, project: str) -> Path:
        return self.root / check_name("project", project) / "ratchet.json"

    def get_ratchet(self, project: str) -> dict[str, Any]:
        try:
            return json.loads(self._ratchet_path(project).read_text())
        except FileNotFoundError:
            return {}

    def put_ratchet(self, project: str, data: Mapping[str, Any]) -> None:
        _atomic_write(self._ratchet_path(project), json.dumps(dict(data), indent=2, sort_keys=True) + "\n")

    def update_ratchet(self, project: str, change: Callable[[dict[str, Any]], Any]) -> Any:
        """Read, change and write ratchet.json under an exclusive lock on the project, as `update_lane`
        does for a lane: two bosun processes never lose each other's change. `change` gets the state as
        it is now ({} when there is none) and returns (new state or None to leave it, or DELETE to
        remove the file; a value given back to the caller). A file that is not JSON raises ValueError."""
        path = self._ratchet_path(project)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _locked(path, f"bosun: waiting for {project}'s ratchet lock (another bosun ratchet command holds it)"):
            new, value = change(self.get_ratchet(project))
            if new is DELETE:
                path.unlink(missing_ok=True)
            elif new is not None:
                self.put_ratchet(project, new)
            return value

    # -- events
    @property
    def events_path(self) -> Path:
        return self.root / "events.jsonl"

    def append_event(self, event: Event) -> None:
        """One write() on an O_APPEND descriptor, so concurrent appenders never interleave lines."""
        self.root.mkdir(parents=True, exist_ok=True)
        line = event_to_line(event)
        fd = os.open(self.events_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            if os.write(fd, line) != len(line):
                raise OSError("short write to events.jsonl")
        finally:
            os.close(fd)

    def read_events(self, offset: int = 0) -> Iterator[tuple[Event, int]]:
        """Yield (event, next_offset) for each complete line at or after byte `offset`.
        A trailing line without a newline (a write in progress) is left for the next call."""
        try:
            f = open(self.events_path, "rb")
        except FileNotFoundError:
            return
        with f:
            f.seek(offset)
            pos = offset
            for raw in f:
                if not raw.endswith(b"\n"):
                    return
                pos += len(raw)
                if not raw.strip():
                    continue
                d = json.loads(raw)
                yield Event(d["kind"], d.get("lane_id"), d["at"], d.get("data", {})), pos
