"""Tracker over the `bd` (beads) CLI. Every call runs `bd --json ...` in the repo directory."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Callable, Sequence

from ..errors import PortError
from ..model import Issue

LANE_LABEL = "lane:"

# runner(argv, cwd) -> (returncode, stdout, stderr)
Runner = Callable[[Sequence[str], Path], "tuple[int, str, str]"]


def _subprocess_runner(argv: Sequence[str], cwd: Path) -> tuple[int, str, str]:
    try:
        p = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return 127, "", f"{argv[0]}: command not found"
    return p.returncode, p.stdout, p.stderr


def _summary(text: str, limit: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _issue(d: dict) -> Issue:
    return Issue(
        id=d["id"],
        title=d.get("title", ""),
        body=d.get("description") or "",
        labels=tuple(d.get("labels") or ()),
        status=d.get("status", "open"),
        type=d.get("issue_type") or "",
        priority=d["priority"] if isinstance(d.get("priority"), int) else 2,
    )


class BeadsTracker:
    def __init__(self, repo: str | Path = ".", runner: Runner | None = None, bd: str = "bd") -> None:
        self._repo = Path(repo)
        self._run = runner or _subprocess_runner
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

    # -- Tracker port ------------------------------------------------------
    def ready(self) -> list[Issue]:
        data = self._json("ready", "--limit", "0")
        return [_issue(d) for d in data or []]

    def get(self, issue_id: str) -> Issue:
        data = self._json("show", issue_id)
        if isinstance(data, list):
            if not data:
                raise PortError(f"no such issue: {issue_id}")
            data = data[0]
        return _issue(data)

    def claim(self, issue_id: str, lane_id: str) -> None:
        self._call("update", issue_id, "--claim", "--add-label", f"{LANE_LABEL}{lane_id}")

    def release(self, issue_id: str) -> None:
        stale = [l for l in self.get(issue_id).labels if l.startswith(LANE_LABEL)]
        args = ["update", issue_id, "--status", "open", "--assignee", ""]
        for label in stale:
            args += ["--remove-label", label]
        self._call(*args)

    def drop_claim(self, issue_id: str, lane_id: str) -> None:
        self._call("update", issue_id, "--remove-label", f"{LANE_LABEL}{lane_id}")

    def close(self, issue_id: str, reason: str) -> None:
        self._call("close", issue_id, "--reason", reason)

    def comment(self, issue_id: str, text: str) -> None:
        self._call("comments", "add", issue_id, text)
