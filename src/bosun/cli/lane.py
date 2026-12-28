"""`bosun lane open|restart|send|list|close|merge`."""

from __future__ import annotations

import argparse
import dataclasses
import json
import re
import shutil
import subprocess
import sys
import time

from pathlib import Path
from typing import Any, Mapping, Sequence

from .. import away, reports, scan
from ..errors import PortError
from ..fsutil import atomic_write
from ..model import AgentStatus, LaneHandle, LaneRequest, TIERS, WORKSPACE_MODES
from ..pipeline import (LANE_DIR, OUTCOMES, close_lane, inbox_claimed_at, inbox_dir, inbox_pending, inbox_unseen,
                        model_label, open_lane, record_merged, restart_lane)
from ..state import LaneRecord, StateStore, check_name
from . import core, wait
from .brief import BriefPlacer, PushScanPlacer, kit_line
from .coordinator import add_send_from, caller_handle, send_timeout, send_to, sender_program
from .core import (CliError, EXIT_DEFERRED, EXIT_ERROR, EXIT_OK, LANE_ROLES, Orchestrators, add_send_wait,
                   build_ports, chosen_projects, coordinator_id, default_base, default_harness_of, lane_config,
                   lane_policy, load, persona_loader, persona_meta, print_json, project_ctx, resolve_project, shown, to_json,
                   trust_problem, unattended, warn)


def derive_lane_id(issue: str, key: str, role: str, taken: set[str]) -> str:
    """bosun-hka.3 -> hka-3 (the part after the tracker prefix); bosun-556 -> bosun-556 (all digits after
    it: the whole id); 42 -> <key>-42. A taken id gets -r1, -r2 ... for a review role and -2, -3 ...
    otherwise."""
    head, sep, rest = issue.partition("-")
    if sep and rest.isascii() and rest.isdigit():
        raw = issue
    else:
        raw = rest if sep and rest else f"{key or 'lane'}-{issue}"
    base = re.sub(r"[^A-Za-z0-9]+", "-", raw).strip("-").lower() or f"{(key or 'lane').lower()}-1"
    if base not in taken:
        return base
    review = role in ("reviewer", "design-reviewer")
    n = 1 if review else 2
    while True:
        cand = f"{base}-r{n}" if review else f"{base}-{n}"
        if cand not in taken:
            return cand
        n += 1


def issue_titles(store: StateStore, project: str) -> dict[str, str]:
    try:
        return json.loads((store.root / project / "issues.json").read_text())
    except (FileNotFoundError, ValueError):
        return {}


def remember_title(store: StateStore, project: str, issue: str, title: str) -> None:
    titles = issue_titles(store, project)
    titles[issue] = title
    path = store.root / project / "issues.json"
    atomic_write(path, json.dumps(titles, indent=2, sort_keys=True) + "\n")


def cmd_lane_open(args: argparse.Namespace) -> int:
    name, repo, store = project_ctx(args)
    cfg = load(repo)
    brief_text = None
    if args.brief:
        try:
            brief_text = Path(args.brief).expanduser().read_text()
        except OSError as e:
            raise CliError(f"--brief: {e}") from None
    meta = persona_meta(args.role)
    mode = meta.get("workspace") or "branch"
    if mode not in WORKSPACE_MODES:
        raise CliError(f"persona {args.role}: workspace {mode!r}: one of {', '.join(WORKSPACE_MODES)}")
    if mode == "commit" and not args.commit:
        raise CliError(f"a {args.role} lane checks out the commit under review: pass --commit <sha>")
    if mode != "commit" and args.commit:
        raise CliError(f"--commit is for review roles; a {args.role} lane gets "
                       + ("a new branch" if mode == "branch" else "no worktree"))
    base = None
    if args.ratchet:
        if mode != "branch":
            raise CliError(f"--ratchet is for a lane on a new branch; a {args.role} lane gets "
                           + ("the commit under review" if mode == "commit" else "no worktree"))
        if args.machine:
            raise CliError("--ratchet runs the lane on this machine: its push scan hook is set up here only")
        st = shown(store, name)
        if st is None:
            raise CliError(f"the ratchet is off for {name}; a ratchet lane needs a period (`bosun ratchet on`)")
        base = st["git"]["branch"]
    tier = args.tier or meta.get("default_tier") or "standard"
    if tier not in TIERS:
        raise CliError(f"tier {tier!r}: one of {', '.join(TIERS)}")
    ports = build_ports(name, repo, cfg, store, tier, model=args.model)
    if ports.harness is None:
        raise CliError(f'tier {tier!r} is "none" in {name}: no agent runs on it; pass another --tier')
    if args.ratchet:
        why = ratchet_open_refusal(store, name, args.issue, ports.tracker)
        if why:
            raise CliError(f"refused: {why}; the owner's work and open lanes come first")
    taken = {r.request.lane_id for r in store.list_lanes(name)} | {coordinator_id(name)}
    lane_id = args.lane or derive_lane_id(args.issue, cfg.project_key, args.role, taken)
    try:
        check_name("lane", lane_id)
    except ValueError as e:
        raise CliError(str(e)) from None
    if lane_id in taken:
        raise CliError(f"lane {lane_id} already exists in {name}")
    coord = store.get_coordinator(name)
    if coord is not None and (on := Orchestrators(store).name_of(coord)) != cfg.orchestrator:
        # Its `lane wait` would not see every event of a lane on another orchestrator: refuse the mix.
        raise CliError(f"{name}'s coordinator runs on orchestrator {on}, the project is now on "
                       f"{cfg.orchestrator}: restart the coordinator (`bosun coordinator stop {name}`, then "
                       f"`bosun coordinator start {name}`), or set the project's orchestrator back to {on}")
    parent = caller_handle(name, store, ports.orchestrator)
    trust = trust_problem(ports.harness, repo)
    if trust:
        warn(trust)
    request = LaneRequest(project=name, issue=args.issue, role=args.role, tier=tier, lane_id=lane_id,
                          brief=LANE_DIR / lane_id / "brief.md", parent=parent, workspace=mode,
                          commit=args.commit if mode == "commit" else None, machine=args.machine or None,
                          base=base, model=args.model, policy=lane_policy(cfg, args.role))
    ports = dataclasses.replace(ports, workspace=BriefPlacer(ports.workspace, brief_text, ports.orchestrator,
                                                             kit_line(cfg.roles.get(args.role))))
    if args.ratchet:  # every push the lane makes is scanned first (docs/ratchet.md, The push scan)
        ports = unattended(dataclasses.replace(ports, workspace=PushScanPlacer(ports.workspace, name)))
    result = open_lane(request, ports, store, persona_loader(), home=cfg.machine)
    for err in result.errors:
        warn(err)
    if result.ok and parent is None:
        # After the open, so a caller that `coordinator attach` made the coordinator meanwhile is not told
        # its lane gets no parent.
        now = adopt_if_attached(store, name, lane_id, ports.orchestrator)
        if now is not None:
            print(f"lane {lane_id} reports to {now.lane_id} (attached meanwhile)", file=sys.stderr)
        elif coord is not None:
            warn(f"{name}'s coordinator is recorded at {coord.get('address')} and this caller is not it, so lane "
                 f"{lane_id} gets no parent. If this session is the coordinator (resumed in a new terminal), run "
                 f"`bosun coordinator attach {name}`: its record and this lane follow it")
    if result.ok:
        try:
            remember_title(store, name, args.issue, ports.tracker.get(args.issue).title)
        except (PortError, OSError) as e:
            warn(f"issue title: {e}")
    if args.json:
        print_json(result)
    elif result.ok:
        ws = result.workspace
        print(f"{lane_id} {result.handle.address} {ws.branch or ws.commit or '-'}")
    if result.ok:
        return EXIT_OK
    if not args.json:
        extra = f" (retry after {int(result.retry_after)}s)" if result.retry_after else ""
        print(f"bosun: lane {lane_id} {result.status}: {result.reason}{extra}", file=sys.stderr)
    return EXIT_DEFERRED if result.status == "deferred" else EXIT_ERROR


def adopt_if_attached(store: StateStore, project: str, lane_id: str, orch: Any) -> LaneHandle | None:
    """A lane opened with no parent by a caller that became the coordinator meanwhile (`coordinator attach`
    ran while it opened, after its adopt had looked) gets the coordinator as parent. Gives the lane's parent
    when it has one now, else None."""
    try:
        now = caller_handle(project, store, orch)
    except CliError:
        return None
    if now is None:
        return None
    try:
        rec, _ = store.update_lane(project, lane_id, lambda r: None if r.request.parent is not None else
                                   dataclasses.replace(r, request=dataclasses.replace(r.request, parent=now)))
    except FileNotFoundError:
        return None
    return rec.request.parent


def ratchet_open_refusal(store: StateStore, project: str, issue: str, tracker: Any) -> str | None:
    """Why a ratchet build lane may not open for `issue`, or None: the rules bosun can check exactly. The
    free slot, one working ratchet builder (a blocked item's lane waits open beside its fix item's) and the
    files open lanes change stay with the coordinator (skills/bosun-ratchet)."""
    for r in store.list_lanes(project):
        if r.phase in ("closed", "failed"):  # as the pipeline counts the lanes that hold an issue
            continue
        if r.request.issue == issue:
            return f"{issue} has an open lane ({r.request.lane_id})"
    try:
        status = tracker.get(issue).status
    except PortError as e:
        return f"cannot read {issue} ({e.reason})"
    if status != "open":
        return f"{issue} is {status}, not open: a claimed issue is someone's work"
    return None


def find_lane(lane_id: str, project: str | None) -> tuple[str, Path, LaneRecord | None, dict | None]:
    """(project, repo, lane record or None, coordinator record or None) for a lane id."""
    store = StateStore()
    projects = core.read_projects()
    if project is None:
        try:
            project = resolve_project(None)[0]
        except CliError:
            project = None
    order = [project] if project else sorted(projects)
    hits = []
    for p in order:
        if p not in projects:
            raise CliError(f"no project named {p!r}")
        try:
            hits.append((p, projects[p], store.read_lane(p, lane_id), None))
        except (FileNotFoundError, ValueError):
            coord = store.get_coordinator(p)
            if coord is not None and coord.get("lane_id") == lane_id:
                hits.append((p, projects[p], None, coord))
    if not hits:
        raise CliError(f"no lane {lane_id!r}" + (f" in {project}" if project else ""))
    if len(hits) > 1:
        raise CliError(f"lane {lane_id!r} is in several projects ({', '.join(h[0] for h in hits)}); pass --project")
    return hits[0]


def cmd_lane_send(args: argparse.Namespace) -> int:
    timeout = send_timeout(args)
    program = sender_program(args)
    project, repo, rec, coord = find_lane(args.lane, args.project)
    if rec is not None and (rec.handle is None or rec.phase == "closed"):
        raise CliError(f"lane {args.lane} is {rec.phase}; nothing to send to")
    store = StateStore()
    at = time.time()  # before sending: a report written in answer is newer
    result, earlier = send_to(project, repo, store, rec, coord, args.text, timeout, program)
    if result.route == "pending":  # not typed and maybe never read: not a send the lane works on
        return EXIT_ERROR
    if rec is not None:
        delivered = result.delivered  # None for a terminal lane: the send's time counts
        if result.route == "inbox" and (inbox := reports.local_inbox(rec)):  # exact where the folder is here
            delivered = inbox_claimed_at(inbox) or delivered

        def sent(now: LaneRecord) -> LaneRecord:
            # A lane that reported is at work again: its phase says so until its next report.
            phase = "started" if now.phase == "reported" else now.phase
            times = {**now.times, "sent": at}
            if delivered is not None:
                times["delivered"] = delivered
            new = dataclasses.replace(now, phase=phase, times=times)
            if earlier is None or now.times.get("reported", 0) > (delivered or at):  # an answer was taken
                return new
            # Seen, not taken: `lane wait` takes only a report that differs from this one.
            return dataclasses.replace(new, remote_report=reports.seen_report(earlier))
        store.update_lane(project, args.lane, sent)
    return EXIT_OK


def cmd_lane_restart(args: argparse.Namespace) -> int:
    project, repo, rec, _ = find_lane(args.lane, args.project)
    if rec is None:
        raise CliError(f"{args.lane} is a coordinator; use `bosun coordinator start {project}`")
    store = StateStore()
    cfg = lane_config(load(repo), rec)
    ports = build_ports(project, repo, cfg, store, rec.request.tier, model=rec.request.model)
    if rec.request.base is not None:  # a ratchet lane: only `--ratchet` sets its base
        ports = unattended(ports)
    result = restart_lane(project, args.lane, ports, store, persona_loader(), home=cfg.machine,
                          parent=caller_handle(project, store, ports.orchestrator))
    for err in result.errors:
        warn(err)
    if args.json:
        print_json(result)
    elif result.ok:
        ws = result.workspace
        print(f"{args.lane} {result.handle.address} {ws.branch or ws.commit or '-'}")
    else:
        print(f"bosun: lane {args.lane} not restarted: {result.reason}", file=sys.stderr)
    return EXIT_OK if result.ok else EXIT_ERROR


def cmd_lane_close(args: argparse.Namespace) -> int:
    project, repo, rec, _ = find_lane(args.lane, args.project)
    if rec is None:
        raise CliError(f"{args.lane} is a coordinator; use `bosun coordinator stop {project}`")
    if rec.phase == "closed":
        raise CliError(f"lane {args.lane} is already closed")
    store = StateStore()
    ports = build_ports(project, repo, lane_config(load(repo), rec), store)
    result = close_lane(project, args.lane, args.outcome, ports, store, reason=args.reason or "",
                        force=args.force)
    if args.json:
        print_json(result)
    else:
        verb = "closed" if result.closed else "not closed"
        print(f"{args.lane} {verb} ({args.outcome}" + (", workspace removed)" if result.workspace_removed else ")"))
    for err in result.errors:
        print(f"bosun: {args.lane}: {err}", file=sys.stderr)
    return EXIT_OK if result.ok else EXIT_ERROR


_GOOD_CHECK = {"SUCCESS", "SKIPPED", "NEUTRAL"}


def check_problems(rollup: Any) -> list[str]:
    """`name (state)` for every check in a gh statusCheckRollup that is not success, skipped or neutral."""
    bad = []
    for c in rollup or []:
        name = c.get("name") or c.get("context") or "check"
        status = str(c.get("status") or "").upper()
        value = str(c.get("conclusion") or c.get("state") or "").upper()
        if status and status != "COMPLETED":
            bad.append(f"{name} (pending)")
        elif value not in _GOOD_CHECK:
            bad.append(f"{name} ({(value or 'pending').lower()})")
    return bad


def head_refusal(pr: Mapping[str, Any], head: str) -> str | None:
    """Why this PR may not be merged at `head` whatever its checks: not open, a draft, or its head moved."""
    n, actual = pr.get("number"), str(pr.get("headRefOid") or "")
    if str(pr.get("state", "")).upper() != "OPEN":
        return f"PR #{n} is {str(pr.get('state', '')).lower()}, not open"
    if pr.get("isDraft"):
        return f"PR #{n} is a draft"
    if actual != head:
        return f"head moved, review the new commit: PR #{n} is at {actual[:12]}, you passed {head[:12]}"
    return None


def succeeded(rollup: Any) -> bool:
    """Whether any check in a gh statusCheckRollup succeeded: skipped or neutral ones prove nothing."""
    return any(str(c.get("conclusion") or c.get("state") or "").upper() == "SUCCESS" for c in rollup or [])


def merge_refusal(pr: Mapping[str, Any], head: str, ci: bool = True, again: str = "merge") -> str | None:
    """Why this PR may not be merged at `head`, as one line, or None when it may. Some check must have
    succeeded (a draft's skipped runs prove nothing); with `ci` false (project.toml) a PR with none passes."""
    refusal = head_refusal(pr, head)
    if refusal:
        return refusal
    n, rollup = pr.get("number"), pr.get("statusCheckRollup")
    bad = check_problems(rollup)
    if bad:
        return f"PR #{n} checks not green: {', '.join(bad)}"
    if (rollup or ci) and not succeeded(rollup):
        return f"PR #{n} has no successful check yet; wait for CI and run {again} again"
    mergeable = str(pr.get("mergeable", "")).upper()
    state = str(pr.get("mergeStateStatus", "")).upper()
    if mergeable == "CONFLICTING" or state == "DIRTY":
        return f"PR #{n} has merge conflicts with {pr.get('baseRefName') or 'the base'}"
    if state == "BEHIND":
        return f"PR #{n} is behind {pr.get('baseRefName') or 'the base'}; merge the base in and rerun the checks"
    if mergeable != "MERGEABLE":
        return f"PR #{n} is not mergeable yet (mergeable={mergeable.lower() or 'unknown'}); try again shortly"
    return None


def pr_of_branch(repo: Path, branch: str) -> tuple[int, dict[str, Any]]:
    """The lane's PR, as `gh pr view <branch>` gives it: (number, fields)."""
    if shutil.which("gh") is None:
        raise CliError("gh is not installed; cannot merge")
    fields = ("number,state,headRefOid,isDraft,mergeable,mergeStateStatus,statusCheckRollup,baseRefName,"
              "headRefName,isCrossRepository,body")
    try:
        p = subprocess.run(["gh", "pr", "view", branch, "--json", fields], cwd=repo,
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise CliError(f"gh pr view failed: {e}") from None
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip().splitlines()
        raise CliError(f"no PR for {branch}" + (f" ({detail[0]})" if detail else ""))
    try:
        pr = json.loads(p.stdout)
        return int(pr["number"]), pr
    except (ValueError, KeyError, TypeError):
        raise CliError(f"no PR for {branch} (unreadable gh output)") from None


def cmd_lane_merge(args: argparse.Namespace) -> int:
    project, repo, rec, _ = find_lane(args.lane, args.project)
    if rec is None:
        raise CliError(f"{args.lane} is a coordinator, not a lane")
    if rec.phase == "closed":
        raise CliError(f"lane {args.lane} is already closed")
    if rec.workspace is None:
        raise CliError(f"lane {args.lane} has no branch")
    branch = rec.workspace.branch
    if rec.workspace.mode != "branch" or not branch:
        raise CliError(f"lane {args.lane} is a {rec.request.role} lane with no branch; "
                       "merge the builder's lane")
    if rec.workspace.base.startswith("away/"):
        return away.merge_away(args, project, repo, rec)
    number, pr = pr_of_branch(repo, branch)
    cfg = load(repo)
    refusal = merge_refusal(pr, args.head, cfg.ci)
    if not refusal and str(pr.get("baseRefName") or "").startswith("away/"):
        refusal = (f"PR #{number} targets {pr['baseRefName']}; only a ratchet lane (`bosun lane open --ratchet`) "
                   "merges into an away branch")
    if not refusal:
        try:
            refusal = away.away_commits(repo, rec.workspace.base, branch, args.head)
        except away.AwayError as e:
            refusal = f"cannot check the head for away commits ({e})"
    if refusal:
        raise CliError(f"{args.lane}: {refusal}")
    sha = str(pr["headRefOid"])
    try:
        m = subprocess.run(["gh", "pr", "merge", str(number), f"--{cfg.merge}", "--delete-branch",
                            "--match-head-commit", sha], cwd=repo, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        raise CliError(f"{args.lane}: gh pr merge failed: {e}; lane left open") from None
    if m.returncode != 0:
        detail = (m.stderr or m.stdout).strip()
        raise CliError(f"{args.lane}: gh pr merge failed: {detail}; lane left open")
    store = StateStore()
    ports = build_ports(project, repo, lane_config(cfg, rec), store)
    record_merged(project, args.lane, ports, store, pr=number, sha=sha)
    result = close_lane(project, args.lane, "merged", ports, store,
                        reason=args.reason or f"PR #{number} merged")
    note = core.pull_base(repo, str(pr.get("baseRefName") or default_base(repo)))
    if args.json:
        print_json({"lane": args.lane, "project": project, "pr": number, "sha": sha,
                    "workspace_removed": result.workspace_removed, "errors": list(result.errors), "note": note})
    else:
        print(f"merged {args.lane} PR #{number} {sha[:7]}")
    if note:
        print(f"bosun: {note}", file=sys.stderr)
    for err in result.errors:
        print(f"bosun: {args.lane}: {err}", file=sys.stderr)
    return EXIT_OK if result.ok else EXIT_ERROR


def away_refusal(pr: Mapping[str, Any], head: str, branch: str) -> str | None:
    """Why a ratchet lane's PR may not merge into `branch` at `head`, or None. CI is not asked."""
    refusal = head_refusal(pr, head)
    if refusal:
        return refusal
    if pr.get("baseRefName") != branch:
        return f"PR #{pr.get('number')} targets {pr.get('baseRefName')}, not the away branch {branch}"
    return None


def names_to_scan(project: str, repo: Path) -> dict[str, str] | None:
    """The private names an away merge or `drained` refuses, or None when the repo is private. Its
    visibility is read through gh once; unreadable counts as public (fail closed)."""
    rc, out = core.run_tool(["gh", "repo", "view", "--json", "visibility", "--jq", ".visibility"], repo, timeout=60)
    if rc == 0 and out.strip().upper() in ("PRIVATE", "INTERNAL"):
        return None
    return scan.private_names(project, core.read_projects())


def scan_refusal(hits: Sequence[str], outcome: str = "nothing merged") -> str:
    """A scan's refusal: one line, then one line per hit (kind and where, never the value)."""
    return (f"what it would publish holds {len(hits)} secret or private-name hit(s), values not shown; "
            f"{outcome}\n{scan.refusal(hits)}")


def lane_json(rec: LaneRecord, titles: Mapping[str, str], live: Mapping[str, AgentStatus],
              pr: Any = None, default_harness: str = "") -> dict[str, Any]:
    q, h = rec.request, rec.handle
    return {
        "lane_id": q.lane_id, "issue": q.issue, "issue_title": titles.get(q.issue), "role": q.role,
        "tier": q.tier,
        "model": model_label(q.model, default_harness) if q.model else None,
        "branch": (rec.workspace.branch or None) if rec.workspace else None, "pr": pr,
        "phase": rec.phase, "address": h.address if h else None,
        "machine": lane_machine(rec),
        "parent": q.parent.lane_id if q.parent else None,
        "status": live.get(h.address, AgentStatus.UNKNOWN) if h else AgentStatus.UNKNOWN,
        "report_path": str(path) if (path := reports.report_path(rec)) else None,
        "doc": reports.doc_of(rec),
        "pending": inbox_pending(inbox) if rec.phase != "closed" and (inbox := reports.local_inbox(rec)) else None,
        "unseen": inbox_unseen(inbox) if rec.phase != "closed" and rec.seen_marker and inbox else None,
    }


def lane_machine(rec: LaneRecord) -> str | None:
    """The machine the lane runs on, as the orchestrator names it; None: this one."""
    return ((rec.handle.machine if rec.handle else None) or (rec.workspace.machine if rec.workspace else None)
            or rec.request.machine)


def coordinator_pending(repo: Path, coord: Mapping[str, Any]) -> int | None:
    """Messages waiting in the coordinator's inbox; None for one that is typed to."""
    if coord.get("delivery") != "inbox":
        return None
    return inbox_pending(inbox_dir(repo, coord["lane_id"]))


def coordinator_json(repo: Path, coord: Mapping[str, Any], live: Mapping[str, AgentStatus],
                     default_harness: str = "") -> dict[str, Any]:
    """A `lane list` row for the coordinator: the lane keys, role "coordinator", no issue or branch."""
    address = coord.get("address")
    return {
        "lane_id": coord["lane_id"], "issue": None, "issue_title": None, "role": "coordinator",
        "tier": coord.get("tier"),
        "model": model_label(coord["model"], default_harness) if coord.get("model") else None,
        "branch": None, "pr": None, "phase": "started", "address": address,
        "machine": coord.get("machine"),
        "parent": None, "status": live.get(address, AgentStatus.UNKNOWN) if address else AgentStatus.UNKNOWN,
        "report_path": None, "doc": None, "pending": coordinator_pending(repo, coord), "unseen": None,
    }


def cmd_lane_list(args: argparse.Namespace) -> int:
    projects = core.read_projects()
    names = chosen_projects(args.project)
    store = StateStore()
    orchs = Orchestrators(store)  # each lane's live status from the orchestrator it runs on
    rows = []
    lanes = 0
    for n in names:
        titles = issue_titles(store, n)
        default_harness = default_harness_of(n, projects[n], store)
        coord = store.get_coordinator(n)
        if coord is not None:  # first, so `lane send` targets are all in one list
            rows.append({"project": n, **coordinator_json(projects[n], coord, orchs.live(coord),
                                                          default_harness)})
        recs = reports.open_lanes(store, n)
        lanes += len(recs)
        rows += [{"project": n, **lane_json(r, titles, orchs.live(r), default_harness=default_harness)}
                 for r in recs]
    if args.json:
        print_json(rows)
        return EXIT_OK
    for r in rows:
        status = to_json(r["status"])
        print(f"{r['lane_id']}  {r['phase']}/{status}  {r['role']}·{r['tier']}  {r['issue'] or '-'}  "
              f"{r['branch'] or '-'}  {r['address'] or '-'}" + (f"  on {r['machine']}" if r.get("machine") else "")
              + (f"  parent {r['parent']}" if r["parent"] else ""))
    if not lanes:
        print("no open lanes")
    return EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    lane = sub.add_parser("lane", help="open, wait on, message, list and close lanes").add_subparsers(
        dest="sub", required=True, metavar="SUBCOMMAND")
    p = lane.add_parser("open", help="open a lane for an issue")
    p.add_argument("issue")
    p.add_argument("--role", required=True, choices=LANE_ROLES)
    p.add_argument("--tier", choices=TIERS)
    p.add_argument("--model", metavar="HARNESS:MODEL",
                   help="run this lane on this harness and model instead of the tier's mapping, for this "
                        "lane only (the tier is still recorded)")
    p.add_argument("--brief", help="brief file; copied into the lane with its report path filled in")
    p.add_argument("--project")
    p.add_argument("--lane", help="lane id (default: derived from the issue)")
    p.add_argument("--commit", metavar="SHA", help="the commit under review (reviewer, design-reviewer)")
    p.add_argument("--machine", metavar="NAME",
                   help="open the lane on another machine, as the orchestrator names it (that machine must opt in)")
    p.add_argument("--ratchet", action="store_true",
                   help="a ratchet build lane: its branch is cut from the project's away branch and merges back there")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_lane_open)
    wait.register(lane)
    p = lane.add_parser("restart", help="start a fresh agent for a lane whose agent exited (a reboot, a crash)")
    p.add_argument("lane")
    p.add_argument("--project")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_lane_restart)
    p = lane.add_parser("send", help="send a message to a lane (or the coordinator, by its lane id)")
    p.add_argument("lane")
    p.add_argument("text")
    p.add_argument("--project")
    add_send_wait(p)
    add_send_from(p)
    p.set_defaults(fn=cmd_lane_send)
    p = lane.add_parser("list", help="open lanes")
    p.add_argument("--project")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_lane_list)
    p = lane.add_parser("close", help="stop a lane and settle its issue and workspace")
    p.add_argument("lane")
    p.add_argument("--outcome", required=True, choices=OUTCOMES)
    p.add_argument("--reason")
    p.add_argument("--force", action="store_true", help="remove the workspace even with unmerged work")
    p.add_argument("--project")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_lane_close)
    p = lane.add_parser("merge", help="merge a lane's PR, pinned to the commit that was reviewed")
    p.add_argument("lane")
    p.add_argument("--head", required=True, help="the commit sha the review passed")
    p.add_argument("--reason")
    p.add_argument("--project")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_lane_merge)

