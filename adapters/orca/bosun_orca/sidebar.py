"""A lane in Orca's own sidebar: display name, comment, board status and PR on the worktree bosun made.

No port tells an adapter that a lane reported, merged or closed, so the lane record is the truth and
`sync` brings Orca up to it whenever bosun calls the orchestrator.

A field the owner changed is theirs. Per lane, `<state dir>/orca/meta/<project>/<lane>.json` keeps what
the worktree held when bosun made it (`base`), what bosun last wrote (`written`) and every value it sent
without an answer since (`tried`); a field is written only while it still holds one of these, and only then
does its value count as bosun's. No file, no write.

Best effort throughout: nothing here raises, and a failure is a warning, tried again a minute later at
the earliest."""

from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from bosun.errors import PortError
from bosun.model import LaneRequest
from bosun.state import LaneRecord, StateStore

FIELDS = {  # Orca's field -> the `worktree set` flag that writes it
    "displayName": "--display-name",
    "comment": "--comment",
    "workspaceStatus": "--workspace-status",
    "linkedPR": "--pr",
}
RETRY_AFTER = 60.0


def _warn(lane: str, e: Exception) -> None:
    why = e.reason if isinstance(e, PortError) else f"{type(e).__name__}: {e}"
    print(f"bosun: warning: orca sidebar: {lane}: {why}", file=sys.stderr)


def _unanswered(e: PortError) -> bool:
    """Whether Orca may have done what was asked."""
    from .orchestrator import _unknown_outcome  # here: orchestrator.py imports this module
    return _unknown_outcome(e)


def _phase(phase: str, role: str, times: dict, pr: int | None) -> tuple[str, str] | None:
    """(the word in the comment, the board status), or None for a lane that never got going."""
    if phase == "started":
        return ("working" if "reported" in times else "opened"), "in-progress"
    if phase == "reported":
        return ("in review" if pr and role != "reviewer" else "reported"), "in-review"
    if phase in ("merged", "closed"):
        return phase, "completed"
    return None


def _desired(request: LaneRequest, phase: str, times: dict, pr: int | None) -> dict | None:
    found = _phase(phase, request.role, times, pr)
    if found is None:
        return None
    word, status = found
    fields = {"displayName": f"{request.lane_id} · {request.role}",
              "comment": f"{request.issue} · {request.model or request.tier} · {word}",
              "workspaceStatus": status}
    if pr:
        fields["linkedPR"] = pr
    return fields


def _report_pr(worktree: Path, lane: str) -> int | None:
    """The `pr:` number under `## Result` in the lane's report. The lane wrote it: digits only."""
    try:
        with open(worktree / ".bosun" / "lanes" / lane / "report.md", encoding="utf-8", errors="replace") as f:
            text = f.read(65536)
    except OSError:
        return None
    section = re.search(r"^## Result[ \t]*$(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    found = section and re.search(r"^pr:[ \t]*#?([1-9][0-9]{0,8})[ \t]*$", section.group(1), re.MULTILINE)
    return int(found.group(1)) if found else None


class Sidebar:
    def __init__(self, store: StateStore | None, call: Callable[[list[str]], dict],
                 environment: str = "local") -> None:
        self.store = store
        self._call = call  # `orca-ide <argv>` -> its result, or PortError
        self.environment = environment or "local"

    def opened(self, request: LaneRequest, path: Path) -> None:
        """A worktree bosun has just made: note what Orca gave it, then write the lane on it."""
        if self.store is None:
            return
        try:
            file = self._root() / request.project / f"{request.lane_id}.json"
            with self._locked(file):
                file.unlink(missing_ok=True)  # an earlier lane of this id
                shown = self._show(path)
                state = {"path": str(path), "at": time.time(), "base": {k: shown.get(k) for k in FIELDS}, "written": {},
                         "tried": {}}
                self._apply(file, state, _desired(request, "started", {}, None), shown)
        except Exception as e:  # noqa: BLE001 - the sidebar never fails a lane
            _warn(request.lane_id, e)

    def sync(self) -> None:
        """Every lane with a file: write what its record now says, if that is news."""
        if self.store is None:
            return
        try:
            files = sorted(self._root().glob("*/*.json"))
        except OSError:
            return
        for file in files:
            try:
                with self._locked(file):
                    self._one(file)
            except Exception as e:  # noqa: BLE001
                _warn(file.stem, e)
                if isinstance(e, PortError) and _unanswered(e):
                    return  # Orca did not answer: don't wait out a timeout for every lane

    # -- internals ---------------------------------------------------------

    def _root(self) -> Path:
        return self.store.root / "orca" / "meta"

    def _one(self, file: Path) -> None:
        state = json.loads(file.read_text())
        try:
            record: LaneRecord = self.store.read_lane(file.parent.name, file.stem)
        except FileNotFoundError:
            return  # being opened: its record is written after its terminal
        # A terminal handle belongs to the server that issued it: only this environment's lanes are ours.
        if (record.environment or "local") != self.environment:
            return
        workspace, path = record.workspace, Path(state["path"])
        if workspace is None or workspace.path != path or record.times.get("requested", state["at"]) < state["at"]:
            return  # not this worktree's lane, or an earlier one of its id: the new record is not written yet
        if not path.is_dir():
            if record.phase == "closed":
                file.unlink(missing_ok=True)
            return
        pr = state.get("pr")
        if record.phase == "reported":
            pr = _report_pr(path, file.stem) or pr
        desired = _desired(record.request, record.phase, dict(record.times), pr)
        if desired is None or desired == state.get("done"):
            return
        if desired == state.get("failed") and time.time() < state.get("retry_at", 0):
            return
        state["pr"] = pr
        self._apply(file, state, desired)

    def _show(self, path: Path) -> dict:
        shown = self._call(["worktree", "show", "--worktree", f"path:{path}"]).get("worktree")
        if not isinstance(shown, dict):
            raise PortError("orca: `worktree show` gave no worktree")
        return shown

    def _apply(self, file: Path, state: dict, desired: dict, shown: dict | None = None) -> None:
        """Write the fields of `desired` that differ and are still bosun's to write."""
        try:
            shown = self._show(Path(state["path"])) if shown is None else shown
            changes = {}
            for key, value in desired.items():
                now = shown.get(key)
                ours = [state["written"].get(key, state["base"].get(key)), *state["tried"].get(key, [])]
                if (now or None) not in [v or None for v in ours]:  # unset and "" are the same
                    continue  # the owner's, even when it is what bosun would write
                if now == value:
                    state["written"][key] = value
                    state["tried"].pop(key, None)  # settled: an unanswered value is no longer bosun's
                else:
                    changes[key] = value
            if changes:
                self._set(file, state, changes)
            state.update(done=desired, failed=None)
            self._save(file, state)
        except PortError:
            state.update(done=None, failed=desired, retry_at=time.time() + RETRY_AFTER)
            self._save(file, state)
            raise

    def _set(self, file: Path, state: dict, changes: dict) -> None:
        before = state["tried"]
        state["tried"] = {**before, **{k: [*before.get(k, []), v] for k, v in changes.items()}}
        self._save(file, state)  # before: Orca may apply it and never answer
        flags = [word for key, value in changes.items() for word in (FIELDS[key], str(value))]
        try:
            self._call(["worktree", "set", "--worktree", f"path:{state['path']}", *flags])
        except PortError as e:
            if not _unanswered(e):
                state["tried"] = before  # refused: Orca holds none of it
            raise
        state["written"].update(changes)
        state["tried"] = {k: v for k, v in state["tried"].items() if k not in changes}

    def _save(self, file: Path, state: dict) -> None:
        tmp = file.with_name(f".{file.name}.tmp")  # the file's lock is held
        tmp.write_text(json.dumps(state, sort_keys=True) + "\n")
        os.replace(tmp, file)

    @contextmanager
    def _locked(self, file: Path) -> Iterator[None]:
        file.parent.mkdir(parents=True, exist_ok=True)
        with open(file.with_name(f".{file.name}.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # released on close
            yield
