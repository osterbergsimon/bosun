"""`bosun status`: the shape of every project, coordinator and lane."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import time

from pathlib import Path
from typing import Any, Mapping

from .. import ratchet, reports
from ..builtin.gates import Caps, LaneCap, MachineLaneCap
from ..config import ConfigError, tier_harness
from ..errors import ApiMismatch, PortError
from ..fsutil import atomic_write
from ..model import AgentStatus, Queue
from ..pipeline import model_label
from ..state import StateStore
from . import core
from .core import EXIT_OK, Orchestrators, context, create, load, make_registry, to_json, warn
from .lane import coordinator_pending, issue_titles, lane_json


PR_CACHE_SECONDS = 60


SETTLED_NO_PR_SECONDS = 600


GH_BUDGET_SECONDS = 8.0  # total time `bosun status` spends asking GitHub; stale beats slow


_FAIL = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}


def checks_of(rollup: Any) -> str:
    if not rollup:
        return "none"
    pending = False
    for c in rollup:
        conclusion = str(c.get("conclusion") or "").upper()
        state = str(c.get("state") or "").upper()
        status = str(c.get("status") or "").upper()
        if conclusion in _FAIL or state in _FAIL:
            return "failing"
        if (status and status != "COMPLETED") or state in ("PENDING", "EXPECTED"):
            pending = True
    return "pending" if pending else "passing"


def pr_of(item: Mapping[str, Any]) -> dict[str, Any]:
    state = str(item.get("state", "")).upper()
    pr_state = {"MERGED": "merged", "CLOSED": "closed"}.get(state, "draft" if item.get("isDraft") else "open")
    url = item.get("url")
    return {"number": int(item["number"]), "state": pr_state, "checks": checks_of(item.get("statusCheckRollup")),
            "url": url if isinstance(url, str) and url else None}


def with_url(pr: Any) -> Any:
    """A cached PR from before `url` was kept has none: say null, never leave the key out."""
    return {**pr, "url": pr.get("url")} if isinstance(pr, dict) else pr


class PrLookup:
    """`gh pr list --head <branch>` per branch, cached in <state>/pr-cache.json for 60 s. Best effort:
    any failure gives the cached value (however old) or null, never an error."""

    def __init__(self, store: StateStore):
        self.path = store.root / "pr-cache.json"
        try:
            self.cache = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.cache = {}
        self.spent = 0.0
        self.gh_missing = shutil.which("gh") is None
        self.dirty = False

    def get(self, repo: Path, branch: str | None, settled: bool = False) -> dict[str, Any] | None:
        return with_url(self.lookup(repo, branch, settled))

    def lookup(self, repo: Path, branch: str | None, settled: bool = False) -> dict[str, Any] | None:
        """`settled` (a parked lane's check): a merged or closed PR in the cache stays good however old,
        and "no PR" for ten minutes (a PR opened after the lane closed shows by then), or every lane
        that ever was kept would ask gh again every minute."""
        if not branch:
            return None
        key = f"{repo}|{branch}"
        hit = self.cache.get(key)
        age = time.time() - hit.get("at", 0) if hit else None
        if hit and (age <= PR_CACHE_SECONDS
                    or (settled and ((hit.get("pr") or {}).get("state") in ("merged", "closed")
                                     or (hit.get("pr") is None and age <= SETTLED_NO_PR_SECONDS)))):
            return hit.get("pr")
        stale = hit.get("pr") if hit else None
        if self.gh_missing or self.spent >= GH_BUDGET_SECONDS:
            return stale
        started = time.monotonic()
        try:
            p = subprocess.run(
                ["gh", "pr", "list", "--head", branch, "--state", "all", "--limit", "1",
                 "--json", "number,state,statusCheckRollup,isDraft,url"],
                cwd=repo, capture_output=True, text=True, timeout=max(1.0, GH_BUDGET_SECONDS - self.spent))
            items = json.loads(p.stdout) if p.returncode == 0 else None
            if items is None:
                return stale
            pr = pr_of(items[0]) if items else None
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
            return stale
        finally:
            self.spent += time.monotonic() - started
        self.cache[key] = {"at": time.time(), "pr": pr}
        self.dirty = True
        return pr

    def save(self) -> None:
        if not self.dirty:
            return
        try:
            atomic_write(self.path, json.dumps(self.cache))
        except OSError:
            pass


def ratchet_of(store: StateStore, project: str) -> dict[str, Any] | None:
    """The status entry: null while off. `on` stays true until `drained`; `phase` is the cycle's, or
    "draining" once the period drains and the cycle is idle. Read only: the lazy end rule is applied to
    what is shown, not written. An unreadable ratchet.json is a warning and null."""
    try:
        data = store.get_ratchet(project)
        if not data:
            return None
        st = ratchet.check(data)
    except (ValueError, OSError, ratchet.RatchetError) as e:
        warn(f"{project}: ratchet.json: {e}")
        return None
    draining = st["phase"] == "draining" or ratchet.ended(st, ratchet.now())
    phase = st["cycle"]["phase"]
    return {"on": True, "phase": "draining" if draining and phase == "idle" else phase,
            "until": st["period"]["end"]}


READY_CAP = 25


NOT_WORKABLE = ("epic", "decision")  # containers and open questions: ready, but nobody builds them


def workable(issues: Any) -> list[dict[str, Any]]:
    """Ready issues a lane could take, as status JSON entries, by priority then id."""
    rows = [{"id": i.id, "title": i.title, "priority": i.priority, "type": i.type}
            for i in issues if i.type not in NOT_WORKABLE]
    return sorted(rows, key=lambda r: (r["priority"], r["id"]))


def queue_of(tracker: Any) -> Queue:
    """The owner's queue; a tracker without one has an empty queue."""
    read = getattr(tracker, "queue", None)
    return read() if read else Queue()


def queue_json(queue: Queue) -> dict[str, list[dict[str, Any]]]:
    return {part: [{"id": i.id, "title": i.title, "priority": i.priority, "type": i.type, "on_done": i.on_done,
                    "lane_work": i.type not in NOT_WORKABLE} for i in getattr(queue, part)]
            for part in ("ready", "in_progress", "waiting")}


WAITING_LABEL = "waiting"  # the owner's mark on a queued item that waits on them


def note_queue_unreadable(store: StateStore, project: str) -> bool:
    """Record the first unreadable queue of the period in the ratchet state (nothing when the ratchet is off).
    True when it is new, or when there is no period to record it in (then it is always worth the warning)."""
    def change(raw: dict[str, Any]) -> Any:
        if not raw:
            return None, True
        new = ratchet.queue_unreadable(raw, ratchet.now())
        return new, new is not None

    try:
        return store.update_ratchet(project, change)
    except (ValueError, OSError):
        return True


def queue_split(store: StateStore, project: str, tracker: Any) -> tuple[str | None, list[Any]]:
    """(why the owner's queue holds back a new ratchet cycle or None, the items held back for the owner).
    An item is ready or has an open lane: that holds. Unless its lane has reported or it carries the
    `waiting` label: it waits on the owner, holds nothing and is listed for the summary. An epic or decision
    is not lane work and holds nothing. An unreadable queue holds nothing, warns and is recorded once per
    period: a broken tracker must not stall the whole period."""
    try:
        queue = queue_of(tracker)
    except PortError as e:
        if note_queue_unreadable(store, project):  # the first time of the period; the summary lists it
            warn(f"{project}: cannot read the owner's queue ({e.reason}); it holds nothing")
        return None, []
    records = {r.request.issue: r for r in store.list_lanes(project) if r.phase not in ("closed", "failed")}
    held: list[Any] = []

    def live(issue: Any) -> bool:
        if issue.type in NOT_WORKABLE:
            return False
        rec = records.get(issue.id)
        if WAITING_LABEL in issue.labels or (rec and rec.phase == "reported"):
            held.append(issue)
            return False
        return True

    ready = [i for i in queue.ready if live(i)]
    rest = [i for i in (*queue.in_progress, *queue.waiting) if live(i)]
    if ready:
        return f"the owner's queue comes first: {ready[0].id} is ready", held
    for issue in rest:
        if issue.id in records:
            return f"the owner's queue comes first: {issue.id} has an open lane ({records[issue.id].request.lane_id})", held
    return None, held


def queue_hold(store: StateStore, project: str, tracker: Any) -> str | None:
    return queue_split(store, project, tracker)[0]


def queue_held_back(store: StateStore, project: str, tracker: Any) -> list[Any]:
    """The queued items that wait on the owner (reported lane or `waiting` label), for the summary."""
    return queue_split(store, project, tracker)[1]


def running_return(store: StateStore, project: str, st: Mapping[str, Any], phase: str,
                   lane: str | None) -> bool:
    """A build that takes up a recorded block again, which the owner's queue does not hold back: the blocked
    item with its still-open lane, or its one fix item."""
    held = st["cycle"].get("blocked_item")
    if phase != "build" or not held:
        return False
    if not any(r.request.lane_id == held.get("lane") and r.phase not in ("closed", "failed")
               for r in store.list_lanes(project)):
        return False
    return lane == held.get("lane") or not held.get("fix")


def capacity_of(store: StateStore, project: str, gate: Any) -> dict[str, Any]:
    """Lanes in use against the lane-cap gate's caps now, the active machine profile's included; a cap is null
    when no lane-cap gate applies or its caps are wrong. `tiers` has one entry per tier with a cap, and
    `profile` names the profile that sets a cap."""
    caps, reviewers = Caps(None, {}, None, frozenset()), None
    try:
        if gate is not None:
            caps, reviewers = gate.caps(), gate.reviewers
    except ConfigError as e:
        warn(f"{project}: lane capacity: {e}")
    used = (gate or LaneCap(store)).used

    def builders(tier: str, cap: int | None) -> dict[str, Any]:
        return {"used": used(project, False, tier or None), "cap": cap,
                "profile": caps.profile if tier in caps.by_profile else None}

    return {"builders": builders("", caps.max),
            "reviewers": {"used": used(project, True), "cap": reviewers, "profile": None},
            "tiers": {t: builders(t, cap) for t, cap in caps.per_tier.items()}}


def machine_lanes(store: StateStore, projects: Mapping[str, Path]) -> dict[str, Any]:
    """Lanes in use on the whole machine against its cap now; the cap is null when there is none or it is wrong."""
    cap = profile = None
    try:
        cap, profile = MachineLaneCap(store, load(None).max_lanes).cap()
    except ConfigError as e:
        warn(f"machine lane cap: {e}")
    return {"used": MachineLaneCap(store, None).used(projects), "cap": cap, "profile": profile}


PARKED_ROLES = ("builder", "frontend-builder", "team-lead", "debugger", "scout")  # a reviewer's branch is the builder's: its PR shows there


def branch_exists(repo: Path, branch: str | None) -> bool:
    """Is the branch still in the checkout, here or on origin? A lane whose branch is gone has no PR to wait on."""
    if not branch:
        return False
    try:
        p = subprocess.run(["git", "for-each-ref", "--count=1", "--format=x", f"refs/heads/{branch}",
                            f"refs/remotes/origin/{branch}"], cwd=repo, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return True  # cannot tell: ask gh
    return p.returncode != 0 or bool(p.stdout.strip())


def parked_lanes(store: StateStore, project: str, repo: Path, titles: Mapping[str, str],
                 prs: PrLookup, default_harness: str = "") -> list[dict[str, Any]]:
    """Lanes closed as kept whose PR is still open: nobody's row shows the PR otherwise."""
    recs = [r for r in store.list_lanes(project)
            if r.phase == "closed" and r.outcome == "kept" and r.request.role in PARKED_ROLES and r.workspace]
    recs.sort(key=lambda r: (r.times.get("requested", r.times.get("started", 0)), r.request.lane_id))
    rows = []
    for rec in recs:
        if not branch_exists(repo, rec.workspace.branch):
            continue
        pr = prs.get(repo, rec.workspace.branch, settled=True)
        if pr is not None and pr["state"] in ("open", "draft"):
            rows.append({**lane_json(rec, titles, {}, pr, default_harness),
                         "status": AgentStatus.EXITED, "report": None})
    return rows


def build_status(store: StateStore) -> dict[str, Any]:
    projects = core.read_projects()
    orchs = Orchestrators(store)  # each lane's live status from the orchestrator it runs on
    prs = PrLookup(store)
    out = []
    later: list[tuple[dict[str, Any], str, Path, Mapping[str, str], str]] = []
    for name, repo in sorted(projects.items()):
        ready: list[dict[str, Any]] = []
        cap_gate = None
        queue = Queue()
        default_harness = ""
        try:
            cfg = load(repo)
            reg = make_registry(cfg)
            ctx = context(name, repo, cfg, store, reg, lenient=True)
            default_harness = tier_harness(ctx["tiers"], "standard") or cfg.harness
            if "lane-cap" in cfg.gates:
                try:
                    cap_gate = create(reg, "Gate", "lane-cap", ctx, cfg.gate_options.get("lane-cap"))
                except (ConfigError, ApiMismatch, PortError, ValueError) as e:
                    warn(f"{name}: lane capacity: {e}")  # caps stay null; the ready list survives
            tracker = create(reg, "Tracker", cfg.tracker, ctx)
            ready = workable(tracker.ready())
            try:
                queue = queue_of(tracker)
            except PortError as e:
                warn(f"{name}: queue: {e}")
        except (ConfigError, ApiMismatch, PortError) as e:
            warn(f"{name}: ready count: {e}")
        coord = store.get_coordinator(name)
        titles = issue_titles(store, name)
        lanes = []
        for rec in reports.open_lanes(store, name):
            branch = rec.workspace.branch if rec.workspace else None
            row = lane_json(rec, titles, orchs.live(rec), prs.get(repo, branch), default_harness)
            report = reports.report_of(rec)
            if report is not None and reports.resumed(store, name, rec, row["status"]):
                # Answered by hand: the agent was seen waiting after it wrote this report, and works again.
                report = None
                if row["phase"] == "reported":
                    row["phase"] = "started"
            elif report is not None and rec.phase == "started":
                try:  # `resumed` may have put a shown-again report's phase back to reported
                    row["phase"] = store.read_lane(name, rec.request.lane_id).phase
                except FileNotFoundError:
                    pass
            lanes.append({**row, "report": report})
        out.append({
            "name": name, "repo": str(repo), "ready_count": len(ready), "ready": ready[:READY_CAP],
            "queue": queue_json(queue),
            "ratchet": ratchet_of(store, name),
            "capacity": capacity_of(store, name, cap_gate),
            "coordinator": None if coord is None else {
                "lane_id": coord["lane_id"], "address": coord.get("address"),
                "status": orchs.live(coord).get(coord.get("address"), AgentStatus.UNKNOWN),
                "model": model_label(coord["model"], default_harness) if coord.get("model") else None,
                "pending": coordinator_pending(repo, coord)},
            "lanes": lanes,
            "parked": [],
        })
        later.append((out[-1], name, repo, titles, default_harness))
    # Parked lanes ask gh last, so they never use up the budget the open lanes of any project need.
    for entry, name, repo, titles, default_harness in later:
        entry["parked"] = parked_lanes(store, name, repo, titles, prs, default_harness)
    prs.save()
    return to_json({"version": 1, "generated_at": time.time(), "machine_lanes": machine_lanes(store, projects),
                    "projects": out})


def pending_note(row: Mapping[str, Any]) -> str:
    """`  inbox: 2 pending` for messages not claimed yet; `, 1 not seen` (`unseen`) for claimed messages the
    agent has not got yet, which hold back its reports."""
    notes = [f"{row['pending']} pending"] if row["pending"] else []
    if row.get("unseen"):
        notes.append(f"{row['unseen']} not seen (reports held back)")
    return f"  inbox: {', '.join(notes)}" if notes else ""


def usage_text(usage: Mapping[str, Any]) -> str:
    """`1/2`, and the profile that sets the cap, if one does."""
    return f"{usage['used']}/{usage['cap']}" + (f" (profile {usage['profile']})" if usage["profile"] else "")


def cmd_status(args: argparse.Namespace) -> int:
    status = build_status(StateStore())
    if args.json:
        print(json.dumps(status, indent=2))
        return EXIT_OK
    if not status["projects"]:
        print("no bosun projects yet; run `bosun project init --key KEY` in a repo")
    if status["machine_lanes"]["profile"]:
        print(f"machine lanes: {usage_text(status['machine_lanes'])}")
    for p in status["projects"]:
        badge = f"  [ratchet · {p['ratchet']['phase'] or 'on'}]" if p["ratchet"] else ""
        print(f"{p['name']}  {p['ready_count']} ready{badge}  {p['repo']}")
        if p["capacity"]["builders"]["profile"]:
            print(f"  lane cap: {usage_text(p['capacity']['builders'])}")
        if tiers := p["capacity"]["tiers"]:
            print("  tier caps: " + ", ".join(f"{t} {usage_text(u)}" for t, u in tiers.items()))
        for part, items in p["queue"].items():
            for i in items:
                note = "" if i["lane_work"] else "  (not lane work)"
                print(f"  queued  {i['id']}  {part}  on_done={i['on_done']}  {i['title']}{note}")
        c = p["coordinator"]
        print(f"  coordinator: {c['lane_id']} {c['address']} {c['status']}{pending_note(c)}" if c else "  coordinator: none")
        for l in p["lanes"]:
            pr = f"  #{l['pr']['number']} {l['pr']['state']}/{l['pr']['checks']}" if l["pr"] else ""
            print(f"  {l['lane_id']}  {l['phase']}/{l['status']}  {l['role']}·{l['tier']}  {l['issue']}"
                  f"  {l['branch'] or '-'}{pr}{pending_note(l)}")
        if p["parked"]:
            print("  parked (closed, PR open):")
        for l in p["parked"]:
            print(f"    {l['lane_id']}  {l['role']}·{l['tier']}  {l['issue']}  {l['branch'] or '-'}"
                  f"  #{l['pr']['number']} {l['pr']['state']}/{l['pr']['checks']}")
    return EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("status", help="every project, coordinator and lane (--json: docs/status-json.md)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_status)

