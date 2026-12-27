"""The lane pipeline: open a lane (steps 1-8 of docs/architecture.md) and close it again.

Ports arrive already constructed, bundled in `Ports`. A failure at step N unwinds the steps before it in
reverse. Gate DEFER/DENY and port failures come back as an `OpenResult`, never an exception; an
unexpected error (a bug) is raised after the unwind. Hooks never break the pipeline: their failures are
recorded in the result's `errors`.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping

from .config import REMOTE_CONFIG_PATH, SEND_TIMEOUT, ConfigError, accepted_homes
from .errors import PortError
from .fsutil import atomic_write
from .model import (
    AgentStatus, Decision, Event, Issue, LaneHandle, LaneRequest, LaunchSpec, Workspace,
)
from .ports import PERSONA_TEMPLATES, REMOTE, REMOTE_REPORT, Gate, Harness, Hook, Orchestrator, Tracker, Wrapper, WorkspaceProvider
from .state import LaneRecord, StateStore

PersonaLoader = Callable[[str], str]  # role -> persona text

OUTCOMES = ("merged", "abandoned", "kept")  # kept: stop the lane, leave the workspace in place
LANE_DIR = Path(".bosun") / "lanes"  # inside a lane's workspace: brief.md, report.md and inbox/, gitignored
SEND_POLL = 0.25  # seconds between looks at a message file here
SEND_POLL_REMOTE = 2.0  # on another machine (each look is a read there)
REMOTE_STEP = 15.0  # seconds for each command around a send on another machine (the move in, the take-back)
ENDED = ("closed", "failed", "merged")  # phases no restart brings back
RESTART_CLAIM = 600.0  # seconds a `lane restart` holds times.restarting; an older one was left by a crashed restart


@dataclass(frozen=True)
class Ports:
    tracker: Tracker
    workspace: WorkspaceProvider
    harness: Harness | None  # the harness of the lane's tier; None when the tier is "none"
    orchestrator: Orchestrator
    gates: tuple[Gate, ...] = ()
    wrappers: tuple[Wrapper, ...] = ()
    hooks: tuple[Hook, ...] = ()
    model: str = ""  # the tier's "harness:model", for the record of what ran the lane; "" = not given
    # The project's default harness (the standard tier's), so the model label can leave that harness off;
    # "" = not known.
    default_harness: str = ""
    # The registry names of the orchestrator and workspace provider, kept on the lane record so later
    # commands on the lane use the same ones; "" = not given (the machine's).
    orchestrator_name: str = ""
    workspace_name: str = ""
    # The environment the orchestrator drives (the adapter's own name), kept on the lane record the same way.
    environment: str = ""
    # The registry names of `wrappers`, kept on the lane record so its close and restart use the same ones.
    wrapper_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class OpenResult:
    status: str  # "started" | "deferred" | "denied" | "failed"
    request: LaneRequest
    handle: LaneHandle | None = None
    workspace: Workspace | None = None
    reason: str = ""
    retry_after: float | None = None  # seconds, for "deferred"
    step: int | None = None  # pipeline step that stopped the open (3 for a gate, 4..8 for the rest)
    errors: tuple[str, ...] = ()  # hook, state and unwind problems that did not stop anything

    @property
    def ok(self) -> bool:
        return self.status == "started"


@dataclass(frozen=True)
class CloseResult:
    lane_id: str
    outcome: str
    workspace_removed: bool = False
    errors: tuple[str, ...] = ()  # steps that failed; the close carried on past each of them
    closed: bool = True  # the lane's record is `closed`; False for a merged close that stopped at the tracker

    @property
    def ok(self) -> bool:
        return not self.errors


def file_persona_loader(repo_root: Path | str) -> PersonaLoader:
    """Read `<repo_root>/personas/<role>.md` and return its body (frontmatter removed)."""
    root = Path(repo_root)

    def load(role: str) -> str:
        text = (root / "personas" / f"{role}.md").read_text()
        return re.sub(r"\A---\n.*?\n---\n", "", text, count=1, flags=re.DOTALL).strip()

    return load


def undelivered(orchestrator: object, handle: LaneHandle) -> str | None:
    """The orchestrator's optional `undelivered(handle)`: why spawn's first message did not arrive.
    Spawn returns the handle in that case (the terminal exists), so the caller records it first."""
    get = getattr(orchestrator, "undelivered", None)
    try:
        return get(handle) if callable(get) else None
    except Exception:  # noqa: BLE001 - an optional diagnostic must not break the open
        return None


def _held(state: StateStore, project: str, lane_id: str, issue_id: str) -> bool:
    """Whether another open lane of the project holds the issue (any phase but closed or failed)."""
    return any(r.request.issue == issue_id and r.request.lane_id != lane_id and r.phase not in ("closed", "failed")
               for r in state.list_lanes(project))


def _unclaim(ports: Ports, state: StateStore, project: str, lane_id: str, issue_id: str) -> None:
    """Give up one lane's claim. A closed issue is left alone. Otherwise it is released only when no other
    open lane of the project holds it; else just this lane's mark goes, if the tracker has the optional
    `drop_claim`.

    The lanes are read before the issue: a merged close closes the issue before it records its lane
    closed, so a close that sees no other holder then also sees the issue closed if a merge closed it."""
    if not _held(state, project, lane_id, issue_id):
        if ports.tracker.get(issue_id).status != "closed":
            ports.tracker.release(issue_id)
        return
    drop = getattr(ports.tracker, "drop_claim", None)
    if not callable(drop):
        return
    try:
        closed = ports.tracker.get(issue_id).status == "closed"
    except Exception:
        drop(issue_id, lane_id)  # dropping a mark never reopens anything, so a failed read need not stop it
        raise
    if not closed:
        drop(issue_id, lane_id)


def model_label(model: str, default_harness: str | None = None) -> str:
    """The value of a lane's `bosun.model` label: `model` is the "harness:model" that ran it. When its
    harness is the project's default, just the model name (a harness that names a provider, as
    `harness:provider/model`, leaves the provider off), so the common case reads short; a lane on another
    harness keeps the full "harness:model", so it reads apart from the default."""
    harness, sep, rest = model.partition(":")
    if sep and harness and default_harness and harness == default_harness:
        return rest.rsplit("/", 1)[-1]
    return model


def lane_labels(request: LaneRequest, model: str = "") -> dict[str, str]:
    labels = {
        "bosun.project": request.project, "bosun.role": request.role, "bosun.lane": request.lane_id,
        "bosun.issue": request.issue, "bosun.tier": request.tier,
    }
    if model:
        labels["bosun.model"] = model
    if request.parent is not None:
        labels["bosun.parent"] = request.parent.address
    return labels


def _stamp(spec: LaunchSpec, request: LaneRequest, model: str = "") -> LaunchSpec:
    return replace(spec, labels={**spec.labels, **lane_labels(request, model)}, parent=request.parent)


def _task(issue: Issue, request: LaneRequest) -> str:
    text = f"Issue {issue.id}: {issue.title}"
    if request.brief is not None:
        text += f"\n\nYour brief is at {request.brief}. Read it first."
    return text


def _relative_paths(files: Mapping[str, str]) -> list[Path]:
    """Each `spec.files` path; an absolute one or one with `..` is refused (PortError)."""
    paths = []
    for rel in files:
        p = Path(rel)
        if p.is_absolute() or ".." in p.parts or not p.parts:
            raise PortError(f"spec.files path {rel!r} must be relative to the workspace, without '..'")
        paths.append(p)
    return paths


def _place_files(files: Mapping[str, str], root: Path) -> list[Path]:
    """Write each `spec.files` entry under `root`. Absolute paths and `..` are refused (PortError)
    before anything is written. Returns the paths written."""
    targets = [root / p for p in _relative_paths(files)]
    for target, content in zip(targets, files.values()):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    return targets


def placement_problem(spec: LaunchSpec, orchestrator: Orchestrator, home: str) -> str | None:
    """Why the lane `spec` describes cannot be placed, or None. A lane on this machine (`spec.machine`
    None) always can. One on another machine needs the orchestrator's `remote`, `remote_report` when it
    has a starter to report to, and that machine's opt-in: its bosun config must list this machine's
    name (`home`, the machine config's `machine`) in `accept_lanes_from`. When in doubt it refuses."""
    return machine_problem(spec.machine, spec.parent, orchestrator, home)


def machine_problem(target: str | None, parent: LaneHandle | None, orchestrator: Orchestrator,
                    home: str) -> str | None:
    """`placement_problem` for a lane on `target` with starter `parent`."""
    if target is None:
        return None
    caps = orchestrator.capabilities()
    if REMOTE not in caps:
        return f"cannot place the lane on {target}: the orchestrator cannot start lanes on another machine " \
               f"(no {REMOTE} capability)"
    if parent is not None and REMOTE_REPORT not in caps:
        return f"cannot place the lane on {target}: a lane there could not report to its starter on this " \
               f"machine (the orchestrator has no {REMOTE_REPORT} capability)"
    if not home:
        return f"cannot place the lane on {target}: this machine has no name; set machine = \"<name>\" in " \
               f"its bosun config, the name {target} lists in accept_lanes_from"
    read = getattr(orchestrator, "read_file", None)
    if not callable(read):
        return f"cannot place the lane on {target}: the orchestrator cannot read {target}'s bosun config " \
               f"to check that it accepts lanes from {home}"
    source = f"{target}:~/{REMOTE_CONFIG_PATH}"
    try:
        text = read(target, REMOTE_CONFIG_PATH)
        accepted = () if text is None else accepted_homes(text, source)
    except (PortError, ConfigError) as exc:
        return f"cannot place the lane on {target}: its opt-in could not be read ({exc})"
    if home not in accepted:
        return f"cannot place the lane on {target}: it does not accept lanes from {home}; on {target}, add " \
               f"\"{home}\" to accept_lanes_from in ~/{REMOTE_CONFIG_PATH}"
    return None


# A shell script that prints each program in "$@" that is not on PATH, one per line.
MISSING = 'for p; do command -v "$p" >/dev/null 2>&1 || printf "%s\\n" "$p"; done'


def missing_programs(orchestrator: Any, machine: str, programs: list[str]) -> list[str]:
    """The programs of `programs` not on PATH on `machine` (PortError when it cannot be asked)."""
    run = getattr(orchestrator, "run_command", None)
    if not callable(run):
        raise PortError(f"the orchestrator cannot run commands on {machine}")
    res = run(machine, ["sh", "-c", MISSING, "sh", *programs], 60.0)
    if res.returncode != 0:
        said = " ".join((res.stderr or res.stdout).split())[:300] or f"exit {res.returncode}"
        raise PortError(f"could not check the programs on {machine}: {said}")
    return [p for p in res.stdout.split() if p in programs]


def _programs(ports: Ports) -> list[str]:
    """What a lane needs on the PATH of the machine it runs on: bosun, what the workspace provider needs
    there (its optional `requires()`) and the agent program (the harness's optional `requires()`)."""
    found = ["bosun"]
    for impl in (ports.workspace, ports.harness):
        get = getattr(impl, "requires", None)
        if callable(get):
            got = get()
            found += [got] if isinstance(got, str) else list(got)
    return list(dict.fromkeys(str(p) for p in found))


def remote_problem(request: LaneRequest, ports: Ports, home: str) -> str | None:
    """Why the lane cannot be opened on the machine its request names, or None: `machine_problem`, then
    the programs it needs there (`_programs`). Asked before anything is created."""
    target = request.machine
    problem = machine_problem(target, request.parent, ports.orchestrator, home)
    if problem or target is None:
        return problem
    try:
        missing = missing_programs(ports.orchestrator, target, _programs(ports))
    except PortError as exc:
        return f"cannot place the lane on {target}: {exc.reason}"
    if missing:
        return f"cannot place the lane on {target}: not on its PATH there: {', '.join(missing)}"
    return None


def _place_remote_files(orchestrator: Orchestrator, machine: str, files: Mapping[str, str], root: Path) -> list[str]:
    """`_place_files` on another machine, through the orchestrator's optional `write_file`."""
    write = getattr(orchestrator, "write_file", None)
    if not callable(write):
        raise PortError(f"the orchestrator cannot write files on {machine}")
    targets = [str(root / p) for p in _relative_paths(files)]
    for target, content in zip(targets, files.values()):
        write(machine, target, content)
    return targets


def inbox_dir(workspace_path: Path, lane_id: str) -> Path:
    """A lane's (or the coordinator's) inbox: `<workspace>/.bosun/lanes/<lane>/inbox/`."""
    return Path(workspace_path) / LANE_DIR / lane_id / "inbox"


def _messages(folder: Path) -> list[str]:
    """The message files in an inbox folder: `*.md`, hidden files left out. OSError when it cannot be listed."""
    with os.scandir(folder) as entries:
        return [e.name for e in entries if e.name.endswith(".md") and not e.name.startswith(".")]


def inbox_pending(inbox: Path) -> int | None:
    """How many messages wait in `inbox` for the reader to claim them; None when it cannot be listed."""
    try:
        return len(_messages(inbox))
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def seen_marker(inbox: Path, name: str) -> Path:
    """Where a queueing reader marks that its agent saw the claimed message `name`: beside it, hidden."""
    return inbox / "delivered" / f".{name}.seen"


def handed_marker(inbox: Path, name: str) -> Path:
    """Where a queueing reader marks that it queued the claimed message `name` with its program: its mtime is
    the message's place in the queue."""
    return inbox / "delivered" / f".{name}.handed"


def cancelled_marker(inbox: Path, name: str) -> Path:
    """Where a queueing reader marks that the claimed message `name` was taken out of its program's queue
    before the agent got it: no answer is owed."""
    return inbox / "delivered" / f".{name}.cancelled"


def _mtime(path: Path) -> float | None:
    try:
        return os.lstat(path).st_mtime
    except OSError:
        return None


def _claimed(folder: Path) -> list[tuple[float, str]] | None:
    """(ctime, name) of the message files in a `delivered/` folder; None when it cannot be read."""
    claimed = []
    try:
        for name in _messages(folder):
            try:
                claimed.append((os.lstat(folder / name).st_ctime, name))
            except FileNotFoundError:
                pass  # tidied away since the listing
    except OSError:
        return None
    return claimed


def _queue(inbox: Path, claimed: list[tuple[float, str]]) -> tuple[list[str], float | None]:
    """For a reader that queues: the claimed messages its agent has not got yet, in queue order, and when
    the last one it got (or that was cancelled) was settled (None: none was). The queue order is the
    `.handed` marker's mtime, so a message retried after later ones were queued is behind them; one not
    handed over yet is last. Every message behind the last settled one is unseen; one before it whose
    marker was never written is not, as the agent got the queue in order."""
    entries = []
    for ctime, name in claimed:
        settled = [t for t in (_mtime(seen_marker(inbox, name)), _mtime(cancelled_marker(inbox, name)))
                   if t is not None]
        at = min(settled) if settled else None
        handed = _mtime(handed_marker(inbox, name))
        place = handed if handed is not None else (at if at is not None else math.inf)
        entries.append((place, ctime, name, at))
    entries.sort()
    last = max((i for i, e in enumerate(entries) if e[3] is not None), default=-1)
    return [e[2] for e in entries[last + 1:]], (entries[last][3] if last >= 0 else None)


def inbox_unseen(inbox: Path) -> int | None:
    """How many claimed messages a queueing reader's agent has not got yet (`inbox_claimed_at`): while
    there is one, no report is the answer. None when `inbox/delivered/` cannot be read."""
    claimed = _claimed(inbox / "delivered")
    if claimed is None:
        try:
            (inbox / "delivered").lstat()
        except FileNotFoundError:
            return 0
        return None
    return len(_queue(inbox, claimed)[0])


def inbox_claimed_at(inbox: Path, queued: bool = False) -> float | None:
    """When a reader last claimed a message: the newest ctime of the message files in `inbox/delivered/`,
    which the claiming rename sets (their mtime stays the time of writing). Not the folder's mtime: a reader
    may keep its own hidden files there. None: nothing claimed yet, or it cannot be read.

    For a reader that queues (`queued`), claimed is not seen: it is when the agent got the last message
    in its queue (`_queue`), from the mtime of that message's seen or cancelled marker, and math.inf while
    any claimed message is unseen, so no report answers a message before its agent got it."""
    claimed = _claimed(inbox / "delivered")
    if not claimed:
        return None
    at = max(claimed)[0]
    if not queued:
        return at
    unseen, settled = _queue(inbox, claimed)
    if unseen or settled is None:
        return math.inf
    return max(at, settled)


def delivery_of(harness: object, request: LaneRequest, workspace: Workspace) -> str:
    """"inbox" when the harness's optional `inbox(request, workspace)` says its program reads the lane's
    inbox, else "terminal". A harness that raises there counts as one without it."""
    get = getattr(harness, "inbox", None)
    try:
        return "inbox" if callable(get) and get(request, workspace) is True else "terminal"
    except Exception:  # noqa: BLE001 - an optional capability must not break the open
        return "terminal"


def queues_inbox(harness: object) -> bool:
    """The harness's optional `inbox_queues = True`: its reader claims a message at once but its agent gets
    it only when a turn starts, and the reader then writes the message's seen marker (`seen_marker`)."""
    return getattr(harness, "inbox_queues", False) is True


def make_inbox(orchestrator: object, workspace_path: Path, lane_id: str, machine: str | None) -> None:
    """Make the inbox and its `delivered/` folder, here or (through `run_command`) on `machine`."""
    folder = inbox_dir(workspace_path, lane_id) / "delivered"
    if machine is None:
        folder.mkdir(parents=True, exist_ok=True)
        return
    run = getattr(orchestrator, "run_command", None)
    if not callable(run):
        raise PortError(f"the orchestrator cannot make folders on {machine}")
    res = run(machine, ["mkdir", "-p", str(folder)], 60.0)
    if res.returncode != 0:
        raise PortError(f"mkdir {folder} on {machine}: exit {res.returncode}")


def message_header(sender: str, target: str) -> str:
    """The fixed first line of an inbox message, e.g. `bosun: message from coordinator orchard-coord to
    lane abc-1`, so the agent knows the text comes from bosun and who sent it."""
    return f"bosun: message from {sender} to {target}"


@dataclass(frozen=True)
class SendResult:
    """How `send_message` reached the lane. route: "terminal" (a terminal lane: typed, as always),
    "inbox" (the lane's reader took the file in time), "typed" (an inbox lane that did not take it in
    time, or whose inbox could not be written: typed instead) or "pending" (the file could be neither
    confirmed taken nor taken back, so it was left in the inbox and not typed)."""

    route: str
    path: str | None = None  # the message file, for an inbox lane whose file was written
    reason: str = ""  # why a message to an inbox lane was typed or left pending
    # Epoch seconds the lane cannot have had the message before, so a report written in answer is always
    # newer. "inbox": when it was written, or when a look last still found it. "typed": just before typing.
    delivered: float | None = None


def send_message(
    orchestrator: Orchestrator,
    handle: LaneHandle,
    text: str,
    *,
    delivery: str,
    inbox: Path | None,
    machine: str | None = None,
    header: str,
    timeout: float = SEND_TIMEOUT,
    notify: Callable[[str], None] = lambda line: None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    before_typing: Callable[[], None] = lambda: None,
) -> SendResult:
    """Send `text` to a lane. A `terminal` lane (or one without an inbox folder) gets it typed through
    `Orchestrator.send`, as always. An `inbox` lane gets one file in `inbox`, opening with `header`
    (`machine` set: on that machine, where the lane's workspace is, through the orchestrator's
    `write_file`, `run_command` and `read_file`). bosun waits up to `timeout` seconds for the lane's
    reader to take it (the file leaves the inbox). A remote move-in that fails is judged by the temp file:
    gone, the move ran; there, it is set aside (`.<name>.dead`) before it is typed. If it is not taken, bosun takes the file back (unlink or `rm`, which fails when the reader took it first, so
    the message is never given twice) and types `text` instead. `notify` gets a line before the wait.
    `timeout` bounds the wait for the reader, not the commands on another machine around it (each at most
    REMOTE_STEP, or the adapter's own read timeout). Lines of `text` that could pass for a header are
    quoted. `before_typing` is called when an
    inbox lane's message is about to be typed, while the lane cannot have it yet. PortError only from `Orchestrator.send`; ValueError for a timeout that is not finite."""
    if delivery != "inbox" or inbox is None:
        orchestrator.send(handle, text)
        return SendResult("terminal")
    if not math.isfinite(timeout):
        raise ValueError(f"send timeout must be a finite number of seconds, not {timeout!r}")
    body = f"{header}\n\n{_quoted(text.rstrip())}\n"
    name = f"{time.time_ns()}-{os.getpid()}.md"  # sorts in sending order; unique per sender
    path = inbox / name
    where = f"{machine}:{path}" if machine else str(path)
    there = time.time()  # the last moment the message is known not to have been claimed

    def typed(written: str | None, reason: str) -> SendResult:
        before_typing()
        at = time.time()  # before: a quick answer must still be newer
        orchestrator.send(handle, text)
        return SendResult("typed", written, reason, delivered=at)

    if machine is None:
        try:
            atomic_write(path, body)  # a hidden temp file in the same folder, then rename
        except OSError as exc:
            return typed(None, f"its inbox could not be written ({exc})")
    else:
        write = getattr(orchestrator, "write_file", None)
        run = getattr(orchestrator, "run_command", None)
        tmp = inbox / f".{name}.tmp"
        try:
            if not (callable(write) and callable(run) and callable(getattr(orchestrator, "read_file", None))):
                raise PortError(f"the orchestrator cannot write, move and read files on {machine}")
            write(machine, str(tmp), body)
        except PortError as exc:  # nothing reached the inbox
            return typed(None, f"its inbox could not be written ({exc.reason})")
        try:
            res = run(machine, ["mv", "-f", str(tmp), str(path)], REMOTE_STEP)
            failed = None if res.returncode == 0 else f"mv: exit {res.returncode}"
        except PortError as exc:
            failed = exc.reason  # the mv may have run: only a look says whether the message is there
        if failed:
            # Decide by the temp file, not the inbox path: the reader may already have claimed a file that
            # the mv put there. Temp file gone: the mv ran, so wait as for any written message.
            unread = (f"the move into the inbox failed ({failed}) and the inbox could not be read: "
                      f"the message may be in it; not typed")
            staged = _look(orchestrator, machine, tmp)
            if staged is None:
                return SendResult("pending", where, unread)
            if staged:
                # The mv did not run (yet). Set the temp file aside under a name a late mv cannot pick up,
                # and type only once that is known to have happened.
                dead = inbox / f".{name}.dead"
                try:
                    run(machine, ["mv", "-f", str(tmp), str(dead)], REMOTE_STEP)
                except PortError:
                    pass  # it may have run: the looks below say
                aside, staged = _look(orchestrator, machine, dead), _look(orchestrator, machine, tmp)
                if aside is None or staged is None:
                    return SendResult("pending", where, unread)
                if aside:
                    _remove(orchestrator, machine, dead)
                    return typed(None, f"its inbox could not be written ({failed})")
                if staged:
                    return SendResult("pending", where, f"the move into the inbox failed ({failed}) and the "
                                                        f"message could not be set aside: it may still reach "
                                                        f"the inbox; not typed")
                # The late mv took it after all: wait for the reader as for any written message.

    notify(f"bosun: wrote {where}; waiting up to {timeout:g}s for {handle.lane_id} to take it")
    deadline = clock() + max(timeout, 0.0)
    poll = SEND_POLL if machine is None else SEND_POLL_REMOTE
    while True:
        looked = time.time()
        found = _look(orchestrator, machine, path)
        if found is False:
            return SendResult("inbox", where, delivered=there)
        if found:
            there = looked
        left = deadline - clock()
        if left <= 0:
            break
        sleep(min(poll, left))
    # Not taken in time: take it back, then type it. Whoever moves the file first owns the message.
    late = f"it was not taken from the inbox within {timeout:g}s"
    if machine is None:
        try:
            path.unlink()
        except FileNotFoundError:
            return SendResult("inbox", where, delivered=there)  # the reader took it as the time ran out
        except OSError as exc:
            return SendResult("pending", where, f"could not take it back ({exc}); it stays in the inbox")
        return typed(where, late)
    # There: rename it to a hidden name (readers ignore those), so a call that fails after it ran can be
    # told apart from one that never ran by looking at both names.
    back = inbox / f".{name}.back"
    try:
        res = orchestrator.run_command(machine, ["mv", str(path), str(back)], REMOTE_STEP)  # type: ignore[attr-defined]
        moved = res.returncode == 0
    except PortError:
        moved = False
    if not moved:
        here, gone_back = _look(orchestrator, machine, path), _look(orchestrator, machine, back)
        if here is None or gone_back is None:
            return SendResult("pending", where, "could not take it back, and could not read the inbox to see "
                                                "where it is: not typed; its state is unknown")
        if here:
            return SendResult("pending", where, "could not take it back; it stays in the inbox, not typed")
        if not gone_back:
            return SendResult("inbox", where, delivered=there)  # the reader took it first
    _remove(orchestrator, machine, back)
    return typed(where, late)


HEADER_PREFIX = "bosun: message from"


def _quoted(text: str) -> str:
    """The text with each line that could pass for a header quoted (`> `): only the first line of a
    message is bosun's."""
    return "\n".join(f"> {line}" if _unquoted(line).startswith(HEADER_PREFIX) else line
                     for line in text.split("\n"))


def _unquoted(line: str) -> str:
    """The line without any leading whitespace and `>` marks, in any mix."""
    while True:
        bare = line.lstrip().lstrip(">")
        if bare == line:
            return line
        line = bare


def _look(orchestrator: object, machine: str | None, path: Path) -> bool | None:
    """Whether the file is there: True, False, or None when it could not be looked at (another machine)."""
    if machine is None:
        return os.path.lexists(path)
    try:
        return orchestrator.read_file(machine, str(path)) is not None  # type: ignore[attr-defined]
    except PortError:
        return None


def _remove(orchestrator: object, machine: str, path: Path) -> None:
    """Best effort: a leftover hidden file is not a message."""
    try:
        orchestrator.run_command(machine, ["rm", "-f", str(path)], REMOTE_STEP)  # type: ignore[attr-defined]
    except PortError:
        pass


class _Run:
    """Event emission and error collection shared by open and close."""

    def __init__(self, ports: Ports, state: StateStore, project: str):
        self.ports, self.state, self.project, self.errors = ports, state, project, []
        self.step = 1  # the pipeline step under way, for a result that stops there

    def note(self, what: str, exc: Exception) -> None:
        self.errors.append(f"{what}: {exc}")

    def emit(self, kind: str, lane_id: str, **data: object) -> None:
        event = Event(kind, lane_id, time.time(), {"project": self.project, **data})
        try:
            self.state.append_event(event)
        except Exception as exc:  # noqa: BLE001 - the log must not break the pipeline
            self.note(f"event log {kind}", exc)
        for hook in self.ports.hooks:
            try:
                hook.on_event(event)
            except Exception as exc:  # noqa: BLE001 - hooks must never break the pipeline
                self.note(f"hook {type(hook).__name__} on {kind}", exc)


def _unwind(run: _Run, undo: list[tuple[str, Callable[[], None]]]) -> None:
    for what, fn in reversed(undo):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - keep unwinding past a failed undo
            run.note(f"unwind {what}", exc)


def _note_undelivered(run: _Run, lane_id: str, handle: LaneHandle) -> None:
    problem = undelivered(run.ports.orchestrator, handle)
    if problem:
        run.errors.append(f"first message not delivered to {lane_id} ({problem}); the agent may "
                          f"be waiting at a prompt: answer it, then resend with `bosun lane send`")


def _ran(request: LaneRequest, persona: str, ports: Ports) -> dict[str, str]:
    """What `lane.started` records of what ran the lane (the ledger reads it)."""
    ran = {"role": request.role, "tier": request.tier, "persona_sha": hashlib.sha1(persona.encode()).hexdigest()}
    if ports.model:
        ran["model"] = ports.model
    return ran


def _launch(run: _Run, request: LaneRequest, persona: str, task: str, ws: Workspace, model: str, home: str,
            undo: list[tuple[str, Callable[[], None]]]) -> tuple[LaneHandle | None, str, str | None]:
    """Steps 5-7: the agent's command for `ws`, its wrappers and its terminal. Gives (handle, delivery, None),
    or (None, delivery, why) when the placement is refused before anything reaches the orchestrator. What it
    makes is pushed on `undo`; PortError from a port, as for a harness of None."""
    ports = run.ports
    run.step = 5
    if ports.harness is None:
        raise PortError(f'tier {request.tier!r} is "none": no lane runs on it')
    # With persona templates the persona lives in the template, so the harness gets none.
    templated = PERSONA_TEMPLATES in ports.orchestrator.capabilities()
    spec = ports.harness.launch(request, "" if templated else persona, task, ws)
    if ws.machine is not None and spec.machine is None:  # a harness that leaves it out: where its workspace is
        spec = replace(spec, machine=ws.machine)
    delivery = delivery_of(ports.harness, request, ws)

    run.step = 6
    spec = _stamp(spec, request, model)
    for wrapper in ports.wrappers:
        undo.append((f"wrapper {type(wrapper).__name__}", lambda w=wrapper: w.teardown(request.lane_id)))
        wrapper.prepare(request, ws)
        spec = wrapper.wrap(spec, request, ws)
    spec = _stamp(spec, request, model)

    run.step = 7
    # Before anything reaches the orchestrator: a placement it cannot do, or that the target machine
    # did not opt in to, is refused (the caller undoes what steps 4-6 made).
    if ws.machine is not None and spec.machine != ws.machine:
        raise PortError(f"the lane must run where its workspace is ({ws.machine}), not on "
                        f"{spec.machine or 'this machine'}")
    problem = None if spec.machine == request.machine else placement_problem(spec, ports.orchestrator, home)
    if problem:
        return None, delivery, problem
    if templated:  # after the wrappers, so the template's command is the final argv
        name = ports.orchestrator.install_persona(request.role, request.tier, persona, spec.argv)
        if not name:
            raise PortError("orchestrator has persona_templates but install_persona returned no name")
        spec = replace(spec, template=name)
    if spec.files:
        if ws.mode == "none":
            raise PortError("spec.files cannot be placed in the main checkout (a lane without a worktree)")
        if ws.machine is not None:
            remote = _place_remote_files(ports.orchestrator, ws.machine, spec.files, ws.path)
            undo.append(("files", lambda: ports.orchestrator.run_command(ws.machine, ["rm", "-f", *remote])))
        else:
            placed = _place_files(spec.files, ws.path)
            undo.append(("files", lambda: [f.unlink(missing_ok=True) for f in placed]))
    if delivery == "inbox":  # before the program starts, so its reader finds the folder
        try:
            make_inbox(ports.orchestrator, ws.path, request.lane_id, ws.machine)
        except (OSError, PortError) as exc:
            delivery = "terminal"  # a message is typed, as for a harness without an inbox
            run.note("inbox", exc)
    handle = ports.orchestrator.spawn(spec)
    undo.append(("spawn", lambda: ports.orchestrator.stop(handle)))
    return handle, delivery, None


def open_lane(
    request: LaneRequest,
    ports: Ports,
    state: StateStore,
    persona_loader: PersonaLoader,
    home: str = "",
) -> OpenResult:
    """`home` is this machine's name (the machine config's `machine`), which a lane placed on another
    machine must be accepted from (`placement_problem`)."""
    run = _Run(ports, state, request.project)
    undo: list[tuple[str, Callable[[], None]]] = []  # pushed in step order, run in reverse

    def failed(reason: str) -> OpenResult:
        _unwind(run, undo)
        return OpenResult("failed", request, reason=reason, step=run.step,
                          errors=tuple(run.errors))

    try:
        issue = ports.tracker.get(request.issue)  # 1
        run.step = 2
        run.emit("lane.requested", request.lane_id, issue=request.issue, role=request.role, tier=request.tier)
        run.step = 3
        for gate in ports.gates:
            verdict = gate.check(request)
            if verdict.decision is Decision.ALLOW:
                continue
            kind = "lane.deferred" if verdict.decision is Decision.DEFER else "lane.denied"
            run.emit(kind, request.lane_id, reason=verdict.reason, retry_after=verdict.retry_after,
                     gate=type(gate).__name__)
            return OpenResult("deferred" if verdict.decision is Decision.DEFER else "denied", request,
                              reason=verdict.reason, retry_after=verdict.retry_after, step=3,
                              errors=tuple(run.errors))

        run.step = 4
        if ports.harness is None:
            raise PortError(f'tier {request.tier!r} is "none": no lane runs on it')
        persona = persona_loader(request.role)
        resolved_model = ports.model or request.model
        model = model_label(ports.model, ports.default_harness)
        # A lane asked for on another machine: that machine's opt-in, the orchestrator's reach and the
        # programs the lane needs there are checked before anything is created on it.
        problem = remote_problem(request, ports, home)
        if problem:
            run.emit("lane.denied", request.lane_id, reason=problem, step=4)
            return OpenResult("denied", request, reason=problem, step=4, errors=tuple(run.errors))
        # The workspace provider gets the request with the model that will run the lane: a provider that
        # writes the lane on first sight (a sidebar comment) needs it before the record exists.
        ws = ports.workspace.create(replace(request, model=resolved_model))
        if ws.created:
            undo.append(("workspace", lambda: ports.workspace.remove(ws, force=False)))
        if ws.mode != request.workspace:  # a provider that ignores the mode must not pass as one that has it
            raise PortError(f"workspace provider {type(ports.workspace).__name__} gave a {ws.mode} workspace; "
                            f"role {request.role} needs {request.workspace}")
        if request.base is not None and ws.base != request.base:  # nor one that ignores the base
            raise PortError(f"workspace provider {type(ports.workspace).__name__} cut the lane from {ws.base}; "
                            f"it was asked for on {request.base}")
        if request.machine is not None and ws.machine != request.machine:  # nor one that ignores the machine
            raise PortError(f"workspace provider {type(ports.workspace).__name__} gave a workspace on "
                            f"{ws.machine or 'this machine'}; the lane was asked for on "
                            f"{request.machine or 'this machine'}")

        handle, delivery, problem = _launch(run, request, persona, _task(issue, request), ws, model, home, undo)
        if problem:
            _unwind(run, undo)
            run.emit("lane.denied", request.lane_id, reason=problem, step=7)
            return OpenResult("denied", request, reason=problem, step=7, errors=tuple(run.errors))

        run.step = 8
        # The record first: a close of another lane on this issue sees this lane as open from the moment
        # the claim exists, so it cannot release the claim out from under it.
        # A claim that fails is given up too when other lanes held the issue: they may have closed meanwhile,
        # each leaving the claim to this lane, which is then the last to let it go. Otherwise a failed claim
        # leaves the issue alone, since it may be someone else's.
        others = _held(state, request.project, request.lane_id, request.issue)
        claimed = False
        now = time.time()
        # The record carries the "harness:model" that ran the lane (the tier's mapping or the owner's
        # --model override), so later commands and the sidebar show what ran it.
        state.write_lane(LaneRecord(replace(request, model=resolved_model or None), ws, handle, "started",
                                    {"requested": now, "started": now},
                                    delivery=delivery,
                                    seen_marker=delivery == "inbox" and queues_inbox(ports.harness),
                                    orchestrator=ports.orchestrator_name,
                                    workspace_provider=ports.workspace_name,
                                    environment=ports.environment, wrappers=ports.wrapper_names))
        undo.append(("lane record", lambda: state.update_phase(request.project, request.lane_id, "failed")))
        undo.append(("claim", lambda: (claimed or others)
                     and _unclaim(ports, state, request.project, request.lane_id, request.issue)))
        ports.tracker.claim(request.issue, request.lane_id)
        claimed = True
        _note_undelivered(run, request.lane_id, handle)
    except PortError as exc:
        return failed(exc.reason)
    except Exception:
        _unwind(run, undo)
        raise

    run.emit("lane.started", request.lane_id, issue=request.issue, address=handle.address,
             **_ran(request, persona, ports))
    return OpenResult("started", request, handle=handle, workspace=ws, step=8, errors=tuple(run.errors))


def record_merged(project: str, lane_id: str, ports: Ports, state: StateStore, **data: object) -> None:
    """Record that the lane's PR was merged: phase `merged` and a lane.merged event (before the close)."""
    run = _Run(ports, state, project)
    try:
        state.update_phase(project, lane_id, "merged")
    except Exception as exc:  # noqa: BLE001
        run.note("state", exc)
    run.emit("lane.merged", lane_id, **data)


def close_lane(
    project: str,
    lane_id: str,
    outcome: str,
    ports: Ports,
    state: StateStore,
    reason: str = "",
    force: bool = False,
) -> CloseResult:
    """Stop the lane, tear down its wrappers (reverse), remove its workspace (merged or abandoned only;
    never a lane without a worktree, whose workspace is the main checkout),
    close (merged) or give up the claim (otherwise; see `_unclaim`), record the phase and emit lane.closed.
    Each step is attempted even if an earlier one failed; failures come back in `errors`. The exception: a
    merged close whose tracker close fails leaves the lane `merged` and emits nothing, so it can be rerun.
    Raises FileNotFoundError for an unknown lane."""
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome {outcome!r}; one of {', '.join(OUTCOMES)}")
    record = state.read_lane(project, lane_id)
    request, run = record.request, _Run(ports, state, project)
    removed = False
    # A review checkout holds no branch: its lane never closes the issue, whatever the outcome (bosun-0pq).
    closes_issue = outcome == "merged" and request.workspace != "commit"

    def attempt(what: str, fn: Callable[[], None]) -> bool:
        try:
            fn()
            return True
        except Exception as exc:  # noqa: BLE001
            run.note(what, exc)
            return False

    if record.handle is not None:
        h = record.handle
        attempt("stop", lambda: ports.orchestrator.stop(h))
    for wrapper in reversed(ports.wrappers):
        attempt(f"teardown {type(wrapper).__name__}", lambda w=wrapper: w.teardown(lane_id))
    if record.workspace is not None and record.workspace.mode != "none" and outcome in ("merged", "abandoned"):
        ws = record.workspace
        # A merged lane was merged into its base (squashed or with a merge commit, as the project's `merge`
        # says), or squashed onto an away branch, after the merge gate checked it; git here may not see its
        # branch as merged (a squash never shows), so removing it must not wait for that.
        removed = attempt("workspace remove",
                          lambda: ports.workspace.remove(ws, force=force or outcome == "merged"))
    if closes_issue:
        # Close the issue first: until it is closed, the lane's own phase (`merged`) is what keeps another
        # lane's close from releasing it. If the tracker close fails the lane stays `merged`, still holding
        # the issue, so the close can be rerun.
        if not attempt("tracker close", lambda: ports.tracker.close(request.issue, reason or "merged")):
            attempt("state", lambda: state.update_phase(project, lane_id, "merged"))
            return CloseResult(lane_id, outcome, removed, tuple(run.errors), closed=False)
        recorded = attempt("state", lambda: state.update_phase(project, lane_id, "closed", outcome=outcome))
    else:
        # Here the phase goes first: `_unclaim` reads it to see who else holds the issue, so of two lanes
        # closing together the later one sees the earlier as closed and releases the issue. A close
        # interrupted before the unclaim finishes puts the lane back as it was, so it can be closed again.
        recorded = attempt("state", lambda: state.update_phase(project, lane_id, "closed", outcome=outcome))
        if recorded:
            try:
                attempt("tracker unclaim", lambda: _unclaim(ports, state, project, lane_id, request.issue))
            except BaseException:
                attempt("state", lambda: state.update_lane(  # only what the close changed: not a send's or a wait's times
                    project, lane_id, lambda cur: replace(cur, phase=record.phase, outcome=record.outcome)))
                raise
        else:
            attempt("tracker unclaim", lambda: _unclaim(ports, state, project, lane_id, request.issue))
    run.emit("lane.closed", lane_id, issue=request.issue, outcome=outcome, workspace_removed=removed)
    return CloseResult(lane_id, outcome, removed, tuple(run.errors), closed=recorded)


def restart_lane(
    project: str,
    lane_id: str,
    ports: Ports,
    state: StateStore,
    persona_loader: PersonaLoader,
    home: str = "",
    parent: LaneHandle | None = None,
) -> OpenResult:
    """Start a fresh agent for a lane whose agent exited (a reboot, a crash): steps 5-7 again on the lane's
    own workspace, branch and brief, its task asking it to continue from its branch and its last report. The
    claim and the workspace are the ones it had. `parent`: the starter its reports go to now; None keeps
    the recorded one. Refused ("denied") for a lane closed, failed or merged, and while the orchestrator
    lists its agent as anything but exited or cannot be asked; a lane it no longer lists has exited. A
    failed start undoes what it made and leaves the record as it was. A restart first claims the lane in its
    record (times.restarting, under the record's lock), so an overlapping one is refused before it starts an
    agent; one that finds its claim taken over (it outlived RESTART_CLAIM) stops its own agent and fails. The
    old terminal, when listed as exited, is stopped once the record names the new one. FileNotFoundError for
    an unknown lane."""
    record = state.read_lane(project, lane_id)
    request = record.request if parent is None else replace(record.request, parent=parent)
    ws, run = record.workspace, _Run(ports, state, project)

    def refused(reason: str) -> OpenResult:
        return OpenResult("denied", request, reason=reason, step=run.step, errors=tuple(run.errors))

    if record.phase in ENDED or ws is None:
        return refused(f"lane {lane_id} is {record.phase}" + ("" if ws else ", with no workspace recorded"))
    listed = []
    if record.handle is not None:
        try:
            listed = [s for s in ports.orchestrator.list() if s.handle.address == record.handle.address
                      and s.labels.get("bosun.lane", lane_id) == lane_id]  # an address reused by another lane is not it
        except PortError as exc:
            return refused(f"cannot tell whether lane {lane_id} still runs: {exc.reason}")
        if listed and listed[0].status is not AgentStatus.EXITED:
            return refused(f"lane {lane_id} is still running ({listed[0].status.value} at {record.handle.address})")
    stamp = time.time()

    def claim(cur: LaneRecord) -> LaneRecord | None:  # the lane as checked above, and no live claim on it
        held = cur.times.get("restarting")
        if cur.handle != record.handle or cur.phase in ENDED or (held is not None and stamp - held < RESTART_CLAIM):
            return None
        return replace(cur, times={**cur.times, "restarting": stamp})

    if not state.update_lane(project, lane_id, claim)[1]:
        return refused(f"lane {lane_id} is already being restarted (or just was, or has ended)")

    def unclaimed(cur: LaneRecord) -> dict[str, float]:
        return {k: v for k, v in cur.times.items() if k != "restarting"}

    def release(cur: LaneRecord) -> LaneRecord | None:  # only a claim that is still this call's
        return replace(cur, times=unclaimed(cur)) if cur.times.get("restarting") == stamp else None

    undo: list[tuple[str, Callable[[], None]]] = [("restart claim", lambda: state.update_lane(project, lane_id, release))]

    def unwind() -> None:
        """A wrapper is torn down by lane id, so not when that would take it from a newer restart: one that
        holds the claim now, or that used it (the record names its agent)."""
        try:
            cur = state.read_lane(project, lane_id)
            newer = cur.phase not in ENDED and (cur.times.get("restarting", stamp) != stamp
                                                or cur.handle != record.handle)
        except (OSError, ValueError):
            newer = False
        _unwind(run, [(what, fn) for what, fn in undo if not (newer and what.startswith("wrapper "))])

    try:
        issue = ports.tracker.get(request.issue)
        persona = persona_loader(request.role)
        where = f"your branch {ws.branch}" if ws.branch else "your workspace"
        task = (f"{request.first_message(_task(issue, request))}\n\nThis lane ran before and its agent exited. "
                f"Continue from {where} and from your last report, {LANE_DIR / lane_id / 'report.md'}, if there "
                f"is one.")
        # Without a brief on the request a harness asks the task itself first, so the line above reaches it.
        handle, delivery, problem = _launch(run, replace(request, brief=None), persona, task, ws,
                                            model_label(ports.model, ports.default_harness), home, undo)
        if problem:
            raise PortError(problem)
        now = time.time()  # also the last message: a report from before the restart answers nothing

        def take(cur: LaneRecord) -> LaneRecord | None:  # only while the claim is still this call's
            if cur.times.get("restarting") != stamp or cur.phase in ENDED:
                return None
            return replace(cur, request=request, handle=handle, phase="started", delivery=delivery,
                           seen_marker=delivery == "inbox" and queues_inbox(ports.harness),
                           times={**unclaimed(cur), "started": now, "restarted": now, "sent": now})

        if not state.update_lane(project, lane_id, take)[1]:
            raise PortError(f"another `lane restart` restarted it meanwhile, or it ended; its new agent "
                            f"({handle.address}) is stopped")
    except PortError as exc:
        unwind()
        return OpenResult("failed", request, reason=exc.reason, step=run.step, errors=tuple(run.errors))
    except Exception:
        unwind()
        raise
    if listed:  # the old terminal, exited: stopped, so it does not pile up
        try:
            ports.orchestrator.stop(record.handle)
        except Exception as exc:  # noqa: BLE001 - the new agent runs; a leftover terminal is only noted
            run.note(f"stop old terminal {record.handle.address}", exc)
    _note_undelivered(run, lane_id, handle)
    run.emit("lane.started", lane_id, issue=request.issue, address=handle.address, restarted=True,
             **_ran(request, persona, ports))
    return OpenResult("started", request, handle=handle, workspace=ws, step=8, errors=tuple(run.errors))
