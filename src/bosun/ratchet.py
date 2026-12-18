"""The ratchet's state machine: one `ratchet.json` per project, as plain data. Standard library only.

No git, no GitHub, no files: the CLI reads the state under the project's lock, calls these functions and
writes what they give back. Layout and rules: docs/architecture.md (The ratchet).

    phase "on"        cycles may start (below every cap)
    phase "draining"  `off` ran or the end time passed: no new cycle; the running one still lands
    (no file)         off; history is in events.jsonl
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping, Sequence

VERSION = 1
CYCLE_PHASES = ("idle", "scout", "build", "review", "merge")
# Where a cycle may go from each phase; any phase may go back to idle (the lane was dropped).
NEXT = {"idle": ("scout", "build"), "scout": ("build",), "build": ("review",),
        "review": ("build", "merge"), "merge": ()}
MAX_ROUNDS = 2  # review rounds per item; not clean after the second: park it
BUDGET_MIN = 240  # a lane's default budget, minutes from its start to its deadline
FINDINGS_MAX = 4000
ISSUE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")  # a bosun issue id: one safe token
OWNER_REPORT_KINDS = ("scouts-empty", "parked-ask")
DIGEST_HOUR = "08:00"  # local time of day of the once-a-day digest on the summary PR
DIGEST_WINDOW_H = 24  # hours the digest covers


class RatchetError(Exception):
    """A refused change, as one line."""


def now() -> datetime:
    return datetime.now().astimezone()


def stamp(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _time_of_day(text: str, flag: str) -> tuple[int, int] | None:
    """(hour, minute) of an `HH:MM` text; None when it is not in that shape."""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", text.strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        raise RatchetError(f"{flag} {text!r}: not a time of day")
    return hour, minute


NO_LIMIT = "none"  # `--until none`, `--max-items none`: the explicit "no end", "no cap"
_UNIT = {"m": timedelta(minutes=1), "h": timedelta(hours=1), "d": timedelta(days=1), "w": timedelta(weeks=1)}


def parse_until(text: str, at: datetime) -> datetime | None:
    """`none` (no end: until `ratchet off`), a relative duration (`90m`, `12h`, `3d`, `2w`), `HH:MM` (the
    next such local time after `at`) or an ISO 8601 time (local when it has no offset)."""
    if text.strip().lower() == NO_LIMIT:
        return None
    rel = re.fullmatch(r"(\d+)([mhdw])", text.strip().lower())
    if rel:
        if int(rel.group(1)) < 1:
            raise RatchetError(f"--until {text!r}: a duration is 1 or more")
        try:
            return at + int(rel.group(1)) * _UNIT[rel.group(2)]
        except (OverflowError, ValueError):
            raise RatchetError(f"--until {text!r}: too far ahead") from None
    hm = _time_of_day(text, "--until")
    if hm is not None:
        end = at.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
        return end if end > at else end + timedelta(days=1)
    try:
        end = datetime.fromisoformat(text.strip())
    except ValueError:
        raise RatchetError(f"--until {text!r}: give a duration (12h, 3d, 2w), HH:MM, an ISO 8601 time or "
                           f"{NO_LIMIT}") from None
    end = end if end.tzinfo else end.astimezone()
    if end <= at:
        raise RatchetError(f"--until {text!r} is not in the future")
    return end


def parse_digest_hour(text: str) -> tuple[int, int]:
    """`HH:MM` (local time of day) for the daily digest; refuses anything else."""
    hm = _time_of_day(text, "--digest-hour")
    if hm is None:
        raise RatchetError(f"--digest-hour {text!r}: give HH:MM")
    return hm


def away_branch(at: datetime) -> str:
    return f"away/{at.date().isoformat()}"


def check(state: Any) -> dict[str, Any]:
    """The state as read, or RatchetError when it is not one this version can trust. An unreadable state
    starts nothing and is never overwritten by `on`: it holds the record of what was merged."""
    if not isinstance(state, Mapping):
        raise RatchetError("ratchet.json is not an object")
    if state.get("v") != VERSION:
        raise RatchetError(f"ratchet.json has version {state.get('v')!r}; this bosun reads {VERSION}")
    if state.get("phase") not in ("on", "draining"):
        raise RatchetError(f"ratchet.json has phase {state.get('phase')!r}")
    for key in ("period", "caps", "owner", "git", "cycle"):
        if not isinstance(state.get(key), Mapping):
            raise RatchetError(f"ratchet.json has no {key}")
    if not isinstance(state.get("merges"), list):
        raise RatchetError("ratchet.json has no merges")
    if not isinstance(state.get("syncs", []), list):
        raise RatchetError("ratchet.json has syncs that are not a list")
    if not isinstance(state.get("parks", []), list):
        raise RatchetError("ratchet.json has parks that are not a list")
    if not isinstance(state.get("blocked") or {}, Mapping):
        raise RatchetError("ratchet.json has blocked that is not an object")
    raw_reports = state.get("reports")
    if raw_reports is not None:
        if not isinstance(raw_reports, list):
            raise RatchetError("ratchet.json has reports that are not a list")
        for entry in raw_reports:
            if not isinstance(entry, Mapping) or entry.get("kind") not in OWNER_REPORT_KINDS:
                raise RatchetError("ratchet.json has a report with an unknown kind")
            if entry["kind"] == "parked-ask":
                issue = entry.get("issue")
                if not isinstance(issue, str) or not ISSUE_ID.fullmatch(issue):
                    raise RatchetError("ratchet.json has a parked-ask report without a bosun issue id")
            elif entry.get("issue") not in (None, ""):
                raise RatchetError("ratchet.json has a scouts-empty report with an issue id")
    if not isinstance(state["cycle"].get("blocked_item") or {}, Mapping):
        raise RatchetError("ratchet.json has cycle.blocked_item that is not an object")
    if state["cycle"].get("phase") not in CYCLE_PHASES:
        raise RatchetError(f"ratchet.json has cycle phase {state['cycle'].get('phase')!r}")
    for where, key, required in (("period", "started", True), ("period", "end", False),
                                 ("period", "ended", False), ("cycle", "lane_started", False),
                                 ("cycle", "deadline", False)):
        value = state[where].get(key)
        if value is None and not required:
            continue
        try:
            if parse_time(value).tzinfo is None:
                raise ValueError
        except (TypeError, ValueError):
            raise RatchetError(f"ratchet.json has {where}.{key} {value!r}, not an ISO 8601 time with offset") from None
    return dict(state)


def idle_cycle(at: datetime, last_outcome: str | None = None,
               blocked_item: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """`blocked_item` {item, lane, fix}: an item waiting, its lane open, for a fix item; kept until it is back."""
    cycle = {"phase": "idle", "item": None, "lane": None, "reviewer": None, "pr": None, "round": 0,
             "lane_started": None, "budget_min": None, "deadline": None, "updated": stamp(at), "last_outcome": last_outcome}
    return {**cycle, "blocked_item": dict(blocked_item)} if blocked_item else cycle


def start(at: datetime, integration: str, start_sha: str, end: datetime | None, max_items: int | None,
          focus: str = "", deny_paths: tuple[str, ...] = ()) -> dict[str, Any]:
    """A new period. `end` None: until the owner says off."""
    if max_items is not None and max_items < 1:
        raise RatchetError("--max-items must be 1 or more")
    return {
        "v": VERSION, "phase": "on",
        "period": {"started": stamp(at), "end": None if end is None else stamp(end), "ended": None},
        "caps": {"max_items": max_items},
        "owner": {"focus": focus, "deny_paths": list(deny_paths)},
        "git": {"branch": away_branch(at), "integration": integration, "pr": None, "start_sha": start_sha},
        "merges": [], "parks": [], "syncs": [], "blocked": None, "reports": [],
        "cycle": idle_cycle(at),
    }


def parse_max_items(text: str) -> int | None:
    """`--max-items`: a count of 1 or more, or `none` for no cap (None)."""
    if text.strip().lower() == NO_LIMIT:
        return None
    try:
        n = int(text)
    except ValueError:
        raise RatchetError(f"--max-items {text!r}: give a number of 1 or more, or {NO_LIMIT}") from None
    if n < 1:
        raise RatchetError("--max-items must be 1 or more")
    return n


def change_caps(state: Mapping[str, Any], at: datetime, end: datetime | None | str, max_items: int | None | str,
                focus: str | None, deny_paths: tuple[str, ...] | None) -> dict[str, Any]:
    """`on --continue`: change what is given, keep the rest. `end` and `max_items` "keep" leave them as
    they are; None removes the end or the cap."""
    if state["phase"] != "on":
        raise RatchetError("the ratchet is draining; wrap it up with `bosun ratchet drained` before a new period")
    new = {**state, "period": dict(state["period"]), "caps": dict(state["caps"]), "owner": dict(state["owner"])}
    if end != "keep":
        new["period"]["end"] = None if end is None else stamp(end)  # type: ignore[arg-type]
    if max_items != "keep":
        if max_items is not None and max_items < 1:  # type: ignore[operator]
            raise RatchetError("--max-items must be 1 or more")
        new["caps"]["max_items"] = max_items
    if focus is not None:
        if focus != state["owner"].get("focus"):  # a new focus voids "both scout passes came up empty"
            new["reports"] = [r for r in reports_of(state) if r["kind"] != "scouts-empty"]
        new["owner"]["focus"] = focus
    if deny_paths is not None:
        new["owner"]["deny_paths"] = list(deny_paths)
    return new


def ended(state: Mapping[str, Any], at: datetime) -> bool:
    end = state["period"].get("end")
    return end is not None and parse_time(end) <= at


def settle(state: Mapping[str, Any], at: datetime) -> tuple[dict[str, Any], bool]:
    """The lazy end rule: a period whose end time has passed drains, written by whoever reads it first.
    Gives (state, whether it changed)."""
    if state["phase"] == "on" and ended(state, at):
        return drain(state, at), True
    return dict(state), False


def drain(state: Mapping[str, Any], at: datetime) -> dict[str, Any]:
    return {**state, "phase": "draining", "period": {**state["period"], "ended": stamp(at)}}


def counted(state: Mapping[str, Any]) -> int:
    """The merges that count toward --max-items: every one not dropped since."""
    return sum(1 for m in state.get("merges") or () if not m.get("dropped"))


def cap_reached(state: Mapping[str, Any]) -> str | None:
    """Why no new cycle may start for a cap, or None."""
    most = state["caps"].get("max_items")
    if most is not None and counted(state) >= most:
        return f"--max-items {most} reached ({counted(state)} merged)"
    return None


def find_merge(merges: Sequence[Mapping[str, Any]], item: str) -> int:
    """The index of the merge `item` names: its PR number (`41` or `#41`) or a prefix of at least 7 hex
    digits of its squash commit's sha."""
    text = item.strip().removeprefix("#")
    found = [i for i, m in enumerate(merges) if text.isdigit() and m.get("pr") == int(text)]
    if not found and re.fullmatch(r"[0-9a-f]{7,64}", text):
        found = [i for i, m in enumerate(merges) if str(m.get("sha", "")).startswith(text)]
    if len(found) != 1:
        what = f"#{text}" if text.isdigit() else text
        raise RatchetError(f"no item {what} in this period" if not found else f"{what} names more than one item")
    return found[0]


def dropped(state: Mapping[str, Any], at: datetime, index: int, revert: str,
            checks: Sequence[Mapping[str, str]] = ()) -> tuple[dict[str, Any], dict[str, Any]]:
    """Record merge `index` dropped: its squash commit reverted on the away branch as commit `revert`. It
    stays listed, marked, and no longer counts toward --max-items. Gives (new state, event data)."""
    merges = [dict(m) for m in state["merges"]]
    m = merges[index]
    if m.get("dropped"):
        raise RatchetError(f"#{m.get('pr')} is already dropped (reverted as {m['dropped'].get('revert')})")
    m["dropped"] = {"revert": revert, "at": stamp(at), **({"checks": [dict(c) for c in checks]} if checks else {})}
    data = {"outcome": "dropped", "branch": state["git"]["branch"], "pr": m.get("pr"), "item": m.get("item"),
            "sha": m.get("sha"), "revert": revert, "issue": m.get("issue"), "at": stamp(at)}
    return {**state, "merges": merges}, data


def why_no_new_cycle(state: Mapping[str, Any]) -> str | None:
    if state["phase"] != "on":
        return "the ratchet is draining"
    return cap_reached(state)  # a recorded sync block does not hold cycles back: they build on the unsynced branch


def starts_lane(state: Mapping[str, Any], phase: str) -> bool:
    """Whether stepping the cycle to `phase` starts a new lane: a scout, or a build not after its own review."""
    old = state["cycle"]["phase"]
    return phase != old and (phase == "scout" or (phase == "build" and old != "review"))


def why_no_sync(state: Mapping[str, Any], wrap_up: bool = False) -> str | None:
    """Why the away branch may not take the integration branch in now, or None: only on, between cycles;
    or, `wrap_up`, when the period may be drained (the summary PR is made ready to land)."""
    if wrap_up:
        try:
            may_drain(state)
        except RatchetError as e:
            return str(e)
    elif state["phase"] != "on":
        return "the ratchet is draining; no new cycle needs the integration branch"
    c = state["cycle"]
    if c["phase"] != "idle":
        return f"a cycle is at {c['phase']} ({c.get('item') or 'no item yet'}); sync between cycles"
    return None


def synced(state: Mapping[str, Any], at: datetime, integration_sha: str, sha: str | None,
           wrap_up: bool = False, checks: Sequence[Mapping[str, str]] = ()) -> tuple[dict[str, Any], dict[str, Any]]:
    """Record the integration branch at `integration_sha` taken into the away branch as merge commit `sha`
    (None: it already was), and clear a block. Never counts toward --max-items. Gives (new state, event data)."""
    why = why_no_sync(state, wrap_up)
    if why:
        raise RatchetError(why)
    syncs = list(state.get("syncs", []))
    data: dict[str, Any] = {"outcome": "merged" if sha else "current", "branch": state["git"]["branch"],
                            "integration": state["git"]["integration"], "from": integration_sha}
    if sha:
        data["sha"] = sha
        syncs.append({"from": integration_sha, "sha": sha, "at": stamp(at)})
        if checks:
            data["checks"] = syncs[-1]["checks"] = [dict(c) for c in checks]
    # `met`: the integration sha the away branch now has, merged in or already there (the empty-scouts hold).
    return {**state, "syncs": syncs, "blocked": None, "git": {**state["git"], "met": integration_sha}}, data


def queue_unreadable(state: Mapping[str, Any], at: datetime) -> dict[str, Any] | None:
    """The state with the first time the owner's queue could not be read this period recorded (kept for the
    summary), or None when it is already recorded."""
    if state.get("queue_unreadable"):
        return None
    return {**state, "queue_unreadable": {"at": stamp(at)}}


def sync_blocked(state: Mapping[str, Any], at: datetime, outcome: str, reason: str,
                 integration_sha: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Record a sync that could not land (`conflict` or `red`). Cycles go on, on the unsynced away branch; the
    next sync is tried again before each cycle, and one that lands clears the block."""
    if outcome not in ("conflict", "red"):
        raise RatchetError(f"unknown sync outcome {outcome!r}; conflict or red")
    blocked = {"outcome": outcome, "reason": reason, "from": integration_sha, "at": stamp(at)}
    data = {"outcome": outcome, "branch": state["git"]["branch"], "integration": state["git"]["integration"],
            "from": integration_sha, "reason": reason}
    return {**state, "blocked": blocked}, data


def step(state: Mapping[str, Any], at: datetime, phase: str, item: str | None = None, lane: str | None = None,
         pr: int | None = None, budget_min: int | None = None, blocked: bool = False) -> dict[str, Any]:
    """Record the cycle's next phase. A scout, or a build that does not follow its own review, is a new
    lane: its start is now and its deadline now plus its budget. A build after a review keeps both.
    `blocked` (with idle) records the item and its lane as waiting for a fix item (`blocked_item`)."""
    cycle = dict(state["cycle"])
    old = cycle["phase"]
    if phase not in CYCLE_PHASES:
        raise RatchetError(f"unknown phase {phase!r}; one of {', '.join(CYCLE_PHASES)}")
    held = cycle.get("blocked_item")
    if blocked:
        if phase != "idle" or old not in ("build", "review", "merge") or not cycle.get("lane"):
            raise RatchetError("--blocked goes with --phase idle, on a build, review or merge whose lane is recorded")
        held = {"item": cycle.get("item"), "lane": cycle["lane"], "fix": False}
    if phase == "idle":
        return {**state, "cycle": idle_cycle(at, cycle.get("last_outcome"), held)}
    # The same phase again is allowed: it fills in what is now known (the lane id, the PR).
    if phase != old and phase not in NEXT[old]:
        allowed = ", ".join((*NEXT[old], "idle"))
        hint = " (close it: --close merged or parked)" if old == "merge" else ""
        raise RatchetError(f"the cycle is at {old}; next is {allowed}, not {phase}{hint}")
    new_lane = starts_lane(state, phase)
    if new_lane:
        why = why_no_new_cycle(state)
        if why:
            raise RatchetError(f"no new cycle: {why}. Wrap up with `bosun ratchet drained`")
    if phase == "review" and old == "build" and cycle["round"] >= MAX_ROUNDS:
        raise RatchetError(f"{MAX_ROUNDS} review rounds done; park it: --close parked --findings ...")
    if phase == "build" and old == "scout" and not item:
        raise RatchetError("a build needs the --item it builds (the scout's pick)")
    if new_lane:
        budget = BUDGET_MIN if budget_min is None else budget_min
        if budget < 1:
            raise RatchetError("--budget-min must be 1 or more")
        cycle.update(lane=None, reviewer=None, pr=None, round=0, lane_started=stamp(at), budget_min=budget,
                     deadline=stamp(at + timedelta(minutes=budget)))
        if phase == "scout":
            cycle["item"] = None
    elif budget_min is not None:
        raise RatchetError("--budget-min is set when a lane starts (scout, or a build after a scout or idle)")
    if phase == "review" and old == "build":
        cycle["round"] += 1
        cycle["reviewer"] = None  # a fresh reviewer each round
    if lane:  # the builder (or scout) is `lane`; a reviewer is its own lane, beside it
        cycle["reviewer" if phase == "review" else "lane"] = lane
    if item:
        cycle["item"] = item
    if pr is not None:
        cycle["pr"] = pr
    if phase in ("build", "review", "merge") and not cycle.get("item"):
        raise RatchetError(f"a {phase} needs the --item it is for")
    if new_lane and phase == "build" and held:
        if lane == held.get("lane"):
            del cycle["blocked_item"]  # the blocked item is back
        else:
            cycle["blocked_item"] = {**held, "fix": True}
    cycle["phase"] = phase
    cycle["updated"] = stamp(at)
    return {**state, "cycle": cycle}


def close(state: Mapping[str, Any], at: datetime, outcome: str, sha: str | None = None, pr: int | None = None,
          findings: str | None = None, issue: str | None = None,
          checks: Sequence[Mapping[str, str]] = (),
          paths: Sequence[str] = ()) -> tuple[dict[str, Any], dict[str, Any]]:
    """Close the cycle as merged (at the merge phase, with the item's squash commit's sha) or parked (with the
    findings that stopped it). Gives (new state, the `ratchet.cycle` event's data)."""
    cycle = state["cycle"]
    if cycle["phase"] == "idle":
        raise RatchetError("no cycle to close: it is idle")
    data: dict[str, Any] = {"outcome": outcome, "item": cycle.get("item"), "pr": pr or cycle.get("pr"),
                            "rounds": cycle.get("round", 0), "lane": cycle.get("lane")}
    started = cycle.get("lane_started")
    if started:
        data["lane_minutes"] = int((at - parse_time(started)).total_seconds() // 60)
    merges = list(state["merges"])
    parks = list(state.get("parks", []))
    if outcome == "merged":
        if cycle["phase"] != "merge":
            raise RatchetError(f"the cycle is at {cycle['phase']}; only a merge closes as merged")
        if not sha or not re.fullmatch(r"[0-9a-f]{7,64}", sha):
            raise RatchetError("--close merged needs --sha, the item's squash commit on the away branch")
        if not data["pr"]:
            raise RatchetError("--close merged needs --pr, the PR that was merged")
        data["sha"] = sha
        merge = {"pr": data["pr"], "item": data["item"], "sha": sha, "at": stamp(at)}
        if issue:
            merge["issue"] = issue
        if paths:
            merge["paths"] = sorted(set(paths))
        if checks:
            data["checks"] = merge["checks"] = [dict(c) for c in checks]
        merges.append(merge)
    elif outcome == "parked":
        text = (findings or "").strip()
        if not text:
            raise RatchetError("--close parked needs --findings: why the item did not land")
        if len(text) > FINDINGS_MAX:
            raise RatchetError(f"--findings is {len(text)} characters; at most {FINDINGS_MAX}")
        data["findings"] = text
        parks.append({"item": cycle.get("item"), "pr": cycle.get("pr"), "at": stamp(at)})
        parks = [p for p in parks if _events_in_window([p], at)]  # the digest reads only the last day
    else:
        raise RatchetError(f"unknown outcome {outcome!r}; merged or parked")
    return {**state, "merges": merges, "parks": parks,
            "cycle": idle_cycle(at, outcome, cycle.get("blocked_item"))}, data


def why_no_merge(state: Mapping[str, Any], lane: str) -> str | None:
    """Why `lane`'s item may not merge into the away branch now, or None. A draining period still lands
    the running item; a reached --max-items cap lands nothing more (the Nth merge is the last)."""
    cap = cap_reached(state)
    if cap:
        return f"{cap}; nothing more merges this period"
    c = state["cycle"]
    if c["phase"] not in ("review", "merge"):
        return (f"the cycle is at {c['phase']}, not review or merge; record the item's review first "
                "(`bosun ratchet cycle --phase review`)")
    if c.get("lane") != lane:
        return (f"the cycle's build lane is {c.get('lane') or 'not recorded'}, not {lane}; "
                f"record it with `bosun ratchet cycle --phase {c['phase']} --lane {lane}`")
    if not c.get("item"):
        return "the cycle names no item"
    return None


def merged(state: Mapping[str, Any], at: datetime, lane: str, sha: str, pr: int,
           issue: str | None = None, checks: Sequence[Mapping[str, str]] = (),
           paths: Sequence[str] = ()) -> tuple[dict[str, Any], dict[str, Any]]:
    """Record `lane`'s item squashed onto the away branch as commit `sha`: the cycle goes to merge
    (from review) and closes as merged, counting toward --max-items. Gives (new state, event data)."""
    why = why_no_merge(state, lane)
    if why:
        raise RatchetError(why)
    if state["cycle"]["phase"] == "review":
        state = step(state, at, "merge", pr=pr)
    return close(state, at, "merged", sha=sha, pr=pr, issue=issue, checks=checks, paths=paths)


def _deny_variants(glob: str) -> list[str]:
    """The glob as written, and as the owner may have meant it: no leading `./` or `/`, no trailing `/`,
    and each `**/` segment also read as no folder at all."""
    found = [glob]
    bare = re.sub(r"^(\./|/)+", "", glob).rstrip("/")
    if bare != glob:
        found.append(bare)
    for v in found:  # grows while we walk it: every combination of dropped `**/` segments
        for m in re.finditer(r"(?<![^/])\*\*/", v):
            w = v[:m.start()] + v[m.end():]
            if w not in found:
                found.append(w)
    return found


def deny_hits(paths: Iterable[str], globs: Iterable[str]) -> list[str]:
    """The paths a deny glob matches, or that lie under a folder it matches (fnmatch: `*` also crosses
    `/`), in order, each once."""
    variants = [v for g in globs if g for v in _deny_variants(g)]
    return [p for p in dict.fromkeys(paths)
            if any(fnmatch.fnmatchcase(p, v) or fnmatch.fnmatchcase(p, v + "/*") for v in variants)]


def may_drain(state: Mapping[str, Any]) -> None:
    """`drained` closes the period once nothing more will land: draining (or on at a cap) and idle."""
    if state["phase"] == "on" and cap_reached(state) is None:
        raise RatchetError("the ratchet is on and below its caps; run `bosun ratchet off` first")
    if state["cycle"]["phase"] != "idle":
        c = state["cycle"]
        raise RatchetError(f"a cycle is at {c['phase']} ({c.get('item') or 'no item yet'}); "
                           "land it or close it (--close merged or parked) first")


def describe(state: Mapping[str, Any]) -> str:
    """One status line, without the project name."""
    g, caps, c = state["git"], state["caps"], state["cycle"]
    parts = [state["phase"], g["branch"], f"PR #{g['pr']}" if g.get("pr") else "no PR yet"]
    most = caps.get("max_items")
    parts.append(f"items {counted(state)}/{most if most is not None else '-'}")
    parts.append(f"until {state['period']['end']}" if state["period"].get("end") else "until off")
    cyc = f"cycle {c['phase']}"
    if c["phase"] != "idle":
        cyc += f" {c['item']!r}" if c.get("item") else ""
        cyc += f" lane {c['lane']}" if c.get("lane") else ""
        cyc += f" reviewer {c['reviewer']}" if c.get("reviewer") else ""
        cyc += f" round {c['round']}" if c.get("round") else ""
        cyc += f" deadline {c['deadline']}" if c.get("deadline") else ""
    parts.append(cyc)
    why = cap_reached(state)
    if why:
        parts.append(f"cap: {why}")
    blocked = state.get("blocked")
    if blocked:
        parts.append(f"sync {blocked['outcome']}: cycles go on unsynced")
    return " · ".join(parts)


# -- the tick: the watchdog's decisions, as data (the CLI asks the orchestrator and sends) ----------------

TICK_BACKOFF_MIN = (45, 90, 180)  # minutes until the same kind of action may repeat: 1st, 2nd, 3rd and later
TICK_KINDS = ("start", "nudge", "deadline", "blocked", "unknown", "unreachable")
TICK_START_MAX = 3  # starts in the rolling window below: past it the tick starts nothing more
TICK_START_WINDOW_MIN = 6 * 60
TICK_PROJECT_TIMEOUT = 120  # seconds one project's tick may take; past it that project fails and the next runs
# What the coordinator is, as the tick sees it: gone (no record, exited, or not listed by an orchestrator that
# answered), unreachable (the orchestrator could not be asked), working, idle (idle or done), blocked (at a
# prompt) or unknown (listed, but its status is not known: alive, so never started beside, never typed to).
COORD_STATES = ("gone", "unreachable", "working", "idle", "blocked", "unknown")


def tick_of(state: Mapping[str, Any]) -> dict[str, Any]:
    """The `tick` field as {last, sent: {kind: {count, next_at} or None}}. Read leniently: a missing or
    malformed entry is no record (the worst it costs is one early repeat)."""
    raw = state.get("tick")
    raw = raw if isinstance(raw, Mapping) else {}
    sent_raw = raw.get("sent") if isinstance(raw.get("sent"), Mapping) else {}
    sent: dict[str, Any] = {}
    for kind in TICK_KINDS:
        entry = sent_raw.get(kind)
        try:
            count, next_at = int(entry["count"]), parse_time(entry["next_at"])
            if count < 1 or next_at.tzinfo is None:
                raise ValueError
            about = entry.get("about", "")
            sent[kind] = {"count": count, "next_at": stamp(next_at), "about": about if isinstance(about, str) else ""}
        except (TypeError, KeyError, ValueError, AttributeError):
            sent[kind] = None
    return {"last": raw.get("last") if isinstance(raw.get("last"), str) else None, "sent": sent}


def past_deadline(state: Mapping[str, Any], at: datetime) -> str | None:
    """`<lane> past its deadline <time>` while a running cycle's lane is over its budget, else None."""
    c = state["cycle"]
    if c["phase"] == "idle" or not c.get("deadline") or parse_time(c["deadline"]) > at:
        return None
    return f"the cycle's {c['phase']} lane {c.get('lane') or '(not recorded)'} is past its deadline {c['deadline']}"


def tick_pending(state: Mapping[str, Any], open_lane_ids: Iterable[str], hold: str | None,
                 at: datetime, integration_tip: str | None = None) -> list[str]:
    """What the ratchet itself has pending for the coordinator, one line each. `open_lane_ids`: the project's
    open lanes; `hold`: why the owner's queue holds back a new cycle, or None. A running cycle whose lane is
    open is not pending, draining or not: the lane's report is (the CLI adds it). An idle cycle after both
    scout passes came up empty starts nothing until a sync took in new commits, the integration branch moved
    (`integration_tip`, read by the caller) or 24 hours passed (then a fresh scout: empty scouts never wrap the
    period up). A recorded sync block does not stop a new cycle: the line
    adds a retry of the sync first. At the cap it wraps up."""
    c = state["cycle"]
    open_ids = set(open_lane_ids)
    out = []
    blocked = state.get("blocked")
    wrapping = c["phase"] == "idle" and (state["phase"] == "draining" or cap_reached(state))
    if wrapping:
        why = "the period is draining" if state["phase"] == "draining" else "the period is at its --max-items cap"
        if blocked:
            out.append(f"{why}, but a sync {blocked['outcome']} blocks the wrap-up "
                       f"({blocked['reason']}): run `bosun ratchet drained` again (it syncs first); the owner has "
                       "the notice")
        else:
            out.append(f"{why}: wrap it up with `bosun ratchet drained`")
    elif c["phase"] == "idle" and hold is None and not scouts_empty_holds(state, at, integration_tip):
        if blocked:
            out.append(f"the cycle is idle, and a sync {blocked['outcome']} is recorded: run `bosun ratchet "
                       "sync` again, then start the next one (it goes on, unsynced, if the sync is still blocked)")
        else:
            out.append("the cycle is idle: start the next one")
    if c["phase"] != "idle":
        lanes = [x for x in (c.get("lane"), c.get("reviewer")) if x]
        if not any(x in open_ids for x in lanes):
            out.append(f"the cycle is at {c['phase']} ({c.get('item') or 'no item yet'}) but "
                       + (f"its lane {' or '.join(lanes)} is not open" if lanes
                          else "no lane is recorded: open it again (a gate deferred it, or it never opened)"))
    return out


def tick_starts(state: Mapping[str, Any], at: datetime) -> list[datetime]:
    """The tick's coordinator starts still inside the rolling window ending at `at`, oldest first. Read
    leniently: a missing or malformed entry is no record. A start older than the window has dropped out,
    so a coordinator that held for a full window resets the count."""
    raw = state.get("tick")
    raw = raw.get("starts") if isinstance(raw, Mapping) else None
    out: list[datetime] = []
    if not isinstance(raw, list):
        return out
    cutoff = at - timedelta(minutes=TICK_START_WINDOW_MIN)
    for value in raw:
        try:
            t = parse_time(value)
            if t.tzinfo is None:
                continue
        except (TypeError, ValueError):
            continue
        if cutoff < t <= at:
            out.append(t)
    return sorted(out)


def tick_crash_loop(state: Mapping[str, Any], at: datetime) -> bool:
    """Whether the tick has already started the coordinator TICK_START_MAX times in the rolling window:
    past that it starts nothing more and tells the owner once."""
    return len(tick_starts(state, at)) >= TICK_START_MAX


def tick_about(state: Mapping[str, Any], at: datetime, coord: str, pending: Iterable[str]) -> dict[str, str]:
    """What each kind of action would be about now, for the kinds whose cause is there; a kind not in it has
    no cause. A kind's backoff restarts only when what it is about changes or goes, never because the
    coordinator worked in between: pending work it cannot finish (a report waiting on the owner) is nudged
    at 45, 90, 180 minutes, not once per idle spell."""
    pending = sorted(pending)
    late = past_deadline(state, at)
    about: dict[str, str] = {}
    if pending:
        about["nudge"] = hashlib.sha1("\n".join(pending).encode()).hexdigest()[:12]
    if late:
        about["deadline"] = str(state["cycle"].get("deadline"))
    if coord == "unreachable":
        about["unreachable"] = coord
    elif coord == "gone" and not tick_crash_loop(state, at):
        about["start"] = coord
    if coord in ("blocked", "unknown") and (pending or late):
        about[coord] = coord
    return about


def tick_due(state: Mapping[str, Any], at: datetime, coord: str,
             pending: Iterable[str]) -> tuple[list[str], list[str], dict[str, str]]:
    """(the kinds of action due now, the kinds whose cause has gone or changed, what each kind is about).
    A working coordinator is left alone; a gone one is started; an idle one with work pending or a lane
    past its deadline is nudged; a blocked or unknown one is reported, never typed to."""
    if coord not in COORD_STATES:
        raise RatchetError(f"unknown coordinator state {coord!r}")
    pending = list(pending)
    about = tick_about(state, at, coord, pending)
    want: set[str] = set()
    if coord in ("gone", "unreachable", "blocked", "unknown"):
        want = {k for k in about if k not in ("nudge", "deadline")}
    elif coord == "idle":
        want = {k for k in ("nudge", "deadline") if k in about}
    sent = tick_of(state)["sent"]
    keep = {"start", "blocked", "unknown"} if coord == "unreachable" else set()  # nothing is known of it
    clear = [k for k in TICK_KINDS if k not in keep and sent[k] is not None
             and (k not in about or sent[k]["about"] != about[k])]
    due = [k for k in TICK_KINDS if k in want
           and (sent[k] is None or k in clear or parse_time(sent[k]["next_at"]) <= at)]
    return due, clear, about


def tick_actions(state: Mapping[str, Any], at: datetime) -> list[dict[str, str]]:
    """The tick actions recorded in the last DIGEST_WINDOW_H hours ending at `at`, oldest first, each
    {kind, at}. Read leniently: a missing or malformed entry is no record."""
    raw = state.get("tick")
    raw = raw.get("actions") if isinstance(raw, Mapping) else None
    out: list[dict[str, str]] = []
    if not isinstance(raw, list):
        return out
    cutoff = at - timedelta(hours=DIGEST_WINDOW_H)
    for entry in raw:
        if not isinstance(entry, Mapping) or entry.get("kind") not in TICK_KINDS:
            continue
        try:
            t = parse_time(entry.get("at"))
        except (TypeError, ValueError):
            continue
        if t.tzinfo is not None and cutoff < t <= at:
            out.append({"kind": entry["kind"], "at": stamp(t)})
    return sorted(out, key=lambda e: parse_time(e["at"]))


def tick_record(state: Mapping[str, Any], at: datetime, due: Iterable[str], clear: Iterable[str],
                about: Mapping[str, str]) -> dict[str, Any]:
    """The state with the tick written: each cleared kind forgotten, each due kind counted with what it is
    about and its next time set (written before the action, so a crash never repeats it), and each start
    kept in the rolling crash-loop window. The owner-notice record under `tick.owner` is kept."""
    tick = tick_of(state)
    sent = dict(tick["sent"])
    for kind in clear:
        sent[kind] = None
    due = list(due)
    for kind in due:
        count = (sent[kind] or {}).get("count", 0) + 1
        wait = TICK_BACKOFF_MIN[min(count, len(TICK_BACKOFF_MIN)) - 1]
        sent[kind] = {"count": count, "next_at": stamp(at + timedelta(minutes=wait)), "about": about.get(kind, "")}
    starts = [stamp(t) for t in tick_starts(state, at)]
    if "start" in due:
        starts.append(stamp(at))
    actions = tick_actions(state, at)
    for kind in due:
        actions.append({"kind": kind, "at": stamp(at)})
    new_tick: dict[str, Any] = {"last": stamp(at), "sent": sent, "starts": starts, "actions": actions}
    raw = state.get("tick")
    if isinstance(raw, Mapping) and isinstance(raw.get("owner"), Mapping):
        new_tick["owner"] = dict(raw["owner"])
    return {**state, "tick": new_tick}


# -- the owner notice on the summary PR: states, fixed text, recorded before posting ------------------

OWNER_COORD_KINDS = {
    "unreachable": "orchestrator unreachable",
    "blocked": "coordinator blocked",
    "unknown": "coordinator unknown",
    "start-failed": "coordinator start failed",
    "dying": "coordinator keeps dying",
}
OWNER_RECOVERY = "coordinator running again"
OWNER_WRAP = {"draining": "wrap-up stalled: draining", "cap": "wrap-up stalled: at its cap"}
OWNER_DRAINED = "period wrapped up"
OWNER_NO_PROGRESS = "no progress"
TICK_NO_PROGRESS_MIN = 12 * 60  # no ratchet.cycle step or close for this long: one owner notice per stall

# Fixed wording for each state kind. Nothing lane- or agent-written is ever put in a notice: only the
# bosun fields phase, state kind, PR and item counts and times are filled in.
OWNER_WORDING = {
    "sync blocked (conflict)": "the away branch could not take in the integration branch (sync conflict); "
                               "cycles go on without it, and a later clean sync clears this",
    "sync blocked (red)": "the away branch could not take in the integration branch (sync red); "
                          "cycles go on without it, and a later clean sync clears this",
    "sync blocked": "the away branch could not take in the integration branch (sync blocked); "
                    "cycles go on without it, and a later clean sync clears this",
    "coordinator blocked": "the coordinator is blocked at a prompt; the tick could not start or reach it",
    "coordinator unknown": ("the coordinator's status is unknown (listed without one, or an attached "
                            "session bosun cannot see); the tick could not start or reach it"),
    "coordinator start failed": "the coordinator could not be started or messaged; the tick could not start or reach it",
    "coordinator keeps dying": "the coordinator keeps dying after the tick starts it; the tick stopped starting it",
    "orchestrator unreachable": "the orchestrator could not be asked; the tick could not start or reach the coordinator",
    "coordinator running again": "the coordinator is running again",
    "wrap-up stalled: draining": "the period is draining with an idle cycle and the coordinator has not wrapped "
                                 "it up for two ticks",
    "wrap-up stalled: at its cap": "the period is at its cap with an idle cycle and the coordinator has not "
                                   "wrapped it up for two ticks",
    "period wrapped up": "the period wrapped up (`drained` ran) and the summary PR is ready for the owner",
    "both scout passes empty": "both scout passes came up empty; the next cycle scouts again once main moves or after 24 hours",
    "item parked with a question for the owner": "an item was parked with a question for the owner",
}
OWNER_REPORT_LABELS = {
    "scouts-empty": "both scout passes empty",
    "parked-ask": "item parked with a question for the owner",
}


def owner_of(state: Mapping[str, Any]) -> dict[str, Any]:
    """The `tick.owner` record as {sync, coord, wrap: {count, announced}, pending: [{kind, text}], drained,
    stall, digest}. `stall` is the last progress time already announced as stalled, or ""; `digest` is the
    local day (YYYY-MM-DD) a daily digest was last recorded for, or "". Read leniently: a missing or malformed
    part is no record."""
    raw = state.get("tick")
    raw = raw if isinstance(raw, Mapping) else {}
    owner = raw.get("owner")
    owner = owner if isinstance(owner, Mapping) else {}
    pending: list[dict[str, str]] = []
    raw_pending = owner.get("pending")
    if isinstance(raw_pending, list):
        for item in raw_pending:
            if isinstance(item, Mapping) and isinstance(item.get("kind"), str) and isinstance(item.get("text"), str) \
                    and item["kind"] and item["text"]:
                pending.append({"kind": item["kind"], "text": item["text"]})
    raw_wrap = owner.get("wrap")
    raw_wrap = raw_wrap if isinstance(raw_wrap, Mapping) else {}
    try:
        count = int(raw_wrap.get("count", 0))
        if count < 0:
            count = 0
    except (TypeError, ValueError):
        count = 0
    drained = owner.get("drained")
    if not (isinstance(drained, Mapping) and isinstance(drained.get("text"), str) and drained["text"]):
        drained = None
    else:
        drained = {"text": drained["text"]}
    return {
        "sync": owner["sync"] if isinstance(owner.get("sync"), str) else "",
        "coord": owner["coord"] if isinstance(owner.get("coord"), str) else "",
        "wrap": {"count": count, "announced": raw_wrap.get("announced") is True},
        "pending": pending,
        "drained": drained,
        "stall": owner["stall"] if isinstance(owner.get("stall"), str) else "",
        "digest": owner["digest"] if isinstance(owner.get("digest"), str) else "",
    }


def tick_owner_set(state: Mapping[str, Any], owner: Mapping[str, Any]) -> dict[str, Any]:
    """The state with `tick.owner` written, keeping the rest of `tick`."""
    raw = state.get("tick")
    tick = dict(raw) if isinstance(raw, Mapping) else {}
    tick["owner"] = dict(owner)
    return {**state, "tick": tick}


def _items_and_pr(state: Mapping[str, Any]) -> tuple[str, str]:
    """`items <merged>/<cap>` and `PR #<n>` (or `no PR`), from bosun's own fields only."""
    pr = state["git"].get("pr")
    pr_text = f"PR #{pr}" if isinstance(pr, int) and not isinstance(pr, bool) else "no PR"
    most = state["caps"].get("max_items")
    most_text = str(most) if isinstance(most, int) and not isinstance(most, bool) else "-"
    return f"items {counted(state)}/{most_text}", pr_text


def owner_notice_text(state: Mapping[str, Any], at: datetime, kind: str, issue: str | None = None) -> str:
    """Fixed wording for an owner notice, filled only from bosun's own fields (phase, state kind, PR and
    item counts, issue id, times). No lane- or agent-written text is used, so there is nothing to scan."""
    c = state["cycle"]
    items, pr_text = _items_and_pr(state)
    issue_text = f"; issue {issue}" if issue else ""
    fields = (f"state kind {kind}; phase {state['phase']} (cycle {c['phase']}); {items}; {pr_text}"
              f"{issue_text}; at {stamp(at)}")
    if kind == OWNER_DRAINED:
        period = state.get("period") or {}
        # Times come from bosun's own period fields.
        fields = (f"state kind {kind}; phase {state['phase']}; {items}; {pr_text}; "
                  f"started {period.get('started', '-')}; ended {period.get('ended') or '-'}; at {stamp(at)}")
    if kind == OWNER_NO_PROGRESS:
        sent = tick_of(state)["sent"]
        nudges = sum((sent.get(k) or {}).get("count", 0) for k in ("nudge", "deadline"))
        sentence = f"{OWNER_NO_PROGRESS} since {c.get('updated') or '-'}; {nudges} nudges sent"
    else:
        sentence = OWNER_WORDING.get(kind, OWNER_WORDING["sync blocked"])
    return f"bosun ratchet notice: {sentence} ({fields})."


def _in_window(entries: Any, at: datetime) -> list[Mapping[str, Any]]:
    cutoff = at - timedelta(hours=DIGEST_WINDOW_H)
    found: list[Mapping[str, Any]] = []
    if not isinstance(entries, list):
        return found
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        try:
            t = parse_time(entry.get("at"))
        except (TypeError, ValueError):
            continue
        if t.tzinfo is not None and cutoff < t <= at:
            found.append(entry)
    return found


def _events_in_window(entries: Any, at: datetime) -> int:
    return len(_in_window(entries, at))


def check_seconds(entries: Any, at: datetime) -> float:
    """Seconds the recorded checks took, summed over the entries (merges, syncs) in the digest window;
    a check with no number (recorded before durations were kept) counts nothing."""
    return sum(c["seconds"] for e in _in_window(entries, at) if isinstance(e.get("checks"), list)
               for c in e["checks"]
               if isinstance(c, Mapping) and isinstance(c.get("seconds"), (int, float))
               and not isinstance(c["seconds"], bool))


def next_deadline(state: Mapping[str, Any]) -> str:
    """The earliest recorded deadline in the future field sense: the running cycle's deadline or the
    period's end, whichever is first; `none` when neither is set."""
    found: list[datetime] = []
    c = state["cycle"]
    if c["phase"] != "idle" and isinstance(c.get("deadline"), str):
        try:
            found.append(parse_time(c["deadline"]))
        except ValueError:
            pass
    end = state["period"].get("end")
    if isinstance(end, str):
        try:
            found.append(parse_time(end))
        except ValueError:
            pass
    if not found:
        return "none"
    return stamp(min(found))


def tick_digest_text(state: Mapping[str, Any], at: datetime) -> str:
    """Fixed wording for the once-a-day digest, filled only from bosun's own fields: counts in the last
    DIGEST_WINDOW_H hours, the phase, the next deadline, the PR, and the time. No item text or other
    agent-written text is used."""
    c = state["cycle"]
    items, pr_text = _items_and_pr(state)
    merged = _events_in_window(state.get("merges"), at)
    parked = _events_in_window(state.get("parks"), at)
    syncs = _events_in_window(state.get("syncs"), at)
    took = check_seconds(state.get("merges"), at) + check_seconds(state.get("syncs"), at)
    actions = tick_actions(state, at)
    nudges = sum(1 for a in actions if a["kind"] in ("nudge", "deadline"))
    starts = sum(1 for a in actions if a["kind"] == "start")
    return (f"bosun ratchet digest: last {DIGEST_WINDOW_H}h: {merged} merged, {parked} parked, "
            f"{syncs} syncs, {nudges} nudges sent, {starts} starts sent; "
            f"checks took {took:.0f}s; "
            f"phase {state['phase']} (cycle {c['phase']}); next deadline {next_deadline(state)}; "
            f"{items}; {pr_text}; at {stamp(at)}.")


def tick_digest(state: Mapping[str, Any], at: datetime, hour: tuple[int, int]) -> dict[str, Any]:
    """Queue the daily digest once on the first tick at or after `hour` local time, recording the local day
    under `tick.owner.digest` before it can be posted. Nothing before the hour or again that day."""
    h, m = hour
    if (at.hour, at.minute) < (h, m):
        return state
    owner = owner_of(state)
    day = at.date().isoformat()
    if owner["digest"] == day:
        return state
    owner["digest"] = day
    # An unposted digest (an outage) is replaced, so only the newest posts when posting works again.
    owner["pending"] = [n for n in owner["pending"] if n["kind"] != "digest"]
    owner["pending"].append({"kind": "digest", "text": tick_digest_text(state, at)})
    return tick_owner_set(state, owner)


def reports_of(state: Mapping[str, Any]) -> list[dict[str, str]]:
    """The coordinator-only states reported so far, each only a kind and (for parked-ask) a bosun issue
    id. Read leniently: a missing or malformed entry is no record."""
    raw = state.get("reports")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        kind = entry.get("kind")
        if kind == "scouts-empty":
            seen = entry.get("at")
            out.append({"kind": kind, "at": seen} if isinstance(seen, str) else {"kind": kind})
        elif kind == "parked-ask":
            issue = entry.get("issue")
            if isinstance(issue, str) and ISSUE_ID.fullmatch(issue):
                out.append({"kind": kind, "issue": issue})
    return out


SCOUTS_EMPTY_HOLD_HOURS = 24  # an empty scouting stops counting after this long, or once a sync took in commits


def scouts_empty_holds(state: Mapping[str, Any], at: datetime, integration_tip: str | None = None) -> bool:
    """Whether a `scouts-empty` report still holds back the next scout: it is under 24 hours old, no sync
    that took in commits came after it, and the integration branch has not moved: `integration_tip` (None:
    unknown) is not the sha the away branch last met (`last_integration`). An entry without a readable time (a file from before) holds nothing."""
    known = last_integration(state)
    if integration_tip and known and integration_tip != known:
        return False
    syncs = [t for x in state.get("syncs", []) if isinstance(x, Mapping) for t in [_time_or_none(x.get("at"))]]
    for r in reports_of(state):
        then = _time_or_none(r.get("at"))
        if r["kind"] == "scouts-empty" and then and then.tzinfo is not None \
                and at - then < timedelta(hours=SCOUTS_EMPTY_HOLD_HOURS) \
                and not any(t and t > then for t in syncs):
            return True
    return False


def last_integration(state: Mapping[str, Any]) -> str | None:
    """The integration branch's sha the away branch last met: a recorded sync block's, else `git.met` (set
    at `on` to the start commit's parent, moved by every sync, merged or current). None in a file from
    before: the empty-scouts hold then ends by a sync or by time alone."""
    blocked = state.get("blocked")
    if isinstance(blocked, Mapping) and blocked.get("from"):
        return blocked["from"]
    met = state["git"].get("met")
    return met if isinstance(met, str) and met else None


def _time_or_none(value: Any) -> datetime | None:
    try:
        return parse_time(value)
    except (TypeError, ValueError):
        return None


def record_report(state: Mapping[str, Any], at: datetime, kind: str, issue: str | None = None) -> dict[str, Any]:
    """Record a coordinator-only state (one kind, and for a parked ask its bosun issue id; never
    agent-written text) under the ratchet lock and queue its fixed-wording owner notice once. The same
    state reported again is no new record, so it posts nothing more."""
    if kind not in OWNER_REPORT_KINDS:
        raise RatchetError(f"unknown owner report kind {kind!r}")
    if kind == "parked-ask":
        if not isinstance(issue, str) or not ISSUE_ID.fullmatch(issue):
            raise RatchetError("--ask needs the item's bosun issue id (letters, digits, '.', '_' or '-' only)")
        entry = {"kind": kind, "issue": issue}
    else:
        if issue not in (None, ""):
            raise RatchetError("--scouts-empty takes no issue id")
        if scouts_empty_holds(state, at):
            return state
        entry = {"kind": kind, "at": stamp(at)}
    reports = [r for r in reports_of(state) if not (kind == "scouts-empty" and r["kind"] == kind)]
    if entry in reports:
        return state
    new = {**state, "reports": [*reports, entry]}
    owner = owner_of(new)
    owner["pending"].append({
        "kind": kind,
        "text": owner_notice_text(new, at, OWNER_REPORT_LABELS[kind], issue=entry.get("issue")),
    })
    return tick_owner_set(new, owner)


def tick_stalled(state: Mapping[str, Any]) -> str | None:
    """What the tick sees as a wrap-up the coordinator has not done: `draining` or `cap`, else None."""
    if state["cycle"]["phase"] != "idle":
        return None
    if state["phase"] == "draining":
        return "draining"
    if cap_reached(state):
        return "cap"
    return None


def tick_no_progress(state: Mapping[str, Any], at: datetime) -> str | None:
    """The cycle's last recorded step or close time when the period is on and nothing has progressed for
    TICK_NO_PROGRESS_MIN minutes, else None. `cycle.updated` is written by every cycle step and close (and by
    start); a missing or malformed value is no record."""
    if state["phase"] != "on":
        return None
    updated = state["cycle"].get("updated")
    if not isinstance(updated, str):
        return None
    try:
        last = parse_time(updated)
    except ValueError:
        return None
    if last.tzinfo is None or at - last < timedelta(minutes=TICK_NO_PROGRESS_MIN):
        return None
    return updated


def _owner_coord_failed(state: Mapping[str, Any], owner: dict[str, Any], at: datetime, kind: str) -> None:
    if owner["coord"] == kind:
        return
    owner["coord"] = kind
    label = OWNER_COORD_KINDS[kind]
    owner["pending"].append({"kind": "coordinator", "text": owner_notice_text(state, at, label)})


def _owner_coord_recovered(state: Mapping[str, Any], owner: dict[str, Any], at: datetime) -> None:
    if not owner["coord"]:
        return
    owner["coord"] = ""
    owner["pending"].append({"kind": "recovery", "text": owner_notice_text(state, at, OWNER_RECOVERY)})


def tick_owner_observe(state: Mapping[str, Any], at: datetime, coord: str, work: bool,
                       stalled: str | None, dying: bool = False) -> dict[str, Any]:
    """Record what the tick sees of the owner-visible states, queueing one notice per new state under
    `tick.owner.pending` before anything is posted. `coord`, `work` and `stalled` are as the tick saw them;
    `dying` is the crash-loop breaker having stopped the next start."""
    owner = owner_of(state)
    blocked = state.get("blocked")
    if isinstance(blocked, Mapping) and blocked:
        outcome = blocked.get("outcome")
        outcome = outcome if outcome in ("conflict", "red") else ""
        # The condition, not when `sync` last recorded it: the same block recorded again is no new state.
        key = f"{outcome}:{blocked.get('from', '')}"
        if owner["sync"] != key:
            owner["sync"] = key
            label = f"sync blocked ({outcome})" if outcome else "sync blocked"
            owner["pending"].append({"kind": "sync", "text": owner_notice_text(state, at, label)})
    else:
        owner["sync"] = ""
    if dying:
        _owner_coord_failed(state, owner, at, "dying")
    elif coord == "unreachable":
        _owner_coord_failed(state, owner, at, "unreachable")
    elif coord in ("blocked", "unknown") and work:
        _owner_coord_failed(state, owner, at, coord)
    elif coord in ("working", "idle"):
        _owner_coord_recovered(state, owner, at)
    if stalled:
        owner["wrap"]["count"] += 1
        if owner["wrap"]["count"] >= 2 and not owner["wrap"]["announced"]:
            owner["wrap"]["announced"] = True
            owner["pending"].append({"kind": "wrap-up", "text": owner_notice_text(state, at, OWNER_WRAP[stalled])})
    else:
        owner["wrap"] = {"count": 0, "announced": False}
    last = tick_no_progress(state, at)
    if owner["stall"] and owner["stall"] != last:
        owner["stall"] = ""
    if last and not owner["stall"] and owner["drained"] is None:
        owner["stall"] = last
        owner["pending"].append({"kind": "no-progress", "text": owner_notice_text(state, at, OWNER_NO_PROGRESS)})
    return tick_owner_set(state, owner)


def tick_owner_coord_failed(state: Mapping[str, Any], at: datetime, kind: str) -> dict[str, Any]:
    """Record a failed coordinator start (or message) and queue its notice once."""
    owner = owner_of(state)
    _owner_coord_failed(state, owner, at, kind)
    return tick_owner_set(state, owner)


def tick_owner_coord_recovered(state: Mapping[str, Any], at: datetime) -> dict[str, Any]:
    """A start that held: if a coordinator failure was announced, queue the one 'running again' notice."""
    owner = owner_of(state)
    _owner_coord_recovered(state, owner, at)
    return tick_owner_set(state, owner)


def tick_owner_drained(state: Mapping[str, Any], at: datetime) -> dict[str, Any]:
    """Queue the wrap-up notice once and mark the drained state pending, so `drained` and a later tick
    retry it if posting fails. A period still on (at a cap) drains here, so a pending wrap-up is always
    draining: `on --continue` refuses it and the tick can finish it."""
    owner = owner_of(state)
    if owner["drained"] is not None:
        return state
    if state["phase"] == "on":
        state = drain(state, at)
    text = owner_notice_text(state, at, OWNER_DRAINED)
    owner["drained"] = {"text": text}
    owner["pending"].append({"kind": "drained", "text": text})
    return tick_owner_set(state, owner)
