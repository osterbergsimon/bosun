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
from typing import Any, Mapping, Sequence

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
    commit, checked out in a temporary worktree (`path`). Remove it with `close()`. `pushed`: `tip` is that
    squash commit itself, already on origin from a run that died before its state write; it is taken as
    the merge, onto its parent, and nothing new is made."""

    def __init__(self, repo: Path, tip: str, sha: str, message: str, conflict: str | None = None,
                 squash: bool = False, pushed: bool = False) -> None:
        self.repo, self.tip, self.sha = repo, tip, sha
        self.path = Path(tempfile.mkdtemp(prefix="bosun-away-"))
        try:
            git(repo, "worktree", "add", "-q", "--detach", str(self.path), tip)
            if pushed:
                self.tip, self.merge = git(repo, "rev-parse", f"{tip}^"), tip
                return
            try:
                git(self.path, "merge", "-q", *(("--squash",) if squash else ("--no-ff", "--no-edit", "-m", message)),
                    sha)
            except AwayError:
                raise Conflict(conflict or f"{sha[:12]} does not merge cleanly onto the away branch at {tip[:12]}; "
                               "merge the away branch into the lane and review again") from None
            if squash:  # the lane's commits passed its hooks; the project's checks are the gate here
                if git(self.path, "write-tree") == git(repo, "rev-parse", f"{tip}^{{tree}}"):
                    raise AwayError(f"{sha[:12]} changes nothing on the away branch at {tip[:12]}; "
                                    "nothing to merge")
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


def _ran(results: Sequence[Mapping[str, str]]) -> str:
    return ", ".join(f"`{r['command']}` {r['result']}" for r in results)


@dataclass(frozen=True)
class CheckRun:
    """What `run_checks` ran: `failed` is None when all passed, else why, as one line; `results` is one
    {command, result, log} per check that ran (result: pass, fail, timeout or error)."""
    failed: str | None
    results: tuple[dict[str, str], ...]

    def line(self) -> str:
        """`checks: `a` pass, `b` pass; log <path>`: each check with its result, and where the log is."""
        return f"checks: {_ran(self.results)}; log {self.results[0]['log']}"


def run_checks(checks: Sequence[Sequence[str]], cwd: Path, timeout: float, log: Path) -> CheckRun:
    """Run each check in `cwd`, in order, without a shell; stop at the first that fails. Everything
    they print goes to `log`."""
    log.parent.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, str]] = []

    def done(line: str, result: str, why: str | None = None) -> CheckRun | None:
        results.append({"command": line, "result": result, "log": str(log)})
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
            return new, new, [("ratchet.sync", {"project": name, **data})]
        return settled(store, hooks, name, change)

    def block(main: str, outcome: str, reason: str) -> str:
        def change(st: dict[str, Any], at: Any) -> Any:
            new, data = ratchet.sync_blocked(st, at, outcome, reason, main)
            return new, new, [("ratchet.sync", {"project": name, **data})]
        settled(store, hooks, name, change)
        held = ("still draining, the summary PR not made ready" if wrap_up
                else "no new cycle until a sync lands")
        raise CliError(f"{name}: sync refused, nothing pushed: {reason}; {held}. "
                       "Tell the owner; never resolve it by dropping either side")

    try:
        tip = away_tip(repo, branch)
        main = away_tip(repo, integration)
        lacking = lacks(repo, tip, main)
    except (AwayError, ValueError) as e:
        raise CliError(f"{name}: {e}") from None
    if not lacking:
        if st.get("blocked"):
            record(main)
        else:
            refresh_summary(store, hooks, name, repo)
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
        ran = run_checks(cfg.checks, trial.path, cfg.checks_timeout, log)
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


def merge_away(args: argparse.Namespace, project: str, repo: Path, rec: LaneRecord) -> int:
    """A ratchet lane: squash its reviewed head onto the away branch as one commit, gated on the project's
    own checks run on that very commit, record it under the project's ratchet lock and close the item PR
    with a note naming the commit (GitHub does not see it as merged). GitHub CI is shown only."""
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
        items = f"{len(st['merges'])}/{most if most is not None else '-'}" if st else None
        if args.json:
            print_json({"lane": lane, "project": project, "pr": number, "sha": args.head, "merge": merge,
                        "target": target, "items": len(st["merges"]) if st else None, "ci": ci,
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
        integration = st["git"]["integration"]
        flattened = carried_from(repo, args.head, tip, away_tip(repo, integration))
        if flattened:
            raise CliError(f"{lane}: the head carries {flattened} commit(s) of {integration} that {target} lacks; "
                           f"merge {target} into the lane, not {integration}, and review again")
        # The squash commit's message: the item, its PR, then every message of the commits it squashes.
        carried = scan.commit_messages(repo, args.head, tip)
        made = f"Pull request #{number} (lane {lane}, head {args.head})"
        # A run that died after its push left this very squash commit on the away branch: at the tip, take it
        # and make no second; below a later commit, say so.
        found = git(repo, "log", "--first-parent", "-F", f"--grep={made}", "--format=%H", "-1", tip,
                    "--not", st["git"]["start_sha"])
        pushed = found == tip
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
        log = store.root / project / "checks" / f"{lane}.log"
        ran = run_checks(cfg.checks, trial.path, cfg.checks_timeout, log)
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
