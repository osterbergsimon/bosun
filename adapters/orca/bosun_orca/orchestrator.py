"""Orchestrator over the Orca CLI (`orca-server` on a box, `orca-ide` on a desktop). Every call goes
through an injectable runner (argv -> OrcaResult).

The program is never `orca`: on Linux `orca` is the GNOME screen reader. JSON shapes are those of Orca
1.4.308."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable
from urllib.parse import quote

from bosun.errors import PortError
from bosun.fsutil import atomic_write
from bosun.model import AgentStatus, CommandResult, Event, LaneHandle, LaneStatus, LaunchSpec
from bosun.ports import PROMPT_FLAG, REMOTE, REMOTE_REPORT
from bosun.state import StateStore

from .events import Seen, caller_lanes, diff
from .remote import Remote
from .setup import await_setup
from .sidebar import Sidebar

PROGRAMS = ("orca-server", "orca-ide")  # a box's server CLI, then a desktop install's IDE CLI
PROGRAM = "orca-ide"  # fallback when neither is on PATH, so the error names a real Orca CLI
PROGRAM_ENV = "ORCA_PROGRAM"  # an explicit program name (or path) overrides the search
TIMEOUT = 30.0  # seconds per call: a hung Orca must not hang bosun
LIMIT = 10000  # `terminal list` gives 200 rows unless asked for more
# Orca's error codes for a terminal that no longer exists: stopping it is done.
GONE = ("terminal_not_found", "terminal_gone")
# Not in GONE: Orca says this for a closed tab and for a terminal that runs on under a new handle.
STALE = "terminal_handle_stale"
BLOCKED = "agent_prompt_blocked"  # Orca refuses a prompt while the agent shows a permission or trust menu
READY_TIMEOUT = 60.0  # seconds `terminal wait` gives a starting agent
SUBMIT_WAIT = 10  # seconds `terminal send` watches for the turn to start; it never resends
AGENT_POLLS = 30  # looks, a second apart, for an agent in a new terminal
FIRST_DELAY, MAX_DELAY = 1.0, 5.0  # seconds between next_event's looks, doubling while nothing happens
IDLE_WAIT = 60.0  # seconds one `terminal wait` of next_event lasts at most
# `terminal create` codes that mean Orca does not have the folder
NO_WORKTREE = ("selector_not_found", "repo_not_found", "worktree_not_found_on_server")
AGENT_STATES = {
    "working": AgentStatus.WORKING, "blocked": AgentStatus.BLOCKED, "waiting": AgentStatus.BLOCKED,
    "done": AgentStatus.DONE,
}


@dataclass(frozen=True)
class OrcaResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


Runner = Callable[[list[str], float], OrcaResult]


def program_name(program: str = "") -> str:
    """The Orca CLI to run: `program`, else $ORCA_PROGRAM, else the first of `orca-server` (a box's
    headless server) and `orca-ide` (a desktop install) that is on PATH. Never `orca`: on Linux that is
    the GNOME screen reader, so a configured program whose basename is `orca` is refused. When both are
    on PATH, `orca-server` wins. With neither on PATH the fallback `orca-ide` is named in the error."""
    chosen = (program or os.environ.get(PROGRAM_ENV) or "").strip()
    if chosen:
        if Path(chosen).name == "orca":
            raise PortError(f"orca: refusing `{chosen}`: on Linux `orca` is the GNOME screen reader; "
                            f"use `orca-server` or `orca-ide`")
        return chosen
    for name in PROGRAMS:
        if shutil.which(name):
            return name
    return PROGRAM


def subprocess_runner(argv: list[str], timeout: float) -> OrcaResult:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise PortError(f"orca: `{argv[0]}` not found on PATH") from None
    except subprocess.TimeoutExpired:
        raise PortError(f"orca: `{' '.join(argv[:3])}` timed out") from None
    except (OSError, UnicodeDecodeError) as e:
        raise PortError(f"orca: `{' '.join(argv[:3])}` could not be run: {e}") from None
    return OrcaResult(p.returncode, p.stdout, p.stderr)


class OrcaError(PortError):
    """A PortError that keeps Orca's `error.code`."""

    def __init__(self, reason: str, code: str | None = None) -> None:
        super().__init__(reason)
        self.code = code


class _NoClone(PortError):
    """spawn could not add a worktree's clone to Orca there. The create before it had failed, so no terminal
    was made: not an unknown outcome."""


def _unknown_outcome(e: PortError) -> bool:
    """Whether Orca may have done what was asked: no answer from it, or one that only says it took too long."""
    return not isinstance(e, OrcaError) or "timeout" in (e.code or "")


def _quote(word: str) -> str:
    """`word` for the login shell Orca types into: sh, bash, zsh or fish. They read `'...'` alike only
    without a quote or a backslash in it (fish escapes both there), so those two go in double quotes."""
    escaped = {"'": '"\'"', "\\": '"\\\\"'}
    return "".join(escaped.get(part) or f"'{part}'" for part in re.split(r"(['\\])", word) if part) or "''"


def _command(spec: LaunchSpec) -> str:
    """`sh -c '<env K=V... argv>'`, so only the one quoted word is read by the login shell. A control
    character other than a newline is refused: typed into a shell, a tab completes and others edit the line."""
    named = [(f"env value {k}", f"{k}={v}") for k, v in spec.env.items()]
    named += [(f"argv word {n}", word) for n, word in enumerate(spec.argv, 1)]
    for what, word in named:
        if any(c != "\n" and unicodedata.category(c) == "Cc" for c in word):
            raise PortError(f"orca: cannot type {what} into a terminal: it has a control character other than "
                            f"a newline (a tab, a carriage return, an escape)")
    argv = list(spec.argv)
    if spec.env:
        argv = ["env", *(f"{k}={v}" for k, v in spec.env.items()), *argv]
    return f"sh -c {_quote(shlex.join(argv))}"


def _split(address: str) -> tuple[str | None, str]:
    """The machine of a `<machine>/<terminal>` address (None: one of this instance's environment) and the
    terminal handle that machine's Orca knows."""
    machine, sep, terminal = address.partition("/")
    return (machine, terminal) if sep else (None, address)


def _status(terminal: dict, agent: dict | None, all_agents: bool) -> AgentStatus:
    connected = terminal.get("connected") is True
    if not connected and terminal.get("exitCause"):
        return AgentStatus.EXITED
    if agent is not None:
        return AGENT_STATES.get(str(agent.get("state")), AgentStatus.UNKNOWN)
    # No row means no agent only when Orca listed every agent.
    return AgentStatus.IDLE if connected and all_agents else AgentStatus.UNKNOWN


def run_orca(runner: Runner, argv: list[str], timeout: float = TIMEOUT, any_exit: bool = False,
             environment: str | None = "local", program: str = "") -> dict:
    """The one way the adapter calls Orca: run `<program> ARGV... --environment <environment> --json` (see
    `program_name`) and give the `result` of its `{ok, result, error}` answer. Anything else is a PortError
    (OrcaError, with `error.code`, when Orca says why). `any_exit`: give the result of an `ok: true` answer
    whatever the exit status, for `terminal wait` and `send`, which exit 1 to say no and put why in the
    result. `environment` is the saved Orca environment (id or name) to drive; `local` is this machine's
    own Orca; None leaves `--environment` out (for `environment list`, which is not about one)."""
    program = program_name(program)
    what = f"`{program} {' '.join(argv[:2])}`"
    scope = [] if environment is None else ["--environment", environment or "local"]
    res = runner([program, *argv, *scope, "--json"], timeout)
    try:
        out = json.loads(res.stdout)
    except ValueError:
        out = None
    if not isinstance(out, dict):
        said = (res.stderr.strip() or res.stdout.strip())[:200]
        raise PortError(f"orca: {what} gave no JSON (exit {res.returncode}): {said!r}")
    if out.get("ok") is not True:
        error = out.get("error")
        error = error if isinstance(error, dict) else {}
        code = str(error.get("code") or "") or None
        message = error.get("message") or f"exit {res.returncode}"
        raise OrcaError(f"orca: {what} failed: {code or 'unknown error'}: {message}", code)
    if res.returncode != 0 and not any_exit:
        raise PortError(f"orca: {what} exited {res.returncode}")
    result = out.get("result")
    if not isinstance(result, dict):
        raise PortError(f"orca: {what} gave no result")
    return result


def rows(result: dict, key: str) -> list[dict]:
    found = result.get(key)
    if not isinstance(found, list) or not all(isinstance(r, dict) for r in found):
        raise PortError(f"orca: no {key!r} list in Orca's answer")
    return found


def _environment_problem(runner: Runner, environment: str, program: str = "") -> str | None:
    """Why Orca cannot drive `environment`, or None. `local` is this machine's own Orca and is not asked
    about. Any other is asked with the read-only `environment show`, which resolves an id or a name as
    `--environment` does. Its answer holds the pairing, so only Orca's error message is ever passed on."""
    if environment in ("", "local"):
        return None
    exe = program_name(program)
    try:
        res = runner([exe, "environment", "show", "--environment", environment, "--json"], TIMEOUT)
        out = json.loads(res.stdout)
        if out.get("ok") is True:
            return None
        why = str(out["error"]["message"])[:200]
    except PortError as e:
        return f"cannot check the environment {environment!r}: {e.reason}"
    except (ValueError, AttributeError, KeyError, TypeError):
        return f"cannot check the environment {environment!r}: `{exe} environment show` gave no answer"
    return (f"Orca does not know the environment {environment!r} ({why}); see `{exe} environment list`, "
            f"or unset `environment`")


class OrcaOrchestrator:
    """The Orchestrator port. `next_event` polls, since Orca cannot wait for several terminals.

    Which Orca environment this instance drives is its `environment` (`local`: this machine's own, the
    default; otherwise a saved paired server, id or name). Terminal handles belong to the server that
    issued them, so a lane's record keeps its environment and every later call uses it.

    Orca has no labels on terminals and no parent between them, so `list` gives every terminal of this
    Orca, with an empty lane id and no labels; the core matches them by address (the terminal handle)."""

    @staticmethod
    def requires() -> list[str]:
        """Programs that must be on PATH for this to be usable (read off the class, no instance)."""
        return [program_name()]

    @staticmethod
    def workspaces() -> list[str]:
        """The Workspace providers that make worktrees Orca knows (`doctor` warns about any other)."""
        return ["orca-worktree"]

    @staticmethod
    def check_environment(environment: str) -> tuple[str, str | None]:
        """For `bosun doctor`: the environment this adapter would drive, and why it cannot, or None."""
        return environment or "local", _environment_problem(subprocess_runner, environment)

    def __init__(self, runner: Runner | None = None, sleep: Callable[[float], None] = time.sleep,
                 store: StateStore | None = None, clock: Callable[[], float] = time.monotonic,
                 environment: str = "", program: str = "") -> None:
        self._runner = runner or subprocess_runner
        self._sleep = sleep
        self._clock = clock
        self._store = store
        self._environment = environment or "local"
        self._program = program_name(program)  # reject a bad configured name before any call
        self._seen = Seen(store, self.caller_address(), self._environment)
        self._sidebar = Sidebar(store, self._run, self._environment)
        self._delay = FIRST_DELAY
        self._undelivered: dict[str, str] = {}  # address -> why spawn's first message did not arrive
        self._remote = Remote(self._run_on, None if store is None else store.root, sleep, clock, self._program)

    # -- Orchestrator port -------------------------------------------------

    def capabilities(self) -> frozenset[str]:
        """`remote`: spec.machine names a paired Orca environment, where the lane's terminal is made.
        `remote_report`: next_event polls that environment's agents, so its lanes' turn ends reach here."""
        return frozenset({REMOTE, REMOTE_REPORT})

    def spawn(self, spec: LaunchSpec) -> LaneHandle:
        """`terminal create` in the Orca worktree at spec.cwd, running `sh -c` on `env K=V... argv` (the CLI
        has no env flag); then the task with `terminal send`, only once `terminal wait --for tui-idle` is
        satisfied and Orca lists an agent in the terminal: a task typed into a bare shell would be run by it.
        In a worktree bosun made, the project's setup has to succeed first (setup.py).
        `--keep-open` so a lane outlives an Orca worker that started it. Once Orca has given a terminal,
        spawn returns its handle whatever happens next: the failure is kept for `undelivered(handle)`.

        With the `bosun.prompt_flag` label (a program that never reports it is ready, so Orca would wait on
        a `tui-idle` it may never give and never send) the task goes in argv after that flag instead, the
        program is started from argv, and nothing is waited for or sent afterwards.

        With spec.machine, the name of a saved Orca environment (a paired machine), the terminal is made
        there, in the worktree the core made at spec.cwd, and its address is `<machine>/<handle>`. A clone
        that Orca there does not know yet is added once (`repo add`). There is no Orca setup to wait for:
        that is this machine's."""
        machine = spec.machine
        if machine is not None and (not machine or "/" in machine):
            raise PortError(f"orca: {machine!r} is not an Orca environment name")
        if machine == self._environment:
            raise PortError(f"orca: {machine} is this Orca's own environment; open the lane without --machine")
        self._sidebar.sync()  # lanes that reported or merged since (see sidebar.py)
        prompt_flag = spec.labels.get(PROMPT_FLAG)
        if prompt_flag and spec.task:
            # Orca could not tell when the program is ready: the persona leads the task (the harness put it
            # there) and the whole first message is one argv word the program submits as the session opens.
            spec = replace(spec, argv=(*spec.argv, prompt_flag, spec.task), task="")
        command = _command(spec)  # first: a spec it refuses waits for nothing
        if machine is None:
            await_setup(spec.cwd, self._sleep, self._clock, self._program)
        address = self._create(spec, command, machine)
        handle = LaneHandle(lane_id=spec.labels.get("bosun.lane") or spec.name, address=address, machine=machine)
        if spec.task:
            try:
                self._await_agent(handle)
                self.send(handle, spec.task)
            except PortError as e:
                self._undelivered[handle.address] = e.reason
        self._record_pane(handle.address)  # last: by now Orca has had time to give the PTY its pane
        return handle

    def undelivered(self, handle: LaneHandle) -> str | None:
        """Why spawn's first message did not reach this terminal, or None (delivered, or there was
        none). Optional; not part of the port: the caller records the handle first, then asks."""
        return self._undelivered.get(handle.address)

    def send(self, handle: LaneHandle, text: str) -> None:
        """`terminal send --text=T --enter --wait-submit S`. Accepted input is sent: a turn Orca did not see
        start is no error, since sending again could give the agent the message twice. `--text=` because
        Orca reads a separate value that starts with `--` as another flag."""
        environment, terminal = self._at(handle.address)
        before = self._row_time(handle.address)
        blocked = (f"orca: {BLOCKED}: the agent at {handle.address} shows a permission or trust menu; answer "
                   f"it in that terminal, check what arrived, then send again")
        try:
            result = self._run_on(environment, ["terminal", "send", "--terminal", terminal, f"--text={text}",
                                                "--enter", "--wait-submit", str(SUBMIT_WAIT)], any_exit=True)
        except PortError as e:
            if isinstance(e, OrcaError) and (BLOCKED in (e.code or "") or BLOCKED in e.reason):
                raise PortError(blocked) from None
            moved = self._moved(handle.address) if isinstance(e, OrcaError) and e.code == STALE else None
            if moved is not None:  # refused, so nothing was typed: send it to the new handle
                return self.send(replace(handle, address=moved), text)
            if not _unknown_outcome(e):
                raise
            raise self._unsure(e) from None
        got = result.get("send")
        got = got if isinstance(got, dict) else {}
        prompt = got.get("prompt")
        # `observation: permission`: the menu came up after the text went in, so it was not submitted.
        if got.get("refusedReason") == BLOCKED or (isinstance(prompt, dict)
                                                   and prompt.get("observation") == "permission"):
            raise PortError(blocked)
        if got.get("accepted") is not True:
            why = got.get("refusedReason") or "no reason given"
            raise PortError(f"orca: {handle.address} did not accept the message: {why}")
        self._mark_sent(handle.address, before)

    def caller_address(self) -> str | None:
        """The Orca terminal this process runs in, or None. Optional; not part of the port."""
        return os.environ.get("ORCA_TERMINAL_HANDLE") or None

    def next_event(self, timeout: float | None = None) -> Event | None:
        """The next change of one of the caller's lanes (see events.py), looking until `timeout`: agent
        done -> lane.reported, blocked or waiting -> lane.asked, terminal exited or gone -> lane.exited.
        With one lane, and that one working, `terminal wait --for tui-idle` blocks for it once; else it
        sleeps between looks, longer each time. Nothing is written while it blocks or sleeps."""
        self._sidebar.sync()
        deadline = None if timeout is None else self._clock() + max(0.0, timeout)
        waited = False
        while True:
            event, working = self._look()
            if event is not None:
                self._delay = FIRST_DELAY
                return event
            left = None if deadline is None else deadline - self._clock()
            if left is not None and left <= 0:
                return None
            if working is not None and not waited:
                waited = self._turn_ended(working, IDLE_WAIT if left is None else min(left, IDLE_WAIT))
                if waited:
                    continue
                left = None if deadline is None else deadline - self._clock()
                if left is not None and left <= 0:
                    return None
            self._sleep(self._delay if left is None else min(self._delay, left))
            self._delay = min(self._delay * 2, MAX_DELAY)
            if deadline is not None and self._clock() >= deadline:
                return None

    def list(self) -> list[LaneStatus]:
        """`terminal list` joined to `agent list` on the pane: an agent's `paneKey` is its terminal's
        `<tabId>:<leafId>`. A list Orca cut short is an error: a missing terminal reads as gone. Also those of
        each machine an open lane runs on, as `<machine>/<handle>`; a machine that does not answer gives its
        lanes as unknown, not gone. A recorded coordinator whose handle Orca reissued (a reloaded window) is
        also given under its recorded address, with the status of the terminal that has the PTY spawn
        recorded, so a live coordinator never reads as gone."""
        self._sidebar.sync()
        lanes = [address for _, address in caller_lanes(self._store, None, self._environment)]
        ptys: dict[str, str] = {}
        snapshot = self._snapshot(lanes, ptys=ptys)
        for address in self._coordinators():
            moved = ptys.get(self._recorded_pty(address)) if address not in snapshot else None
            if moved is not None:
                snapshot[address] = snapshot[moved]
        return [LaneStatus(LaneHandle("", address, _split(address)[0]), status)
                for address, (status, _) in snapshot.items()]

    def stop(self, handle: LaneHandle) -> None:
        """`terminal close --terminal <h> --tab`. A terminal Orca no longer has counts as stopped, also
        behind a stale handle when a whole list shows nothing of it: not the handle, nor (when recorded) its
        PTY or pane (bosun-6q8: with no record, the handle alone). One whose handle Orca
        reissued (the PTY spawn recorded is listed under another) is closed by its new handle."""
        self._sidebar.sync()  # a merged lane says so before its worktree goes
        environment, terminal = self._at(handle.address)
        try:
            self._run_on(environment, ["terminal", "close", "--terminal", terminal, "--tab"])
        except OrcaError as e:
            moved = self._moved(handle.address) if e.code == STALE else None
            if moved is not None:
                return self.stop(replace(handle, address=moved))
            if e.code not in GONE and not (e.code == STALE and self._closed(handle.address)):
                raise

    def install_persona(self, role: str, tier: str, text: str, argv: Iterable[str]) -> str | None:
        return None  # no persona_templates

    # -- another machine: a paired Orca environment, through its helper terminal (remote.py) ----------

    def machines(self) -> list[str]:
        """The saved Orca environments lanes can be placed on (`environment list`; not this instance's own)."""
        out = run_orca(self._runner, ["environment", "list"], TIMEOUT, environment=None, program=self._program)
        found = out.get("environments")
        if not isinstance(found, list):
            raise PortError("orca: no 'environments' list in Orca's answer")
        names = [str(r["name"]) for r in found if isinstance(r, dict) and r.get("name")]
        return [n for n in dict.fromkeys(names) if n not in (self._environment, "local")]

    def machine_status(self, machine: str) -> tuple[str, str | None]:
        """For `bosun doctor`: the Orca version running on `machine` (`status`), and a warning when it is not
        this instance's own. PortError when it does not answer."""
        theirs = self._version(machine)
        shown = f"orca {theirs}" if theirs else "orca (version not given)"
        try:
            ours = self._version(self._environment)
        except PortError:
            ours = None
        if theirs and ours and theirs != ours:
            return shown, f"its Orca is {theirs} and this one is {ours}; update the older one"
        return shown, None

    def _version(self, environment: str) -> str | None:
        version = self._run_on(environment, ["status"]).get("appVersion")
        return str(version) if version else None

    def run_command(self, machine: str, argv: list[str], timeout: float = 60.0) -> CommandResult:
        return self._remote.run_command(machine, argv, timeout)

    def read_file(self, machine: str, path: str) -> str | None:
        return self._remote.read_file(machine, path)

    def write_file(self, machine: str, path: str, text: str) -> None:
        self._remote.write_file(machine, path, text)

    # -- internals ---------------------------------------------------------

    def repo_problem(self, repo: Path) -> str | None:
        """For `bosun doctor`: why Orca cannot show `repo`, with the command that adds it; None when it can."""
        try:
            self._run(["repo", "show", "--repo", f"path:{repo}"])
        except OrcaError as e:
            return f"{e.reason}; if Orca does not have this project yet, add it with `{self._program} repo add --path {repo}`"
        return None

    def _run(self, argv: list[str], timeout: float = TIMEOUT, any_exit: bool = False) -> dict:
        return self._run_on(self._environment, argv, timeout, any_exit)

    def _run_on(self, environment: str, argv: list[str], timeout: float = TIMEOUT, any_exit: bool = False) -> dict:
        return run_orca(self._runner, argv, timeout, any_exit, environment, self._program)

    def _at(self, address: str) -> tuple[str, str]:
        """The environment to ask about `address`, and the terminal handle there."""
        machine, terminal = _split(address)
        return machine or self._environment, terminal

    def _pane_file(self, address: str) -> Path | None:
        return None if self._store is None else self._store.root / "orca" / f"pane-{quote(address, safe='')}.json"

    def _record_pane(self, address: str) -> None:
        """Keep the terminal's `ptyId`, `tabId` and `leafId`, which outlast its handle, for `stop`. Nothing
        is kept when Orca cannot tell them (a PTY with no pane yet is listed with `pty:<id>` as both), and
        that never fails the spawn."""
        path = self._pane_file(address)
        if path is None:
            return
        environment, terminal = self._at(address)
        try:
            terminals = rows(self._run_on(environment, ["terminal", "list", "--limit", str(LIMIT)]), "terminals")
            row = next((t for t in terminals if t.get("handle") == terminal), {})
            pane = {key: row.get(key) for key in ("ptyId", "tabId", "leafId")}
            if not all(isinstance(v, str) and v for v in pane.values()) or pane["tabId"].startswith("pty:"):
                return
            atomic_write(path, json.dumps(pane) + "\n")
        except (PortError, OSError):
            pass  # `stop` then keeps a stale handle as an error

    def _moved(self, address: str) -> str | None:
        """The address of the terminal that now has the PTY spawn recorded for `address`, when Orca listed it
        under another handle (a reloaded window); None when none was recorded or that cannot be told."""
        pty = self._recorded_pty(address)
        if pty is None:
            return None
        environment, terminal = self._at(address)
        try:
            terminals = rows(self._run_on(environment, ["terminal", "list", "--limit", str(LIMIT)]), "terminals")
        except PortError:
            return None
        new = next((str(t["handle"]) for t in terminals
                    if t.get("ptyId") == pty and t.get("handle") and t["handle"] != terminal), None)
        machine = _split(address)[0]
        return None if new is None else f"{machine}/{new}" if machine else new

    def _closed(self, address: str) -> bool:
        """Whether a whole `terminal list` shows nothing of the terminal behind this stale handle: not the
        handle, and, when spawn recorded them, not its PTY (kept when Orca reissues a handle) nor its pane
        (kept when the PTY is replaced). False when that cannot be told: the list failed or is cut short."""
        environment, terminal = self._at(address)
        pty, where = None, None
        path = self._pane_file(address)
        try:
            if path is not None and path.exists():
                pane = json.loads(path.read_text())
                pty, where = pane["ptyId"], (pane["tabId"], pane["leafId"])
            result = self._run_on(environment, ["terminal", "list", "--limit", str(LIMIT)])
            terminals = rows(result, "terminals")
        except (PortError, OSError, ValueError, KeyError, TypeError):
            return False
        if result.get("truncated"):
            return False
        return not any(t.get("handle") == terminal or (pty is not None and t.get("ptyId") == pty)
                       or (where is not None and (t.get("tabId"), t.get("leafId")) == where) for t in terminals)

    def _coordinators(self) -> list[str]:
        """The recorded address of each project's coordinator on this instance's environment (not on a machine)."""
        if self._store is None or not self._store.root.is_dir():
            return []
        out = []
        for folder in sorted(self._store.root.iterdir()):
            try:
                coord = self._store.get_coordinator(folder.name)
            except (OSError, ValueError):  # a file, or an unreadable record
                continue
            address = coord.get("address") if isinstance(coord, dict) else None
            if (isinstance(address, str) and address and "/" not in address
                    and (coord.get("environment") or "local") == self._environment):
                out.append(address)
        return out

    def _recorded_pty(self, address: str) -> str | None:
        """The `ptyId` spawn recorded for `address`; None when none was (or it cannot be read)."""
        path = self._pane_file(address)
        try:
            pty = json.loads(path.read_text())["ptyId"] if path is not None else None
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return pty if isinstance(pty, str) and pty else None

    def _snapshot(self, addresses: Iterable[str] = (), local: bool = True,
                  ptys: dict[str, str] | None = None) -> dict[str, tuple[AgentStatus, object]]:
        """address -> (status, the agent row's updatedAt) of every terminal of this instance's environment
        (with `local`) and of each machine one of `addresses` is on (`<machine>/<handle>`): one listing per
        environment. A machine that does not answer gives those addresses as unknown: a lost link is not
        proof that its lanes are gone. `ptys`, when given, gets ptyId -> handle of this environment's terminals."""
        addresses = list(addresses)
        out = self._listing(self._environment, ptys) if local else {}
        for machine in sorted({m for m, _ in map(_split, addresses) if m}):
            try:
                out.update({f"{machine}/{h}": row for h, row in self._listing(machine).items()})
            except PortError:
                theirs = [a for a in addresses if a.startswith(f"{machine}/")]
                out.update(dict.fromkeys(theirs, (AgentStatus.UNKNOWN, None)))
        return out

    def _listing(self, environment: str, ptys: dict[str, str] | None = None) -> dict[str, tuple[AgentStatus, object]]:
        """handle -> (status, the agent row's updatedAt) of every terminal of one environment; `ptys`, when
        given, gets each terminal's ptyId -> handle."""
        result = self._run_on(environment, ["terminal", "list", "--limit", str(LIMIT)])
        terminals = rows(result, "terminals")
        if result.get("truncated"):
            raise PortError(f"orca: `terminal list` gave only part of the terminals (limit {LIMIT})")
        listing = self._run_on(environment, ["agent", "list"])
        agents = {a["paneKey"]: a for a in rows(listing, "agents") if a.get("paneKey")}
        all_agents = not listing.get("truncated")
        out = {}
        for t in terminals:
            if not t.get("handle"):
                continue
            agent = agents.get(f"{t.get('tabId')}:{t.get('leafId')}")
            if ptys is not None and isinstance(t.get("ptyId"), str) and t["ptyId"]:
                ptys[t["ptyId"]] = str(t["handle"])
            out[str(t["handle"])] = (_status(t, agent, all_agents), (agent or {}).get("updatedAt"))
        return out

    def _look(self) -> tuple[Event | None, str | None]:
        """One diff of the caller's lanes, and the terminal to wait on: the only lane's, while it works."""
        lanes = caller_lanes(self._store, self.caller_address(), self._environment)
        if not lanes:
            return None, None
        addresses = [a for _, a in lanes]
        with self._seen.locked() as seen:
            snapshot = self._snapshot(addresses, local=any(_split(a)[0] is None for a in addresses))
            event = diff(seen, lanes, snapshot)
            live = [a for _, a in lanes if a in snapshot and seen.get(a, {}).get("status") != "exited"]
        working = len(live) == 1 and snapshot[live[0]][0] is AgentStatus.WORKING
        return event, live[0] if working else None

    def _turn_ended(self, address: str, seconds: float) -> bool:
        """Block until the agent's TUI is idle, `seconds` at most. False also when Orca could not say."""
        environment, terminal = self._at(address)
        try:
            result = self._run_on(environment, ["terminal", "wait", "--terminal", terminal, "--for", "tui-idle",
                                                "--timeout-ms", str(max(1, int(seconds * 1000)))], seconds + 10,
                                  any_exit=True)
        except PortError:
            return False
        wait = result.get("wait")
        return isinstance(wait, dict) and wait.get("satisfied") is True

    def _row_time(self, address: str) -> object:
        """The updatedAt of a watched lane's agent row, read before a send; None when not watched or not
        readable."""
        try:
            with self._seen.locked() as seen:
                if address not in seen:
                    return None
            machine = _split(address)[0]
            return self._snapshot([address], local=machine is None).get(address, (None, None))[1]
        except (PortError, OSError):
            return None  # never a reason not to send

    def _mark_sent(self, address: str, before: object) -> None:
        """A send starts a new turn, which may end again before anyone looks: remember it, and the row's
        time before it, so the old turn's row is not taken for the new one."""
        try:
            with self._seen.locked() as seen:
                if address in seen:
                    seen[address].update(sent=True, after=before)
        except OSError:
            pass  # the message is delivered: that must not read as a failed send

    @staticmethod
    def _unsure(e: PortError) -> PortError:
        return PortError(f"{e.reason}; the text may have arrived: check the terminal before sending again")

    def _create(self, spec: LaunchSpec, command: str, machine: str | None = None) -> str:
        """`terminal create`, giving the new terminal's address. When it may have made one without saying
        which (a timeout, no handle), the terminal of this title that was not there before is taken. On a
        machine whose Orca does not know the worktree, its clone is added there and the create tried once more."""
        environment, prefix = (machine, f"{machine}/") if machine else (self._environment, "")
        argv = ["terminal", "create", "--worktree", f"path:{spec.cwd}", "--title", spec.name, "--command", command,
                "--keep-open"]
        before = self._titled(spec, environment)
        try:
            try:
                result = self._run_on(environment, argv)
            except OrcaError as e:
                if machine is None or e.code not in NO_WORKTREE:
                    raise
                self._add_repo(machine, spec.cwd)
                before = self._titled(spec, environment)
                result = self._run_on(environment, argv)
            terminal = result.get("terminal")
            address = terminal.get("handle") if isinstance(terminal, dict) else None
            if address:
                return prefix + str(address)
            failure: PortError = PortError("orca: `terminal create` gave no terminal handle")
        except PortError as e:
            if isinstance(e, OrcaError) and e.code in NO_WORKTREE:
                if machine:
                    raise PortError(f"{e.reason}; Orca on {machine} does not take the worktree {spec.cwd}, "
                                    f"even with its clone added") from None
                raise PortError(f"{e.reason}; Orca runs terminals only in worktrees it knows: set "
                                f'`workspace = "orca-worktree"` and add the project with '
                                f"`{self._program} repo add --path <main checkout>`") from None
            if isinstance(e, _NoClone) or not _unknown_outcome(e):
                raise
            failure = e
        after = self._titled(spec, environment) if before is not None else None
        new = sorted(set(after or ()) - set(before or ()))
        if len(new) == 1:
            return prefix + new[0]
        left = f"these new terminals are titled {spec.name}: {', '.join(new)}" if new else "it may have left one"
        where = f" --environment {machine}" if machine else ""
        raise PortError(f"{failure.reason}; {left}; check `{self._program} terminal list{where}`")

    def _add_repo(self, machine: str, worktree: Path) -> None:
        """`repo add` on `machine` of the clone that `worktree` there is a worktree of. Any failure is a
        _NoClone. git's answer is its last line: run_command gives stderr with stdout."""
        try:
            res = self.run_command(machine, ["git", "-C", str(worktree), "rev-parse", "--path-format=absolute",
                                             "--git-common-dir"])
            said = res.stdout.strip()
            if res.returncode != 0 or not said:
                raise PortError(f"`git rev-parse` there: {' '.join(said.split())[:200] or f'exit {res.returncode}'}")
            common = PurePosixPath(said.splitlines()[-1])
            self._run_on(machine, ["repo", "add", "--path", str(common.parent if common.name == ".git" else common)])
        except PortError as e:
            raise _NoClone(f"orca: cannot add the clone of {worktree} on {machine}: {e.reason}") from None

    def _titled(self, spec: LaunchSpec, environment: str) -> set[str] | None:
        """The handles of spec.cwd's terminals titled spec.name; None when Orca cannot list them all."""
        try:
            result = self._run_on(environment, ["terminal", "list", "--worktree", f"path:{spec.cwd}",
                                                "--limit", str(LIMIT)])
            terminals = rows(result, "terminals")
        except PortError:
            return None
        if result.get("truncated"):
            return None
        return {str(t["handle"]) for t in terminals
                if t.get("handle") and spec.name in (t.get("title"), t.get("paneTitle"))}

    def _await_agent(self, handle: LaneHandle) -> None:
        """Return once the terminal is idle with an agent in it, or raise why not. An idle shell may satisfy
        `tui-idle` before the agent has drawn anything, so an agent seen only later is waited for again."""
        self._wait_ready(handle)
        for look in range(AGENT_POLLS):
            if look:
                self._sleep(1.0)
            if self._has_agent(handle):
                if not look:
                    return
                self._wait_ready(handle)
                if self._has_agent(handle):
                    return
                break
        raise PortError(f"orca: no agent running in {handle.address} (it did not start, or Orca does not "
                        f"see it); nothing was sent")

    def _has_agent(self, handle: LaneHandle) -> bool:
        environment, terminal = self._at(handle.address)
        terminals = rows(self._run_on(environment, ["terminal", "list", "--limit", str(LIMIT)]), "terminals")
        pane = next((f"{t.get('tabId')}:{t.get('leafId')}" for t in terminals if t.get("handle") == terminal), None)
        return pane is not None and any(a.get("paneKey") == pane
                                        for a in rows(self._run_on(environment, ["agent", "list"]), "agents"))

    def _wait_ready(self, handle: LaneHandle) -> None:
        """Wait until the agent's TUI is idle; a message sent to a booting agent can be dropped."""
        environment, terminal = self._at(handle.address)
        result = self._run_on(environment, ["terminal", "wait", "--terminal", terminal, "--for", "tui-idle",
                                            "--timeout-ms", str(int(READY_TIMEOUT * 1000))], READY_TIMEOUT + 10,
                              any_exit=True)
        wait = result.get("wait")
        wait = wait if isinstance(wait, dict) else {}
        if wait.get("satisfied") is not True:
            why = wait.get("blockedReason") or wait.get("status") or "no reason given"
            raise PortError(f"orca: the agent at {handle.address} did not get ready: {why}")
