"""Built-in gates: clean-checkout and lane-cap."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable, Iterable, Sequence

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


def _active_lanes(store: StateStore, project: str) -> list:
    """Lanes of the project working or awaiting review, of every role but the coordinator."""
    return [r for r in store.list_lanes(project)
            if r.phase in ("started", "reported") and r.request.role != "coordinator"]


class LaneCap:
    """DEFER when the project already has its cap of lanes working or awaiting review.

    Review lanes have their own cap (`reviewers`), so a `max` full of builders awaiting review
    never blocks the review they wait for. The coordinator counts toward neither."""

    REVIEW_ROLES = ("reviewer", "design-reviewer")

    def __init__(self, store: StateStore, max: int = 3, reviewers: int = 2) -> None:
        self.store = store
        self.max = int(max)
        self.reviewers = int(reviewers)

    def used(self, project: str, review: bool) -> int:
        """Lanes of the project counting toward the review cap (`review`) or the builder cap."""
        return sum(1 for r in _active_lanes(self.store, project)
                   if (r.request.role in self.REVIEW_ROLES) == review)

    def check(self, request: LaneRequest) -> Verdict:
        review = request.role in self.REVIEW_ROLES
        n = self.used(request.project, review)
        cap = self.reviewers if review else self.max
        if n >= cap:
            kind, name = ("review lanes", "reviewers cap") if review else ("lanes", "cap")
            return Verdict.defer(f"{n} {kind} active in {request.project} ({name} {cap})", retry_after=300)
        return Verdict.allow()


class MachineLaneCap:
    """DEFER a non-review lane when active lanes across every registered project reach `max_lanes`.

    Review lanes are never deferred by this cap, so reported work can always drain; they still
    count in the total for non-review opens. The coordinator is not a lane and does not count."""

    REVIEW_ROLES = LaneCap.REVIEW_ROLES

    def __init__(self, store: StateStore, max_lanes: int,
                 projects: Iterable[str] | Callable[[], Iterable[str]] = ()) -> None:
        self.store = store
        self.max_lanes = int(max_lanes)
        self.projects = projects

    def check(self, request: LaneRequest) -> Verdict:
        if request.role in self.REVIEW_ROLES:
            return Verdict.allow()
        registered = self.projects() if callable(self.projects) else self.projects
        names = list(dict.fromkeys([*registered, request.project]))
        total = sum(len(_active_lanes(self.store, p)) for p in names)
        if total >= self.max_lanes:
            scope = "1 project" if len(names) == 1 else f"{len(names)} projects"
            many = "lanes" if total != 1 else "lane"
            return Verdict.defer(f"{total} {many} active across {scope} "
                                 f"(machine cap {self.max_lanes})", retry_after=300)
        return Verdict.allow()
