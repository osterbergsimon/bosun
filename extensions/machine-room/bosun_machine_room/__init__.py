"""The `machine-room` Gate: defer a lane while this machine is short of memory (README.md)."""

from __future__ import annotations

import math
import tomllib
from pathlib import Path
from typing import Any, Mapping

from bosun.config import ConfigError, default_machine_path
from bosun.machine import active_profile, loosens
from bosun.model import LaneRequest, Verdict

API = {"Gate": 1}

MEMINFO = Path("/proc/meminfo")
FLOOR_GIB = 6.0
RETRY_AFTER = 300


def _floor_gib() -> float:
    """`floor_gib` of machine-room.toml beside bosun's machine config; the default without the file."""
    path = default_machine_path().with_name("machine-room.toml")
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        return FLOOR_GIB
    except (OSError, ValueError) as e:
        raise ConfigError(f"{path}: cannot read it: {e}") from None
    if unknown := sorted(set(data) - {"floor_gib"}):
        raise ConfigError(f"{path}: unknown key {unknown[0]!r}; only floor_gib")
    floor = data.get("floor_gib", FLOOR_GIB)
    if type(floor) not in (int, float) or not 0 < floor < math.inf:
        raise ConfigError(f"{path}: floor_gib must be a number of GiB above 0")
    return floor


def _available_gib() -> float:
    def bad(why: str) -> ConfigError:
        return ConfigError(f"machine-room: {why}; this gate needs Linux's MemAvailable, "
                           "so take it out of `gates` on this machine")

    try:
        for line in MEMINFO.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / (1024 * 1024)  # meminfo's kB are KiB
    except (OSError, ValueError, IndexError) as e:
        raise bad(f"cannot read {MEMINFO}: {e}") from None
    raise bad(f"{MEMINFO} has no MemAvailable line")


class MachineRoomGate:
    """DEFER any lane, reviewers too, while MemAvailable is under the floor. The floor is the active
    machine profile's `room_floor_gib` where it sets one, else the machine's own; when the gate is required
    (`required_options` is not None) a profile may only raise it. All are read at each check; a bad setting or
    no meminfo raises ConfigError here, so only `lane open` stops on it."""

    def __init__(self, required_options: Mapping[str, Any] | None = None) -> None:
        self.required = required_options is not None

    def check(self, request: LaneRequest) -> Verdict:
        floor, profile, by = _floor_gib(), active_profile(), ""
        if (own := profile.values.get("room_floor_gib")) is not None:
            if self.required and own < floor:
                raise loosens(profile, "room_floor_gib", own, floor, "machine-room")
            floor, by = own, f" (profile {profile.name})"
        available = _available_gib()
        if available >= floor:
            return Verdict.allow()
        shown = math.floor(available * 100) / 100  # rounded down: never reads as the floor
        return Verdict.defer(f"machine-room: {shown:.2f} GiB of memory available, under the floor of "
                             f"{floor:.2f} GiB{by}", retry_after=RETRY_AFTER)


def register(registry) -> None:
    registry.add_gate("machine-room", MachineRoomGate)
