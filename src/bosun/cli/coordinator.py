"""`bosun coordinator start|stop|send`, and the send path lanes share."""

from __future__ import annotations

import argparse
import dataclasses
import math
import os
import sys
import time

from pathlib import Path
from typing import Any, Mapping

from .. import reports
from ..config import Config
from ..errors import PortError
from ..model import AgentStatus, LaneHandle, LaneRequest, TIERS, Workspace
from ..pipeline import (Ports, SendResult, delivery_of, inbox_dir, make_inbox, message_header, model_label,
                        send_message, undelivered)
from ..state import LaneRecord, StateStore
from .core import (CliError, EXIT_ERROR, EXIT_OK, Orchestrators, _git, add_send_wait, build_ports, context,
                   coordinator_id, create, default_base, emit, lane_policy, load, make_registry, persona_loader,
                   persona_meta, print_json, project_ctx, shown, tick_alarm_held, trust_problem, warn)


def coordinator_handle(coord: Mapping[str, Any]) -> LaneHandle:
    return LaneHandle(coord["lane_id"], coord["address"], coord.get("machine"))


def unattended(ports: Ports) -> Ports:
    """`ports` with the harness's optional `unattended()` copy, for the ratchet's coordinator and lanes: they
    refuse instead of waiting at a permission prompt. A harness without it is kept, with a warning."""
    make = getattr(ports.harness, "unattended", None)
    if not callable(make):
        warn(f"harness {getattr(ports.harness, 'name', type(ports.harness).__name__)} cannot refuse instead of "
             "prompting: this ratchet agent may stop at a permission prompt")
        return ports
    return dataclasses.replace(ports, harness=make())


def cmd_coordinator_start(args: argparse.Namespace) -> int:
    name, repo, store = project_ctx(args)
    cfg = load(repo)
    tier = args.tier or persona_meta("coordinator").get("default_tier") or "deep"
    ports = build_ports(name, repo, cfg, store, tier, model=args.model)
    if ports.harness is None:
        raise CliError(f'tier {tier!r} is "none" in {name}: no agent runs on it; pass another --tier')
    orch = ports.orchestrator
    orchs = Orchestrators(store)
    elsewhere = [r.request.lane_id for r in reports.open_lanes(store, name) if orchs.name_of(r) != cfg.orchestrator]
    if elsewhere:
        # Its `lane wait` would not see every event of a lane on another orchestrator: refuse the mix.
        raise CliError(f"{name} is on orchestrator {cfg.orchestrator}, but open lanes run on another "
                       f"({', '.join(elsewhere)}): finish and close them first, or set the project's "
                       "orchestrator back to theirs")
    # One start at a time per project (a tick and the owner's at once): the live check, the spawn and the
    # record are one locked step, so the second start sees the first coordinator and is refused.
    with store.coordinator_lock(name):
        return _start_coordinator(args, name, repo, store, cfg, tier, ports, orch, orchs)


def _start_coordinator(args: argparse.Namespace, name: str, repo: Path, store: StateStore, cfg: Config, tier: str,
                       ports: Ports, orch: Any, orchs: Orchestrators) -> int:
    old = store.get_coordinator(name)
    if old is not None:
        status = orchs.live(old).get(old.get("address"))
        if status is not None and status is not AgentStatus.EXITED:
            raise CliError(f"{name} already has a coordinator ({old['lane_id']} at {old['address']}, "
                           f"{status.value}); `bosun coordinator stop {name}` first")
    try:
        period = shown(store, name) is not None
    except CliError:  # an unreadable ratchet.json: start it as the ratchet's, the side that never waits
        period = True
    if period:  # the ratchet's coordinator (docs/ratchet.md, No prompts)
        ports = unattended(ports)
    lane_id = coordinator_id(name)
    request = LaneRequest(project=name, issue="", role="coordinator", tier=tier, lane_id=lane_id,
                          model=args.model, policy=lane_policy(cfg, "coordinator"))
    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], repo) or ""
    ws = Workspace(path=repo, branch=branch, base=default_base(repo), created=False)
    persona = persona_loader()("coordinator")
    task = (f"You are the coordinator of the bosun project {name} (repo {repo}). Read the bd memories "
            f"standing-yes and handover, run `bosun status` and `bosun lane list`, then wait for the owner.")
    spec = ports.harness.launch(request, persona, task, ws)
    labels = {"bosun.project": name, "bosun.role": "coordinator", "bosun.lane": lane_id, "bosun.tier": tier}
    if ports.model:
        labels["bosun.model"] = model_label(ports.model, ports.default_harness)
    spec = dataclasses.replace(spec, labels={**spec.labels, **labels}, name=lane_id)
    trust = trust_problem(ports.harness, repo)
    if trust:
        warn(trust)
    delivery = delivery_of(ports.harness, request, ws)
    if delivery == "inbox":  # before the program starts, so its reader finds the folder
        try:
            make_inbox(orch, repo, lane_id, None)
        except OSError as e:
            warn(f"could not make {inbox_dir(repo, lane_id)} ({e}); messages to {lane_id} will be typed")
            delivery = "terminal"
    with tick_alarm_held():  # a tick's time limit waits until the terminal is recorded
        handle = orch.spawn(spec)
        # The terminal exists from here on: record it before anything else can fail.
        store.put_coordinator(name, {"lane_id": lane_id, "address": handle.address, "machine": handle.machine,
                                     "tier": tier, "model": ports.model or args.model,
                                     "started_at": time.time(), "delivery": delivery,
                                     "orchestrator": cfg.orchestrator, "environment": cfg.environment})
    emit(store, ports.hooks, "coordinator.started", lane_id, project=name, address=handle.address)
    problem = undelivered(orch, handle)
    if problem:
        warn(f"the first message did not reach {lane_id} at {handle.address} ({problem}); it is recorded, "
             f"but may be waiting at a prompt" + (" (folder trust, see above)" if trust else "")
             + f": answer it in that terminal, then `bosun coordinator send {name} <text>`")
    if args.json:
        print_json({"project": name, "lane_id": lane_id, "address": handle.address, "tier": tier,
                    "undelivered": problem})
    else:
        print(f"{lane_id} {handle.address}")
    return EXIT_OK


def cmd_coordinator_send(args: argparse.Namespace) -> int:
    timeout = send_timeout(args)
    name, repo, store = project_ctx(args)
    rec = store.get_coordinator(name)
    if rec is None:
        raise CliError(f"{name} has no coordinator recorded; `bosun coordinator start {name}`")
    result, _ = send_to(name, repo, store, None, rec, args.text, timeout)
    return EXIT_ERROR if result.route == "pending" else EXIT_OK


def send_timeout(args: argparse.Namespace) -> float | None:
    """`--wait` or `--timeout` (one name each for the same wait) checked as the config's `send_timeout` is: a finite number of seconds from 0 to 3600."""
    flag, value = ("--wait", args.wait) if args.wait is not None else ("--timeout", args.timeout)
    if value is not None and not (math.isfinite(value) and 0 <= value <= 3600):
        raise CliError(f"{flag} must be a number of seconds from 0 to 3600, not {value:g}")
    return value


def message_sender(project: str, store: StateStore, orch: Any) -> str:
    """Who is sending, for an inbox message's header: the calling coordinator or lane, else the owner."""
    try:
        caller = caller_handle(project, store, orch)
    except CliError:  # $BOSUN_LANE names no open lane of the project
        return "an unknown sender"
    if caller is None:
        return "the owner"
    return f"{'coordinator' if caller.lane_id == coordinator_id(project) else 'lane'} {caller.lane_id}"


def send_to(project: str, repo: Path, store: StateStore, rec: LaneRecord | None, coord: Mapping[str, Any] | None,
            text: str, timeout: float | None) -> tuple[SendResult, str | None]:
    """Send `text` to a lane (`rec`) or the project's coordinator (`coord`) by the route its record names
    (pipeline.send_message) and say which route it took. Gives (the result, and for an inbox lane on another
    machine the text of a report there that was written before the lane got the message, else None).
    PortError when it could not be typed."""
    cfg = load(repo)
    orch = Orchestrators(store).of(rec if rec is not None else coord)
    if rec is not None:
        handle, delivery, target = rec.handle, rec.delivery, f"lane {rec.request.lane_id}"
        ws = rec.workspace
        inbox = inbox_dir(ws.path, rec.request.lane_id) if ws is not None else None
        machine = ws.machine if ws is not None else None
    else:
        handle = coordinator_handle(coord)
        delivery, target = coord.get("delivery", "terminal"), f"coordinator {coord['lane_id']}"
        inbox, machine = inbox_dir(repo, coord["lane_id"]), None  # the coordinator works in the main checkout
    sender = message_sender(project, store, orch) if delivery == "inbox" else ""
    wait = cfg.send_timeout if timeout is None else timeout
    remote = rec if rec is not None and delivery == "inbox" and reports.remote_report_path(rec) is not None else None
    earlier: list[str] = []

    def note_report() -> None:
        found = report_there(remote, orch) if remote is not None else None
        if found is not None:
            earlier.append(found)

    result = send_message(orch, handle, text, delivery=delivery, inbox=inbox, machine=machine,
                          header=message_header(sender, target), timeout=wait, before_typing=note_report,
                          notify=lambda line: print(line, file=sys.stderr, flush=True))
    lane = handle.lane_id
    if result.route == "terminal":
        print(f"sent to {lane}")
    elif result.route == "inbox":
        print(f"sent to {lane} through its inbox ({result.path})")
    elif result.route == "typed":
        print(f"sent to {lane} by typing: {result.reason}")
    else:
        warn(f"not delivered to {lane}: {result.reason}")
    if remote is not None and result.route == "inbox" and result.path:
        found = report_before_claim(remote, orch, result.path.rsplit("/", 1)[1])
        if found is not None:
            earlier.append(found)
    return result, earlier[0] if earlier else None


def report_there(rec: LaneRecord, orch: Any) -> str | None:
    """The text of the report on the lane's machine; None: there is none, or it cannot be read (warned)."""
    text, reason = reports.read_remote(rec, orch)
    if reason is not None:
        warn(f"{rec.request.lane_id}: an earlier report there may be taken as the answer: {reason}")
    return text


def report_before_claim(rec: LaneRecord, orch: Any, name: str) -> str | None:
    """The report on the lane's machine when it was written before the lane claimed message `name`, by that
    machine's own file times (`find -newermc`: report mtime against message ctime). None: there is none,
    it is newer (the answer), or that cannot be told (warned). Read first, then compare: a report that
    replaces the one read shows as newer."""
    text = report_there(rec, orch)
    if text is None:
        return None
    claimed = inbox_dir(rec.workspace.path, rec.request.lane_id) / "delivered" / name
    try:
        res = orch.run_command(rec.workspace.machine,
                               ["find", reports.remote_report_path(rec), "-prune", "-newermc", str(claimed)], 15.0)
        failed = None if res.returncode == 0 else f"find: exit {res.returncode}"
    except PortError as e:
        failed = e.reason
    if failed:
        warn(f"{rec.request.lane_id}: an earlier report there may be taken as the answer: {failed}")
        return None
    return None if res.stdout.strip() else text


def cmd_coordinator_stop(args: argparse.Namespace) -> int:
    name, repo, store = project_ctx(args)
    rec = store.get_coordinator(name)
    if rec is None:
        raise CliError(f"{name} has no coordinator recorded")
    cfg = load(repo)
    reg = make_registry(cfg)
    ctx = context(name, repo, cfg, store, reg, lenient=True)
    orch = Orchestrators(store).of(rec)  # the one it was started on, and its environment
    hooks = [create(reg, "Hook", h, ctx) for h in cfg.hooks]
    try:
        orch.stop(coordinator_handle(rec))
    except PortError as e:
        warn(f"stop {rec['address']}: {e.reason} (forgetting it anyway)")
    store.put_coordinator(name, None)
    emit(store, hooks, "coordinator.stopped", rec["lane_id"], project=name, address=rec["address"])
    print(f"{rec['lane_id']} stopped")
    return EXIT_OK


def caller_handle(project: str, store: StateStore, orch: Any) -> LaneHandle | None:
    """The lane calling the CLI: $BOSUN_LANE (a lane id), else the orchestrator's caller_address()
    (optional method) matched against the project's coordinator and open lanes. None: the owner."""
    known: list[LaneHandle] = []
    coord = store.get_coordinator(project)
    if coord is not None:
        known.append(coordinator_handle(coord))
    known += [r.handle for r in store.list_lanes(project) if r.handle is not None and r.phase != "closed"]
    lane = os.environ.get("BOSUN_LANE")
    if lane:
        for h in known:
            if h.lane_id == lane:
                return h
        raise CliError(f"BOSUN_LANE={lane} is not an open lane or the coordinator of {project}")
    get = getattr(orch, "caller_address", None)
    address = get() if callable(get) else None
    if address:
        for h in known:
            if h.address == address:
                return h
    return None


def register(sub: argparse._SubParsersAction) -> None:
    coord = sub.add_parser("coordinator", help="start, stop or message a project's coordinator").add_subparsers(
        dest="sub", required=True, metavar="SUBCOMMAND")
    p = coord.add_parser("start", help="start the project's coordinator")
    p.add_argument("project")
    p.add_argument("--tier", choices=TIERS)
    p.add_argument("--model", metavar="HARNESS:MODEL",
                   help="run the coordinator on this harness and model instead of the tier's mapping "
                        "(the tier is still recorded)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_coordinator_start)
    p = coord.add_parser("stop", help="stop the project's coordinator and forget it")
    p.add_argument("project")
    p.set_defaults(fn=cmd_coordinator_stop)
    p = coord.add_parser("send", help="send a message to the project's coordinator")
    p.add_argument("project")
    p.add_argument("text")
    add_send_wait(p)
    p.set_defaults(fn=cmd_coordinator_send)

