"""bosun's inbox reader for Claude Code: a hook script, standard library only.

The Claude harness places this file in the lane folder (`spec.files`) and wires it with `--settings` hooks:

    drain <Event> <inbox>   PostToolUse and UserPromptSubmit: hand every waiting message to the agent as
                            additionalContext (JSON on stdout), at its next step or at the start of a turn.
    wait <inbox>            Stop, with asyncRewake: while the session is idle, wait for a message, then
                            write it on stderr and exit 2, which wakes the session. One waiter per inbox.

A message is `<inbox>/<name>.md`, written by bosun in place by rename; hidden files are not messages. A
reader claims one by renaming it into `<inbox>/delivered/` and reads it only after that rename succeeded,
so a message is handed over once: by whichever hook renamed it first, never by bosun's take-back too. A
file that is not a bosun message (unreadable, not UTF-8, no bosun header) is skipped and left where it is.

`<inbox>/.busy` is there while a turn runs (a drain or a wake made it; Stop removes it). The waiter claims
nothing while it is there, so a message that arrives mid-turn goes in at the next tool step, as asked,
not after the turn. `<inbox>/.waiter.lock` makes the waiter a singleton: Stop runs at the end of every
turn, and a second waiter exits at once instead of piling up.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import sys
import time
from pathlib import Path

HEADER_PREFIX = "bosun: message from"  # the first line of every bosun message (pipeline.HEADER_PREFIX)
BUDGET = 9000  # characters handed over at once; Claude Code turns more than 10,000 into a file preview
POLL = 0.5  # seconds between looks while waiting
WAIT_LIMIT = 3500.0  # seconds a waiter waits: under its hook timeout (3600), so it is never killed mid-claim
BUSY = ".busy"
LOCK = ".waiter.lock"
SIGNALS = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}


def waiting(inbox: Path) -> list[Path]:
    """The messages in the inbox, oldest first (names sort in sending order)."""
    try:
        names = sorted(os.listdir(inbox))
    except OSError:
        return []
    return [inbox / n for n in names if n.endswith(".md") and not n.startswith(".") and (inbox / n).is_file()]


def _message(path: Path) -> str | None:
    """The text of a bosun message at `path`, or None when it is not one (or cannot be read)."""
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return text if text.startswith(HEADER_PREFIX) else None


def claim(inbox: Path, budget: int = BUDGET) -> list[tuple[Path, str]]:
    """Claim waiting messages, oldest first, up to `budget` characters (always at least one):
    rename each into `delivered/`, then read it there. A file that is not a bosun message is looked at
    in place, skipped and kept; one another reader renamed first is not ours. Returns (delivered path,
    text) pairs."""
    taken: list[tuple[Path, str]] = []
    size = 0
    for path in waiting(inbox):
        peek = _message(path)  # a look only: bosun writes by rename, so the text cannot change
        if peek is None:
            continue
        if taken and size + len(peek) > budget:
            break
        done = inbox / "delivered" / path.name
        try:
            os.rename(path, done)
        except OSError:  # gone (another reader, or bosun took it back) or no delivered/: not ours
            continue
        text = _message(done)
        if text is None:  # claimed but unreadable now: say where it is rather than lose it
            text = f"bosun: a message for you could not be read here; it is at {done}"
        taken.append((done, text))
        size += len(text)
    return taken


def render(taken: list[tuple[Path, str]]) -> str:
    parts = [f"{text.rstrip()}\n(kept at {done})" for done, text in taken]
    return "\n\n---\n\n".join(parts)


def set_busy(inbox: Path, busy: bool) -> None:
    flag = inbox / BUSY
    try:
        if busy:
            flag.touch()
        else:
            flag.unlink(missing_ok=True)
    except OSError:
        pass


def drain(event: str, inbox: Path, out=sys.stdout) -> int:
    """PostToolUse / UserPromptSubmit: a turn is running; hand over what waits."""
    if not inbox.is_dir():
        return 0
    set_busy(inbox, True)
    signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)  # claimed means printed: no stop in between
    taken = claim(inbox)
    if taken:
        out.write(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": render(taken)}}))
        out.flush()
    return 0


def wait(inbox: Path, err=sys.stderr, limit: float = WAIT_LIMIT, poll: float = POLL) -> int:
    """Stop (asyncRewake): the turn ended. Wait while idle; exit 2 with the messages on stderr to wake."""
    if not inbox.is_dir():
        return 0
    set_busy(inbox, False)
    try:
        lock = open(inbox / LOCK, "a")
    except OSError:
        return 0
    with lock:  # the lock goes with the file: on return, or when this process ends
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0  # a waiter is already armed
        return _wait(inbox, err, limit, poll)


def _wait(inbox: Path, err, limit: float, poll: float) -> int:
    parent = os.getppid()
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if not inbox.is_dir() or os.getppid() != parent:  # lane folder gone, or the session ended
            return 0
        if not (inbox / BUSY).exists() and waiting(inbox):
            signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
            taken = claim(inbox)
            if taken:
                set_busy(inbox, True)  # the wake starts a turn
                err.write(render(taken) + "\n")
                err.flush()
                return 2
            signal.pthread_sigmask(signal.SIG_UNBLOCK, SIGNALS)
        time.sleep(poll)
    return 0


def main(argv: list[str]) -> int:
    try:
        sys.stdin.read()  # the hook's JSON input: not needed, but read so Claude Code never blocks on it
    except (OSError, ValueError):
        pass
    if len(argv) == 3 and argv[0] == "drain":
        return drain(argv[1], Path(argv[2]))
    if len(argv) == 2 and argv[0] == "wait":
        return wait(Path(argv[1]))
    print("usage: claude_inbox_hook.py drain <Event> <inbox> | wait <inbox>", file=sys.stderr)
    return 0  # never block or wake the session over a bad call


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
