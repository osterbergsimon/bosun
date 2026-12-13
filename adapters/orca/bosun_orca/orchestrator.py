"""Orchestrator over `orca-ide`. Every call goes through an injectable runner (argv -> OrcaResult).

The program is `orca-ide`, never `orca`: on Linux `orca` is the GNOME screen reader. JSON shapes are
those of Orca 1.4.308."""

from __future__ import annotations

import json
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


def run_orca(runner: Runner, argv: list[str], timeout: float = TIMEOUT) -> dict:
    """The one way the adapter calls Orca: run `orca-ide ARGV... --environment local --json` and give the
    `result` of its `{ok, result, error}` answer. Anything else is a PortError (OrcaError, with
    `error.code`, when Orca says why)."""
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
    if res.returncode != 0:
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
    """The first slice: `list` and `stop`. `spawn`, `send` and `next_event` raise PortError.

    Only this machine's own Orca: every call pins it, whatever ORCA_ENVIRONMENT or ORCA_PAIRING_CODE say.

    Orca has no labels on terminals and no parent between them, so `list` gives every terminal of this
    Orca, with an empty lane id and no labels; the core matches them by address (the terminal handle)."""

    never_default = True  # until it can start, message and wait for a lane (bosun-ero.13, .14)

    @staticmethod
    def requires() -> list[str]:
        """Programs that must be on PATH for this to be usable (read off the class, no instance)."""
        return [PROGRAM]

    def __init__(self, runner: Runner | None = None) -> None:
        self._runner = runner or subprocess_runner

    # -- Orchestrator port -------------------------------------------------

    def capabilities(self) -> frozenset[str]:
        return frozenset()

    def spawn(self, spec: LaunchSpec) -> LaneHandle:
        raise _not_built("starting a lane", "bosun-ero.13")

    def send(self, handle: LaneHandle, text: str) -> None:
        raise _not_built("sending to a lane", "bosun-ero.13")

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

    def _run(self, argv: list[str]) -> dict:
        return run_orca(self._runner, argv)

    @staticmethod
    def _rows(result: dict, key: str) -> list[dict]:
        return rows(result, key)
