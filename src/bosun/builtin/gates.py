"""Built-in gates: clean-checkout and lane-cap."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable, Sequence

from ..model import LaneRequest, Verdict
from ..state import StateStore

Runner = Callable[[Sequence[str], Path], "subprocess.CompletedProcess[str]"]


def _run(argv: Sequence[str], cwd: Path) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, timeout=120)


class CleanCheckout:
    """DENY when the project's main checkout is dirty or behind its upstream."""

    def __init__(self, repo: Path | str, runner: Runner | None = None) -> None:
        self.repo = Path(repo)
        self._run = runner or _run

    def check(self, request: LaneRequest) -> Verdict:
        try:
            self._run(["git", "fetch", "--quiet"], self.repo)  # offline is fine: compare what we have
            status = self._run(["git", "status", "--porcelain"], self.repo)
            if status.returncode != 0:
                return Verdict.deny(f"clean-checkout: git status failed: {status.stderr.strip()}")
            if status.stdout.strip():
                return Verdict.deny(f"main checkout {self.repo} has uncommitted changes")
            behind = self._run(["git", "rev-list", "--count", "HEAD..@{u}"], self.repo)
            if behind.returncode == 0 and behind.stdout.strip() not in ("", "0"):
                return Verdict.deny(f"main checkout {self.repo} is {behind.stdout.strip()} commit(s) behind origin; pull first")
        except (OSError, subprocess.SubprocessError) as e:
            return Verdict.deny(f"clean-checkout: could not inspect {self.repo}: {e}")
        return Verdict.allow()


class LaneCap:
    """DEFER when the project already has `max` lanes working or awaiting review."""

    def __init__(self, store: StateStore, max: int = 3) -> None:
        self.store = store
        self.max = int(max)

    def check(self, request: LaneRequest) -> Verdict:
        n = sum(1 for r in self.store.list_lanes(request.project) if r.phase in ("started", "reported"))
        if n >= self.max:
            return Verdict.defer(f"{n} lanes active in {request.project} (cap {self.max})", retry_after=300)
        return Verdict.allow()
