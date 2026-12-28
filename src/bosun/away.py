"""The away branch: the git side of the ratchet's merge gate, and the away merge and sync built on it.
Standard library only.

An away merge is tried in a clean, detached worktree: the current away branch with the reviewed head
squashed onto it as one commit (`away: <item>`); a sync merges the integration branch in (`--no-ff`). The
project's own checks run there, each an argv without a shell, with a timeout. Only that very commit is
pushed, without force, so the away branch gets exactly the tree that passed. Rules: docs/architecture.md
(The ratchet, The CLI: `bosun lane merge`).
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import ratchet, ratchet_summary
from .pipeline import close_lane, record_merged
from .state import LaneRecord, StateStore

GIT_TIMEOUT = 300.0


class AwayError(Exception):
    """A refusal, as one line."""


class Conflict(AwayError):
    """The trial merge did not merge cleanly."""


def git(repo: Path, *args: str, timeout: float = GIT_TIMEOUT) -> str:
    try:
        p = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        raise AwayError(f"git {args[0]} failed: {e}") from None
    if p.returncode != 0:
        lines = (p.stderr or p.stdout).strip().splitlines()
        raise AwayError(f"git {args[0]} failed: {lines[0] if lines else f'exit {p.returncode}'}")
    return p.stdout.strip()


def fetch_commit(repo: Path, branch: str, sha: str) -> None:
    """Fetch `branch` from origin and make sure `sha` can be read here."""
    git(repo, "fetch", "-q", "origin", f"refs/heads/{branch}")
    try:
        git(repo, "cat-file", "-e", f"{sha}^{{commit}}")
    except AwayError:
        raise AwayError(f"{sha[:12]} is not on origin's {branch}") from None


def away_tip(repo: Path, branch: str) -> str:
    """A branch's tip on origin, fetched now (the away branch, or the integration branch)."""
    git(repo, "fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
    return git(repo, "rev-parse", f"refs/remotes/origin/{branch}")


def lacks(repo: Path, tip: str, other: str) -> int:
    """How many commits of `other` the commit `tip` does not have (0: it has them all)."""
    return int(git(repo, "rev-list", "--count", other, "--not", tip))


class Trial:
    """The away branch at `tip` with `sha` merged in (`--no-ff`), or with `squash` as one single-parent
    commit, or with `revert` its single-parent commit `sha` reverted, checked out in a temporary worktree
    (`path`). Remove it with `close()`. `pushed`: `tip` is that squash commit itself, already on origin from
    a run that died before its state write; it is taken as the merge, onto its parent, and nothing new is
    made."""

    def __init__(self, repo: Path, tip: str, sha: str, message: str, conflict: str | None = None,
                 squash: bool = False, pushed: bool = False, revert: bool = False) -> None:
        self.repo, self.tip, self.sha = repo, tip, sha
        self.path = Path(tempfile.mkdtemp(prefix="bosun-away-"))
        try:
            git(repo, "worktree", "add", "-q", "--detach", str(self.path), tip)
            if pushed:
                self.tip, self.merge = git(repo, "rev-parse", f"{tip}^"), tip
                return
            how = (("revert", "--no-commit") if revert else ("merge", "-q", "--squash") if squash
                   else ("merge", "-q", "--no-ff", "--no-edit", "-m", message))
            try:
                git(self.path, *how, sha)
            except AwayError:
                raise Conflict(conflict or f"{sha[:12]} does not merge cleanly onto the away branch at {tip[:12]}; "
                               "merge the away branch into the lane and review again") from None
            if squash or revert:  # the lane's commits passed its hooks; the project's checks are the gate here
                if git(self.path, "write-tree") == git(repo, "rev-parse", f"{tip}^{{tree}}"):
                    raise AwayError(f"{'reverting ' if revert else ''}{sha[:12]} changes nothing on the away "
                                    f"branch at {tip[:12]}; nothing to {'drop' if revert else 'merge'}")
                git(self.path, "commit", "-q", "--no-verify", "-m", message)
            self.merge = git(self.path, "rev-parse", "HEAD")
        except BaseException:
            self.close()
            raise

    def changed_paths(self) -> list[str]:
        """Every path the item changes against the away branch, both sides of a rename."""
        out = git(self.repo, "diff", "--name-only", "--no-renames", "-z", self.tip, self.merge)
        return [p for p in out.split("\0") if p]

    def close(self) -> None:
        subprocess.run(["git", "worktree", "remove", "--force", str(self.path)], cwd=self.repo,
                       capture_output=True, timeout=GIT_TIMEOUT)
        shutil.rmtree(self.path, ignore_errors=True)
        subprocess.run(["git", "worktree", "prune"], cwd=self.repo, capture_output=True, timeout=GIT_TIMEOUT)


def _ran(results: Sequence[Mapping[str, Any]]) -> str:
    return ", ".join(f"`{r['command']}` {r['result']} {r['seconds']:.0f}s" for r in results)


@dataclass(frozen=True)
class CheckRun:
    """What `run_checks` ran: `failed` is None when all passed, else why, as one line; `results` is one
    {command, result, log, seconds} per check that ran (result: pass, fail, timeout or error; seconds:
    how long it ran, to a tenth)."""
    failed: str | None
    results: tuple[dict[str, Any], ...]
    reused: str | None = None  # when the merge took a recorded run (`bosun ratchet checks`): when it ran

    def line(self) -> str:
        """`checks: [reused from <time>; ]`a` pass, `b` pass; log <path>[; profile away_checks]`: each check with
        its result, where the log is, and (for an item merge or a drop) which list gated it."""
        profile = self.results[0].get("profile")
        return (f"checks: {f'reused from {self.reused}; ' if self.reused else ''}{_ran(self.results)}; "
                f"log {self.results[0]['log']}" + (f"; profile {profile}" if profile else ""))


def gate_profile(cfg: Any) -> tuple[str, Sequence[Sequence[str]]]:
    """What gates an item's away merge and a drop: (`away_checks`, its list) when the project names one,
    else (`checks`, `checks`). A sync always runs `checks`."""
    return ("away_checks", cfg.away_checks) if cfg.away_checks else ("checks", cfg.checks)


def run_checks(checks: Sequence[Sequence[str]], cwd: Path, timeout: float, log: Path, profile: str = "") -> CheckRun:
    """Run each check in `cwd`, in order, without a shell; stop at the first that fails. Everything
    they print goes to `log`. `profile` (which list this is) is recorded on each result when given."""
    log.parent.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    started = 0.0

    def done(line: str, result: str, why: str | None = None) -> CheckRun | None:
        results.append({"command": line, "result": result, "log": str(log),
                        "seconds": round(time.monotonic() - started, 1),
                        **({"profile": profile} if profile else {})})
        if not why:
            return None
        return CheckRun(f"check `{line}` {why}; log {log}; checks: {_ran(results)}", tuple(results))

    with open(log, "w") as out:
        for argv in checks:
            line = shlex.join(argv)
            out.write(f"$ {line}\n")
            out.flush()
            started = time.monotonic()
            try:
                p = subprocess.Popen(list(argv), cwd=cwd, stdout=out, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
            except OSError as e:
                out.write(f"{e}\n")
                return done(line, "error", f"could not start ({e.strerror or e})")
            try:
                rc = p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_group(p)
                out.write(f"timed out after {timeout:g}s\n")
                return done(line, "timeout", f"timed out after {timeout:g}s")
            out.write(f"exit {rc} after {time.monotonic() - started:.0f}s\n")
            out.flush()
            if rc != 0:
                return done(line, "fail", f"failed (exit {rc})")
            done(line, "pass")
    return CheckRun(None, tuple(results))


def _kill_group(p: subprocess.Popen) -> None:
    """Stop the check and everything it started (its own session), then reap it."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        try:
            p.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            continue
    p.wait()


def push(repo: Path, merge: str, branch: str, tip: str) -> None:
    """Move origin's away branch from `tip` to `merge`, a compare-and-swap: refused unless origin still has
    exactly `tip` (moved forward, or back by a force push that dropped an item). `merge` descends from
    `tip`, so the lease never forces anything; it only adds the exact-tip check."""
    try:
        git(repo, "push", "-q", f"--force-with-lease=refs/heads/{branch}:{tip}", "origin",
            f"{merge}:refs/heads/{branch}")
    except AwayError as e:
        raise AwayError(f"pushing {branch} failed ({e}); it may have moved, so run the merge again") from None


def away_commits(repo: Path, base: str, branch: str, sha: str) -> str | None:
    """An ordinary lane's head must carry no away commit: ratchet work reaches the integration branch only
    through the owner's summary PR. Gives why not, as one line, or None. Unreadable: refused."""
    heads = git(repo, "ls-remote", "--heads", "origin", "refs/heads/away/*")
    aways = [line.split()[1].removeprefix("refs/heads/") for line in heads.splitlines() if line.strip()]
    if not aways:
        return None
    try:
        git(repo, "fetch", "-q", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}",
            *(f"+refs/heads/{a}:refs/remotes/origin/{a}" for a in aways))
        fetch_commit(repo, branch, sha)
        mine = set(git(repo, "rev-list", sha, "--not", f"refs/remotes/origin/{base}").split())
    except AwayError as e:
        return f"cannot check the head for away commits ({e})"
    for a in aways:
        theirs = set(git(repo, "rev-list", f"refs/remotes/origin/{a}", "--not", f"refs/remotes/origin/{base}").split())
        shared = mine & theirs
        if shared:
            return (f"the head carries {len(shared)} commit(s) of {a}; ratchet work reaches {base} only "
                    "through the owner's summary PR")
    return None


def carried_from(repo: Path, head: str, tip: str, other: str) -> int:
    """How many commits of `other` that `tip` lacks the commit `head` carries (a squash would flatten them)."""
    def lacking(c: str) -> set[str]:
        return set(git(repo, "rev-list", c, "--not", tip).split())
    return len(lacking(head) & lacking(other))


def behind(repo: Path, st: Mapping[str, Any]) -> str | None:
    """Why the away branch is not up with the integration branch on origin, or None. Unreadable: why too."""
    g = st["git"]
    try:
        lacking = lacks(repo, away_tip(repo, g["branch"]), away_tip(repo, g["integration"]))
    except (AwayError, ValueError) as e:
        return f"cannot tell whether {g['branch']} has {g['integration']} ({e})"
    if lacking:
        return (f"{g['branch']} lacks {lacking} commit(s) of {g['integration']}; "
                "run `bosun ratchet sync` first")
    return None


def refresh_summary(store: StateStore, hooks: Sequence[Any], name: str, repo: Path) -> Any:
    """Open or refresh the draft summary PR, recording its number under the lock if it was just opened.
    Run after a state write, never inside it: a death in its `gh` calls then loses nothing recorded."""
    from .cli.ratchet import settled

    def refresh(st: dict[str, Any], at: Any) -> Any:
        new = ratchet_summary._ensure_summary_pr(name, repo, st)
        return (new if new != st else None), new, []
    return settled(store, hooks, name, refresh)


def sync_in(name: str, repo: Path, store: StateStore, hooks: Sequence[Any], st: Mapping[str, Any],
            wrap_up: bool = False) -> str:
    """A trial merge of the integration branch onto the away branch in a clean worktree, the project's
    checks run on it, then a compare-and-swap push, as the away merge does. A conflict or a red check pushes
    nothing and records a block: no new cycle (or, `wrap_up`, no wrap-up) until a sync lands. Gives the line
    to print."""
    from .cli.core import CliError, load
    from .cli.ratchet import settled

    cfg = load(repo)
    why = ratchet.why_no_sync(st, wrap_up)
    if why:
        raise CliError(f"{name}: {why}")
    branch, integration = st["git"]["branch"], st["git"]["integration"]

    def record(main: str, merge: str | None = None, tip: str | None = None,
               checks: Sequence[Mapping[str, str]] = ()) -> Any:
        def change(st: dict[str, Any], at: Any) -> Any:
            if st["git"]["branch"] != branch:
                raise CliError(f"{name}: the away branch is now {st['git']['branch']}, not {branch}; nothing pushed")
            new, data = ratchet.synced(st, at, main, merge, wrap_up, checks)  # refuses if a cycle started meanwhile
            if merge:
                try:
                    push(repo, merge, branch, tip)  # under the lock, as the away merge
                except AwayError as e:
                    raise CliError(f"{name}: {e}") from None
            new = ratchet_summary._ensure_summary_pr(name, repo, new)
            # A sync that finds the branch current and clears nothing only moves `git.met`: no event.
            told = merge or st.get("blocked")
            return new, new, [("ratchet.sync", {"project": name, **data})] if told else []
        return settled(store, hooks, name, change)

    def block(main: str, outcome: str, reason: str) -> str:
        def change(st: dict[str, Any], at: Any) -> Any:
            new, data = ratchet.sync_blocked(st, at, outcome, reason, main)
            return new, new, [("ratchet.sync", {"project": name, **data})]
        settled(store, hooks, name, change)
        held = ("still draining, the summary PR not made ready: run `bosun ratchet drained` again when the tick "
                "says" if wrap_up else "cycles go on, unsynced")
        raise CliError(f"{name}: sync refused, nothing pushed: {reason}; {held}; "
                       "the owner has the notice; never resolve it by dropping either side")

    try:
        tip = away_tip(repo, branch)
        main = away_tip(repo, integration)
        lacking = lacks(repo, tip, main)
    except (AwayError, ValueError) as e:
        raise CliError(f"{name}: {e}") from None
    if not lacking:
        record(main)  # records `git.met` (and clears a block); `synced` with no merge adds no `syncs` entry
        return (f"{name}: {branch} already has {integration} at {main[:7]}; nothing to sync"
                + (" (block cleared)" if st.get("blocked") else ""))
    if not cfg.checks:
        raise CliError(f"{name} names no local checks, and a sync is gated on them: set "
                       'checks = ["<command>", ...] in .bosun/project.toml')
    try:
        trial = Trial(repo, tip, main, f"away: sync {integration}\n\n{integration} at {main}",
                      conflict=f"{integration} at {main[:12]} does not merge cleanly onto {branch} at {tip[:12]}")
    except Conflict as e:
        return block(main, "conflict", str(e))
    except AwayError as e:
        raise CliError(f"{name}: {e}") from None
    try:
        log = store.root / name / "checks" / "sync.log"
        ran = run_checks(cfg.checks, trial.path, cfg.checks_timeout, log, "checks")
        if ran.failed:
            return block(main, "red", ran.failed)
        new = record(main, trial.merge, trial.tip, ran.results)
    finally:
        trial.close()
    return (f"{name}: synced {integration} {main[:7]} ({lacking} commit(s)) into {branch} as {trial.merge[:7]} "
            f"(checks passed; not counted: {ratchet.describe(new)})\n{ran.line()}")


def squashed(repo: Path, target: str, mark: str) -> tuple[int, str] | None:
    """(PR number, sha) of the squash commit on origin's `target` whose message has the line
    `Pull request #<n> <mark>` (`(lane L, head H)`), in its first-parent history; None if none."""
    try:
        out = git(repo, "log", "--first-parent", "-F", f"--grep={mark}", "--format=%x1e%H%n%B",
                  away_tip(repo, target))
    except AwayError:
        return None
    for commit in filter(None, out.split("\x1e")):  # `git` strips the first separator
        sha, *lines = commit.strip().splitlines()
        for line in lines:
            number = line.removeprefix("Pull request #").removesuffix(f" {mark}")
            if line.startswith("Pull request #") and line.endswith(f" {mark}") and number.isdigit():
                return int(number), sha
    return None


def flattens(repo: Path, head: str, tip: str, target: str, integration: str) -> str | None:
    """Why squashing `head` onto the away tip would flatten commits of the integration branch into the item, or None."""
    flattened = carried_from(repo, head, tip, away_tip(repo, integration))
    if flattened:
        return (f"the head carries {flattened} commit(s) of {integration} that {target} lacks; "
                f"merge {target} into the lane, not {integration}, and review again")
    return None


def _tree(trial: Trial) -> str:
    return git(trial.repo, "rev-parse", f"{trial.merge}^{{tree}}")


def reusable(st: Mapping[str, Any] | None, lane: str, trial: Trial, cfg: Any) -> Mapping[str, Any] | None:
    """With `reuse_checks` on, the cycle's recorded check run (`bosun ratchet checks`) when it passed on exactly this item merge's
    tree, onto exactly this away tip, with exactly the list, profile and timeout that gate it now; else None
    (the merge runs the checks)."""
    if not cfg.reuse_checks:  # off by default: docs/ratchet.md says why
        return None
    rec = ((st or {}).get("cycle") or {}).get("checked")
    profile, gating = gate_profile(cfg)
    if not isinstance(rec, Mapping) or rec.get("failed") is not None or not isinstance(rec.get("at"), str):
        return None
    results = rec.get("results")
    if not (isinstance(results, list) and len(results) == len(gating)
            and all(isinstance(r, Mapping) and r.get("result") == "pass" for r in results)):
        return None
    want = {"lane": lane, "tree": _tree(trial), "tip": trial.tip, "profile": profile,
            "checks": [list(a) for a in gating], "timeout": cfg.checks_timeout}
    return rec if all(rec.get(k) == v for k, v in want.items()) else None


def check_item(name: str, repo: Path, store: StateStore, hooks: Sequence[Any], lane: str, head: str) -> tuple[bool, str]:
    """`bosun ratchet checks`: run the checks that gate `lane`'s away merge on its head squashed onto the away
    tip, in a clean worktree, as the merge would, and record the run on the cycle (`checked`) for the reviewer
    to read and the merge to reuse. Gives (passed, the lines to print)."""
    from .cli.core import CliError, load, shown
    from .cli.ratchet import settled

    try:
        rec = store.read_lane(name, lane)
    except (OSError, ValueError):
        rec = None
    if rec is None or rec.workspace is None or not rec.workspace.branch:
        raise CliError(f"{lane}: no such lane with a branch in {name}")
    cfg = load(repo)
    branch, target = rec.workspace.branch, rec.workspace.base

    def gate(st: Mapping[str, Any] | None) -> str | None:
        if st is None:
            return f"the ratchet is off for {name}"
        if st["git"]["branch"] != target:
            return f"the lane was cut from {target}, but the ratchet's away branch is {st['git']['branch']}"
        return ratchet.why_no_merge(st, lane)

    st = shown(store, name)
    why = gate(st) or (None if cfg.checks else f"{name} names no local checks: set checks = [\"<command>\", ...] "
                                                 "in .bosun/project.toml")
    if why:
        raise CliError(f"{lane}: {why}")
    try:
        fetch_commit(repo, branch, head)
        tip = away_tip(repo, target)
        why = flattens(repo, head, tip, target, st["git"]["integration"])
        if why:
            raise CliError(f"{lane}: {why}")
        trial = Trial(repo, tip, head, f"away: {st['cycle']['item']}", squash=True)
    except AwayError as e:
        raise CliError(f"{lane}: {e}") from None
    try:
        profile, gating = gate_profile(cfg)
        ran = run_checks(gating, trial.path, cfg.checks_timeout, store.root / name / "checks" / f"{lane}.review.log",
                         profile)
        record = {"lane": lane, "head": head, "tree": _tree(trial), "tip": trial.tip, "profile": profile,
                  "checks": [list(a) for a in gating], "timeout": cfg.checks_timeout, "failed": ran.failed,
                  "results": list(ran.results)}
    finally:
        trial.close()

    def change(st: dict[str, Any], at: Any) -> Any:
        why = gate(st)  # again, under the lock: the cycle may have moved on meanwhile
        if why:
            raise CliError(f"{lane}: {why}; nothing recorded")
        return {**st, "cycle": {**st["cycle"], "checked": {**record, "at": ratchet.stamp(at)}}}, None, []
    settled(store, hooks, name, change)
    said = (f"{lane}: checks {'failed' if ran.failed else 'passed'} on {head[:7]} squashed onto {target} at "
            f"{tip[:7]}; recorded")
    return not ran.failed, "\n".join([said, *([ran.failed] if ran.failed else []), ran.line()])


CiKey = tuple[str, ...]  # a check, as away_ci matches it: ("check", workflow, name) or ("status", context)


def _ci_key(c: Mapping[str, Any]) -> CiKey:
    if c.get("context") and not c.get("name"):
        return ("status", str(c["context"]))
    return ("check", str(c.get("workflowName") or ""), str(c.get("name") or "check"))


def _ci_shown(key: CiKey) -> str:
    return " / ".join(k for k in key[1:] if k)


def _gh_json(repo: Path, path: str, key: str) -> list[Mapping[str, Any]]:
    """`gh api repos/{owner}/{repo}/<path>`'s list under `key`; [] when gh cannot read it."""
    try:
        p = subprocess.run(["gh", "api", f"repos/{{owner}}/{{repo}}/{path}"], cwd=repo, capture_output=True,
                           text=True, timeout=60)
        data = json.loads(p.stdout) if p.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, ValueError):
        data = {}
    got = data.get(key) if isinstance(data, dict) else None
    return [c for c in got if isinstance(c, dict)] if isinstance(got, list) else []


def baseline_ci(repo: Path, sha: str) -> dict[CiKey, bool]:
    """Every CI check gh reads on commit `sha` (its check runs, each with its Actions workflow's name, and its
    commit statuses), mapped to whether it is red: completed as failure or timed out, or a status failure or
    error. Cancelled, stale, pending and the like are not red, and what gh cannot read is absent, so `delta`
    never passes a red it cannot prove was already there: an Actions check whose workflow gh cannot name too
    (its runs unread, or past the first 100), since it can neither be shown missing nor match by name alone."""
    workflows = {r.get("check_suite_id"): r.get("name") for r in
                 _gh_json(repo, f"actions/runs?head_sha={sha}&per_page=100", "workflow_runs")}
    out: dict[CiKey, bool] = {}
    for c in _gh_json(repo, f"commits/{sha}/check-runs?per_page=100", "check_runs"):
        suite = c.get("check_suite") if isinstance(c.get("check_suite"), dict) else {}
        app = c.get("app") if isinstance(c.get("app"), dict) else {}
        workflow = workflows.get(suite.get("id"))
        if app.get("slug") == "github-actions" and not workflow:
            continue
        key = _ci_key({"name": c.get("name"), "workflowName": workflow})
        out[key] = (str(c.get("status") or "").upper() == "COMPLETED"
                    and str(c.get("conclusion") or "").upper() in ("FAILURE", "TIMED_OUT"))
    for c in _gh_json(repo, f"commits/{sha}/status", "statuses"):
        out[_ci_key({"context": c.get("context")})] = str(c.get("state") or "").upper() in ("FAILURE", "ERROR")
    return out


def ci_refusal(mode: str, rollup: Any, baseline: Callable[[], Mapping[CiKey, bool]]) -> str | None:
    """Why `away_ci = <mode>` refuses an item PR's CI (`rollup`, gh's statusCheckRollup), or None. `baseline()`:
    the away tip's checks, each mapped to whether it is red (`baseline_ci`) (docs/ratchet.md, Checks)."""
    from .cli.lane import check_problems, succeeded

    if mode == "none":
        return None
    if not rollup:
        return (f"away_ci = {mode} needs CI on the item PR, and it has none (docs/ratchet.md, \"CI that costs "
                "less\": branches-ignore away/** turns item CI off)")
    pending, red = [], {}
    for c in rollup:
        for bad in check_problems([c]):
            if bad.endswith(" (pending)"):
                pending.append(bad)
            else:
                red[_ci_key(c)] = bad
    if pending:
        return f"away_ci = {mode}: CI pending: {', '.join(pending)}; merge again once it has finished"
    if not red and not succeeded(rollup):
        return f"away_ci = {mode}: no successful check yet (only skipped or neutral); merge again once CI has run"
    base = baseline()
    seen = {_ci_key(c) for c in rollup}
    missing = [_ci_shown(k) for k in base if k not in seen]
    if missing:
        return (f"away_ci = {mode}: CI on the away tip runs checks the item PR lacks: {', '.join(missing)}; "
                "merge again once they have run")
    if mode == "delta":
        red = {key: bad for key, bad in red.items() if not base.get(key)}
    if not red:
        return None
    said = "CI red on the item and not on the away tip" if mode == "delta" else "CI not green"
    return f"away_ci = {mode}: {said}: {', '.join(red.values())}"


def merge_away(args: argparse.Namespace, project: str, repo: Path, rec: LaneRecord) -> int:
    """A ratchet lane: squash its reviewed head onto the away branch as one commit, gated on the project's
    own checks run on that very commit, record it under the project's ratchet lock and close the item PR
    with a note naming the commit (GitHub does not see it as merged). GitHub CI gates it as the project's
    `away_ci` says (none: shown only)."""
    from . import scan  # here: scan imports this module
    from .cli.core import (EXIT_ERROR, EXIT_OK, CliError, build_ports, lane_config, load, print_json, project_hooks,
                           run_tool, shown)
    from .cli.lane import away_refusal, check_problems, names_to_scan, pr_of_branch, scan_refusal
    from .cli.ratchet import settled

    store = StateStore()
    cfg = load(repo)
    lane, branch, target = args.lane, rec.workspace.branch, rec.workspace.base
    paths: list[str] = []

    def gate(st: Mapping[str, Any] | None) -> str | None:
        if st is None:
            return f"the ratchet is off for {project}; nothing merges into {target}"
        if st["git"]["branch"] != target:
            return f"the lane was cut from {target}, but the ratchet's away branch is {st['git']['branch']}"
        why = ratchet.why_no_merge(st, lane)
        if why:
            return why
        hits = ratchet.deny_hits(paths, st["owner"].get("deny_paths") or ())
        if hits:
            return f"the item changes a denied path: {', '.join(hits[:5])}" + (" ..." if len(hits) > 5 else "")
        return None

    def finish(number: int, merge: str, st: Mapping[str, Any] | None, ran: Any = None, ci: str | None = None) -> int:
        """Close the item PR (a note naming the commit: GitHub does not see it as merged), delete its branch,
        record the lane merged and close it. `ran` None: a rerun found the merge already recorded (`st` None:
        the period's record is gone, and the squash commit is on origin)."""
        notes = []
        comment = f"Squashed onto {target} as {merge} by bosun's away merge; closed, not merged."
        rc, why = run_tool(["gh", "pr", "close", str(number), "--comment", comment], repo)
        if rc:
            notes.append(f"could not close PR #{number} ({why}); close it by hand")
        # A rerun after a death inside the closing may find the branch already gone (2: no such ref).
        gone = ran is None and run_tool(["git", "ls-remote", "--exit-code", "--heads", "origin", branch], repo)[0] == 2
        rc, why = (0, "") if gone else run_tool(["git", "push", "-q", "origin", "--delete", branch], repo)
        if rc:
            notes.append(f"could not delete {branch} on origin ({why})")
        ports = build_ports(project, repo, lane_config(cfg, rec), store)
        record_merged(project, lane, ports, store, pr=number, sha=args.head, merge=merge, target=target)
        result = close_lane(project, lane, "merged", ports, store,
                            reason=args.reason or f"PR #{number} merged into {target}")
        most = st["caps"].get("max_items") if st else None
        items = f"{ratchet.counted(st)}/{most if most is not None else '-'}" if st else None
        if args.json:
            print_json({"lane": lane, "project": project, "pr": number, "sha": args.head, "merge": merge,
                        "target": target, "items": ratchet.counted(st) if st else None, "ci": ci,
                        "checks": list(ran.results) if ran else [],
                        "workspace_removed": result.workspace_removed, "errors": list(result.errors),
                        "note": "; ".join(notes) or None})
        else:
            print(f"merged {lane} PR #{number} {args.head[:7]} into {target} as {merge[:7]} "
                  f"(items {items}; checks passed; {ci})\n{ran.line()}" if ran else
                  f"{lane} PR #{number} {args.head[:7]} is already merged into {target} as {merge[:7]} "
                  f"(items {items}); closed what was left open" if st else
                  f"{lane} PR #{number} {args.head[:7]} is already on {target} as {merge[:7]} (the ratchet is off); "
                  "closed what was left open")
            stop = st and ratchet.why_no_new_cycle(st)
            if stop:
                print(f"{project}: no new cycle ({stop}); wrap up with `bosun ratchet drained`")
        for note in notes:
            print(f"bosun: {note}", file=sys.stderr)
        for err in result.errors:
            print(f"bosun: {lane}: {err}", file=sys.stderr)
        return EXIT_OK if result.ok else EXIT_ERROR

    st = shown(store, project)
    refusal = gate(st)
    if refusal:
        # A run that died after its record (bosun-7qc.70): its merge is counted, or the period's record is gone
        # (wrapped up) while its squash commit is on origin; either way, finish the closing.
        done = squashed(repo, target, f"(lane {lane}, head {args.head})")
        if done and (st is None or done[1] in {m["sha"] for m in st["merges"]}):
            return finish(*done, st)
        raise CliError(f"{lane}: {refusal}")
    item = st["cycle"]["item"]
    if not cfg.checks:
        raise CliError(f"{lane}: {project} names no local checks, and an away merge is gated on them: set "
                       'checks = ["<command>", ...] in .bosun/project.toml')
    number, pr = pr_of_branch(repo, branch)
    refusal = away_refusal(pr, args.head, target)
    if refusal:
        raise CliError(f"{lane}: {refusal}")
    bad = check_problems(pr.get("statusCheckRollup"))
    ci = ("CI not run" if not pr.get("statusCheckRollup")
          else "CI green" if not bad else f"CI not green: {', '.join(bad)}")
    found = None
    try:
        fetch_commit(repo, branch, args.head)
        tip = away_tip(repo, target)
        why = flattens(repo, args.head, tip, target, st["git"]["integration"])
        if why:
            raise CliError(f"{lane}: {why}")
        # The squash commit's message: the item, its PR, then every message of the commits it squashes.
        carried = scan.commit_messages(repo, args.head, tip)
        made = f"Pull request #{number} (lane {lane}, head {args.head})"
        # A run that died after its push left this very squash commit on the away branch: at the tip, take it
        # and make no second; below a later commit, say so.
        found = git(repo, "log", "--first-parent", "-F", f"--grep={made}", "--format=%H", "-1", tip,
                    "--not", st["git"]["start_sha"])
        pushed = found == tip
        # The item PR's CI, as `away_ci` says; a run that died after its push, its squash commit at the tip,
        # passed it before pushing. Below a later commit, the refusal below says the commit is on the branch.
        why = None if pushed else ci_refusal(cfg.away_ci, pr.get("statusCheckRollup"),
                                             lambda: baseline_ci(repo, tip))
        if why and found:
            raise AwayError(why)
        if why:
            raise CliError(f"{lane}: {why}; nothing merged")
        trial = Trial(repo, tip, args.head, "\n\n".join(
            [f"away: {item}", made, *(m for _, m in reversed(carried))]), squash=True, pushed=pushed)
    except AwayError as e:
        if found and not pushed:
            raise CliError(f"{lane}: {e}; its squash commit {found[:12]} is already on {target} but not recorded, "
                           f"below a later commit; take it out of {target} and run the merge again") from None
        raise CliError(f"{lane}: {e}") from None
    try:
        paths = trial.changed_paths()
        nothing = (f"{trial.merge[:12]} is already on {target} but not recorded; run the merge again or take it "
                   f"out of {target}") if pushed else "nothing merged"
        refusal = gate(shown(store, project))
        if refusal:
            raise CliError(f"{lane}: {refusal}")
        # What the item publishes: its added lines, its squash commit's message (its title and the messages it
        # squashes, each on its own) and its PR's body (docs: The ratchet, Away merge).
        names = names_to_scan(project, repo)
        try:
            hits = (scan.text_hits("item title", item, names)
                    + scan.text_hits("PR body", str(pr.get("body") or ""), names)
                    + scan.diff_hits(scan.added_paths(repo, trial.tip, trial.merge),
                                     scan.added_lines(repo, trial.tip, trial.merge), names)
                    + scan.message_hits(carried, names))
        except AwayError as e:
            raise CliError(f"{lane}: cannot scan the item ({e}); {nothing}") from None
        if hits:
            raise CliError(f"{lane}: {scan_refusal(hits, nothing)}")
        done = reusable(shown(store, project), lane, trial, cfg)
        if done:  # bosun ran these very checks on this very tree and tip (`bosun ratchet checks`): not again
            ran = CheckRun(None, tuple({**r, "reused": done["at"]} for r in done["results"]), done["at"])
        else:
            profile, gating = gate_profile(cfg)
            ran = run_checks(gating, trial.path, cfg.checks_timeout, store.root / project / "checks" / f"{lane}.log",
                             profile)
        if ran.failed:
            raise CliError(f"{lane}: {ran.failed}; {nothing} ({ci})")

        def record(st: dict[str, Any], at: Any) -> Any:
            why = gate(st)  # again, under the lock: another coordinator may have taken the last slot
            if why:
                raise CliError(f"{lane}: {why}; {nothing}")
            new, data = ratchet.merged(st, at, lane, trial.merge, number, issue=rec.request.issue,
                                    checks=ran.results, paths=paths)
            try:  # under the lock: the count and the branch move together
                if not pushed:
                    push(repo, trial.merge, target, trial.tip)
                elif lacks(repo, away_tip(repo, target), trial.merge):
                    raise AwayError(f"{trial.merge[:12]} is no longer on {target}; run the merge again")
            except AwayError as e:
                raise CliError(f"{lane}: {e}") from None
            return new, new, [("ratchet.cycle", {"project": project, **data})]

        hooks = project_hooks(project, repo, cfg, store)
        st = settled(store, hooks, project, record)
        try:  # best effort: the merge is recorded; the PR and the lane must still close (bosun-7qc.70)
            st = refresh_summary(store, hooks, project, repo)
        except CliError as e:
            print(f"bosun: could not refresh the summary PR ({e}); the next merge or sync does", file=sys.stderr)
    finally:
        trial.close()
    return finish(number, trial.merge, st, ran, ci)


REVERTS = "This reverts commit {sha}"  # git revert's own line: a revert the owner pushed by hand counts too


def summary_open(repo: Path, pr: Any) -> str | None:
    """Why the wrapped-up summary PR `pr` takes no drop (it is not open, or unreadable), or None."""
    from .cli.core import run_tool

    rc, out = run_tool(["gh", "pr", "view", str(pr), "--json", "state"], repo)
    try:
        state = json.loads(out)["state"] if rc == 0 else None
    except (ValueError, KeyError, TypeError):
        state = None
    if state == "OPEN":
        return None
    return f"the summary PR #{pr} is {state}, not open" if state else f"cannot read the summary PR #{pr} ({out})"


def emit_drop(store: StateStore, hooks: Sequence[Any], name: str, data: Mapping[str, Any]) -> None:
    """Record a drop made after the wrap-up: its `ratchet.cycle` event (`dropped`) is then the period's record."""
    from .cli.core import emit

    emit(store, hooks, "ratchet.cycle", None, project=name, **data)


def drop_item(name: str, repo: Path, store: StateStore, hooks: Sequence[Any], item: str) -> list[str]:
    """`bosun ratchet drop`: revert one item's squash commit on the away branch in a clean worktree, gated on
    the project's checks, pushed as a compare-and-swap, recorded, then the summary refreshed and the item's
    issue reopened. During a period (on or draining) and after `drained` until the summary PR lands. A rerun
    takes a revert already on the branch (`This reverts commit <sha>`) instead of making a second, and finishes
    what a death left. Gives the lines to print."""
    from .cli.core import CliError, load, shown, warn
    from .cli.ratchet import project_tracker, ready_line, settled, wrapped_up
    from .cli.status import queue_held_back

    st = shown(store, name)
    view = st if st is not None else wrapped_up(store, name)
    if view is None:
        raise CliError(f"{name}: no period to drop from: the ratchet is off and no wrap-up is recorded")
    branch = view["git"]["branch"]
    why = st is None and summary_open(repo, view["git"]["pr"])
    if why:
        raise CliError(f"{name}: {why}; nothing changed")
    try:
        index = ratchet.find_merge(view["merges"], item)
    except ratchet.RatchetError as e:
        raise CliError(f"{name}: {e}; nothing changed") from None
    m = view["merges"][index]
    sha = m["sha"]
    label = f"#{m.get('pr')} {m.get('item')!r} ({sha[:7]})"
    after = ratchet_summary.shared_after(view["merges"], index)

    def record(revert: str, tip: str | None, checks: Sequence[Mapping[str, str]]) -> None:
        """Push `revert` onto `tip` (None: it is on origin already) and record the drop, under the lock."""
        def pushed() -> None:
            try:
                if tip:
                    push(repo, revert, branch, tip)
            except AwayError as e:
                raise CliError(f"{name}: {e}") from None

        if st is None:  # wrapped up: the ratchet lock still orders the push, and the event is the record
            def locked(raw: dict[str, Any]) -> Any:
                if raw:
                    raise CliError(f"{name}: a period started meanwhile; nothing pushed")
                pushed()
                return None, None
            store.update_ratchet(name, locked)
            emit_drop(store, hooks, name, ratchet.dropped(view, ratchet.now(), index, revert, checks)[1])
            return

        def change(st: dict[str, Any], at: Any) -> Any:
            if st["git"]["branch"] != branch:
                raise CliError(f"{name}: the away branch is now {st['git']['branch']}, not {branch}; nothing pushed")
            j = ratchet.find_merge(st["merges"], sha)
            if st["merges"][j].get("dropped"):
                return None, None, []  # another run dropped it meanwhile
            pushed()
            new, data = ratchet.dropped(st, at, j, revert, checks)
            return new, None, [("ratchet.cycle", {"project": name, **data})]
        settled(store, hooks, name, change)

    lines = []
    if m.get("dropped"):
        revert = m["dropped"]["revert"]
        lines.append(f"{name}: #{m.get('pr')} is already dropped from {branch} (reverted as {revert[:7]})")
    else:
        try:
            tip = away_tip(repo, branch)
            revert = git(repo, "log", "--first-parent", "-F", f"--grep={REVERTS.format(sha=sha)}", "--format=%H",
                         "-1", tip)
        except AwayError as e:
            raise CliError(f"{name}: {e}") from None
        how = "already on origin; recorded, checks not run again"
        if revert:
            record(revert, None, ())
        else:
            cfg = load(repo)
            if not cfg.checks:
                raise CliError(f"{name} names no local checks, and a drop is gated on them: set "
                               'checks = ["<command>", ...] in .bosun/project.toml')
            try:
                git(repo, "merge-base", "--is-ancestor", sha, tip)
            except AwayError:
                raise CliError(f"{name}: {sha[:12]} is not on {branch} at {tip[:12]}; nothing changed") from None
            shared = (f"later items that share its files: {ratchet_summary._prs(after)}" if after
                     else f"later commits on {branch} (no later item records a shared file)")
            try:
                trial = Trial(repo, tip, sha, f"away: drop {m.get('item')}\n\n{REVERTS.format(sha=sha)}, "
                              f"pull request #{m.get('pr')} (bosun ratchet drop).", revert=True,
                              conflict=f"reverting {label} conflicts with {shared}")
            except AwayError as e:  # a conflict too
                raise CliError(f"{name}: {e}; nothing changed") from None
            try:
                profile, gating = gate_profile(cfg)
                ran = run_checks(gating, trial.path, cfg.checks_timeout, store.root / name / "checks" / "drop.log", profile)
                if ran.failed:
                    raise CliError(f"{name}: {ran.failed}; nothing pushed")
                record(trial.merge, trial.tip, ran.results)
            finally:
                trial.close()
            revert, how = trial.merge, "checks passed"
        now = shown(store, name) if st is not None else wrapped_up(store, name)
        most = now["caps"].get("max_items")
        lines.append(f"{name}: dropped {label} from {branch}: reverted as {revert[:7]} "
                     f"({how}; items {ratchet.counted(now)}/{most if most is not None else '-'})")
    if after:
        warn(f"{name}: later items share its files: {ratchet_summary._prs(after)}; check they still stand")
    if st is not None:
        try:  # best effort, as after an away merge: the drop is recorded
            refresh_summary(store, hooks, name, repo)
        except CliError as e:
            warn(f"could not refresh the summary PR ({e}); the next merge or sync does")
    else:
        try:
            held = queue_held_back(store, name, project_tracker(name, repo, store))
        except Exception as e:  # noqa: BLE001 - the body still shows the drop
            warn(f"{name}: cannot read the queue ({e}); the summary lists no held-back items")
            held = []
        ratchet_summary._update_summary_body(name, repo, wrapped_up(store, name), held=held)
    issue = m.get("issue")
    if issue:
        try:
            tracker = project_tracker(name, repo, store)
            if tracker.get(issue).status == "closed":
                tracker.release(issue)
                tracker.comment(issue, f"Dropped from {branch}: its squash commit {sha[:12]} was reverted as "
                                       f"{revert[:12]} (bosun ratchet drop); open again.")
                lines.append(f"{name}: reopened {issue}")
        except Exception as e:  # noqa: BLE001 - the drop stands; reopen it by hand
            warn(f"{name}: could not reopen {issue} ({e}); reopen it by hand")
    if st is None:
        lines.append(f"{name}: {ready_line(repo, view['git'])}")
    return lines
