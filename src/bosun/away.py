"""The git side of the ratchet's merge gate. Standard library only; no GitHub.

An away merge is tried in a clean, detached worktree: the current away branch with the reviewed head
merged in (`--no-ff`, `away: <item>`). The project's own checks run there, each an argv without a
shell, with a timeout. Only that very merge commit is pushed, without force, so the away branch gets
exactly the tree that passed. Rules: docs/architecture.md (The ratchet, The CLI: `bosun lane merge`).
"""

from __future__ import annotations

import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Sequence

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
    """The away branch at `tip` with `sha` merged in, checked out in a temporary worktree (`path`).
    Remove it with `close()`."""

    def __init__(self, repo: Path, tip: str, sha: str, message: str, conflict: str | None = None) -> None:
        self.repo, self.tip, self.sha = repo, tip, sha
        self.path = Path(tempfile.mkdtemp(prefix="bosun-away-"))
        try:
            git(repo, "worktree", "add", "-q", "--detach", str(self.path), tip)
            try:
                git(self.path, "merge", "-q", "--no-ff", "--no-edit", "-m", message, sha)
            except AwayError:
                raise Conflict(conflict or f"{sha[:12]} does not merge cleanly onto the away branch at {tip[:12]}; "
                               "merge the away branch into the lane and review again") from None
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


def run_checks(checks: Sequence[Sequence[str]], cwd: Path, timeout: float, log: Path) -> str | None:
    """Run each check in `cwd`, in order, without a shell; stop at the first that fails. Everything
    they print goes to `log`. Gives None when all pass, else why, as one line."""
    log.parent.mkdir(parents=True, exist_ok=True)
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
                return f"check `{line}` could not start ({e.strerror or e}); log {log}"
            try:
                rc = p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_group(p)
                out.write(f"timed out after {timeout:g}s\n")
                return f"check `{line}` timed out after {timeout:g}s; log {log}"
            out.write(f"exit {rc} after {time.monotonic() - started:.0f}s\n")
            out.flush()
            if rc != 0:
                return f"check `{line}` failed (exit {rc}); log {log}"
    return None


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
