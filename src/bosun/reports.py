"""Lane reports: parsing a report, saying where it is, and taking it onto the lane record (`bosun lane wait`
and what else reads a report). Rules: docs/architecture.md (Wait). Standard library only.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .config import ConfigError
from .errors import ApiMismatch, PortError
from .model import AgentStatus, Event
from .pipeline import LANE_DIR, inbox_claimed_at, inbox_dir
from .state import LaneRecord, StateStore

REMOTE_POLL_AFTER = 15.0  # seconds between reads of a report on another machine that no turn end announced
REMOTE_RETRY_AFTER = 30.0  # seconds after a failed read of a report on another machine before the next try


def open_lanes(store: StateStore, project: str) -> list[LaneRecord]:
    recs = [r for r in store.list_lanes(project) if r.phase != "closed"]
    return sorted(recs, key=lambda r: (r.times.get("requested", r.times.get("started", 0)), r.request.lane_id))


def parse_result(text: str) -> dict[str, str]:
    """The `key: value` lines at the top of a report's `## Result` section."""
    out: dict[str, str] = {}
    lines = text.splitlines()
    try:
        start = next(i for i, l in enumerate(lines) if l.strip() == "## Result")
    except StopIteration:
        return out
    for line in lines[start + 1:]:
        s = line.strip()
        if s.startswith("## "):
            break
        if not s:
            if out:
                break
            continue
        m = re.match(r"^([a-z][a-z0-9_-]*):\s*(.*)$", s)
        if not m:
            break
        out[m.group(1)] = m.group(2).strip()
    return out


def report_path(rec: LaneRecord) -> Path | None:
    if rec.workspace is None or rec.workspace.machine is not None:
        return None
    return rec.workspace.path / LANE_DIR / rec.request.lane_id / "report.md"


def remote_report_path(rec: LaneRecord) -> str | None:
    """The absolute path of the lane's report.md on the machine its workspace is on; None: a local lane."""
    if rec.workspace is None or rec.workspace.machine is None:
        return None
    return str(rec.workspace.path / LANE_DIR / rec.request.lane_id / "report.md")


def local_inbox(rec: LaneRecord) -> Path | None:
    """The inbox of a lane that reads one, when its workspace is on this machine; else None."""
    if rec.delivery != "inbox" or rec.workspace is None or rec.workspace.machine is not None:
        return None
    return inbox_dir(rec.workspace.path, rec.request.lane_id)


def answers_after(rec: LaneRecord) -> float:
    """A report answers the last message only when it is newer than this: the time of the last `lane send`,
    or, later than that, when the lane's reader claimed a message (as the record has it, or, for a lane here,
    as `inbox/delivered/` shows it, which covers a message claimed after `lane send` had ended). For a lane
    whose reader queues, the newest claimed message counts from when its agent saw it, and math.inf until
    then (`inbox_claimed_at`): the report of the turn it was queued behind is no answer. 0: neither."""
    inbox = local_inbox(rec)
    return max(rec.times.get("sent", 0), rec.times.get("delivered", 0),
               (inbox_claimed_at(inbox, queued=rec.seen_marker) if inbox else None) or 0)


def report_time(rec: LaneRecord) -> float | None:
    """When the lane's current report was written: the file's mtime here, or, for a lane on another machine,
    when `lane wait` read it there (times["reported"]). None: no report."""
    if remote_report_path(rec) is not None:
        return rec.times.get("reported") if rec.remote_report else None
    path = report_path(rec)
    try:
        return path.stat().st_mtime if path else None
    except OSError:
        return None


def plain_file(path: Path, root: Path | None = None) -> os.stat_result | None:
    """The lstat of a regular file with one link that is not a symlink, else None: the lane agent writes its
    folder, and a UI shows what we name. With `root` (the workspace), no folder from root down to the file may
    be a symlink either. The check holds when it runs, not when the file is read later."""
    try:
        if root is not None:
            cur = root
            for part in path.relative_to(root).parts[:-1]:
                cur = cur / part
                if not stat.S_ISDIR(os.lstat(cur).st_mode):
                    return None
        st = os.lstat(path)
    except (OSError, ValueError):
        return None
    return st if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 else None


def doc_of(rec: LaneRecord) -> dict[str, str] | None:
    """What a UI shows for the lane: its report.md, else brief.md, as {name, path}. A report counts when it is
    a plain file written after the last message (`answers_after`); the brief when it is a plain file. None: neither."""
    path = report_path(rec)
    if path is None:
        return None
    root = rec.workspace.path
    st = plain_file(path, root)
    if st is not None and st.st_mtime > answers_after(rec):
        return {"name": "report", "path": str(path)}
    brief = path.with_name("brief.md")
    return {"name": "brief", "path": str(brief)} if plain_file(brief, root) is not None else None


def read_result(path: Path) -> dict[str, str]:
    """A report's `## Result` lines; {} when it cannot be read (it is announced all the same)."""
    try:
        return parse_result(path.read_text())
    except (OSError, UnicodeError):
        return {}


def report_digest(path: Path, result: Mapping[str, str]) -> str:
    """What `lane wait` reports for a local report: the parsed `## Result` (what the event carries), or
    the file's bytes when it has none. A rewrite of prose outside `## Result` is the same report."""
    if result:
        data = json.dumps(dict(result), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    else:
        try:
            data = path.read_bytes()
        except OSError:
            data = b""
    return hashlib.sha256(data).hexdigest()


def report_of(rec: LaneRecord) -> dict[str, str | None] | None:
    """What the lane's report says, or None: no report, or the lane got a message after it was written. For a
    lane on another machine, the report `lane wait` last read there (status never reaches that machine)."""
    if remote_report_path(rec) is not None:
        taken = rec.remote_report or {}
        result = taken.get("result") or {}
        if not result or rec.times.get("reported", 0) <= answers_after(rec):
            return None
        return {k: result.get(k) for k in ("status", "verdict", "counts", "summary")}
    path = report_path(rec)
    if path is None:
        return None
    st = plain_file(path, rec.workspace.path)
    if st is None or st.st_mtime <= answers_after(rec):
        return None
    try:
        result = parse_result(path.read_text())
    except (OSError, UnicodeError):
        return None
    if not result:
        return None
    return {k: result.get(k) for k in ("status", "verdict", "counts", "summary")}


def resumed(store: StateStore, project: str, rec: LaneRecord, status: AgentStatus) -> bool:
    """Is the lane's agent at work again after a report it was seen waiting on? A fresh report of a lane
    that never stopped (it waits on a reviewer, polls CI) stays. "Waiting" includes a permission prompt
    (BLOCKED). Writes the lane record, always through the locked `update_lane`, which re-reads it: the
    first time the agent is seen not working after the report it notes `times["idle"]`; when it works
    again, a `reported` phase goes back to `started`, so `lane list` and `status` agree; when the agent
    stops working and the report shows again, the phase goes back to `reported`."""
    found = report_time(rec)
    if found is None:
        return False
    mtime = found
    lane_id = rec.request.lane_id

    def note_idle(now: LaneRecord) -> LaneRecord | None:
        if now.times.get("idle", 0) >= mtime:
            return None  # another status got there first
        return dataclasses.replace(now, times={**now.times, "idle": time.time()})

    def back_to_started(now: LaneRecord) -> LaneRecord | None:
        if now.phase != "reported" or now.times.get("idle", 0) < now.times.get("reported", 0):
            return None  # a newer report was taken since we looked
        return dataclasses.replace(now, phase="started")

    def back_to_reported(now: LaneRecord) -> LaneRecord | None:
        if now.phase != "started" or now.times.get("reported", 0) != mtime or answers_after(now) >= mtime:
            return None
        return dataclasses.replace(now, phase="reported")

    try:
        if status is AgentStatus.WORKING:
            if not rec.times.get("idle", 0) >= mtime > 0:
                return False
            store.update_lane(project, lane_id, back_to_started)
            return True
        if status in (AgentStatus.BLOCKED, AgentStatus.DONE, AgentStatus.IDLE) and rec.times.get("idle", 0) < mtime:
            store.update_lane(project, lane_id, note_idle)
        if rec.phase == "started" and rec.times.get("reported", 0) == mtime > 0:
            store.update_lane(project, lane_id, back_to_reported)  # hidden before, shown again
    except FileNotFoundError:  # the lane was removed under us
        return False
    return False


def take_report(store: StateStore, project: str, lane_id: str, mtime: float, digest: str = "") -> bool:
    """Mark the report written at `mtime` as taken, unless the lane record says it already was, that it
    answers an earlier message, or its `## Result` digest is the one already taken and no message came
    since (a rewrite of other prose is the same report): that one is not taken, but `times["reported"]` moves
    to its mtime, so later waits pass over it and `resumed` sees it as the report taken. The check and the
    write are one locked step: of two waits, one gets True."""
    same = False

    def take(cur: LaneRecord) -> LaneRecord | None:
        nonlocal same
        if cur.phase == "closed" or mtime <= max(cur.times.get("reported", 0), answers_after(cur)):
            return None
        times = {**cur.times, "reported": mtime}
        same = bool(digest) and cur.report_digest == digest and cur.times.get("reported", 0) >= answers_after(cur)
        if same:  # the same report, not an answer to a new message
            return dataclasses.replace(cur, times=times)
        return dataclasses.replace(cur, phase="reported", times=times, report_digest=digest)
    try:
        return store.update_lane(project, lane_id, take)[1] and not same
    except FileNotFoundError:
        return False


def scan_reports(store: StateStore, projects: Sequence[str]) -> Event | None:
    """lane.reported for the first open lane whose report.md is newer than the last one seen."""
    for project in projects:
        for rec in open_lanes(store, project):
            path = report_path(rec)
            if path is None:
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime <= max(rec.times.get("reported", 0), answers_after(rec)):
                continue  # taken already, or it answers an earlier message
            result = read_result(path)  # before it counts as taken: a wait that dies here repeats it
            digest = report_digest(path, result)
            if not take_report(store, project, rec.request.lane_id, mtime, digest):
                continue  # another wait took it between our look and now, or it is the same result
            return Event("lane.reported", rec.request.lane_id, time.time(),
                         {"project": project, "report": str(path), "result": result, "source": "report"})
    return None


def read_remote(rec: LaneRecord, orch: Any) -> tuple[str | None, str | None]:
    """Read a remote lane's report there: (text, None), (None, reason) when it cannot be read, or
    (None, None) when there is no such file. Runs outside any lock: a read may take the adapter's timeout."""
    machine, path = rec.workspace.machine, remote_report_path(rec)
    read = getattr(orch, "read_file", None)
    if read is None:
        return None, f"report not read: the orchestrator cannot read files on {machine}"
    try:
        text = read(machine, path)
    except (PortError, OSError, UnicodeError, ValueError) as e:
        return None, f"report unreadable: {e}"
    if text is None:
        return None, None
    # The lane's output, untrusted: a lone surrogate becomes U+FFFD here, once, so the digest, the result,
    # the event log and a strict UTF-8 stdout all see valid text (a valid pair is kept).
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace"), None


def seen_report(text: str) -> dict[str, Any]:
    """What the lane record keeps of a report read on another machine."""
    return {"digest": hashlib.sha256(text.encode("utf-8")).hexdigest(), "result": parse_result(text)}


def settle_remote(store: StateStore, project: str, rec: LaneRecord,
                  text: str | None) -> tuple[LaneRecord | None, bool, dict[str, str]]:
    """Clear the lane's pending read and, when `text` differs from the last report taken, take it (phase
    `reported`, its result on the lane record), in one locked step. Gives (record as it stands, or None when
    the lane is gone; whether this call took the report; its result)."""
    seen = None if text is None else seen_report(text)
    result = {} if seen is None else seen["result"]
    digest = None if seen is None else seen["digest"]
    at = time.time()

    def change(cur: LaneRecord) -> LaneRecord | None:
        if cur.phase == "closed":
            return None
        times = {k: v for k, v in cur.times.items() if k not in ("pending", "failed")}
        if digest is not None and (cur.remote_report or {}).get("digest") != digest:
            return dataclasses.replace(cur, phase="reported", times={**times, "reported": at},
                                       remote_report=seen)
        return dataclasses.replace(cur, times=times) if times != cur.times else None
    try:
        cur, _ = store.update_lane(project, rec.request.lane_id, change)
    except FileNotFoundError:
        return None, False, result
    taken = digest is not None and cur.times.get("reported") == at and (cur.remote_report or {}).get("digest") == digest
    return cur, taken, result


def mark_pending(store: StateStore, project: str, lane_id: str) -> None:
    """Note on the lane record that its report there is still to be read (times["pending"]), before the
    read: a read that fails, or a wait killed while it reads, leaves it for the next `lane wait`."""
    at = time.time()

    def change(cur: LaneRecord) -> LaneRecord | None:
        return None if cur.phase == "closed" else dataclasses.replace(cur, times={**cur.times, "pending": at})
    try:
        store.update_lane(project, lane_id, change)
    except FileNotFoundError:
        pass


def mark_failed(store: StateStore, project: str, lane_id: str) -> None:
    """Note when the lane's report read last failed (times["failed"]): `scan_remote` waits
    REMOTE_RETRY_AFTER from then before it reads again, so an unreachable machine costs one read per
    interval, not one per wait slice."""
    at = time.time()

    def change(cur: LaneRecord) -> LaneRecord | None:
        return None if cur.phase == "closed" else dataclasses.replace(cur, times={**cur.times, "failed": at})
    try:
        store.update_lane(project, lane_id, change)
    except FileNotFoundError:
        pass


def adopt_remote(data: dict[str, Any], store: StateStore, project: str, rec: LaneRecord,
                 orch: Any) -> bool:
    """The turn end of a lane on another machine: read its report there with the orchestrator's `read_file`
    (an absolute path) and fill `data` in. A report whose text differs from the last one taken is taken
    (phase `reported`, its result kept on the lane record for `status`) and given with `report` and
    `result`. One that cannot be read, or is not there, is given with `report` and a `reason`; one that
    cannot be read stays pending, for the next `lane wait` to read (`scan_remote`). False: the report is the
    one already taken, still current (no `lane send` since): the turn end is dropped."""
    machine, path = rec.workspace.machine, remote_report_path(rec)
    data["report"] = f"{machine}:{path}"
    mark_pending(store, project, rec.request.lane_id)
    text, reason = read_remote(rec, orch)
    if reason is not None:
        mark_failed(store, project, rec.request.lane_id)
        data["reason"] = reason
        return True
    cur, taken, result = settle_remote(store, project, rec, text)
    if text is None:
        data["reason"] = f"no report at {data['report']}"
        return True
    if taken:
        data["result"] = result
        return True
    if cur is None or cur.phase == "closed" or cur.times.get("reported", 0) > answers_after(cur):
        return False  # current and taken already (by an earlier turn end or another wait)
    del data["report"]  # unchanged since the last `lane send`: it answers an earlier message
    return True


def scan_remote(store: StateStore, projects: Sequence[str], orch_of: Callable[[LaneRecord], Any],
                deadline: float | None = None, polled: dict[tuple[str, str], float] | None = None) -> Event | None:
    """lane.reported for the first lane on another machine whose report there is news: one whose read is
    pending (a turn end whose read failed or was cut off), or one polled (a harness that reports no turn end
    would otherwise never be heard): each open lane is read at most once per REMOTE_POLL_AFTER
    (`polled`, by project and lane, keeps when; the caller's, so the first scan reads them all), and only a
    report that differs from the last one taken counts. A read that fails stays pending if it was, with no
    event, and is not tried again for REMOTE_RETRY_AFTER. A lane whose orchestrator cannot be built counts
    as a failed read. A failed read ends the reads on that machine for this scan, and the lane that failed goes last in the
    next, so a machine that hangs costs one read timeout per scan, not one per lane, and a lane that always
    fails starves none. Once `deadline`
    (time.monotonic) has passed, no more reads start in this scan."""
    polled = {} if polled is None else polled
    down: set[str] = set()  # machines a read failed on in this scan
    for project in projects:
        # A lane that failed lately goes last, so one that always fails cannot starve the others.
        for rec in sorted(open_lanes(store, project), key=lambda r: r.times.get("failed", float("-inf"))):
            if remote_report_path(rec) is None or rec.workspace.machine in down:
                continue
            pending = rec.times.get("pending")
            pending = pending is not None and pending > answers_after(rec)
            key = (project, rec.request.lane_id)
            if not pending and time.monotonic() - polled.get(key, float("-inf")) < REMOTE_POLL_AFTER:
                continue
            if time.time() - rec.times.get("failed", float("-inf")) < REMOTE_RETRY_AFTER:
                continue
            if deadline is not None and time.monotonic() > deadline:
                return None
            polled[key] = time.monotonic()
            try:
                text, reason = read_remote(rec, orch_of(rec))
            except (ConfigError, ApiMismatch, PortError) as e:
                text, reason = None, str(e)
            if reason is not None:
                down.add(rec.workspace.machine)
                mark_failed(store, project, rec.request.lane_id)
                continue
            cur, taken, result = settle_remote(store, project, rec, text)
            where = f"{rec.workspace.machine}:{remote_report_path(rec)}"
            data: dict[str, Any] = {"project": project, "report": where, "source": "report"}
            if text is None and cur is not None and pending:
                data["reason"] = f"no report at {where}"
            elif taken:
                data["result"] = result
            else:
                continue
            return Event("lane.reported", rec.request.lane_id, time.time(), data)
    return None


def adopt(event: Event, store: StateStore, projects: Sequence[str], orch: Any = None,
          ours: Callable[[LaneRecord], bool] = lambda rec: True) -> Event | None:
    """An orchestrator event for one of our open lanes, with its project (and report, when one is there).
    `ours` says which lanes run on the orchestrator `orch` that gave the event. None: not ours (a coordinator
    is no lane: its own turns never wake it), or the end of a turn whose report is current (newer than the
    last `lane send`) and already taken."""
    index = {r.request.lane_id: (p, r) for p in projects for r in open_lanes(store, p) if ours(r)}
    if event.lane_id not in index:
        return None
    project, rec = index[event.lane_id]
    data = {**dict(event.data), "project": project, "source": "orchestrator"}
    if event.kind == "lane.reported" and remote_report_path(rec) is not None:
        if not adopt_remote(data, store, project, rec, orch):
            return None
    elif event.kind == "lane.reported":
        path = report_path(rec)
        if path is not None and path.exists():
            mtime = path.stat().st_mtime
            if mtime > answers_after(rec):  # else it answers an earlier message: not shown
                if mtime <= rec.times.get("reported", 0):
                    return None
                data["report"] = str(path)
                data["result"] = read_result(path)
                digest = report_digest(path, data["result"])
                if not take_report(store, project, rec.request.lane_id, mtime, digest):
                    try:
                        cur = store.read_lane(project, rec.request.lane_id)
                    except FileNotFoundError:
                        return None
                    if cur.phase == "closed" or mtime <= cur.times.get("reported", 0):
                        return None  # another wait delivered it first
                    if (digest and cur.report_digest == digest
                            and cur.times.get("reported", 0) >= answers_after(cur)):
                        return None  # the same report (its ## Result), not a new one
                    # A `lane send` got in since we looked: the report answers an earlier message, but the
                    # turn's end is news all the same.
                    del data["report"], data["result"]
    return Event(event.kind, event.lane_id, event.at, data)
