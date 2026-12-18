"""Tracker over the `bd` (beads) CLI. Every call runs `bd --json ...` in the repo directory."""

from __future__ import annotations

import json
import functools
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

from ..errors import PortError
from ..model import Issue, Queue

LANE_LABEL = "lane:"
QUEUE_LABEL = "queued"
UNCLOSED = "open,in_progress,blocked,deferred"  # `bd list --status open` alone leaves deferred issues out

PROBE_TIMEOUT = 30.0  # seconds the doctor probes (`check`, `backup_problem`) get

# runner(argv, cwd) -> (returncode, stdout, stderr)
Runner = Callable[[Sequence[str], Path], "tuple[int, str, str]"]


def _subprocess_runner(argv: Sequence[str], cwd: Path, timeout: float | None = None) -> tuple[int, str, str]:
    try:
        p = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, check=False, timeout=timeout)
    except FileNotFoundError:
        return 127, "", f"{argv[0]}: command not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout:g} s"
    return p.returncode, p.stdout, p.stderr


def _summary(text: str, limit: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _lapsed(d: dict) -> bool:
    """A deferral whose time has passed. bd keeps such an issue `deferred`, out of `ready` and unclaimable."""
    if d.get("status") != "deferred" or not d.get("defer_until"):
        return False  # deferred with no time: until someone undefers it
    try:
        until = datetime.fromisoformat(d["defer_until"])
    except (TypeError, ValueError):
        return False
    return until.astimezone(timezone.utc) <= datetime.now(timezone.utc)


def _issue(d: dict) -> Issue:
    return Issue(
        id=d["id"],
        title=d.get("title", ""),
        body=d.get("description") or "",
        labels=tuple(d.get("labels") or ()),
        status=d.get("status", "open"),
        type=d.get("issue_type") or "",
        priority=d["priority"] if isinstance(d.get("priority"), int) else 2,
        metadata=d["metadata"] if isinstance(d.get("metadata"), dict) else {},
    )


class BeadsTracker:
    def __init__(self, repo: str | Path = ".", runner: Runner | None = None, bd: str = "bd") -> None:
        self._repo = Path(repo)
        self._run = runner or _subprocess_runner
        self._probe = runner or functools.partial(_subprocess_runner, timeout=PROBE_TIMEOUT)
        self._bd = bd

    def _call(self, *args: str) -> str:
        argv = (self._bd, "--json", *args)
        code, out, err = self._run(argv, self._repo)
        if code != 0:
            raise PortError(f"bd {args[0]} failed ({code}): {_summary(err or out) or 'no output'}")
        return out

    def _json(self, *args: str):
        out = self._call(*args)
        try:
            return json.loads(out)
        except ValueError:
            raise PortError(f"bd {args[0]}: output is not JSON: {_summary(out)}") from None

    def check(self) -> None:
        """`bd list --limit 1`: PortError with bd's first error line when the database cannot be read."""
        code, out, err = self._probe((self._bd, "--json", "list", "--limit", "1"), self._repo)
        if code != 0:
            line = next((l.strip() for l in (err or out).splitlines() if l.strip()), "no output")
            raise PortError(f"bd list failed ({code}): {_summary(line)}")

    def backup_problem(self) -> str | None:
        """No Dolt remote: `bd dolt push` has nowhere to go. None when there is one or bd cannot say."""
        code, out, _ = self._probe((self._bd, "--json", "dolt", "remote", "list"), self._repo)
        try:
            remotes = json.loads(out) if code == 0 else True
        except ValueError:
            return None
        if remotes:
            return None
        return "the tracker has no backup remote, so `bd dolt push` does nothing; add one: bd dolt remote add <name> <url>"

    # -- Tracker port ------------------------------------------------------
    def ready(self) -> list[Issue]:
        data = self._json("ready", "--limit", "0")
        return [_issue(d) for d in data or []]

    def queue(self) -> Queue:
        ready = self._json("ready", "--label", QUEUE_LABEL, "--limit", "0") or []
        unclosed = self._json("list", "--label", QUEUE_LABEL, "--status", UNCLOSED, "--limit", "0") or []
        seen = {d["id"] for d in ready}
        lapsed = [d for d in unclosed if d["id"] not in seen and _lapsed(d)]
        if lapsed:  # "not before" has passed: ready, unless a dependency or its parent still holds it
            blocked = {d["id"] for d in self._json("blocked") or []}
            lapsed = [d for d in lapsed if d["id"] not in blocked and not self._parent_holds(d)]
            seen |= {d["id"] for d in lapsed}
        by_priority = lambda issues: tuple(sorted(issues, key=lambda i: i.priority))  # stable: bd's order stays
        rest = [_issue(d) for d in unclosed if d["id"] not in seen]
        return Queue(
            ready=by_priority([_issue(d) for d in [*ready, *lapsed]]),
            in_progress=by_priority([i for i in rest if i.status == "in_progress"]),
            waiting=by_priority([i for i in rest if i.status != "in_progress"]),
        )

    def _show(self, issue_id: str) -> dict:
        data = self._json("show", issue_id)
        if isinstance(data, list):
            if not data:
                raise PortError(f"no such issue: {issue_id}")
            data = data[0]
        return data

    def _parent_holds(self, d: dict) -> bool:
        """Is the parent deferred, its time not passed? bd keeps such a child out of `ready` (the direct
        parent only)."""
        if not d.get("parent"):
            return False
        parent = self._show(d["parent"])
        return parent.get("status") == "deferred" and not _lapsed(parent)

    def get(self, issue_id: str) -> Issue:
        return _issue(self._show(issue_id))

    def claim(self, issue_id: str, lane_id: str) -> None:
        args = ("update", issue_id, "--claim", "--add-label", f"{LANE_LABEL}{lane_id}")
        try:
            self._call(*args)
        except PortError as e:
            # bd checks the assignee first ("already claimed by ..."): this refusal means nobody else holds it
            if "status deferred" not in e.reason:
                raise
            issue = self._show(issue_id)
            if not _lapsed(issue) or self._parent_holds(issue):
                raise
            self._call("undefer", issue_id)
            self._call(*args)

    def release(self, issue_id: str) -> None:
        stale = [l for l in self.get(issue_id).labels if l.startswith(LANE_LABEL)]
        args = ["update", issue_id, "--status", "open", "--assignee", ""]
        for label in stale:
            args += ["--remove-label", label]
        self._call(*args)

    def drop_claim(self, issue_id: str, lane_id: str) -> None:
        self._call("update", issue_id, "--remove-label", f"{LANE_LABEL}{lane_id}")

    def close(self, issue_id: str, reason: str) -> None:
        try:
            self._call("close", issue_id, "--reason", reason)
        except PortError as exc:
            try:
                closed = self.get(issue_id).status == "closed"
            except PortError:
                closed = False
            if not closed:
                raise exc

    def comment(self, issue_id: str, text: str) -> None:
        self._call("comments", "add", issue_id, text)

    def issue_prefix(self) -> str | None:
        try:
            data = self._json("config", "get", "issue_prefix")
        except PortError as e:
            if "no beads database" in e.reason:
                return None
            raise
        value = data.get("value") if isinstance(data, dict) else None
        return value.rstrip("-") if isinstance(value, str) and value else None

    def set_issue_prefix(self, prefix: str) -> bool:
        """`bd config set` refuses this key; `bd rename-prefix` takes it, and on a database with no issues
        only changes the setting. One that holds issues is left alone (a rename rewrites every id)."""
        if self._json("list", "--all", "--limit", "0"):
            return False
        self._call("rename-prefix", f"{prefix}-")
        return True
