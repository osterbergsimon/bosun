"""Orchestrator over `hc`. Every hc call goes through an injectable runner (argv -> HcResult)."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator
from urllib.parse import quote

from bosun.errors import PortError
from bosun.model import ROLES, TIERS, AgentStatus, CommandResult, Event, LaneHandle, LaneStatus, LaunchSpec
from bosun.ports import LABELS, PARENT_CHILD, PERSONA_TEMPLATES, REMOTE, REMOTE_REPORT, UI

LANE_LABEL = "bosun.lane"
LABEL_PREFIX = "bosun."
# Set by a harness whose program never reports a status: the flag that takes its first message in argv.
# hc sends a first message only once the program reports one, so spawn must not leave it to hc.
PROMPT_FLAG = "bosun.prompt_flag"
DEFAULT_TEMPLATES_DIR = Path("~/.config/herdr-core/templates")
# Where hc on another machine looks for templates: from that machine's home, where `hc file --on` starts.
REMOTE_TEMPLATES_DIR = ".config/herdr-core/templates"
# The names this adapter writes or once wrote (unhashed), and the only files it ever prunes.
TEMPLATE_FILE = re.compile(rf"bosun-(?:.+-[0-9a-f]{{10}}|(?:{'|'.join(ROLES)})-(?:{'|'.join(TIERS)}))\.md")
# The optional quote: templates written before bosun-hka.13 quoted the description.
DESCRIPTION = re.compile(r'^description: "?bosun ', re.MULTILINE)
LOCK_FILE = ".bosun.lock"  # held across install and the prune's removals, never across an hc call
PRUNE_TIMEOUT = 5.0  # seconds per hc call: the cleanup must not hang a lane open
PRUNE_AFTER = 3600.0  # seconds since a template was last installed; covers the gap until its `hc run`
LOCK_TIMEOUT = 35.0  # seconds per hc call made under the seen-file lock: above the 30 s a lost remote takes to answer
REAP_BUDGET = 35.0  # seconds _reap works in all per call; the entries left over wait for the next one
EXEC_MAX = 600  # seconds: the most hc exec allows a command
EXEC_SLACK = 30.0  # seconds past a command's own limit before the hc call itself is given up
READ_TIMEOUT = 35.0  # seconds for `hc file read --on`: above the 30 s a lost remote takes to answer
STOP_TIMEOUT = 10.0  # seconds stop waits for a killed terminal to finish before it can be removed
NAME_MAX = 32  # hc: a terminal name is 1-32 of a-z 0-9 - _, unique among live terminals
NAME_HASH = 6
# Appended to the task of a lane with a parent (or, with none, opened from an hc terminal): hc tags the
# first message with `reach="hc send <t> ..."`, and a lane that follows it types into that terminal's input.
NO_SEND = ("Never run `hc send {parent}`, even where an <hc> tag on a message gives it as `reach`: it types "
           "into the input of the terminal that opened you. When you are done or stuck, write your report and "
           "end your turn; it is picked up from there. This holds for the whole session.")


@dataclass(frozen=True)
class HcResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


# (argv, timeout seconds or None[, input=text for stdin]); input is passed only by `hc file write`.
Runner = Callable[..., HcResult]


def subprocess_runner(argv: list[str], timeout: float | None = None, input: str | None = None) -> HcResult:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, input=input)
    except FileNotFoundError:
        raise PortError("herdr: `hc` not found on PATH") from None
    except subprocess.TimeoutExpired:
        raise PortError(f"herdr: `{' '.join(argv[:3])}` timed out") from None
    return HcResult(p.returncode, p.stdout, p.stderr)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", text.lower()).strip("-_")


def _terminal_name(name: str, project: str | None) -> str:
    """The hc name for a lane: <project>-<name>-<hash of both>, cut to fit. The hash keeps apart ids that
    read the same once lowercased, replaced, joined or cut. Without a project, a valid name stays."""
    if not project and len(name) <= NAME_MAX and name == _slug(name):
        return name
    digest = hashlib.sha256(f"{project or ''}\0{name}".encode()).hexdigest()[:NAME_HASH]
    head, tail = _slug(project or ""), _slug(name)
    if head and (tail == head or tail.startswith(f"{head}-")):  # "<project>-coord": say the project once
        tail = tail[len(head):].lstrip("-_")
    room = NAME_MAX - NAME_HASH - 1
    if head and len(head) + 1 + len(tail) > room:
        head = head[:max(8, room - 1 - len(tail))].rstrip("-_")  # a long project leaves room for the lane
    readable = "-".join(p for p in (head, tail) if p)[:room].rstrip("-_")
    return f"{readable}-{digest}" if readable else digest


def _machine(address: str) -> str | None:
    """The machine of a "machine/tN" address; None for a terminal on this one."""
    return address.split("/")[0] if "/" in address else None


def _status(raw: object, state: str | None) -> AgentStatus:
    if state == "finished":
        return AgentStatus.EXITED
    if isinstance(raw, dict):  # `hc get` shape: {"app": ..., "state": ...}
        raw = raw.get("state")
    if raw is None:
        return AgentStatus.WORKING  # a plain program has no agent status; live means running
    return {
        "working": AgentStatus.WORKING, "blocked": AgentStatus.BLOCKED, "error": AgentStatus.BLOCKED,
        "done": AgentStatus.DONE, "idle": AgentStatus.IDLE,
    }.get(str(raw), AgentStatus.UNKNOWN)


@dataclass(frozen=True)
class _Seen:
    status: AgentStatus
    raw: str | None  # hc's own status word, so "error" can be told from "blocked"
    turn: int
    lane_id: str


class HerdrOrchestrator:
    """Lanes are hc terminals carrying a `bosun.lane` label; they are children of the starter.

    Events (next_event): hc reports "news" about children, not which child, so after every wait that
    returns we re-read the lane terminals and diff them against what we saw last. Mapping:
      finished/removed        -> lane.exited (not while its machine is not connected, see below)
      status blocked          -> lane.asked   (a person or the coordinator is needed)
      status error            -> lane.stuck
      status done, or idle after the turn counter advanced -> lane.reported
    A timeout (nothing changed) returns None.

    A lane on another machine missing from `hc ls` is not proof that it is gone: a lost link leaves the
    machine's terminals out, at first still calling it connected. It counts as gone only when `hc get` says
    finished, not_found or machine_unknown (the machine was removed from hc, or renamed; its `lane.exited`
    then says `unreachable`, not that the lane stopped); a machine whose state is not connected is not
    even asked. Otherwise list() gives the lane as unknown, what was last seen is kept, and no event is made until it can be compared with
    that again (bosun-t7h.7).

    Every `bosun lane wait` is a new process, so what was last seen (and events found but not yet
    returned) is kept in a file, one per caller terminal, since `hc wait --children` is the caller's:
    <seen_path>, else <store.root>/herdr/seen-<caller>.json; with no store or no caller terminal
    ($HC_TERMINAL_ID unset: a shell, a script), memory only, as before.
    next_event diffs before it waits: a change made between two calls may not be news to `hc wait`, so
    only the diff against that file is sure to find it.
    A lane missing from the file that is blocked or in error when first seen is reported once (it still
    needs someone); any other first sight is only recorded.
    """

    @staticmethod
    def requires() -> list[str]:
        """Programs that must be on PATH for this to be usable (read off the class, no instance)."""
        return ["hc"]

    def __init__(self, runner: Runner | None = None, templates_dir: str | Path | None = None,
                 wait_slack: float = 15.0, keep: bool = True, store: object | None = None,
                 seen_path: str | Path | None = None) -> None:
        self._keep = keep
        self._run = runner or subprocess_runner
        self._templates = Path(templates_dir or DEFAULT_TEMPLATES_DIR).expanduser()
        self._wait_slack = wait_slack
        root = getattr(store, "root", None)
        caller = self.caller_address()
        if seen_path is not None:
            self._seen_path: Path | None = Path(seen_path).expanduser()
        elif root is not None and caller:
            # quote() is one-to-one, so two addresses never share a file ("vps/t1" -> "vps%2Ft1").
            self._seen_path = Path(root) / "herdr" / f"seen-{quote(caller, safe='')}.json"
        else:
            # No caller terminal (a shell, a script, cron): callers waiting on different projects would
            # consume each other's events from a shared file, so such a caller keeps memory only.
            self._seen_path = None
        self._seen: dict[str, _Seen] = {}
        self._unremoved: set[str] = set()  # stopped lane terminals not yet finished: removed once they are
        self._unreachable: set[str] = set()  # addresses whose machine hc no longer knows, found this call
        self._others: set[str] = set()  # live terminals already read that carry no bosun.* label
        self._undelivered: dict[str, str] = {}  # address -> why spawn's first message did not arrive
        self._queue: deque[Event] = deque()

    # -- Orchestrator port -------------------------------------------------

    def capabilities(self) -> frozenset[str]:
        # remote_report: a lane on another machine reaches its parent here because spawn starts it only
        # from that parent's own terminal (docs/multi-host.md); any other remote parent is refused.
        return frozenset({PARENT_CHILD, LABELS, PERSONA_TEMPLATES, REMOTE, REMOTE_REPORT, UI})

    def read_file(self, machine: str, path: str) -> str | None:
        """`hc file read --json --on <machine> <path>`: the text of a file on another machine, `path`
        absolute or from the home folder there (hc's start with --on). None when hc says not_found. Anything else
        raises PortError, with what to run when hc knows: the machine is not added here, its link needs a
        login, or its hc an update. A read that takes longer than READ_TIMEOUT raises PortError too. A
        file hc gave only in part (it gives at most 8 MB) is refused rather than read short."""
        res = self._run(["hc", "file", "read", "--json", "--on", machine, path], READ_TIMEOUT)
        if res.returncode != 0:
            kind = _error_kind(res.stderr)
            if kind == "not_found":
                return None
            raise PortError(f"herdr: cannot read {path} on {machine}: {_hc_message(res)}{_todo(kind, machine)}")
        out = _loads(res.stdout)
        text = out.get("text")
        if not isinstance(text, str):
            raise PortError(f"herdr: `hc file read` gave no text for {path} on {machine}")
        if out.get("last") != out.get("lines"):
            raise PortError(f"herdr: `hc file read` gave only part of {path} on {machine}")
        return text

    def run_command(self, machine: str, argv: list[str], timeout: float = 60.0) -> CommandResult:
        """`hc exec --json --on <machine> --timeout <s> -- sh -lc 'exec "$@"' sh ARGV...`: ARGV in the home
        folder there, through a login shell so it gets the PATH a lane's terminal gets (hc exec's own
        environment is the remote core's, whose PATH may lack what the login profile adds). hc ends it
        after `timeout` seconds, at most EXEC_MAX (600); a timeout, a signal, cut output or an hc error
        raises PortError. A program not found gives 127 (from the shell)."""
        secs = max(1, min(int(timeout), EXEC_MAX))
        cmd = ["hc", "exec", "--json", "--on", machine, "--timeout", str(secs), "--",
               "sh", "-lc", 'exec "$@"', "sh", *argv]
        res = self._run(cmd, secs + EXEC_SLACK)
        if res.returncode != 0:
            kind = _error_kind(res.stderr)
            raise PortError(f"herdr: cannot run {argv[0]} on {machine}: {_hc_message(res)}{_todo(kind, machine)}")
        out = _loads(res.stdout)
        if out.get("timed_out"):
            raise PortError(f"herdr: {argv[0]} on {machine} did not finish in {secs} s (hc exec's limit is {EXEC_MAX} s)")
        if out.get("truncated"):
            raise PortError(f"herdr: hc exec gave only part of the output of {argv[0]} on {machine}")
        code = out.get("code")
        if not isinstance(code, int):
            raise PortError(f"herdr: {argv[0]} on {machine} ended without an exit code (signal {out.get('signal')})")
        try:
            stdout, stderr = (base64.b64decode(out.get(k) or "").decode() for k in ("stdout", "stderr"))
        except (ValueError, UnicodeDecodeError):
            raise PortError(f"herdr: hc exec gave unreadable output for {argv[0]} on {machine}") from None
        return CommandResult(code, stdout, stderr)

    def write_file(self, machine: str, path: str, text: str) -> None:
        """`hc file write --json --on <machine> <path>` with the text on stdin; hc makes the folders. `path`
        is absolute or from the home folder there. PortError when hc fails or takes over READ_TIMEOUT."""
        res = self._run(["hc", "file", "write", "--json", "--on", machine, path], READ_TIMEOUT, input=text)
        if res.returncode != 0:
            kind = _error_kind(res.stderr)
            raise PortError(f"herdr: cannot write {path} on {machine}: {_hc_message(res)}{_todo(kind, machine)}")

    def spawn(self, spec: LaunchSpec) -> LaneHandle:
        """`hc run --bg --json --name N --cwd C --label k=v... [--on M] [--parent P] [--keep]
        (TEMPLATE [TASK] | -- ARGV...)`; --keep unless keep=False.

        Limits of hc: no env flag (a plain launch gets `env K=V` before argv; a template launch with env
        is refused: a template is reused by every lane with the same command and persona and cannot
        carry env); a plain launch cannot carry a first message, so the task is sent after
        `hc wait <t>` for readiness (a send to a booting agent can be dropped). A template launch passes
        the task to `hc run` as the first message and never waits-then-sends. With spec.parent, or with none and a
        caller terminal ($HC_TERMINAL_ID) and not a coordinator, the task ends with NO_SEND naming that
        terminal (a template launch with no task gets NO_SEND alone). With the PROMPT_FLAG label hc could
        not tell when the program is ready: the launch is a plain one even with a template, whose persona
        leads the task in argv after that flag, and nothing is waited for or sent. `spec.files` is placed by
        the pipeline before spawn, not here. Once `hc run` has returned an address, spawn returns the
        handle even if the wait or the send fails (an agent stopped at a prompt, such as a folder-trust
        dialog, fails the send as blocked): the terminal exists and must be recorded, so the failure is
        kept for `undelivered(handle)` instead of raised. N is made from spec.name and the bosun.project
        label (`_terminal_name`); the lane id itself stays in the bosun.lane label. With spec.parent: `--parent P --outlive-parent --no-notify`; without: `--no-parent`
        and, for a bosun project, labels herdr.space=bosun-<project> and herdr.tab=<project>.<lane> so Herdr gives it a pane.

        With spec.machine (`--on M`) hc resolves --parent on M: a bare `tN` names a stranger's terminal
        there and a qualified one is refused, so --parent is never passed. A parent is accepted only when it
        is the caller's own terminal ($HC_TERMINAL_ID), whom hc makes the parent by default; any other parent
        is refused with a PortError. Without a parent a remote spawn is
        refused: the lane would have nobody to report to. A template launch whose name is one this adapter writes
        (TEMPLATE_FILE) first copies the template to M (`hc file write --on M`), since hc there reads only its own
        templates folder; any other name is passed to hc unchanged, so the owner's own template on M is never
        overwritten.
        """
        lane_id = spec.labels.get(LANE_LABEL) or spec.name
        labels = dict(spec.labels)
        labels.setdefault(LANE_LABEL, lane_id)
        prompt_flag = labels.pop(PROMPT_FLAG, None)
        project = labels.get("bosun.project")
        if spec.parent is None and project:
            # A top-level terminal (a coordinator, or a lane the owner opened by hand) gets its own Herdr
            # space and tab: Herdr adopts a terminal labelled with an id it doesn't know as a new one.
            labels.setdefault("herdr.space", f"bosun-{project}")
            labels.setdefault("herdr.tab", f"{project}.{lane_id}")
        if spec.machine and spec.parent is not None and spec.parent.address != self.caller_address():
            raise PortError(
                f"herdr: cannot start a lane on {spec.machine} with parent {spec.parent.address}: hc would look "
                f"the parent up on {spec.machine}, not here. Open it from the parent's own terminal.")
        if spec.machine and spec.parent is None:
            raise PortError(
                f"herdr: cannot start a lane on {spec.machine} with no parent: nobody would hear it. "
                f"Open it from its coordinator's terminal, so hc makes that terminal its parent.")
        task = spec.task
        # Whom the lane must not `hc send`: its parent, else (a lane the owner opened by hand from an hc
        # terminal, with --no-parent) the caller's terminal, which hc may still name in the reach tag. A
        # coordinator is top-level by design and the owner talks to it, so it is told nothing.
        no_send = spec.parent.address if spec.parent is not None else None
        if no_send is None and labels.get("bosun.role") != "coordinator":
            no_send = self.caller_address()
        if no_send and (task or spec.template):  # a plain program with no task reads nothing
            task = "\n\n".join(filter(None, (task, NO_SEND.format(parent=no_send))))
        cmd = ["hc", "run", "--bg", "--json", "--name", _terminal_name(spec.name, project), "--cwd", str(spec.cwd)]
        for k, v in labels.items():
            cmd += ["--label", f"{k}={v}"]
        if spec.machine:
            cmd += ["--on", spec.machine]
        if spec.parent is not None and spec.machine:
            # The caller (checked above) is the default parent; hc would resolve an explicit one on the target.
            cmd += ["--outlive-parent", "--no-notify"]
        elif spec.parent is not None:
            # Lanes belong to the coordinator that opened them but survive its restarts. --no-notify stops
            # hc's own notes about them; NO_SEND asks the lane not to send to it either.
            cmd += ["--parent", spec.parent.address, "--outlive-parent", "--no-notify"]
        else:
            # Never become a child of whatever shell or agent ran `bosun` (it would end with it).
            cmd.append("--no-parent")
        if self._keep:
            cmd.append("--keep")
        template, argv = spec.template, list(spec.argv)
        if prompt_flag:
            message = "\n\n".join(filter(None, (self._persona(template) if template else None, task)))
            if message:
                argv += [prompt_flag, message]
            template, task = None, None
        if template:
            if spec.env:
                raise PortError("herdr: hc cannot set env for a template launch (hc has no env flag for a template)")
            if spec.machine and TEMPLATE_FILE.fullmatch(f"{template}.md"):
                self._copy_template(template, spec.machine)
            cmd.append(template)
            if task:
                cmd.append(task)
            send_after = None
        else:
            if spec.env:
                argv = ["env", *(f"{k}={v}" for k, v in spec.env.items()), *argv]
            cmd += ["--", *argv]
            send_after = task or None
        out = self._json(cmd)
        address = out.get("address") if isinstance(out, dict) else None
        if not address:
            raise PortError(f"herdr: hc run returned no address: {out!r}")
        handle = LaneHandle(lane_id=lane_id, address=str(address), machine=spec.machine)
        with self._persisted():
            self._seen[handle.address] = _Seen(AgentStatus.WORKING, None, 0, lane_id)
            self._others.discard(handle.address)  # an address a non-lane held before is this lane's now
        if send_after is not None:
            try:
                self._call(["hc", "wait", handle.address, "--timeout", "60"])
                self.send(handle, send_after)
            except PortError as e:
                self._undelivered[handle.address] = e.reason
        return handle

    def _persona(self, name: str) -> str:
        """The body of the local template <name>: the persona install_persona wrote there."""
        try:
            content = (self._templates / f"{name}.md").read_text()
        except OSError:
            raise PortError(f"herdr: template {name} is not in {self._templates}") from None
        return content.split("\n---\n", 1)[-1].strip()

    def _copy_template(self, name: str, machine: str) -> None:
        """Write the local template <name> into the templates folder on machine, or raise PortError."""
        path = self._templates / f"{name}.md"
        try:
            content = path.read_text()
        except OSError:
            raise PortError(f"herdr: template {name} is not in {self._templates}, so it cannot be copied to "
                            f"{machine}, where hc looks for it") from None
        cmd = ["hc", "file", "write", "--on", machine, f"{REMOTE_TEMPLATES_DIR}/{name}.md"]
        res = self._run(cmd, None, input=content)
        if res.returncode != 0:
            msg = _hc_message(res)
            raise PortError(f"herdr: could not copy template {name} to {machine}: {msg}")

    def undelivered(self, handle: LaneHandle) -> str | None:
        """Why spawn's first message did not reach this terminal, or None (delivered, or there was
        none). Optional; not part of the port: the caller records the handle first, then asks."""
        return self._undelivered.get(handle.address)

    def send(self, handle: LaneHandle, text: str) -> None:
        self._call(["hc", "send", handle.address, text])

    def stop(self, handle: LaneHandle) -> None:
        """`hc kill` (unless it already finished), then `hc rm` so finished lanes do not pile up in
        `hc ls --all`. Removed only when the terminal is this handle's bosun lane (its bosun.lane label
        is handle.lane_id), not a coordinator and not the caller's own terminal; any other is only
        killed, as before. A terminal hc no longer knows is already gone. The caller's seen file then
        records it as exited, so its disappearance is not reported as a lane.exited."""
        address = handle.address
        res = self._run(["hc", "get", "--json", address], None)
        if res.returncode != 0:
            if _error_kind(res.stderr) in GONE:
                self._forget(address)
                return
            self._run_checked(["hc", "get", "--json", address])  # raises with hc's message
        got = _loads(res.stdout)
        labels = {str(k): str(v) for k, v in (got.get("labels") or {}).items()}
        self._forget(address)  # first: a concurrent `lane wait` must not see the end of a lane being stopped
        if got.get("state") != "finished":
            try:
                self._call(["hc", "kill", address])
            except PortError:
                # It may have finished (or vanished) on its own since the read; only a live one is a failure.
                res = self._run(["hc", "get", "--json", address], None)
                if res.returncode != 0 and _error_kind(res.stderr) in GONE:
                    return
                got = _loads(res.stdout) if res.returncode == 0 else {}
                if got.get("state") != "finished":
                    raise
        removable = (labels.get(LANE_LABEL) == handle.lane_id and labels.get("bosun.role") != "coordinator"
                     and address != self.caller_address())
        if not removable:
            return
        deadline = time.monotonic() + STOP_TIMEOUT
        while got.get("state") != "finished":
            if time.monotonic() >= deadline:
                with self._persisted():
                    self._unremoved.add(address)
                later = ("a later `bosun lane wait` from this terminal removes it once it has; or "
                         if self._seen_path is not None else "")
                raise PortError(f"herdr: {address} was killed but has not finished; not removed yet "
                                f"({later}`hc rm {address}`)")
            time.sleep(0.2)
            res = self._run(["hc", "get", "--json", address], None)
            if res.returncode != 0:
                if _error_kind(res.stderr) in GONE:
                    return  # removed by someone else meanwhile: gone
                self._run_checked(["hc", "get", "--json", address])  # raises with hc's message
            got = _loads(res.stdout)
        res = self._run(["hc", "rm", address], None)
        if res.returncode != 0 and _error_kind(res.stderr) not in GONE:
            self._run_checked(["hc", "rm", address])  # raises with hc's message

    def _reap(self) -> None:
        """`hc rm` the terminals a slow kill left behind, once finished; drop those hc no longer knows.
        Runs under the seen-file lock, so each hc call has a timeout and the whole pass a budget; an entry
        whose call times out, or that the budget did not reach, is kept and tried again by the next call.
        An entry stays until it is removed or hc says not_found."""
        deadline = time.monotonic() + REAP_BUDGET
        for address in sorted(self._unremoved):
            if time.monotonic() >= deadline:
                break
            try:
                res = self._run(["hc", "get", "--json", address], LOCK_TIMEOUT)
                if res.returncode == 0:
                    if _loads(res.stdout).get("state") != "finished":
                        continue
                    res = self._run(["hc", "rm", address], LOCK_TIMEOUT)
                    if res.returncode != 0 and _error_kind(res.stderr) not in GONE:
                        continue
                elif _error_kind(res.stderr) not in GONE:
                    continue  # hc cannot say now: keep it for the next call
            except PortError:
                continue  # hc hung or is gone: keep it for the next call
            self._unremoved.discard(address)

    def _forget(self, address: str) -> None:
        """Record a terminal bosun is stopping as exited, so neither its end nor its removal is news."""
        with self._persisted():
            old = self._seen.get(address)
            if old is not None:
                self._seen[address] = _Seen(AgentStatus.EXITED, old.raw, old.turn, old.lane_id)

    def list(self) -> list[LaneStatus]:
        if self._seen_path is not None:
            self._load(self._seen_path)  # read only: the terminals already known not to be lanes
        return [s for s, _ in self._snapshot(all_=False).values()]

    def next_event(self, timeout: float | None = None) -> Event | None:
        with self._persisted():  # what changed since the last call, in this process or an earlier one
            self._reap()
            if not self._queue:
                self._diff(self._snapshot(all_=True, labels=False))
            if self._queue:
                return self._queue.popleft()
        cmd = ["hc", "wait", "--children", "any", "--json"]
        if timeout is not None:
            cmd += ["--timeout", str(max(1, int(timeout)))]
        res = self._run_checked(cmd, timeout=None if timeout is None else timeout + self._wait_slack)
        reason = _loads(res.stdout).get("reason") if res.stdout.strip() else None
        if reason == "timeout":
            return None
        with self._persisted():
            if not self._queue:
                self._diff(self._snapshot(all_=True, labels=False))
            return self._queue.popleft() if self._queue else None

    def install_persona(self, role: str, tier: str, text: str, argv: Iterable[str]) -> str:
        """Write <templates_dir>/bosun-<role>-<tier>-<hash>.md: frontmatter name, description, command (hc's
        manual: a single string including the model, so argv is shell-quoted onto one line). hc reads a
        frontmatter value literally, to the end of the line: never quote it (a JSON-quoted command made the
        shell look for a program named `"claude --model sonnet"`, bosun-hka.13). The body is the persona, which hc combines with
        the launch task into the first message. The hash is of command and persona, so lanes that differ in
        either never share a file and an identical one is reused. Unused ones are pruned (`_prune`)."""
        command = shlex.join(list(argv))
        if "\n" in command or "\r" in command:
            raise PortError("herdr: a template command must fit on one line")
        body = text.rstrip("\n") + "\n"
        digest = hashlib.sha256(f"{command}\n{body}".encode()).hexdigest()[:10]
        name = f"bosun-{role}-{tier}-{digest}"
        content = (f"---\nname: {name}\ndescription: bosun {role} ({tier} tier)\n"
                   f"command: {command}\n---\n\n{body}")
        path = self._templates / f"{name}.md"
        self._templates.mkdir(parents=True, exist_ok=True)
        used = self._in_use()  # slow hc calls stay outside the lock: a hung hc must not stall other lane opens
        # One lane open at a time, so another's prune cannot remove the file between check and reuse.
        with open(self._templates / LOCK_FILE, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # released on close
            if path.is_file() and path.read_text() == content:
                os.utime(path)  # in use again: restart the prune grace period
            else:
                tmp = path.with_name(f".{name}.{os.getpid()}.tmp")
                try:
                    tmp.write_text(content)
                    os.replace(tmp, path)  # a concurrent `hc run` never reads half a file
                finally:
                    tmp.unlink(missing_ok=True)
            self._prune(keep=name, used=used)
        return name

    def _ours(self, path: Path) -> bool:
        """Whether this adapter wrote the file (its frontmatter says so), not just a matching name."""
        if not path.is_file():
            return False
        front = path.read_text(errors="replace").split("\n---\n", 1)[0]
        return front.startswith(f"---\nname: {path.stem}\n") and bool(DESCRIPTION.search(front))

    def _in_use(self) -> set[str | None] | None:
        """The templates `hc ls --all` terminals were started from, or None when there is nothing stale to
        prune or hc cannot answer for every terminal. Takes no lock: a template installed after this
        has a fresh mtime, which `_prune` re-checks under the lock."""
        try:
            cutoff = time.time() - PRUNE_AFTER
            if not any(TEMPLATE_FILE.fullmatch(p.name) and p.stat().st_mtime < cutoff and self._ours(p)
                       for p in self._templates.iterdir()):
                return None
            listing = self._json(["hc", "ls", "--json", "--all"], timeout=PRUNE_TIMEOUT)
            return {self._json(["hc", "get", "--json", t["address"]], timeout=PRUNE_TIMEOUT).get("template")
                    for t in listing.get("terminals", [])}
        except (PortError, OSError, KeyError):
            return None

    def _prune(self, keep: str, used: set[str | None] | None) -> None:
        """Remove templates nothing uses: not installed within PRUNE_AFTER and named by no terminal in
        `used` (see `_in_use`). Runs under the templates lock and makes no hc call. Best effort: with no
        `used` nothing is removed, and a launch never fails over it."""
        try:
            cutoff = time.time() - PRUNE_AFTER
            for tmp in self._templates.glob(".bosun-*.tmp"):  # left by a process that died mid-write
                if tmp.stat().st_mtime < cutoff:
                    tmp.unlink(missing_ok=True)
            if used is None:
                return
            for p in self._templates.iterdir():
                if (TEMPLATE_FILE.fullmatch(p.name) and p.stem != keep and p.stem not in used
                        and p.stat().st_mtime < cutoff and self._ours(p)):  # not reinstalled meanwhile
                    p.unlink(missing_ok=True)
        except (PortError, OSError):
            pass

    def caller_address(self) -> str | None:
        """The address of the terminal this process runs in ($HC_TERMINAL_ID), so the CLI can tell
        which lane (or coordinator) is calling it. Optional; not part of the port."""
        return os.environ.get("HC_TERMINAL_ID") or None

    # -- internals ---------------------------------------------------------

    @contextmanager
    def _persisted(self) -> Iterator[None]:
        """Load the seen file under its lock, run the body, write it back atomically. Without a file
        this only runs the body. The lock is never held across `hc wait`."""
        if self._seen_path is None:
            yield
            return
        path = self._seen_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_name(path.name + ".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # released on close
            self._load(path)
            yield
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            try:
                with open(tmp, "w") as f:
                    f.write(json.dumps(self._dump(), sort_keys=True) + "\n")
                    f.flush()
                    os.fsync(f.fileno())  # never an empty file after a crash
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)

    def _load(self, path: Path) -> None:
        try:
            d = json.loads(path.read_text())
            seen = {str(a): _Seen(AgentStatus(v["status"]), v.get("raw"), int(v.get("turn", 0)), str(v["lane_id"]))
                    for a, v in d.get("seen", {}).items()}
            queue = deque(Event(str(e["kind"]), e.get("lane_id"), float(e["at"]), dict(e.get("data") or {}))
                          for e in d.get("queue", []))
            others = {str(a) for a in d.get("others", [])}
            unremoved = {str(a) for a in d.get("unremoved", [])}
        except FileNotFoundError:
            return  # nothing persisted yet: keep what this process knows
        except (ValueError, KeyError, TypeError, AttributeError, OSError):
            return  # unreadable: start from what this process knows; the next write replaces it
        self._seen, self._queue, self._others, self._unremoved = seen, queue, others, unremoved

    def _dump(self) -> dict:
        return {
            "seen": {a: {"status": s.status.value, "raw": s.raw, "turn": s.turn, "lane_id": s.lane_id}
                     for a, s in self._seen.items()},
            "queue": [{"kind": e.kind, "lane_id": e.lane_id, "at": e.at, "data": dict(e.data)} for e in self._queue],
            "others": sorted(self._others),
            "unremoved": sorted(self._unremoved),
        }

    def _snapshot(self, all_: bool, labels: bool = True) -> dict[str, tuple[LaneStatus, _Seen]]:
        """The bosun terminals in `hc ls`. `hc ls` carries no labels and `hc get` does, so `hc get` runs
        only for a terminal whose labels are needed: not one already known to carry no bosun.* label,
        not a finished one the seen state does not know or already has as exited (its end is no news,
        see _diff), and, with labels=False, not a lane already known (its lane id is in the seen state;
        the LaneStatus then has no labels). So `hc ls --all` growing with unrelated or finished
        terminals adds no `hc get` per call.

        A seen lane on another machine that is not listed, and not known to be gone (see the class
        docstring), is added with its seen state unchanged, so _diff finds no change in it, and status
        unknown. One already exited is added, as exited, only with all_ and while not connected. A machine
        that answers `hc get` with unavailable is not asked again in this snapshot: each try can take 30 s."""
        cmd = ["hc", "ls", "--json"] + (["--all"] if all_ else [])
        listing = self._json(cmd, timeout=LOCK_TIMEOUT)
        terminals = [t for t in listing.get("terminals", []) if t.get("address")]
        if all_:  # a terminal gone from `hc ls --all` is gone for good; forget it
            self._others &= {str(t["address"]) for t in terminals}
        out: dict[str, tuple[LaneStatus, _Seen]] = {}
        for t in terminals:
            address = str(t["address"])
            known = self._seen.get(address)
            if address in self._others:
                continue
            if t.get("state") == "finished" and (known is None or known.status == AgentStatus.EXITED):
                continue
            if known is not None and not labels:
                got: dict = {}
                lane_labels: dict[str, str] = {}
                lane_id = known.lane_id
            else:
                got = self._json(["hc", "get", "--json", address], timeout=LOCK_TIMEOUT)
                lane_labels = {str(k): str(v) for k, v in (got.get("labels") or {}).items()}
                if not any(k.startswith(LABEL_PREFIX) for k in lane_labels):
                    self._others.add(address)  # bosun sets bosun.* labels only at `hc run`: it never becomes a lane
                    continue
                lane_id = lane_labels.get(LANE_LABEL) or str(got.get("name") or address)
            status = _status(t.get("status", got.get("status")), t.get("state", got.get("state")))
            handle = LaneHandle(lane_id, address, machine=_machine(address))
            raw = t.get("status", got.get("status"))
            raw = raw.get("state") if isinstance(raw, dict) else raw
            parent = t.get("parent", got.get("parent"))
            out[str(address)] = (
                LaneStatus(handle, status, lane_labels, str(parent) if parent else None),
                _Seen(status, raw, int(t.get("turn", got.get("turn", 0)) or 0), lane_id),
            )
        lost = {str(m.get("name")) for m in listing.get("machines") or [] if m.get("state") != "connected"}
        silent: set[str] = set()
        for address, old in self._seen.items():
            machine = _machine(address)
            if address in out or machine is None:
                continue
            exited = old.status == AgentStatus.EXITED
            if exited and not (all_ and machine in lost):
                continue
            if not exited and machine not in lost | silent:
                try:
                    res = self._run(["hc", "get", "--json", address], LOCK_TIMEOUT)
                except PortError:  # hc hung past the timeout: as silent as `unavailable`
                    silent.add(machine)
                else:
                    if res.returncode == 0:
                        if _loads(res.stdout).get("state") == "finished":
                            continue
                    else:
                        kind = _error_kind(res.stderr)
                        if kind in GONE:
                            if kind == "machine_unknown":
                                self._unreachable.add(address)
                            continue
                        if kind == "unavailable":
                            silent.add(machine)
            handle = LaneHandle(old.lane_id, address, machine=machine)
            status = old.status if exited else AgentStatus.UNKNOWN
            out[address] = (LaneStatus(handle, status, {LANE_LABEL: old.lane_id}), old)
        return out

    def _diff(self, snap: dict[str, tuple[LaneStatus, _Seen]]) -> None:
        now = time.time()
        for address, (ls, new) in snap.items():
            old = self._seen.get(address)
            self._seen[address] = new
            if old is None:
                if new.status != AgentStatus.BLOCKED:
                    continue  # working, done, idle or finished before we ever saw it: not news
                old = _Seen(AgentStatus.WORKING, None, new.turn, new.lane_id)  # still needs someone
            if old.status == AgentStatus.EXITED:
                continue
            data = {"address": address, "turn": new.turn}
            if new.status == AgentStatus.EXITED:
                self._queue.append(Event("lane.exited", new.lane_id, now, data))
            elif new.raw == "error" and old.raw != "error":
                self._queue.append(Event("lane.stuck", new.lane_id, now, data))
            elif new.status == AgentStatus.BLOCKED and old.status != AgentStatus.BLOCKED:
                self._queue.append(Event("lane.asked", new.lane_id, now, data))
            elif (new.status == AgentStatus.DONE and (old.status != AgentStatus.DONE or new.turn > old.turn)) or (
                new.status == AgentStatus.IDLE and new.turn > old.turn
            ):
                self._queue.append(Event("lane.reported", new.lane_id, now, data))
        for address in [a for a in self._seen if a not in snap]:
            old = self._seen.pop(address)
            if old.status != AgentStatus.EXITED:
                data = {"address": address}
                if address in self._unreachable:  # the terminal may still run: bosun just cannot reach it
                    data["unreachable"] = (f"machine {_machine(address)} is no longer known to hc (removed or renamed); "
                                           f"the terminal may still be running: end it by hand on that machine")
                self._queue.append(Event("lane.exited", old.lane_id, now, data))

    def _run_checked(self, cmd: list[str], timeout: float | None = None) -> HcResult:
        res = self._run(cmd, timeout)
        if res.returncode != 0:
            raise PortError(f"herdr: `{' '.join(cmd[:3])}` failed: {_hc_message(res)}")
        return res

    def _call(self, cmd: list[str]) -> HcResult:
        return self._run_checked(cmd)

    def _json(self, cmd: list[str], timeout: float | None = None) -> dict:
        return _loads(self._run_checked(cmd, timeout).stdout)


def _todo(kind: str | None, machine: str) -> str:
    """What to run when hc says why it cannot reach `machine`; "" when it does not say."""
    return {
        "machine_unknown": f"; {machine} is not added to hc here: `hc machine add <ssh target> --name {machine}`",
        "unavailable": f"; check `hc machine ls`, and `hc machine login {machine}` if it needs a login",
        "needs_update": f"; `hc machine update {machine}`",
    }.get(kind or "", "")


def _hc_message(res: HcResult) -> str:
    """Why a failed hc call failed: the message of hc's JSON error, else its raw output."""
    try:
        return str(_loads(res.stderr)["error"]["message"])
    except (KeyError, TypeError, PortError):
        return res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"


GONE = ("not_found", "machine_unknown")  # hc's answers for a terminal that no longer exists to it


def _error_kind(stderr: str) -> str | None:
    """hc's error kind ("not_found", ...) from its JSON error output, or None."""
    try:
        return str(json.loads(stderr)["error"]["kind"])
    except (ValueError, KeyError, TypeError):
        return None


def _loads(text: str) -> dict:
    try:
        v = json.loads(text)
    except ValueError:
        raise PortError(f"herdr: hc printed non-JSON: {text[:200]!r}") from None
    return v if isinstance(v, dict) else {"value": v}
