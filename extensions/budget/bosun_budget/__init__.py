"""A weekly usage budget: the `budget` Gate and the `bosun-budget` line (bosun-ero.3.1, README.md).

The usage figures come from a feed that a status line command appends to; the ceiling and the steps under
it come from one settings file outside every repo. Both are only read."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Mapping

from bosun.model import LaneRequest, Verdict, split_model

API = {"Gate": 1}

FEED = "~/.claude/usage-history.jsonl"
HARNESSES = ("claude", "claude-team")
MARGINS = {"margin_new": 7, "margin_stop": 4}  # percent points under the ceiling
REVIEW_ROLES = ("reviewer", "design-reviewer")
STEP_NAMES = {0: "ok", 2: "no-new-work", 4: "stop"}
RESET_GRAIN = 600  # seconds: reset times jitter, so they are rounded to 10 minutes
TAIL_BYTES = 1 << 20  # "recent samples": what the end of the feed holds
RETRY_AFTER = 300
SETUP = "see extensions/budget/README.md in the bosun checkout"


class BudgetError(Exception):
    """No settings or no usage reading; the message is one line."""


@dataclass(frozen=True)
class Reading:
    weekly: int  # percent
    window: int  # the 5-hour window, percent
    age: float  # seconds


def read_usage(feed: Path, now: float) -> Reading:
    """The newest (weekly reset, session reset) pair among recent samples, and the highest figures in it.

    Within one window usage only rises, so an idle session can only report too little, and one from before
    a reset carries older reset times. A window whose reset has passed reads 0."""
    try:
        with feed.open("rb") as f:
            start = max(0, f.seek(0, os.SEEK_END) - TAIL_BYTES)
            f.seek(start)
            lines = f.read().decode(errors="replace").splitlines()
    except OSError as e:
        raise BudgetError(f"cannot read the usage feed {feed}: {e.strerror}") from None
    samples = []
    for line in lines[1 if start else 0:]:  # a tail starts inside a line
        try:
            raw = json.loads(line)
            values = [raw[k] for k in ("ts", "weekly", "session", "weekly_reset", "session_reset")]
        except (ValueError, TypeError, KeyError):
            continue
        if all(type(v) in (int, float) and math.isfinite(v) for v in values):
            ts, weekly, session, *resets = values
            samples.append((tuple(round(r / RESET_GRAIN) * RESET_GRAIN for r in resets), weekly, session, ts))
    if not samples:
        raise BudgetError(f"no usage sample in {feed}")
    newest = max(s[0] for s in samples)
    current = [s for s in samples if s[0] == newest]
    weekly, session = (round(100 * max(s[i] for s in current)) if newest[i - 1] > now else 0 for i in (1, 2))
    return Reading(weekly, session, max(0.0, now - max(s[3] for s in current)))


@dataclass(frozen=True)
class Settings:
    ceiling: int
    projects: Mapping[str, int] = field(default_factory=dict)
    margin_new: int = MARGINS["margin_new"]
    margin_stop: int = MARGINS["margin_stop"]
    feed: Path = Path(FEED)
    harnesses: tuple[str, ...] = HARNESSES
    override: int | None = None  # an active override's ceiling, for every project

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
    if path := os.environ.get("BOSUN_BUDGET_CONFIG"):
        return Path(path)
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "bosun" / "budget.toml"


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
        raise bad('no settings file; write one with at least `ceiling = <percent>`') from None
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
    if not isinstance(feed, str) or not Path(feed).expanduser().is_absolute():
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
        if until.timestamp() > time.time():  # a time with no offset is local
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
    parser = argparse.ArgumentParser(prog="bosun-budget", description="Show the weekly usage budget. Read-only.")
    parser.add_argument("--project", metavar="P", help="count with this project's ceiling")
    parser.add_argument("--steps", action="store_true", help="show the thresholds instead of the reading")
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
        ceiling = settings.ceiling_for(args.project)
        if args.steps:
            no_new, stop = settings.thresholds(args.project)
            print(f"ceiling={ceiling} margins={settings.margin_new}/{settings.margin_stop} "
                  f"no-new-work={no_new} stop={stop}")
            return 0
        reading = read_usage(settings.feed, time.time())
    except BudgetError as e:
        print(f"bosun-budget: {e}", file=sys.stderr)
        return 1
    step = settings.step(args.project, reading.weekly)
    print(f"weekly={reading.weekly} window={reading.window} ceiling={ceiling} step={step} "
          f"{STEP_NAMES[step]} window_step=0")
    return 0
