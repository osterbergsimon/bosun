"""machine.toml: this machine's named limit profiles, and which one is active now.

The rules are in docs/architecture.md ("The machine profiles"). contrib/heavy/heavy reads the same file with
its own copy of them; tests/fixtures/machine_profiles.json holds the cases both are tested against.
"""

from __future__ import annotations

import datetime
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import ConfigError

ENV = "BOSUN_MACHINE_TOML"  # names another file, for tests
PROFILE_KEYS = {"when_file", "hours", "slots", "slot_mem"}
NAME = re.compile(r"[A-Za-z0-9_-]+")


@dataclass(frozen=True)
class Profile:
    """The active profile: its name (None when none holds) and why it holds, with its own keys."""
    name: str | None
    why: str
    values: dict[str, Any] = field(default_factory=dict)


def machine_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(os.environ.get(ENV) or Path(base) / "bosun" / "machine.toml")


def active_profile(path: Path | None = None, now: datetime.datetime | None = None) -> Profile:
    """The first profile, in file order, whose conditions all hold. ConfigError names a wrong key."""
    path = path or machine_path()
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        return Profile(None, "no machine.toml")
    except (OSError, ValueError) as e:
        raise ConfigError(f"{path}: {e}") from None
    try:
        return _choose(data, now or datetime.datetime.now())
    except ValueError as e:
        raise ConfigError(f"{path}: {e}") from None


def _choose(data: dict[str, Any], now: datetime.datetime) -> Profile:
    for key in set(data) - {"profiles"}:
        raise ValueError(f"{key}: unknown key")
    profiles = data.get("profiles", {})
    if not isinstance(profiles, dict):
        raise ValueError("profiles: needs a table of profiles")
    chosen = None
    for name, profile in profiles.items():
        why = _check(f"profiles.{name}", name, profile, now)
        if chosen is None and why is not None:
            chosen = Profile(name, why, profile)
    return chosen or Profile(None, "no profile holds")


def _check(key: str, name: str, profile: Any, now: datetime.datetime) -> str | None:
    """Why the profile holds, or None when it does not; ValueError when it is not valid."""
    if not NAME.fullmatch(name):
        raise ValueError(f"{key}: use letters, digits, - and _ in a profile's name")
    if not isinstance(profile, dict):
        raise ValueError(f"{key}: needs a table")
    for unknown in set(profile) - PROFILE_KEYS:
        raise ValueError(f"{key}.{unknown}: unknown key")
    slots = profile.get("slots", {})
    if not isinstance(slots, dict):
        raise ValueError(f"{key}.slots: needs a table of pools")
    for pool, count in slots.items():
        if not NAME.fullmatch(pool) or type(count) is not int or count < 0:
            raise ValueError(f"{key}.slots.{pool}: needs a pool name of letters, digits, - and _, "
                             "and a whole number, 0 or more")
    mem = profile.get("slot_mem", "8G")
    if not isinstance(mem, str) or not re.fullmatch(r"[1-9][0-9]*[MGT]", mem):
        raise ValueError(f"{key}.slot_mem: needs an amount such as \"12G\"")
    reasons, holds = [], True
    if "when_file" in profile:
        written = profile["when_file"]
        if not isinstance(written, str) or not os.path.isabs(os.path.expanduser(written)):
            raise ValueError(f"{key}.when_file: needs a path that starts with / or ~")
        holds &= os.path.exists(os.path.expanduser(written))
        reasons.append(f"when_file {written} exists")
    if "hours" in profile:
        written = profile["hours"]
        hours = re.fullmatch(r"([0-9]{1,2})-([0-9]{1,2})", written) if isinstance(written, str) else None
        start, end = map(int, hours.groups()) if hours else (0, 0)
        if not hours or max(start, end) > 23 or start == end:
            raise ValueError(f"{key}.hours: needs two different hours from 0 to 23, such as \"22-07\"")
        holds &= start <= now.hour < end if start < end else (now.hour >= start or now.hour < end)
        reasons.append(f"hours {written}")
    return (", ".join(reasons) or "no condition") if holds else None
