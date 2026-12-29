"""`bosun lane wait`."""

from __future__ import annotations

import argparse
import sys
import time

from typing import Mapping

from .. import reports
from ..config import ConfigError
from ..errors import ApiMismatch, PortError
from ..model import Event
from ..state import StateStore
from .core import (EXIT_OK, EXIT_TIMEOUT, Orchestrators, chosen_projects, error_text, print_json, project_runtime,
                   warn)


WAIT_SLICE = 2.0  # seconds between report-file scans in `bosun lane wait`
FAIL_GRACE = 60.0  # seconds every orchestrator may keep failing (PortError) before `bosun lane wait` gives up


def format_event(e: Event) -> str:
    parts = [e.kind, e.lane_id or "-", str(e.data.get("project", "-"))]
    result = e.data.get("result")
    if isinstance(result, Mapping):
        keys = ["status"] + [k for k in result if k != "status"]
        parts += [f"{k}={result[k]}" for k in keys if k in result and k != "summary"]
        if "summary" in result:
            parts.append(f"summary={result['summary']}")
    for k in ("report", "reason"):
        if e.data.get(k):
            parts.append(f"{k}={e.data[k]}")
    return " ".join(parts)


def cmd_lane_wait(args: argparse.Namespace) -> int:
    projects = chosen_projects(args.project)
    store = StateStore()
    orchs = Orchestrators(store)
    configured = [project_runtime(p, orchs) for p in projects] or [(orchs.machine().orchestrator, "")]
    broken: set[tuple[str, str]] = set()  # orchestrators warned about once already

    def shown(key: tuple[str, str]) -> str:
        return key[0] + (f" ({key[1]})" if key[1] else "")

    def failed(key: tuple[str, str], e: Exception, others: bool) -> None:
        if key not in broken:
            broken.add(key)
            then = "waiting on the others" if others else f"retrying for up to {FAIL_GRACE:.0f} s"
            warn(f"orchestrator {shown(key) or '(none)'}: {error_text(e)}; {then}")

    errors: list[Exception] = []
    unique = list(dict.fromkeys(configured))
    for key in unique:
        try:
            orchs.get(*key)
        except (ConfigError, ApiMismatch) as e:
            errors.append(e)
    if len(errors) == len(unique):
        raise errors[0]  # none can be built: the wait fails now, as before
    deadline = None if args.timeout is None else time.monotonic() + max(0.0, args.timeout)
    first = True
    turn = 0
    streak: float | None = None  # when every orchestrator began failing, None while one answers
    polled: dict[tuple[str, str], float] = {}  # when each remote lane's report was last read
    while True:
        # Retries of pending remote reads: the first scan always, later ones only before the deadline.
        event = (reports.scan_reports(store, projects)
                 or reports.scan_remote(store, projects, orchs.of, None if first else deadline, polled))
        first = False
        if event is None:
            remaining = None if deadline is None else deadline - time.monotonic()
            slice_ = WAIT_SLICE if remaining is None else max(0.0, min(WAIT_SLICE, remaining))
            started = time.monotonic()
            # Every orchestrator (and environment) the waited projects use - their settings and their open
            # lanes, which keep the one they were opened on - each asked in turn for its share of the slice;
            # the one after the last asked goes first next time. One that fails is warned about and the
            # others still asked; the wait fails only when all of them do: at once for a ConfigError or
            # ApiMismatch, for a PortError only once that has lasted FAIL_GRACE (a brief error is retried).
            keys = list(dict.fromkeys(
                configured + [(orchs.name_of(r), orchs.environment_of(r))
                              for p in projects for r in reports.open_lanes(store, p)]))
            raw = None
            errors = []
            for i in range(len(keys)):
                key = keys[(turn + i) % len(keys)]
                try:
                    orch = orchs.get(*key)
                    raw = orch.next_event(timeout=slice_ / len(keys))
                except (ConfigError, ApiMismatch, PortError) as e:
                    errors.append(e)
                    failed(key, e, len(keys) > 1)
                    continue
                if raw is not None:
                    turn = (turn + i + 1) % len(keys)
                    # By name only: which environment strings are the same one is the adapter's to know, and it
                    # reports only its own lanes. An event refused here is already taken, so it would be lost.
                    event = reports.adopt(raw, store, projects, orch, lambda rec, n=key[0]: orchs.name_of(rec) == n)
                    break
            if len(errors) < len(keys):
                if streak is not None:
                    streak = None
                    broken.clear()  # a later streak is warned about again
            else:
                hard = next((e for e in errors if not isinstance(e, PortError)), None)
                if hard is not None:
                    raise hard
                if streak is None:
                    streak = started
                if time.monotonic() - streak > FAIL_GRACE:
                    raise errors[0]
            if event is None and raw is None:
                left = slice_ - (time.monotonic() - started)
                if left > 0:
                    time.sleep(left)
        if event is not None:
            try:
                store.append_event(event)
            except OSError as e:
                warn(f"event log: {e}")
            if args.json:
                print_json({"kind": event.kind, "lane_id": event.lane_id, "at": event.at, "data": event.data})
            else:
                print(format_event(event))
            return EXIT_OK
        if deadline is not None and time.monotonic() >= deadline:
            print("bosun: timeout: no lane event", file=sys.stderr)
            return EXIT_TIMEOUT


def register(lane: argparse._SubParsersAction) -> None:
    p = lane.add_parser("wait", help="wait for the next lane event (exit 2 on timeout)")
    p.add_argument("--timeout", type=float)
    p.add_argument("--project")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_lane_wait)

