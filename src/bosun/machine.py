"""machine.toml: this machine's named limit profiles, and which one is active now.

The rules are in docs/architecture.md ("The machine profiles"). contrib/heavy/heavy reads the same file with
its own copy of them; tests/fixtures/machine_profiles.json holds the cases both are tested against.
"""

from __future__ import annotations

import datetime
import math
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import ConfigError
from .model import TIERS

ENV = "BOSUN_MACHINE_TOML"  # names another file, for tests
PROFILE_KEYS = {"when_file", "hours", "slots", "slot_mem", "lanes_max", "lanes_max_machine", "lanes_per_tier",
                "room_floor_gib"}
NAME = re.compile(r"[A-Za-z0-9_-]+")


@dataclass(frozen=True)
class Profile:
    """A profile: its name and why it holds (None when it does not), with its own keys. For the active one, no
    name when none holds, and why not."""
    name: str | None
    why: str | None
    values: dict[str, Any] = field(default_factory=dict)


def machine_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(os.environ.get(ENV) or Path(base) / "bosun" / "machine.toml")


def active_profile(path: Path | None = None, now: datetime.datetime | None = None) -> Profile:
    """The first profile, in file order, whose conditions all hold. ConfigError names a wrong key."""
    profiles = all_profiles(path, now)
    if profiles is None:
        return Profile(None, "no machine.toml")
    return next((p for p in profiles if p.why is not None), Profile(None, "no profile holds"))


def all_profiles(path: Path | None = None, now: datetime.datetime | None = None) -> list[Profile] | None:
    """Every profile, in file order; None without the file. ConfigError names a wrong key."""
    path, now = path or machine_path(), now or datetime.datetime.now()
    try:
        data = tomllib.loads(path.read_text())
        for key in set(data) - {"profiles"}:
            raise ValueError(f"{key}: unknown key")
        profiles = data.get("profiles", {})
        if not isinstance(profiles, dict):
            raise ValueError("profiles: needs a table of profiles")
        return [Profile(name, _check(f"profiles.{name}", name, values, now), values)
                for name, values in profiles.items()]
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ConfigError(f"{path}: {e}") from None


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
    tiers = profile.get("lanes_per_tier", {})
    if not isinstance(tiers, dict):
        raise ValueError(f"{key}.lanes_per_tier: needs a table of tiers")
    caps = {limit: profile.get(limit, 0) for limit in ("lanes_max", "lanes_max_machine")}
    for tier, most in tiers.items():
        if tier not in TIERS:
            raise ValueError(f"{key}.lanes_per_tier.{tier}: no such tier ({', '.join(TIERS)})")
        caps[f"lanes_per_tier.{tier}"] = most
    for limit, most in caps.items():
        if type(most) is not int or most < 0:
            raise ValueError(f"{key}.{limit}: needs a whole number, 0 or more")
    floor = profile.get("room_floor_gib", 1)
    if type(floor) not in (int, float) or not 0 < floor < math.inf:
        raise ValueError(f"{key}.room_floor_gib: needs a number of GiB above 0")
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
