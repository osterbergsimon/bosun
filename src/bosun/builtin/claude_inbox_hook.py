"""bosun's inbox reader for Claude Code: a hook script, standard library only.

The Claude harness places this file in the lane folder (`spec.files`) and wires it with `--settings` hooks:

    mark <inbox>            PreToolUse: a tool starts, so a turn runs (see `.busy` below). Hands nothing over.
    drain <Event> <inbox>   PostToolUse and UserPromptSubmit: hand every waiting message to the agent as
                            additionalContext (JSON on stdout), at its next step or at the start of a turn.
    wait <inbox>            Stop, with asyncRewake: while the session is idle, wait for a message, then
                            write it on stderr and exit 2, which wakes the session.
    scope <lane> <glob>...  PreToolUse for the file tools in a lane whose write scope is narrower than its
                            workspace (a readonly role's lane folder): see `scope()`.

Each reads the hook's JSON input. Input that carries `agent_id` is another agent's, not the lane agent's: a
subagent's tool call, inside the lane agent's turn, or an agent-team teammate's, which runs outside it (the
lane agent is the team lead; hook input marks a teammate only by `agent_id`, so the two look alike). Such a
hook hands nothing over (its additionalContext would reach that agent, not the lane's), never arms or
replaces the waiter, and never starts a turn: it rewrites `.busy` only while the file is there, never
creating it. So a subagent keeps its caller's turn busy as before (also after a gap that left `.busy`
stale), and a teammate working while the lead is idle (after Stop removed `.busy`) leaves the waiter free
to wake the lead. The trade-off: a lead turn that ends without Stop (Esc, an API error) leaves `.busy`
behind, and teammates still at work keep it fresh, so messages are typed after bosun's send timeout until
they stop. Hook input cannot tell a teammate from a subagent, and a subagent must keep its caller busy.

The lead's Stop ends its turn even while teammates still run (its input lists them in `background_tasks`):
the lead is idle and its prompt empty, so the waiter arms as after any turn and a message wakes the lead.
Holding it until the teammates finish would leave the message to be typed after bosun's send timeout. A
teammate's report reaches the lead as a UserPromptSubmit whose prompt is `<agent-message from=...>`, with
no `agent_id`: that is a lead turn like any other, so it marks the turn busy and hands over what waits.

A message is `<inbox>/<name>.md`, written by bosun in place by rename; hidden files are not messages. A
reader claims one by renaming it into `<inbox>/delivered/` and reads it only after that rename succeeded,
so a message is handed over once: by whichever hook renamed it first, never by bosun's take-back too. One
claimed but not handed over (the output could not be written) is renamed back into the inbox. A file that
is not a bosun message (unreadable, not UTF-8, no bosun header) is skipped and left where it is.

`<inbox>/.busy` says the lane agent's turn runs: its hooks but Stop rewrite it with their event (another
agent's only while it is there, never creating it), Stop removes it. The
waiter claims nothing while it is fresh, so a message that arrives mid-turn goes in at the next step, not
after the turn. A turn that ends without Stop (the owner pressed Esc, an API error) leaves it behind, so it
goes stale: BUSY_STALE seconds after its last write, or TOOL_STALE after a PreToolUse (a tool may run long).

The waiter is a singleton (`<inbox>/.waiter.lock`), and the newest Stop's waiter is the one that waits:
it writes its id to `<inbox>/.waiter`, the waiter holding the lock sees that and leaves, and the new one
takes the lock. So each turn's end re-arms a full wait, and waiters never pile up.
"""

from __future__ import annotations

import fcntl
import fnmatch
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
TAKEOVER = 5.0  # seconds a new waiter waits for the old one to let go of the lock
BUSY_STALE = 90.0  # seconds after a hook's last word that a turn counts as over without Stop
TOOL_STALE = 900.0  # the same after a PreToolUse: a tool call (a test run) can take a while
BUSY = ".busy"
LOCK = ".waiter.lock"
WAITER = ".waiter"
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


def give_back(inbox: Path, taken: list[tuple[Path, str]]) -> None:
    """Put claimed messages back in the inbox under their own names, so their order holds."""
    for done, _ in taken:
        try:
            os.rename(done, inbox / done.name)
        except OSError:
            pass


def render(taken: list[tuple[Path, str]]) -> str:
    parts = [f"{text.rstrip()}\n(kept at {done})" for done, text in taken]
    return "\n\n---\n\n".join(parts)


def hand_over(inbox: Path, write) -> bool:
    """Claim what waits and pass its text to `write`, with no stop signal in between. True when something
    was handed over. A write that fails gives the messages back."""
    old = signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
    try:
        taken = claim(inbox)
        if not taken:
            return False
        try:
            write(render(taken))
        except (OSError, ValueError):  # the session went away: the messages were not seen, so not taken
            give_back(inbox, taken)
            return False
        return True
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def set_busy(inbox: Path, event: str | None) -> None:
    """Note that a turn runs (`event`: the hook that says so), or with None that it ended."""
    flag = inbox / BUSY
    try:
        if event:
            flag.write_text(event)
        else:
            flag.unlink(missing_ok=True)
    except OSError:
        pass


def busy(inbox: Path, now: float | None = None) -> bool:
    """A turn runs: `.busy` is there and not stale."""
    flag = inbox / BUSY
    try:
        age = (time.time() if now is None else now) - flag.stat().st_mtime
        event = flag.read_text()
    except OSError:
        return False
    return age < (TOOL_STALE if event == "PreToolUse" else BUSY_STALE)


def keep_busy(inbox: Path, event: str) -> None:
    """Another agent's hook: rewrite `.busy` only while it is there, never create it. Opened without
    O_CREAT, so a Stop that removes it in between wins."""
    try:
        fd = os.open(inbox / BUSY, os.O_WRONLY | os.O_TRUNC)
    except OSError:
        return
    with os.fdopen(fd, "w") as f:
        f.write(event)


def mark(inbox: Path, agent: bool = False) -> int:
    """PreToolUse: a tool starts. `agent`: the call is a subagent's or a teammate's."""
    if inbox.is_dir():
        (keep_busy if agent else set_busy)(inbox, "PreToolUse")
    return 0


def drain(event: str, inbox: Path, subagent: bool = False, out=sys.stdout) -> int:
    """PostToolUse / UserPromptSubmit: a turn is running; hand over what waits, unless the hook ran for
    another agent's call (`subagent`: a subagent's or a teammate's)."""
    if not inbox.is_dir():
        return 0
    if subagent:
        keep_busy(inbox, event)
        return 0
    set_busy(inbox, event)

    def write(text: str) -> None:
        out.write(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))
        out.flush()

    hand_over(inbox, write)
    return 0


def wait(inbox: Path, err=sys.stderr, limit: float = WAIT_LIMIT, poll: float = POLL, agent: bool = False) -> int:
    """Stop (asyncRewake): the turn ended. Take over from any older waiter, then wait while idle; exit 2
    with the messages on stderr to wake the session. A Stop from another agent (`agent`; Claude Code fires
    none for a teammate) touches nothing: waking it would hand the lane's message to the wrong agent."""
    if agent or not inbox.is_dir():
        return 0
    set_busy(inbox, None)
    me = f"{os.getpid()}-{time.time_ns()}"
    try:
        _atomic(inbox / WAITER, me)  # an older waiter sees this and leaves
        lock = open(inbox / LOCK, "a")
    except OSError:
        return 0
    with lock:  # the lock goes with the file: on return, or when this process ends
        end = time.monotonic() + TAKEOVER
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= end or not _mine(inbox, me):
                    return 0  # the old one would not let go, or a newer Stop came: that one waits
                time.sleep(min(poll, 0.1))
        return _wait(inbox, me, err, limit, poll)


def _atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _mine(inbox: Path, me: str) -> bool:
    try:
        return (inbox / WAITER).read_text() == me
    except OSError:
        return False


def _wait(inbox: Path, me: str, err, limit: float, poll: float) -> int:
    parent = os.getppid()
    deadline = time.monotonic() + limit

    def write(text: str) -> None:
        err.write(text + "\n")
        err.flush()

    while time.monotonic() < deadline:
        if not inbox.is_dir() or os.getppid() != parent or not _mine(inbox, me):
            return 0  # lane folder gone, the session ended, or a newer Stop's waiter takes over
        if not busy(inbox) and waiting(inbox) and hand_over(inbox, write):
            set_busy(inbox, "wake")  # the wake starts a turn
            return 2
        time.sleep(poll)
    return 0


def allowed(path: str, glob: str) -> bool:
    """`path` (absolute, resolved) is `glob` or inside it; a glob with wildcards matches by fnmatch."""
    if any(c in glob for c in "*?["):
        return fnmatch.fnmatchcase(path, glob)
    root = os.path.realpath(glob)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def scope(lane: Path, globs: list[str], raw: str, out=sys.stdout) -> int:
    """PreToolUse for Edit, Write and NotebookEdit: deny a path outside every glob, with a reason, and note
    it in `<lane>/denied.log`. The globs come from argv, set by the harness at launch, never from a file.
    Bad input is allowed (fails open), as is any call by Bash: honest agents only."""
    try:
        data = json.loads(raw)
        tool, inp = data.get("tool_name", ""), data["tool_input"]
        target = inp.get("file_path") or inp.get("notebook_path")
        base = data.get("cwd") or os.getcwd()
        path = os.path.realpath(os.path.join(base, os.path.expanduser(target)))
    except (ValueError, KeyError, TypeError, AttributeError):
        return 0
    if any(allowed(path, os.path.join(base, os.path.expanduser(g))) for g in globs):
        return 0
    try:
        with open(lane / "denied.log", "a") as log:
            log.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {tool} {path}\n")
    except OSError:
        pass
    reason = (f"{path} is outside this lane's write scope ({', '.join(globs)}): this role changes no project "
              "files. Do not route around this denial (not through Bash or another tool); if you need the "
              "change, note it under Notes as `denied: <what> (<why>)`, or stop and ask.")
    out.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))
    return 0


def subagent_call(raw: str) -> bool:
    """The hook input is another agent's, a subagent's or a teammate's: it carries `agent_id`."""
    try:
        data = json.loads(raw)
    except ValueError:
        return False
    return isinstance(data, dict) and bool(data.get("agent_id"))


def main(argv: list[str]) -> int:
    try:
        raw = sys.stdin.read()  # the hook's JSON input; read it all so Claude Code never blocks on it
    except (OSError, ValueError):
        raw = ""
    if len(argv) == 2 and argv[0] == "mark":
        return mark(Path(argv[1]), subagent_call(raw))
    if len(argv) == 3 and argv[0] == "drain":
        return drain(argv[1], Path(argv[2]), subagent_call(raw))
    if len(argv) in (2, 3) and argv[0] == "wait":
        try:
            limit = float(argv[2]) if len(argv) == 3 else WAIT_LIMIT
        except ValueError:
            limit = WAIT_LIMIT
        return wait(Path(argv[1]), limit=limit, poll=POLL, agent=subagent_call(raw))
    if len(argv) >= 2 and argv[0] == "scope":
        return scope(Path(argv[1]), argv[2:], raw)
    print("usage: claude_inbox_hook.py mark <inbox> | drain <Event> <inbox> | wait <inbox> [seconds] "
          "| scope <lane> <glob>...", file=sys.stderr)
    return 0  # never block or wake the session over a bad call


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
