"""Waiting for a project's Orca setup (`orca.yaml`, `scripts.setup`) before a lane's agent starts.

Orca runs the setup in a `Setup` terminal of the new worktree and tells its CLI nothing about the end of
it, so the script reports for itself: its EXIT trap writes the exit status to `bosun-setup-status` in the
worktree's git dir. A script without that line cannot be waited for."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Callable

from bosun.errors import PortError

MARKER = "bosun-lane.json"  # in the git dir of a worktree bosun made
RUNNER = "orca/setup-runner.sh"  # in the git dir: the setup script as Orca runs it
STATUS = "bosun-setup-status"  # in the git dir: written by the project's script
HOLD = "bosun-setup-failed"  # in the git dir: the worktree stays until the owner has looked
REPORT_LINE = f"""trap 'echo $? > "$(git rev-parse --git-dir)/{STATUS}"' EXIT"""
SETUP_TIMEOUT = 600.0
SETUP_POLL = 1.0


def warn(message: str) -> None:
    print(f"bosun: warning: orca setup: {message}", file=sys.stderr)


def git_dir(path: Path) -> Path | None:
    """The git dir a linked worktree's `.git` file names; None for anything else (the main checkout too)."""
    try:
        key, _, where = (path / ".git").read_text(errors="replace").strip().partition(" ")
    except OSError:
        return None
    return path / where if key == "gitdir:" and where else None


def _read(path: Path) -> str | None:
    """The file's text; None when there is no such file."""
    try:
        return path.read_text(errors="replace")
    except FileNotFoundError:
        return None
    except OSError as e:
        raise PortError(f"orca: could not read {path}: {e}") from None


def await_setup(worktree: Path, sleep: Callable[[float], None], clock: Callable[[], float],
                program: str = "orca-ide") -> None:
    """Return once the setup Orca started in `worktree` has succeeded. Nothing to wait for outside a
    worktree bosun made, or where Orca prepared no setup. A failed or unreported setup is a PortError,
    and the worktree is held: the workspace provider then refuses to remove it without force."""
    gitdir = git_dir(worktree)
    if gitdir is None or not (gitdir / MARKER).is_file():
        return
    script = _read(gitdir / RUNNER)
    if script is None:
        return
    if not any(STATUS in line and not line.lstrip().startswith("#") for line in script.splitlines()):
        warn(f"the setup script of {worktree} does not report its end, so the agent starts while it may "
             f"still run; add this as the first line of scripts.setup in orca.yaml: {REPORT_LINE}")
        return
    deadline = clock() + SETUP_TIMEOUT
    while True:
        status = (_read(gitdir / STATUS) or "").strip()  # empty: not written yet
        if status == "0":
            (gitdir / HOLD).unlink(missing_ok=True)
            return
        if status or clock() >= deadline:
            break
        sleep(SETUP_POLL)
    what = (f"failed with status {status[:20]}" if status
            else f"did not report within {SETUP_TIMEOUT:.0f} s")
    try:
        (gitdir / HOLD).write_text(what + "\n")
    except OSError as e:
        warn(f"could not hold {worktree}, so it may be removed: {e}")
    raise PortError(f"orca: the setup script (orca.yaml scripts.setup) in {worktree} {what}; no agent was "
                    f"started. See the Setup tab of that worktree in Orca, then remove it with `{program} "
                    f"worktree rm --worktree path:{worktree} --force` and delete its branch, if it has one")
