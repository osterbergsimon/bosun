"""Built-in gates: clean-checkout and lane-cap."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

from ..config import LANE_CAP_DEFAULTS, ConfigError
from ..machine import active_profile
from ..model import TIERS, LaneRequest, Verdict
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


@dataclass(frozen=True)
class Caps:
    """What lane-cap allows now (`max` None: unknown). `profile` names the active profile, and `by_profile` the
    caps it set: "" for `max`, else the tier."""
    max: int | None
    per_tier: Mapping[str, int]
    profile: str | None
    by_profile: frozenset[str]


class LaneCap:
    """DEFER when the project already has its cap of lanes working or awaiting review.

    Review lanes have their own cap (`reviewers`), so a `max` full of builders awaiting review
    never blocks the review they wait for. `per_tier` (tier -> cap) also caps the non-review lanes
    of one tier: those on that tier or on the model it maps to in `tiers`, so `--model` cannot run the
    capped model past its cap. The coordinator counts toward none.

    The active machine profile's `lanes_max` and `lanes_per_tier`, read at each check, lower `max` and the
    caps of the tiers they name; one that is not lower has no effect."""

    REVIEW_ROLES = ("reviewer", "design-reviewer")

    def __init__(self, store: StateStore, max: int = LANE_CAP_DEFAULTS["max"],
                 reviewers: int = LANE_CAP_DEFAULTS["reviewers"], per_tier: Mapping[str, int] | None = None,
                 tiers: Mapping[str, str] | None = None) -> None:
        self.store = store
        self.tiers = tiers or {}
        self.max = int(max)
        self.reviewers = int(reviewers)
        self.per_tier = {} if per_tier is None else per_tier
        if not isinstance(self.per_tier, Mapping) or not all(
                tier in TIERS and type(cap) is int and cap >= 0 for tier, cap in self.per_tier.items()):
            raise ConfigError(f"gate.lane-cap: per_tier must be a table of tier ({', '.join(TIERS)}) "
                              "to a whole number of 0 or more")

    def configured(self) -> dict[str, int]:
        """The configured caps by the profile key that may lower them, for `bosun doctor`."""
        return {"lanes_max": self.max, **{f"lanes_per_tier.{tier}": cap for tier, cap in self.per_tier.items()}}

    def caps(self) -> Caps:
        """The caps now: the lower of the active profile's and the configured ones."""
        profile = active_profile()
        # Each of these is keyed by tier, with "" for the cap on all of them.
        asked = dict(profile.values.get("lanes_per_tier", {}))
        if "lanes_max" in profile.values:
            asked[""] = profile.values["lanes_max"]
        caps = {"": self.max, **self.per_tier}
        lower = {tier: cap for tier, cap in asked.items() if tier not in caps or cap < caps[tier]}
        caps |= lower
        return Caps(caps.pop(""), caps, profile.name, frozenset(lower))

    def on_tier(self, request: LaneRequest, tier: str) -> bool:
        """Does the lane count under `tier`: is it that tier, or does it run the model that tier maps to?"""
        model = self.tiers.get(tier)
        return request.tier == tier or (model not in (None, "none")
                                        and (request.model or self.tiers.get(request.tier)) == model)

    def used(self, project: str, review: bool, tier: str | None = None) -> int:
        """Lanes of the project counting toward the review cap (`review`) or the builder cap, under `tier` if given."""
        return sum(1 for r in _active_lanes(self.store, project)
                   if (r.request.role in self.REVIEW_ROLES) == review
                   and (tier is None or self.on_tier(r.request, tier)))

    def check(self, request: LaneRequest) -> Verdict:
        if request.role in self.REVIEW_ROLES:
            n = self.used(request.project, True)
            if n >= self.reviewers:
                return Verdict.defer(f"{n} review lanes active in {request.project} (reviewers cap {self.reviewers})",
                                     retry_after=300)
            return Verdict.allow()
        caps = self.caps()
        for tier, cap in {"": caps.max, **caps.per_tier}.items():
            if tier and not self.on_tier(request, tier):
                continue
            n = self.used(request.project, False, tier or None)
            if n < cap:
                continue
            kind = f"{tier} " if tier else ""
            if tier in caps.by_profile:
                return Verdict.defer(f"profile {caps.profile}: {cap} {kind}{'lane' if cap == 1 else 'lanes'} at most "
                                     f"({n} active in {request.project})", retry_after=300)
            many = "lane" if tier and n == 1 else "lanes"
            return Verdict.defer(f"{n} {kind}{many} active in {request.project} ({kind}cap {cap})", retry_after=300)
        return Verdict.allow()


class MachineLaneCap:
    """DEFER a non-review lane when active lanes across every registered project reach the machine's cap: the
    lower of `max_lanes` and the active machine profile's `lanes_max_machine`, either of which may be unset.

    Review lanes are never deferred by this cap, so reported work can always drain; they still
    count in the total for non-review opens. The coordinator is not a lane and does not count."""

    REVIEW_ROLES = LaneCap.REVIEW_ROLES

    def __init__(self, store: StateStore, max_lanes: int | None,
                 projects: Iterable[str] | Callable[[], Iterable[str]] = ()) -> None:
        self.store = store
        self.max_lanes = max_lanes
        self.projects = projects

    def cap(self) -> tuple[int | None, str | None]:
        """The cap now (None: no cap), and the active profile's name when the profile sets it."""
        profile = active_profile()
        own = profile.values.get("lanes_max_machine")
        if own is not None and (self.max_lanes is None or own < self.max_lanes):
            return own, profile.name
        return self.max_lanes, None

    def used(self, projects: Iterable[str]) -> int:
        return sum(len(_active_lanes(self.store, p)) for p in projects)

    def check(self, request: LaneRequest) -> Verdict:
        if request.role in self.REVIEW_ROLES:
            return Verdict.allow()
        cap, profile = self.cap()
        if cap is None:
            return Verdict.allow()
        registered = self.projects() if callable(self.projects) else self.projects
        names = list(dict.fromkeys([*registered, request.project]))
        total = self.used(names)
        if total < cap:
            return Verdict.allow()
        scope = "1 project" if len(names) == 1 else f"{len(names)} projects"
        if profile:
            return Verdict.defer(f"profile {profile}: {cap} {'lane' if cap == 1 else 'lanes'} at most on this machine "
                                 f"({total} active across {scope})", retry_after=300)
        many = "lanes" if total != 1 else "lane"
        return Verdict.defer(f"{total} {many} active across {scope} (machine cap {cap})", retry_after=300)
