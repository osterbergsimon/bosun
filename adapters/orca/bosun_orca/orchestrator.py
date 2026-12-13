"""Orchestrator over `orca-ide`. Every call goes through an injectable runner (argv -> OrcaResult).

The program is `orca-ide`, never `orca`: on Linux `orca` is the GNOME screen reader. JSON shapes are
those of Orca 1.4.308."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from dataclasses import dataclass
from typing import Callable, Iterable

from bosun.errors import PortError
from bosun.model import AgentStatus, Event, LaneHandle, LaneStatus, LaunchSpec

PROGRAM = "orca-ide"
TIMEOUT = 30.0  # seconds per call: a hung Orca must not hang bosun
LIMIT = 10000  # `terminal list` gives 200 rows unless asked for more
# Orca's error codes for a terminal that no longer exists: stopping it is done. Not
# terminal_handle_stale: the terminal may still run under a new handle.
GONE = ("terminal_not_found", "terminal_gone")
BLOCKED = "agent_prompt_blocked"  # Orca refuses a prompt while the agent shows a permission or trust menu
READY_TIMEOUT = 60.0  # seconds `terminal wait` gives a starting agent
SUBMIT_WAIT = 10  # seconds `terminal send` watches for the turn to start; it never resends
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


def subprocess_runner(argv: list[str], timeout: float) -> OrcaResult:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise PortError(f"orca: `{PROGRAM}` not found on PATH") from None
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


def _not_built(what: str, issue: str) -> PortError:
    return PortError(f"orca: {what} is not built yet ({issue})")


def _status(terminal: dict, agent: dict | None, all_agents: bool) -> AgentStatus:
    connected = terminal.get("connected") is True
    if not connected and terminal.get("exitCause"):
        return AgentStatus.EXITED
    if agent is not None:
        return AGENT_STATES.get(str(agent.get("state")), AgentStatus.UNKNOWN)
    # No row means no agent only when Orca listed every agent.
    return AgentStatus.IDLE if connected and all_agents else AgentStatus.UNKNOWN


def run_orca(runner: Runner, argv: list[str], timeout: float = TIMEOUT, any_exit: bool = False) -> dict:
    """The one way the adapter calls Orca: run `orca-ide ARGV... --environment local --json` and give the
    `result` of its `{ok, result, error}` answer. Anything else is a PortError (OrcaError, with
    `error.code`, when Orca says why). `any_exit`: give the result of an `ok: true` answer whatever the
    exit status, for `terminal wait` and `send`, which exit 1 to say no and put why in the result."""
    what = f"`{PROGRAM} {' '.join(argv[:2])}`"
    res = runner([PROGRAM, *argv, "--environment", "local", "--json"], timeout)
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


class OrcaOrchestrator:
    """`spawn`, `send`, `list` and `stop`. `next_event` raises PortError.

    Only this machine's own Orca: every call pins it, whatever ORCA_ENVIRONMENT or ORCA_PAIRING_CODE say.

    Orca has no labels on terminals and no parent between them, so `list` gives every terminal of this
    Orca, with an empty lane id and no labels; the core matches them by address (the terminal handle)."""

    never_default = True  # until it can also wait for a lane (bosun-ero.14)

    @staticmethod
    def requires() -> list[str]:
        """Programs that must be on PATH for this to be usable (read off the class, no instance)."""
        return [PROGRAM]

    def __init__(self, runner: Runner | None = None) -> None:
        self._runner = runner or subprocess_runner
        self._undelivered: dict[str, str] = {}  # address -> why spawn's first message did not arrive

    # -- Orchestrator port -------------------------------------------------

    def capabilities(self) -> frozenset[str]:
        return frozenset()

    def spawn(self, spec: LaunchSpec) -> LaneHandle:
        """`terminal create` in the Orca worktree at spec.cwd, running the shell-quoted `env K=V... argv`
        (the CLI has no env flag); then `terminal wait --for tui-idle`; then the task with `terminal send`.
        `--keep-open` so a lane outlives an Orca worker that started it. Once Orca has given a terminal,
        spawn returns its handle whatever happens next: the failure is kept for `undelivered(handle)`."""
        if spec.machine is not None:
            raise PortError(f"orca: starts lanes on this machine only, not on {spec.machine}")
        argv = list(spec.argv)
        if spec.env:
            argv = ["env", *(f"{k}={v}" for k, v in spec.env.items()), *argv]
        try:
            result = self._run(["terminal", "create", "--worktree", f"path:{spec.cwd}", "--title", spec.name,
                                "--command", shlex.join(argv), "--keep-open"])
        except OrcaError as e:
            raise PortError(f"{e.reason}; Orca runs terminals only in worktrees it knows: set "
                            f'`workspace = "orca-worktree"` and add the project with '
                            f"`orca-ide repo add --path <main checkout>`") from None
        terminal = result.get("terminal")
        address = terminal.get("handle") if isinstance(terminal, dict) else None
        if not address:
            raise PortError("orca: `terminal create` gave no terminal handle; check `orca-ide terminal list`")
        handle = LaneHandle(lane_id=spec.labels.get("bosun.lane") or spec.name, address=str(address))
        if spec.task:
            try:
                self._wait_ready(handle)
                self.send(handle, spec.task)
            except PortError as e:
                self._undelivered[handle.address] = e.reason
        return handle

    def undelivered(self, handle: LaneHandle) -> str | None:
        """Why spawn's first message did not reach this terminal, or None (delivered, or there was
        none). Optional; not part of the port: the caller records the handle first, then asks."""
        return self._undelivered.get(handle.address)

    def send(self, handle: LaneHandle, text: str) -> None:
        """`terminal send --text=T --enter --wait-submit S`. Accepted input is sent: a turn Orca did not see
        start is no error, since sending again could give the agent the message twice. `--text=` because
        Orca reads a separate value that starts with `--` as another flag."""
        blocked = (f"orca: {BLOCKED}: the agent at {handle.address} shows a permission or trust menu; answer "
                   f"it in that terminal, check what arrived, then send again")
        try:
            result = self._run(["terminal", "send", "--terminal", handle.address, f"--text={text}", "--enter",
                                "--wait-submit", str(SUBMIT_WAIT)], any_exit=True)
        except OrcaError as e:
            if BLOCKED in (e.code or "") or BLOCKED in e.reason:
                raise PortError(blocked) from None
            raise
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

    def caller_address(self) -> str | None:
        """The Orca terminal this process runs in, or None. Optional; not part of the port."""
        return os.environ.get("ORCA_TERMINAL_HANDLE") or None

    def next_event(self, timeout: float | None = None) -> Event | None:
        raise _not_built("waiting for a lane", "bosun-ero.14")

    def list(self) -> list[LaneStatus]:
        """`terminal list` joined to `agent list` on the pane: an agent's `paneKey` is its terminal's
        `<tabId>:<leafId>`. A list Orca cut short is an error: a missing terminal reads as gone."""
        result = self._run(["terminal", "list", "--limit", str(LIMIT)])
        terminals = self._rows(result, "terminals")
        if result.get("truncated"):
            raise PortError(f"orca: `terminal list` gave only part of the terminals (limit {LIMIT})")
        listing = self._run(["agent", "list"])
        agents = {a["paneKey"]: a for a in self._rows(listing, "agents") if a.get("paneKey")}
        all_agents = not listing.get("truncated")
        out = []
        for t in terminals:
            if not t.get("handle"):
                continue
            agent = agents.get(f"{t.get('tabId')}:{t.get('leafId')}")
            out.append(LaneStatus(LaneHandle("", str(t["handle"])), _status(t, agent, all_agents)))
        return out

    def stop(self, handle: LaneHandle) -> None:
        """`terminal close --terminal <h> --tab`. A terminal Orca no longer has counts as stopped."""
        try:
            self._run(["terminal", "close", "--terminal", handle.address, "--tab"])
        except OrcaError as e:
            if e.code not in GONE:
                raise

    def install_persona(self, role: str, tier: str, text: str, argv: Iterable[str]) -> str | None:
        return None  # no persona_templates

    # -- internals ---------------------------------------------------------

    def _run(self, argv: list[str], timeout: float = TIMEOUT, any_exit: bool = False) -> dict:
        return run_orca(self._runner, argv, timeout, any_exit)

    def _wait_ready(self, handle: LaneHandle) -> None:
        """Wait until the agent's TUI is idle; a message sent to a booting agent can be dropped."""
        result = self._run(["terminal", "wait", "--terminal", handle.address, "--for", "tui-idle",
                            "--timeout-ms", str(int(READY_TIMEOUT * 1000))], READY_TIMEOUT + 10, any_exit=True)
        wait = result.get("wait")
        wait = wait if isinstance(wait, dict) else {}
        if wait.get("satisfied") is not True:
            why = wait.get("blockedReason") or wait.get("status") or "no reason given"
            raise PortError(f"orca: the agent at {handle.address} did not get ready: {why}")

    @staticmethod
    def _rows(result: dict, key: str) -> list[dict]:
        return rows(result, key)
