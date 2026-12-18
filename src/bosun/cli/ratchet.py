"""`bosun ratchet on|off|cycle|checks|sync|drained|drop|push-scan|land|status`."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .. import away, ratchet, ratchet_summary, scan
from ..config import ConfigError, missing_checks
from ..fsutil import atomic_write
from ..state import DELETE, StateStore
from . import core
from .core import (CliError, EXIT_ERROR, EXIT_OK, chosen_projects, context, create, default_base, emit,
                   lane_caller, load, make_registry, project_hooks, project_trust_problem, resolve_project, shown, warn)
from .lane import check_problems, merge_refusal, names_to_scan, pr_of_branch, scan_refusal
from .status import queue_held_back, queue_hold, running_return


def cmd_ratchet_push_scan(args: argparse.Namespace) -> int:
    """Run by a ratchet lane's pre-push hook, with git's pre-push input on stdin and the worktree as the
    current folder: refuse (exit 1) a push any of whose new commits adds a hit in a line, a path or its
    message."""
    repo = Path.cwd()
    heads = scan.pushed_heads(sys.stdin.read().splitlines())
    if not heads:
        return EXIT_OK
    try:
        hits = scan.push_hits(repo, heads, names_to_scan(args.project, repo))
    except away.AwayError as e:
        raise CliError(f"push refused: cannot scan what it would publish ({e}); nothing pushed") from None
    if hits:
        raise CliError("push refused: " + scan_refusal(hits, "nothing pushed") + "\n"
                       "  fix: rewrite the unpushed commits so that none holds it (a new commit on top "
                       "still pushes the one that does): git commit --amend for the last one, git rebase -i "
                       "to edit or drop an earlier one")
    return EXIT_OK


def flush_owner_notices(name: str, repo: Path, store: StateStore) -> bool:
    """Post the pending owner notices (and daily digest) on the summary PR, oldest first. Each is posted
    and removed from `tick.owner` in one hold of the ratchet lock, so two runners never both post it: the
    second waits and finds it gone. A crash between the post and the write leaves it pending, so it errs
    toward posting it once more, never toward losing it. False when one could not be posted; it stays
    pending for a later tick."""

    def post_head(raw: dict[str, Any]) -> Any:
        if not raw:
            return None, "done"  # off (or drained meanwhile)
        owner = ratchet.owner_of(raw)
        if not owner["pending"]:
            return None, "done"
        pr = raw.get("git", {}).get("pr")
        if not isinstance(pr, int) or isinstance(pr, bool):
            warn(f"{name}: no draft summary PR is recorded; the owner notice waits")
            return None, "failed"
        what = "digest" if owner["pending"][0]["kind"] == "digest" else "owner notice"
        rc, why = core.run_tool(["gh", "pr", "comment", str(pr), "--body", owner["pending"][0]["text"]], repo)
        if rc:
            warn(f"{name}: posting the {what} on PR #{pr} failed ({why}); it will be retried on a later tick")
            return None, "failed"
        owner["pending"].pop(0)
        return ratchet.tick_owner_set(raw, owner), "posted"

    while True:
        try:
            outcome = store.update_ratchet(name, post_head)
        except ValueError as e:
            warn(f"{name}: ratchet.json is unreadable ({e}); the owner notice cannot be read")
            return False
        if outcome != "posted":
            return outcome == "done"


def update_owner_state(store: StateStore, name: str, change: Callable[[dict[str, Any], Any], dict[str, Any]]) -> None:
    """Write an owner-notice change under the ratchet lock (off or unreadable: warn and leave it)."""

    def apply(raw: dict[str, Any]) -> Any:
        if not raw:
            return None, None
        try:
            return change(ratchet.check(raw), ratchet.now()), True
        except ratchet.RatchetError as e:
            warn(f"{name}: {e}; the owner notice was not recorded")
            return None, False

    try:
        store.update_ratchet(name, apply)
    except ValueError as e:
        warn(f"{name}: ratchet.json is unreadable ({e}); the owner notice was not recorded")


def ratchet_project(args: argparse.Namespace, guard: bool = True) -> tuple[str, Path, StateStore, list[Any]]:
    name, repo = resolve_project(args.project)
    cfg = load(repo)
    store = StateStore()
    if guard:
        why = lane_caller(name, cfg, store)
        if why:
            raise CliError(f"refused: lanes never run the ratchet ({why}); the owner or the coordinator does")
    return name, repo, store, project_hooks(name, repo, cfg, store)


def settled(store: StateStore, hooks: Sequence[Any], name: str, change: Any) -> Any:
    """Run `change(state, at)` on the project's ratchet under its lock, after the lazy end rule. `change`
    gives (new state or None or DELETE, value, [(event kind, data)]). Off: CliError."""
    events: list[tuple[str, dict[str, Any]]] = []

    def apply(raw: dict[str, Any]) -> Any:
        if not raw:
            raise CliError(f"the ratchet is off for {name}")
        at = ratchet.now()
        try:
            st, moved = ratchet.settle(ratchet.check(raw), at)
            new, value, evs = change(st, at)
        except ratchet.RatchetError as e:
            raise CliError(f"{name}: {e}") from None
        if moved:
            events.append(("ratchet.off", {"project": name, "reason": "end", "branch": st["git"]["branch"]}))
            new = st if new is None else new
        events.extend(evs)
        return new, value

    try:
        value = store.update_ratchet(name, apply)
    except ValueError as e:
        raise CliError(f"{name}: ratchet.json is unreadable ({e}); nothing changed") from None
    for kind, data in events:
        emit(store, hooks, kind, None, **data)
    return value


def project_tracker(name: str, repo: Path, store: StateStore) -> Any:
    cfg = load(repo)
    reg = make_registry(cfg)
    return create(reg, "Tracker", cfg.tracker, context(name, repo, cfg, store, reg, lenient=True))


HEARTBEAT_FILE = "ratchet-tick.heartbeat"
HEARTBEAT_STALE = timedelta(minutes=30)


def write_heartbeat(store: StateStore, at: datetime) -> None:
    """Record that a `bosun ratchet tick` ran on this machine at `at`."""
    atomic_write(store.root / HEARTBEAT_FILE, ratchet.stamp(at) + "\n")


def heartbeat_age(store: StateStore, at: datetime) -> timedelta | None:
    """How long before `at` the last tick ran on this machine; None when none did (or the file is unreadable)."""
    try:
        return at - datetime.fromisoformat((store.root / HEARTBEAT_FILE).read_text().strip())
    except (OSError, ValueError):
        return None


def preflight_on(name: str, repo: Path, store: StateStore) -> None:
    """Before a new period: refuse what would stall it with the owner gone (no checks, an untrusted
    checkout), warn about what would stop it later (no recent tick, gh not signed in). Only checks."""
    cfg = load(repo)
    if not cfg.checks:
        raise CliError(f"{name}: the project names no checks, so every away merge and sync would be refused; "
                       "add `checks = [\"<command>\", ...]` to .bosun/project.toml on the integration branch")
    problem = project_trust_problem(name, repo)
    if problem:
        raise CliError(f"{name}: {problem}; an agent would stop at its prompt with you gone")
    for key, listed in (("checks", cfg.checks), ("away_checks", cfg.away_checks or ())):
        for line in missing_checks(listed, repo):
            fails = ("every sync" if cfg.away_checks else "every away merge and sync") if key == "checks" \
                else "every away merge and drop"
            warn(f"{name}: check `{line}` is not found on PATH; {fails} would fail it"
                 + (" (away_checks)" if key == "away_checks" else ""))
    age = heartbeat_age(store, ratchet.now())
    if age is None or age > HEARTBEAT_STALE:
        warn(f"{name}: no `bosun ratchet tick` has run on this machine in the last 30 minutes "
             f"({'none recorded' if age is None else f'last ran {int(age.total_seconds() // 60)} min ago'}); "
             "enable the tick timer (docs/ratchet.md) or nothing restarts a stopped coordinator")
    rc, why = core.run_tool(["gh", "auth", "status"], repo, timeout=30)
    if rc:
        warn(f"{name}: gh auth status failed ({why}); the summary PR and merges need `gh auth login`")


def cmd_ratchet_on(args: argparse.Namespace) -> int:
    name, repo, store, hooks = ratchet_project(args)
    try:
        cap: int | None | str = "keep" if args.max_items is None else ratchet.parse_max_items(args.max_items)
    except ratchet.RatchetError as e:
        raise CliError(f"{name}: {e}") from None
    if not args.continue_:
        if not args.until:
            raise CliError(f"{name}: a new period needs --until: a duration (12h, 3d, 2w), HH:MM, an ISO 8601 "
                           "time, or `none` to run until `ratchet off`; an end is a choice, not a default. "
                           "`on --continue` keeps a running period's end")
        preflight_on(name, repo, store)
    deny = None if args.deny_paths is None else tuple(p.strip() for p in args.deny_paths.split(",") if p.strip())
    events: list[dict[str, Any]] = []

    def change(raw: dict[str, Any]) -> Any:
        at = ratchet.now()
        try:
            end = ratchet.parse_until(args.until, at) if args.until else None
            if raw:
                st = ratchet.check(raw)
                if not args.continue_ and st["phase"] == "draining":
                    raise CliError(f"the ratchet is draining for {name} on {st['git']['branch']}; "
                                   "wrap it up (`bosun ratchet drained`) before a new period")
                if not args.continue_:
                    raise CliError(f"the ratchet is already {st['phase']} for {name} on {st['git']['branch']}; "
                                   "change its caps with `on --continue`")
                st, _ = ratchet.settle(st, at)
                new = ratchet.change_caps(st, at, end if args.until else "keep", cap,
                                          args.focus, deny)
                events.append({"continued": True})
                return new, new
            if args.continue_:
                raise CliError(f"the ratchet is off for {name}; nothing to continue")
            integration = default_base(repo)
            st = ratchet.start(at, integration, "", end, None if cap == "keep" else cap, args.focus or "", deny or ())
            sha = ratchet_summary.cut_away_branch(repo, integration, st["git"]["branch"], at)
            st["git"]["start_sha"] = sha
            try:  # the integration sha it was cut from (the empty-scouts hold); unreadable: time alone
                st["git"]["met"] = away.git(repo, "rev-parse", f"{sha}^")
            except away.AwayError:
                st["git"]["met"] = None
            pr, why = ratchet_summary.open_summary_pr(name, repo, st)
            if pr is None:
                warn(f"no draft summary PR yet ({why}); the next sync, away merge or `bosun ratchet drained` opens it")
            st["git"]["pr"] = pr
            events.append({"continued": False})
            return st, st
        except ratchet.RatchetError as e:
            raise CliError(f"{name}: {e}") from None

    try:
        st = store.update_ratchet(name, change)
    except ValueError as e:
        raise CliError(f"{name}: ratchet.json is unreadable ({e}); nothing changed") from None
    g = st["git"]
    emit(store, hooks, "ratchet.on", None, project=name, branch=g["branch"], pr=g["pr"],
         end=st["period"]["end"], max_items=st["caps"]["max_items"], **events[-1])
    print(f"{name}: {ratchet.describe(st)}")
    return EXIT_OK


def cmd_ratchet_off(args: argparse.Namespace) -> int:
    name, _, store, hooks = ratchet_project(args)
    try:
        if not store.get_ratchet(name):
            print(f"{name}: the ratchet is already off")
            return EXIT_OK
    except ValueError as e:
        raise CliError(f"{name}: ratchet.json is unreadable ({e}); nothing changed") from None

    def change(st: dict[str, Any], at: Any) -> Any:
        if st["phase"] == "draining":
            return None, st, []
        new = ratchet.drain(st, at)
        return new, new, [("ratchet.off", {"project": name, "reason": "off", "branch": st["git"]["branch"]})]

    st = settled(store, hooks, name, change)
    print(f"{name}: draining; no new cycle, the running one still lands, then `bosun ratchet drained` "
          f"({ratchet.describe(st)})")
    return EXIT_OK


def blocked_at_tip(repo: Path, st: Mapping[str, Any]) -> bool:
    """Whether a recorded sync block is for the integration head as it is now: that sync was just tried and
    failed, so the cycle builds on the branch as it is. Once main has moved, the sync must be tried again."""
    blocked = st.get("blocked")
    if not blocked:
        return False
    try:
        return away.away_tip(repo, st["git"]["integration"]) == blocked.get("from")
    except (away.AwayError, ValueError):
        return False


def cmd_ratchet_cycle(args: argparse.Namespace) -> int:
    if args.phase and args.close:
        raise CliError("give --phase or --close, not both")
    if args.blocked and args.phase != "idle":
        raise CliError("--blocked goes with --phase idle")
    if args.scouts_empty and (args.phase != "idle" or args.blocked):
        raise CliError("--scouts-empty goes with --phase idle")
    if args.ask is not None and args.close != "parked":
        raise CliError("--ask goes with --close parked")
    name, repo, store, hooks = ratchet_project(args, guard=bool(args.phase or args.close))
    if not (args.phase or args.close):
        if lane_caller(name, load(repo), store):  # a lane reads, never writes
            st = shown(store, name)
            if st is None:
                raise CliError(f"the ratchet is off for {name}")
        else:
            st = settled(store, hooks, name, lambda st, at: (None, st, []))
        print(json.dumps(st["cycle"], indent=2))
        return EXIT_OK

    if args.phase:
        st = shown(store, name)
        # A scout's pick builds on the away branch as it is; the sync runs before the next cycle.
        from_scout = st is not None and st["cycle"]["phase"] == "scout" and args.phase == "build"
        if (st is not None and ratchet.starts_lane(st, args.phase) and not from_scout
                and not ratchet.why_no_new_cycle(st)):
            why = None
            if not running_return(store, name, st, args.phase, args.lane):
                why = queue_hold(store, name, project_tracker(name, repo, store))
            why = why or (None if blocked_at_tip(repo, st) else away.behind(repo, st))
            if why:
                raise CliError(f"{name}: no new cycle: {why}")

    def change(st: dict[str, Any], at: Any) -> Any:
        if args.close:
            issue = None
            lane = st["cycle"].get("lane")
            if args.close == "merged" and lane:
                try:
                    issue = store.read_lane(name, lane).request.issue
                except (FileNotFoundError, ValueError, OSError):
                    pass
            new, data = ratchet.close(st, at, args.close, args.sha, args.pr, args.findings, issue=issue)
            if args.ask is not None:
                new = ratchet.record_report(new, at, "parked-ask", args.ask)
            return new, new, [("ratchet.cycle", {"project": name, **data})]
        new = ratchet.step(st, at, args.phase, args.item, args.lane, args.pr, args.budget_min, args.blocked)
        if args.scouts_empty:
            new = ratchet.record_report(new, at, "scouts-empty")
        c = new["cycle"]
        return new, new, [("ratchet.cycle", {"project": name, "phase": c["phase"], "item": c["item"],
                                             "lane": c["lane"], "reviewer": c["reviewer"], "pr": c["pr"],
                                             "round": c["round"], "deadline": c["deadline"]})]

    st = settled(store, hooks, name, change)
    print(f"{name}: {ratchet.describe(st)}")
    if args.close:
        why = ratchet.why_no_new_cycle(st)
        if why:
            print(f"{name}: no new cycle ({why}); wrap up with `bosun ratchet drained`")
    if args.scouts_empty or args.ask is not None:
        if not flush_owner_notices(name, repo, store):
            return EXIT_ERROR
    return EXIT_OK


def cmd_ratchet_sync(args: argparse.Namespace) -> int:
    """Take the integration branch into the away branch, lane-free, between cycles (`away.sync_in`)."""
    name, repo, store, hooks = ratchet_project(args)
    st = shown(store, name)
    if st is None:
        raise CliError(f"the ratchet is off for {name}")
    print(away.sync_in(name, repo, store, hooks, st))
    return EXIT_OK


def cmd_ratchet_checks(args: argparse.Namespace) -> int:
    """Run and record the checks that gate a ratchet lane's away merge, for its review (`away.check_item`)."""
    name, repo, store, hooks = ratchet_project(args)
    passed, lines = away.check_item(name, repo, store, hooks, args.lane, args.head)
    print(lines, file=sys.stdout if passed else sys.stderr)
    return EXIT_OK if passed else EXIT_ERROR


def cmd_ratchet_drained(args: argparse.Namespace) -> int:
    name, repo, store, hooks = ratchet_project(args)
    summary = None
    if args.summary_file:
        try:
            summary = Path(args.summary_file).read_text()
        except OSError as e:
            raise CliError(f"--summary-file: {e}") from None
        if not summary.strip():
            raise CliError("--summary-file is empty")
        hits = scan.text_hits("summary", summary, names_to_scan(name, repo))
        if hits:
            raise CliError(f"{name}: --summary-file: {scan_refusal(hits, 'nothing changed')}")

    def record_pr(st: dict[str, Any], at: Any) -> Any:
        """First, on its own write: the PR, so a failed comment below never loses one gh made."""
        ratchet.may_drain(st)
        if st["git"]["pr"] is not None:
            return None, None, []
        pr, why = ratchet_summary.open_summary_pr(name, repo, st)
        if pr is None:
            raise CliError(f"{name}: could not open the draft summary PR ({why}); nothing changed")
        return {**st, "git": {**st["git"], "pr": pr}}, None, []

    settled(store, hooks, name, record_pr)
    st = shown(store, name)
    if st is None:
        raise CliError(f"the ratchet is off for {name}")
    synced_line = away.sync_in(name, repo, store, hooks, st, wrap_up=True)

    def change(st: dict[str, Any], at: Any) -> Any:
        ratchet.may_drain(st)
        pr = st["git"]["pr"]
        if shutil.which("gh") is None:
            raise CliError("gh is not installed; cannot ready the summary PR")
        held = queue_held_back(store, name, project_tracker(name, repo, store))
        ratchet_summary._update_summary_body(name, repo, st, summary=summary, strict=True, held=held)
        rc, why = core.run_tool(["gh", "pr", "ready", str(pr)], repo)
        if rc:
            raise CliError(f"{name}: marking PR #{pr} ready failed ({why}); still draining, run `drained` again")
        # Record the wrap-up notice under the lock before posting it; the PR stays recorded until it posts.
        new = ratchet.tick_owner_drained(st, at)
        return new, new, []

    st = settled(store, hooks, name, change)
    if not flush_owner_notices(name, repo, store):
        raise CliError(f"{name}: the wrap-up notice on PR #{st['git']['pr']} could not be posted; "
                       "still draining with its PR ready, the tick retries it (`bosun ratchet drained` retries too)")

    data = settled(store, hooks, name, finish_drained(name))
    if "nothing to sync" not in synced_line:
        print(synced_line)
    print(f"{name}: drained; {data['merged']} item(s); {ready_line(repo, data)}")
    return EXIT_OK


def finish_drained(name: str) -> Callable[[dict[str, Any], Any], Any]:
    """The `settled` change that ends a drained period: deletes the ratchet and gives its
    `ratchet.drained` event data."""

    def finish(st: dict[str, Any], at: Any) -> Any:
        ratchet.may_drain(st)
        g = st["git"]
        data = {"project": name, "branch": g["branch"], "integration": g["integration"], "pr": g["pr"],
                "merged": ratchet.counted(st), "items": [m["item"] for m in st["merges"]],
                "started": st["period"]["started"], "max_items": st["caps"].get("max_items"),
                "merges": st["merges"]}  # the record `drop` reads until the summary PR lands
        return DELETE, data, [("ratchet.drained", data)]

    return finish


def wrapped_up(store: StateStore, name: str) -> dict[str, Any] | None:
    """The project's last wrapped-up period as `drop` reads it once `ratchet.json` is gone: its git fields,
    cap and merges from its `ratchet.drained` event, each later drop of its branch (a `ratchet.cycle` event,
    outcome `dropped`) applied. None: nothing wrapped up (or wrapped up before the event held its merges)."""
    last: dict[str, Any] | None = None
    drops: list[Mapping[str, Any]] = []
    for e, _ in store.read_events():
        if e.data.get("project") != name:
            continue
        if e.kind == "ratchet.drained":
            last, drops = dict(e.data), []
        elif (e.kind == "ratchet.cycle" and e.data.get("outcome") == "dropped" and last
              and e.data.get("branch") == last["branch"]):
            drops.append(e.data)
    if last is None or not isinstance(last.get("merges"), list):
        return None
    merges = [dict(m) for m in last["merges"]]
    for d in drops:
        for m in merges:
            if m.get("sha") == d.get("sha") and not m.get("dropped"):
                m["dropped"] = {"revert": d.get("revert"), "at": d.get("at")}
    return {"git": {k: last.get(k) for k in ("branch", "integration", "pr")},
            "caps": {"max_items": last.get("max_items")}, "merges": merges}


def cmd_ratchet_drop(args: argparse.Namespace) -> int:
    """Revert one item on the away branch, during a period or after the wrap-up (`away.drop_item`)."""
    name, repo, store, hooks = ratchet_project(args)
    print("\n".join(away.drop_item(name, repo, store, hooks, args.item)))
    return EXIT_OK


def ready_line(repo: Path, data: Mapping[str, Any]) -> str:
    """The summary PR as the owner would see it: head sha, CI and mergeability, read from gh now."""
    pr, branch, base = data["pr"], data["branch"], data["integration"]
    rc, out = core.run_tool(["gh", "pr", "view", str(pr), "--json",
                        "headRefOid,statusCheckRollup,mergeable,mergeStateStatus"], repo)
    try:
        view = json.loads(out) if rc == 0 else None
    except ValueError:
        view = None
    if not isinstance(view, dict):
        return f"PR #{pr} ({branch} into {base}) ready for the owner; head, CI and mergeability unread ({out})"
    rollup = view.get("statusCheckRollup")
    bad = check_problems(rollup)
    if not rollup:
        ci = "CI not run"
    elif not bad:
        ci = "CI green"
    elif all(b.endswith("(pending)") for b in bad):
        ci = "CI pending: " + ", ".join(bad)
    else:
        ci = "CI not green: " + ", ".join(bad)
    mergeable = {"MERGEABLE": "mergeable", "CONFLICTING": "conflicting"}.get(
        str(view.get("mergeable") or "").upper(), "mergeable unknown")
    if str(view.get("mergeStateStatus") or "").upper() == "BEHIND":
        mergeable += f", behind {base}"
    return f"PR #{pr} ({branch} into {base}) ready for the owner at {view.get('headRefOid')}; {ci}; {mergeable}"


def summary_refusal(store: StateStore, name: str, repo: Path, pr: Mapping[str, Any]) -> str | None:
    """Why `pr` is not the project's summary PR as `drained` left it, or None: from an away/* branch of this
    repository, into the integration branch, and the PR of the project's last wrap-up of that branch."""
    n, head, base = pr.get("number"), str(pr.get("headRefName") or ""), str(pr.get("baseRefName") or "")
    if not head.startswith("away/") or pr.get("isCrossRepository"):
        return f"PR #{n} is from {head or 'an unknown branch'}, not from an away/* branch; only a summary PR lands"
    last = None
    for e, _ in store.read_events():
        if e.kind == "ratchet.drained" and e.data.get("project") == name and e.data.get("branch") == head:
            last = e.data
    if last is None or last.get("pr") != n:
        return f"PR #{n} is not a summary PR wrapped up for {name} (`bosun ratchet drained`)"
    want = str(last.get("integration") or default_base(repo))
    if base != want:
        return f"PR #{n} targets {base}, not {want}"
    return None


def cmd_ratchet_land(args: argparse.Namespace) -> int:
    """On the owner's typed yes for this PR: merge the wrapped-up summary PR, pinned to the head they saw."""
    name, repo, store, _ = ratchet_project(args)
    st = shown(store, name)
    if st is not None:
        raise CliError(f"the ratchet is {st['phase']} for {name}; wrap it up (`bosun ratchet drained`) first")
    number, pr = pr_of_branch(repo, str(args.pr))
    refusal = summary_refusal(store, name, repo, pr) or merge_refusal(pr, args.head)
    if not refusal and not any(str(c.get("conclusion") or c.get("state") or "").upper() == "SUCCESS"
                               for c in pr.get("statusCheckRollup") or []):
        # the lane gate passes no checks; CI gates the summary PR, and skipped or neutral runs prove nothing
        refusal = f"PR #{number} has no successful check yet; wait for CI and run land again"
    if refusal:
        raise CliError(f"{name}: {refusal}")
    sha, branch, base = str(pr["headRefOid"]), str(pr["headRefName"]), str(pr["baseRefName"])
    # A merge commit, not a squash: each item is already its own reviewed squash commit on the away branch.
    try:
        m = subprocess.run(["gh", "pr", "merge", str(number), "--merge", "--match-head-commit", sha],
                           cwd=repo, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        raise CliError(f"{name}: gh pr merge failed: {e}; nothing else changed") from None
    if m.returncode != 0:
        raise CliError(f"{name}: gh pr merge failed: {(m.stderr or m.stdout).strip()}; nothing else changed")
    print(f"landed PR #{number} {sha[:7]} ({branch}) into {base} with a merge commit")
    note = core.pull_base(repo, base)
    if note:
        print(f"bosun: {note}", file=sys.stderr)
    return EXIT_OK


def cmd_ratchet_status(args: argparse.Namespace) -> int:
    store = StateStore()
    names = chosen_projects(args.project)
    rows, bad = [], False
    for name in names:
        try:
            raw = store.get_ratchet(name)
            if not raw:
                rows.append({"project": name, "phase": "off"})
                continue
            repo = core.read_projects()[name]
            cfg = load(repo)
            if lane_caller(name, cfg, store):  # a lane reads, never writes
                st = shown(store, name) or {}
            else:
                st = settled(store, project_hooks(name, repo, cfg, store), name, lambda st, at: (None, st, []))
            rows.append({"project": name, **st})
        except (CliError, ConfigError, ValueError, OSError) as e:
            bad = True
            rows.append({"project": name, "phase": "unreadable", "error": str(e)})
    if args.json:
        print(json.dumps(rows, indent=2))
        return EXIT_ERROR if bad else EXIT_OK
    if not rows:
        print("no bosun projects yet")
    for r in rows:
        if r["phase"] == "off":
            print(f"{r['project']}: off")
        elif r["phase"] == "unreadable":
            print(f"{r['project']}: unreadable: {r['error']}")
        else:
            print(f"{r['project']}: {ratchet.describe(r)}")
    return EXIT_ERROR if bad else EXIT_OK


def register(sub: argparse._SubParsersAction) -> argparse._SubParsersAction:
    rat = sub.add_parser("ratchet", help="unattended improvement on an away/<date> branch").add_subparsers(
        dest="sub", required=True, metavar="SUBCOMMAND")
    p = rat.add_parser("on", help="start a period: cut away/<date> and open its draft summary PR (the owner)")
    p.add_argument("--until", help="when no new cycle starts: 12h, 3d, 2w, HH:MM, ISO 8601, or none for no end "
                   "(required for a new period; --continue keeps the running end)")
    p.add_argument("--max-items", help="no new cycle after this many merges; none for no cap (left out: none for a "
                   "new period, kept by --continue)")
    p.add_argument("--focus", help="what to prefer (text for the scout)")
    p.add_argument("--deny-paths", help="comma-separated globs no item may touch")
    p.add_argument("--continue", dest="continue_", action="store_true",
                   help="change the caps of the running period; what is not given stays")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_on)
    p = rat.add_parser("off", help="drain: no new cycle; the running one still lands")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_off)
    p = rat.add_parser("cycle", help="record the cycle's next step (no flags: print the cycle)")
    p.add_argument("--phase", choices=ratchet.CYCLE_PHASES)
    p.add_argument("--item", help="the item the cycle works on (the scout's pick)")
    p.add_argument("--lane", help="the lane id doing this step (a reviewer's at review)")
    p.add_argument("--pr", type=int, help="the item's PR into the away branch")
    p.add_argument("--budget-min", type=int, help=f"a new lane's budget in minutes (default {ratchet.BUDGET_MIN})")
    p.add_argument("--blocked", action="store_true",
                   help="--phase idle: the item waits, its lane open, for a fix item")
    p.add_argument("--scouts-empty", action="store_true",
                   help="--phase idle: record that both scout passes came up empty and queue the owner notice")
    p.add_argument("--close", choices=("merged", "parked"), help="close the cycle")
    p.add_argument("--sha", help="--close merged: the item's squash commit on the away branch")
    p.add_argument("--findings", help="--close parked: why it did not land")
    p.add_argument("--ask", metavar="ISSUE",
                   help="--close parked: the item asks the owner; its bosun issue id, for the owner notice")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_cycle)
    p = rat.add_parser("checks", help="run the checks that gate a ratchet lane's away merge on its head squashed "
                                      "onto the away tip; record the run for the review and the merge")
    p.add_argument("lane", help="the build lane")
    p.add_argument("--head", required=True, help="the head sha under review")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_checks)
    p = rat.add_parser("sync", help="merge the integration branch into the away branch, between cycles, "
                                    "gated on the project's checks")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_sync)
    p = rat.add_parser("drained", help="close the period once nothing more lands: sync, summary in the PR body, "
                                       "PR ready for the owner")
    p.add_argument("--summary-file", help="a summary for the owner, put in the summary PR's body")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_drained)
    p = rat.add_parser("drop", help="revert one item on the away branch, gated on the checks; record it, free "
                                    "its slot and reopen its issue (during a period, or until the summary PR lands)")
    p.add_argument("item", help="the item's PR number or squash commit sha (at least 7 digits)")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_drop)
    p = rat.add_parser("push-scan", help="run by a ratchet lane's pre-push hook: refuse a push holding a "
                                         "secret or private name (git's pre-push input on stdin)")
    p.add_argument("--project", required=True)
    p.set_defaults(fn=cmd_ratchet_push_scan)
    p = rat.add_parser("land", help="merge the wrapped-up summary PR at the head the owner saw (their typed yes only)")
    p.add_argument("--pr", type=int, required=True, help="the summary PR")
    p.add_argument("--head", required=True, help="the head sha the owner said yes to")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_land)
    p = rat.add_parser("status", help="the ratchet of this project, or of every project")
    p.add_argument("--project")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_ratchet_status)
    return rat

