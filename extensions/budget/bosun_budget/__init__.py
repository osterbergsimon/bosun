"""A weekly usage budget: the `budget` Gate and the `bosun-budget` line (bosun-ero.3.1, README.md).

The usage figures come from a feed that a status line command appends to; the ceiling and the steps under
it come from one settings file outside every repo. Both are only read."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Mapping

from bosun.config import default_machine_path
from bosun.model import LaneRequest, Verdict, split_model

API = {"Gate": 1}

FEED = "~/.claude/usage-history.jsonl"
HARNESSES = ("claude", "claude-team")
MARGINS = {"margin_new": 7, "margin_stop": 4}  # percent points under the ceiling
REVIEW_ROLES = ("reviewer", "design-reviewer")
BUDGET = "main"  # the budget name in the line, as lane-control prints it
STEP_NAMES = {0: "none", 2: "no-new-work", 4: "stop"}
RESET_JITTER = 600  # seconds: reset times this close to the newest are the same window
WEEKLY_AHEAD = 8 * 86400  # seconds: a weekly reset further from now than this is not one
SESSION_AHEAD = 6 * 3600  # seconds: the same for a session reset, and for a sample's own time
TIME_LIMIT = 1e11  # seconds: beyond it a number is not an epoch time (milliseconds are)
RETRY_AFTER = 300
SETUP = "see extensions/budget/README.md in the bosun checkout"


class BudgetError(Exception):
    """No settings or no usage reading; the message is one line."""


@dataclass(frozen=True)
class Reading:
    weekly: int  # percent
    window: int  # the 5-hour window, percent
    age: float  # seconds
    weekly_reset: float  # epoch seconds: the reset times that name the windows read
    session_reset: float


def _sample(line: str, now: float) -> tuple[float, ...] | None:
    """(weekly_reset, session_reset, weekly, session, ts) of one feed line, or None when it is no sample."""
    try:
        raw = json.loads(line)
        values = [raw[k] for k in ("weekly_reset", "session_reset", "weekly", "session", "ts")]
    except (ValueError, TypeError, KeyError, RecursionError):
        return None
    # Range checks first: they are exact for any integer, and arithmetic on a huge one overflows.
    if not all(type(v) in (int, float) and 0 <= v < TIME_LIMIT for v in values):
        return None
    weekly_reset, session_reset, weekly, session, ts = values
    # Counted from now, not from ts: a line dated far ahead would otherwise be the newest window until then.
    if (weekly > 1 or session > 1 or weekly_reset - now > WEEKLY_AHEAD
            or max(session_reset, ts) - now > SESSION_AHEAD):
        return None
    return tuple(values)


def read_usage(feed: Path, now: float) -> Reading:
    """The samples of the newest weekly reset, of those the ones of the newest session reset, and the
    highest figures among them.

    Within one window usage only rises, so an idle session can only report too little, and one from before
    a reset carries older reset times. A window whose reset has passed reads 0."""
    try:
        with feed.open(errors="replace") as f:
            samples = [s for line in f if (s := _sample(line, now))]
    except (OSError, ValueError) as e:  # ValueError: a NUL in the path
        why = getattr(e, "strerror", None) or e
        raise BudgetError(f"cannot read the usage feed {feed}: {why}") from None
    if not samples:
        raise BudgetError(f"no usage sample in {feed}")
    resets = []
    for i in (0, 1):  # weekly first, then the session among its samples
        resets.append(max(s[i] for s in samples))
        samples = [s for s in samples if s[i] >= resets[i] - RESET_JITTER]
    weekly, session = (round(100 * max(s[2 + i] for s in samples)) if resets[i] > now else 0 for i in (0, 1))
    return Reading(weekly, session, max(0.0, now - max(s[4] for s in samples)), *resets)


@dataclass(frozen=True)
class Settings:
    ceiling: int
    projects: Mapping[str, int]
    margin_new: int
    margin_stop: int
    feed: Path
    harnesses: tuple[str, ...]
    override: int | None  # an active override's ceiling, for every project

    def ceiling_for(self, project: str | None) -> int:
        return self.override if self.override is not None else self.projects.get(project, self.ceiling)

    def thresholds(self, project: str | None) -> tuple[int, int]:
        """The weekly percent at which no new work starts, and at which everything stops."""
        ceiling = self.ceiling_for(project)
        return ceiling - self.margin_new, ceiling - self.margin_stop

    def step(self, project: str | None, weekly: int) -> int:
        no_new, stop = self.thresholds(project)
        return 4 if weekly >= stop else 2 if weekly >= no_new else 0


def settings_path() -> Path:
    """$BOSUN_BUDGET_CONFIG, else budget.toml beside bosun's machine config."""
    path = os.environ.get("BOSUN_BUDGET_CONFIG")
    return Path(path) if path else default_machine_path().with_name("budget.toml")


def load_settings() -> Settings:
    path = settings_path()

    def bad(why: str) -> BudgetError:
        return BudgetError(f"{path}: {why}")

    def keys(table: object, name: str, known: set[str]) -> dict:
        if not isinstance(table, dict):
            raise bad(f"{name or 'the file'} must be a table")
        if unknown := sorted(set(table) - known):
            raise bad(f"unknown key {name}{'.' if name else ''}{unknown[0]}")
        return table

    def percent(value: object, name: str) -> int:
        if type(value) is not int or not 0 <= value <= 100:
            raise bad(f"{name} must be a whole percent, 0 to 100")
        return value

    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise bad("no settings file; write one with at least `ceiling = <percent>`") from None
    except (OSError, ValueError) as e:
        raise bad(f"cannot read it: {e}") from None
    keys(data, "", {"ceiling", "projects", "feed", "harnesses", "override", *MARGINS})
    if "ceiling" not in data:
        raise bad("set `ceiling = <percent>`, the machine's weekly ceiling")
    projects = data.get("projects", {})
    if not isinstance(projects, dict):
        raise bad("projects must be a table")
    harnesses = data.get("harnesses", list(HARNESSES))
    if not isinstance(harnesses, list) or not all(isinstance(h, str) for h in harnesses):
        raise bad("harnesses must be a list of names")
    feed = data.get("feed", FEED)
    # os.path.expanduser leaves an unknown ~user as it is (not absolute); Path.expanduser raises
    if not isinstance(feed, str) or not os.path.isabs(os.path.expanduser(Path(feed))):
        raise bad("feed must be an absolute path (or start with ~)")
    values = {k: percent(data.get(k, v), k) for k, v in MARGINS.items()}
    override_ceiling = None
    if "override" in data:
        override = keys(data["override"], "override", {"until", "note", "ceiling", *MARGINS})
        until, note = override.get("until"), override.get("note")
        if not isinstance(until, datetime):
            raise bad("override.until must be a date and time, such as 2030-01-31T18:00:00Z")
        if not isinstance(note, str) or not note.strip():
            raise bad("override.note must hold the owner's words")
        changes = {k: percent(v, f"override.{k}") for k, v in override.items() if k not in ("until", "note")}
        try:
            live = until.timestamp() > time.time()  # a time with no offset is local
        except (ValueError, OverflowError):
            raise bad("override.until is out of range") from None
        if live:
            override_ceiling = changes.pop("ceiling", None)
            values.update(changes)
    if values["margin_new"] < values["margin_stop"]:
        raise bad("margin_new must not be less than margin_stop: no new work comes first")
    return Settings(ceiling=percent(data["ceiling"], "ceiling"),
                    projects={p: percent(v, f"projects.{p}") for p, v in projects.items()},
                    feed=Path(feed).expanduser(), harnesses=tuple(harnesses), override=override_ceiling, **values)


def _age(seconds: float) -> str:
    return f"{int(seconds // 60)} min" if seconds < 3600 else f"{int(seconds // 3600)} h"


class BudgetGate:
    """DEFER a lane once weekly usage is near its project's ceiling: at "no new work" every lane but the
    reviewers, so finished work can drain; at "stop" every lane. Settings and feed are read at each check."""

    def __init__(self, tiers: Mapping[str, str] | None = None) -> None:
        self.tiers = tiers or {}

    def check(self, request: LaneRequest) -> Verdict:
        harness = split_model(request.model or self.tiers.get(request.tier))[0]
        try:
            settings, problem = load_settings(), None
        except BudgetError as e:
            settings, problem = None, e
        if harness and harness not in (settings.harnesses if settings else HARNESSES):
            return Verdict.allow()
        try:
            if problem:
                raise problem
            reading = read_usage(settings.feed, time.time())
        except BudgetError as e:
            return Verdict.deny(f"budget: {e}; {SETUP}")
        step = settings.step(request.project, reading.weekly)
        if step == 0 or (step == 2 and request.role in REVIEW_ROLES):
            return Verdict.allow()
        threshold = settings.thresholds(request.project)[step // 2 - 1]
        return Verdict.defer(f"budget: weekly usage {reading.weekly}% (reading {_age(reading.age)} old), "
                             f"ceiling {settings.ceiling_for(request.project)}%: step {step} "
                             f"{STEP_NAMES[step]} (from {threshold}%)", retry_after=RETRY_AFTER)


def register(registry) -> None:
    registry.add_gate("budget", BudgetGate)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bosun-budget", description="Show the weekly usage budget.")
    parser.add_argument("--project", metavar="P", help="count with this project's ceiling")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--steps", action="store_true", help="show the thresholds instead of the reading")
    mode.add_argument("--tell", action="store_true",
                      help="at the stop step, tell running lanes and coordinators to push and stop")
    parser.add_argument("--dry-run", action="store_true", help="with --tell: print what it would send")
    args = parser.parse_args(argv)
    if args.dry_run and not args.tell:
        parser.error("--dry-run needs --tell")
    try:
        settings = load_settings()
        ceiling = settings.ceiling_for(args.project)
        if args.steps:
            no_new, stop = settings.thresholds(args.project)
            print(f"{BUDGET} ceiling={ceiling} margins={settings.margin_new}/{settings.margin_stop} "
                  f"no-new-work={no_new} stop={stop}")
            return 0
        try:
            reading = read_usage(settings.feed, time.time())
        except BudgetError:
            if args.tell:
                raise
            print(f"{BUDGET} unknown (the usage feed gave no reading)")  # lane-control's line, exit 0
            return 0
        if args.tell:
            from .tell import tell  # it imports bosun's CLI, which the gate does not need

            return tell(settings, reading, args.project, args.dry_run)
    except (BudgetError, OSError) as e:
        print(f"bosun-budget: {e}", file=sys.stderr)
        return 1 if args.tell else 2  # lane-control's budget-state: 2 is no config
    step = settings.step(args.project, reading.weekly)
    print(f"{BUDGET} weekly={reading.weekly} window={reading.window} ceiling={ceiling} step={step} "
          f"{STEP_NAMES[step]} window_step=0")
    return 0
