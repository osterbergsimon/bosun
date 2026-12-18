"""`bosun ratchet tick`: the watchdog a timer runs."""

from __future__ import annotations

import argparse
import signal

from pathlib import Path
from typing import Any, Callable, Mapping

from .. import away, ratchet, reports
from ..config import ConfigError
from ..errors import ApiMismatch, PortError
from ..model import AgentStatus
from ..state import StateStore
from . import coordinator, core
from .coordinator import send_to
from .core import (CliError, EXIT_ERROR, EXIT_OK, Orchestrators, TickTimeout, emit, error_text, lane_caller, load,
                   project_hooks, resolve_project, tick_alarm, warn)
from .lane import coordinator_pending
from .ratchet import (finish_drained, flush_owner_notices, project_tracker, settled, update_owner_state,
                      write_heartbeat)
from .status import queue_hold


TICK_MESSAGE_END = "Read bosun ratchet status and follow bosun-ratchet."


def coordinator_state(coord: Mapping[str, Any] | None, orchs: Orchestrators) -> tuple[str, str, bool]:
    """(state, why, unseen) of the project's coordinator for the tick: state is one of ratchet.COORD_STATES;
    unseen is True for an attached session the orchestrator does not list. Only an orchestrator that answered
    can say a coordinator is gone; one that cannot be asked is `unreachable`."""
    if coord is None:
        return "gone", "no coordinator is recorded", False
    try:
        listed = {s.handle.address: s.status for s in orchs.of(coord).list()}
    except (ConfigError, ApiMismatch, PortError) as e:
        return "unreachable", f"the orchestrator could not be asked ({error_text(e)})", False
    status = coordinator.recorded_status(coord, listed)
    if status is AgentStatus.UNKNOWN and coord.get("address") not in listed:
        return "unknown", (f"coordinator {coord['lane_id']} at {coord.get('address')} is an attached session the "
                           "orchestrator does not list (alive or not, bosun cannot tell)"), True
    return (*listed_state(coord, status), False)


def listed_state(coord: Mapping[str, Any], status: AgentStatus | None) -> tuple[str, str]:
    """(state, why) of a coordinator from its listed status (None: not listed)."""
    if status is None:
        return "gone", f"coordinator {coord['lane_id']} at {coord.get('address')} is not listed"
    if status is AgentStatus.EXITED:
        return "gone", f"coordinator {coord['lane_id']} at {coord.get('address')} has exited"
    if status is AgentStatus.WORKING:
        return "working", ""
    if status is AgentStatus.BLOCKED:
        return "blocked", f"coordinator {coord['lane_id']} is blocked (waiting at a prompt)"
    if status is AgentStatus.UNKNOWN:
        return "unknown", (f"coordinator {coord['lane_id']} at {coord.get('address')} is listed but its status "
                           "is unknown (alive: neither started again nor typed to)")
    return "idle", f"coordinator {coord['lane_id']} is {status.value}"


def lanes_pending(repo: Path, store: StateStore, name: str, coord: Mapping[str, Any] | None,
                  orchs: Orchestrators) -> tuple[list[str], list[str]]:
    """(the project's open lane ids, what they and the coordinator's inbox have pending for it)."""
    out: list[str] = []
    recs = reports.open_lanes(store, name)
    for rec in recs:
        lane = rec.request.lane_id
        if reports.report_of(rec) is not None:  # `blocked` too: the coordinator answers it or parks the item
            out.append(f"lane {lane} has a report not answered yet")
        elif rec.handle is not None and orchs.live(rec).get(rec.handle.address) is AgentStatus.EXITED:
            out.append(f"lane {lane} exited without a report")
    waiting = coordinator_pending(repo, coord) if coord is not None else None
    if waiting:
        out.append(f"{waiting} message{'s' if waiting != 1 else ''} wait{'' if waiting != 1 else 's'} in your inbox")
    return [r.request.lane_id for r in recs], out


def restart_for_prompts(name: str, store: StateStore, orchs: Orchestrators, hooks: list[Any],
                        coord: Mapping[str, Any], state: str, why: str) -> tuple[str, str]:
    """Stop a coordinator started without the ratchet's no-prompt setting (the one the owner typed /ratchet on
    into), so the start that follows gives it: (gone, why) once stopped, else the (state, why) it had. Only
    idle (its turn is over) or blocked (stuck at a prompt), and only when that start is due now, so the
    project is never left without one. A failed stop keeps the record and starts nothing: the next tick
    tries again, never beside a live one."""
    lane = coord["lane_id"]
    try:
        orchs.of(coord).stop(coordinator.coordinator_handle(coord))
    except (ConfigError, ApiMismatch, PortError) as e:
        warn(f"{name}: could not stop coordinator {lane} to start it with the ratchet's no-prompt setting "
             f"({error_text(e)}); the next tick tries again")
        return state, why
    store.put_coordinator(name, None)
    emit(store, hooks, "coordinator.stopped", lane, project=name, address=coord.get("address"))
    return "gone", f"coordinator {lane} was started without the ratchet's no-prompt setting"


def integration_tip(name: str, repo: Path, raw: Mapping[str, Any]) -> str | None:
    """The integration branch's tip on origin, read only while empty scouts hold the next cycle (it fetches);
    None when unreadable: the hold then ends by a sync or by time alone."""
    if not ratchet.scouts_empty_holds(raw, ratchet.now()):
        return None
    try:
        return away.away_tip(repo, raw["git"]["integration"])
    except (away.AwayError, OSError, KeyError) as e:
        warn(f"{name}: cannot read the integration branch's tip ({e}); empty scouts hold by time")
        return None


def tick_project(name: str, repo: Path, store: StateStore, orchs: Orchestrators,
                 digest_hour: tuple[int, int] = (8, 0), hook_sink: list[Any] | None = None) -> bool:
    """One tick of one project's ratchet. False when it could not act (or the state is unreadable)."""
    try:
        raw = store.get_ratchet(name)
        if not raw:
            return True  # off
        ratchet.check(raw)
    except (ValueError, OSError, ratchet.RatchetError) as e:
        warn(f"{name}: ratchet.json is unreadable ({e}); the tick does nothing")
        return False
    cfg = load(repo)
    hooks = project_hooks(name, repo, cfg, store)
    if hook_sink is not None:
        hook_sink.extend(hooks)
    if ratchet.owner_of(raw)["drained"] is not None:
        # `drained` got the PR ready and recorded its notice, but posting it failed: retry here, then finish.
        if not flush_owner_notices(name, repo, store):
            return False
        try:
            data = settled(store, hooks, name, finish_drained(name))
        except CliError as e:
            warn(str(e))  # it names the project already
            return False
        print(f"{name}: drained; {data['merged']} item(s); PR #{data['pr']} ready for the owner (notice posted)")
        return True
    coord = store.get_coordinator(name)
    state, why, unseen = coordinator_state(coord, orchs)
    # An attached session (coordinator attach) the orchestrator does not list is replaced too, whatever it is
    # doing: bosun cannot see whether its turn is over. A listed one waits for idle or blocked.
    if ((state in ("idle", "blocked") or unseen)
            and coord is not None and coord.get("unattended", False) is False
            and "start" in ratchet.tick_due(raw, ratchet.now(), "gone", [])[0]):
        state, why = restart_for_prompts(name, store, orchs, hooks, coord, state, why)
    open_ids, pending = lanes_pending(repo, store, name, coord, orchs)
    try:
        hold = queue_hold(store, name, project_tracker(name, repo, store))
    except (ConfigError, ApiMismatch, PortError) as e:
        warn(f"{name}: cannot read the owner's queue ({e}); it holds nothing")
        hold = None

    tip = integration_tip(name, repo, raw)

    def change(st: dict[str, Any], at: Any) -> Any:
        todo = pending + ratchet.tick_pending(st, open_ids, hold, at, tip)
        late = ratchet.past_deadline(st, at)
        dying = state == "gone" and ratchet.tick_crash_loop(st, at)
        due, clear, about = ratchet.tick_due(st, at, state, todo)
        new = ratchet.tick_record(st, at, due, clear, about)
        what_now = todo + ([late] if late else [])
        new = ratchet.tick_owner_observe(new, at, state, bool(what_now), ratchet.tick_stalled(st), dying=dying)
        new = ratchet.tick_digest(new, at, digest_hour)
        return new, (due, todo, late, new["tick"]["sent"], dying), []

    try:
        due, todo, late, sent, dying = settled(store, hooks, name, change)
    except CliError:
        try:
            if store.get_ratchet(name):
                raise
        except ValueError:
            raise CliError(f"{name}: ratchet.json became unreadable; the tick did nothing") from None
        return True  # turned off since we looked
    what = todo + ([late] if late else [])
    # Could not act: the orchestrator cannot be asked, a coordinator at a prompt (or of unknown status) has
    # work waiting, or a gone one waits out its restart backoff.
    ok = (state != "unreachable" and not (state in ("blocked", "unknown") and what)
          and not (state == "gone" and "start" not in due))

    def record(action: str, done: bool, reason: str = "") -> None:
        emit(store, hooks, "ratchet.tick", None, project=name, action=action, ok=done, reason=reason or why,
             pending=what, count=(sent.get(action) or {}).get("count"))

    if "start" in due:
        print(f"{name}: {why}; starting it")
        args = argparse.Namespace(project=name, tier=(coord or {}).get("tier"), model=None, json=False)
        try:
            coordinator.cmd_coordinator_start(args)  # holds the time limit itself between spawn and record
            coord = store.get_coordinator(name)
            text = (f"bosun ratchet tick started you: {why}."
                    + (f" Pending: {'; '.join(what)}." if what else "") + f" {TICK_MESSAGE_END}")
            delivered = send_to(name, repo, store, None, coord, text, None)[0].route != "pending"
            record("start", delivered, why if delivered else f"{why}; started, but the message was not delivered")
            if delivered:
                update_owner_state(store, name, ratchet.tick_owner_coord_recovered)
            else:
                update_owner_state(store, name, lambda st, at: ratchet.tick_owner_coord_failed(st, at, "start-failed"))
            ok = ok and delivered
        except (CliError, ConfigError, ApiMismatch, PortError) as e:
            warn(f"{name}: could not start the coordinator: {error_text(e)}")
            record("start", False, f"{why}; start failed: {error_text(e)}")
            update_owner_state(store, name, lambda st, at: ratchet.tick_owner_coord_failed(st, at, "start-failed"))
            ok = False
    elif "nudge" in due or "deadline" in due:
        text = f"bosun ratchet tick: you are idle with work pending: {'; '.join(what)}. {TICK_MESSAGE_END}"
        try:
            delivered = send_to(name, repo, store, None, coord, text, None)[0].route != "pending"
        except PortError as e:
            warn(f"{name}: could not nudge {coord['lane_id']}: {e.reason}")
            delivered = False
        for action in ("nudge", "deadline"):
            if action in due:
                record(action, delivered, "" if delivered else "the nudge was not delivered")
        ok = ok and delivered
    elif "unreachable" in due:
        warn(f"{name}: {why}; nothing started, nothing sent")
        record("unreachable", False)
    elif "blocked" in due or "unknown" in due:
        warn(f"{name}: {why}, with work pending: {'; '.join(what)}")
        record(state, False)
    elif dying:
        warn(f"{name}: {why}; coordinator keeps dying ({ratchet.TICK_START_MAX} starts in "
             f"{ratchet.TICK_START_WINDOW_MIN // 60}h); not started again until the window passes")
    elif state == "gone":
        nxt = (sent.get("start") or {}).get("next_at")
        warn(f"{name}: {why}; not started again before {nxt} (backoff after a start that did not hold)")
    elif not ok:
        warn(f"{name}: {why}" + (f", with work pending: {'; '.join(what)}" if what else "")
             + "; recorded earlier, the next record after the backoff")
    elif state == "working" or not what:
        print(f"{name}: coordinator {state}; nothing to do")
    else:
        print(f"{name}: coordinator {state}, pending: {'; '.join(what)}; the next nudge at "
              f"{(sent.get('nudge') or sent.get('deadline') or {}).get('next_at')} at the earliest (backoff)")
    if not flush_owner_notices(name, repo, store):
        ok = False
    return ok


def tick_with_timeout(seconds: float, fn: Callable[[], Any]) -> Any:
    """Run one project's tick under its own time limit (SIGALRM); past it raise TickTimeout. The signal
    interrupts whatever the tick is waiting on, cancels the timer and restores the old handler."""
    def expired(signum: int, frame: Any) -> None:
        if tick_alarm["held"]:
            tick_alarm["expired"] = True
            return
        raise TickTimeout

    tick_alarm.update(held=False, expired=False)
    old = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        return fn()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def cmd_ratchet_tick(args: argparse.Namespace) -> int:
    try:
        digest_hour = ratchet.parse_digest_hour(args.digest_hour)
    except ratchet.RatchetError as e:
        raise CliError(str(e)) from None
    store = StateStore()
    try:
        write_heartbeat(store, ratchet.now())  # what `ratchet on` reads: a tick ran here, whatever it found
    except OSError as e:
        warn(f"the tick heartbeat could not be written ({e})")
    projects = core.read_projects()
    names = [resolve_project(args.project)[0]] if args.project else sorted(projects)
    orchs = Orchestrators(store)
    limit = ratchet.TICK_PROJECT_TIMEOUT
    ok = True
    for name in names:
        repo = projects[name]
        hooks: list[Any] = []

        def tick_one(name: str = name, repo: Path = repo, hooks: list[Any] = hooks) -> bool:
            why = lane_caller(name, load(repo), store)
            if why:
                raise CliError(f"refused: lanes never run the ratchet tick ({why})")
            return tick_project(name, repo, store, orchs, digest_hour, hooks)

        try:
            ok = tick_with_timeout(limit, tick_one) and ok
        except TickTimeout as e:
            reason = f"the tick timed out after {limit:g}s"
            if e.__cause__ is not None:
                reason += f" (the coordinator start had failed: {error_text(e.__cause__)})"
            warn(f"{name}: {reason}")
            emit(store, hooks, "ratchet.tick", None, project=name, action="timeout", ok=False, reason=reason)
            ok = False
        except (CliError, ConfigError, ApiMismatch, PortError, OSError) as e:
            warn(f"{name}: {error_text(e)}")
            ok = False
    return EXIT_OK if ok else EXIT_ERROR


def register(rat: argparse._SubParsersAction) -> None:
    p = rat.add_parser("tick", help="the watchdog (a systemd timer runs it): restart a gone coordinator, nudge an "
                                    "idle one with work pending, post the daily digest")
    p.add_argument("--project", help="one project (default: every registered one)")
    p.add_argument("--digest-hour", default=ratchet.DIGEST_HOUR, metavar="HH:MM",
                   help="post the once-a-day digest on the first tick at or after this local time "
                        f"(default: {ratchet.DIGEST_HOUR})")
    p.set_defaults(fn=cmd_ratchet_tick)

