"""Commands and files on a paired machine, through one helper terminal per machine.

Orca has no exec or file-read command for a paired server, so each machine (a saved Orca environment)
gets one long-lived terminal titled `bosun-exec`, running `exec /bin/sh` in the folder workspace
`~/.local/share/bosun` there. A call types one line into it and reads the answer back by cursor:

    printf '%s-%s\\n' BOSUN-BEGIN <nonce>; { sh -c "$(printf %s '<script, base64>' | base64 -d)" </dev/null 2>&1;
    printf '\\n%s' "$?"; } | gzip | base64; printf '%s-%s\\n' BOSUN-END <nonce>

The typed line holds only base64 and fixed text, so no argv or file content is ever read by a shell's
line editor, and the echo of it never holds a marker (`printf '%s-%s'` joins them only in the output).
The output and the exit code travel gzip+base64, so nothing a command prints can look like a marker.
One call at a time per machine (a lock in the state folder). A call that times out closes the helper,
which kills what it ran; the next call makes a new one (a shell start takes seconds, so it is kept open)."""

from __future__ import annotations

import base64
import binascii
import gzip
import json
import secrets
import shlex
import threading
import zlib
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import quote

from bosun.errors import PortError
from bosun.fsutil import atomic_write, locked
from bosun.model import CommandResult

TITLE = "bosun-exec"
WORKSPACE = ".local/share/bosun"  # the helper's folder workspace, under the home folder there
EXEC_MAX = 600.0  # seconds: run_command's timeout is capped here
FILE_TIMEOUT = 120.0  # seconds a read_file or write_file may take in all
READY_TIMEOUT = 60.0  # seconds a new helper's shell gets to answer
PING_EVERY = 5.0  # seconds between pings while a new helper's shell starts
POLL = 0.25  # seconds between reads while a command runs
PAGE = 2000  # lines per `terminal read`
CHUNK = 12000  # base64 characters of file content per typed line (a 20 KB line was seen to work)
GONE = ("terminal_not_found", "terminal_gone", "terminal_handle_stale")
MISSING = 66  # read_file's exit code for a file that is not there


class Remote:
    """`run_command`, `read_file` and `write_file` on a paired machine. `run(environment, argv, timeout,
    any_exit)` is the adapter's `run_orca` for that environment; `root` the state folder (None: the
    helper's handle is kept in memory only)."""

    def __init__(self, run: Callable[..., dict], root: Path | None, sleep: Callable[[float], None],
                 clock: Callable[[], float], program: str) -> None:
        self._run, self._root, self._sleep, self._clock, self._program = run, root, sleep, clock, program
        self._handles: dict[str, str] = {}
        self._mutex = threading.Lock()

    def run_command(self, machine: str, argv: list[str], timeout: float = 60.0) -> CommandResult:
        """ARGV in the home folder there, with the helper's PATH (its login shell's). stdout and stderr come
        back together, as stdout. A program not found gives 127; a timeout, at most EXEC_MAX, raises."""
        if not argv:
            raise PortError("orca: run_command needs a program")
        code, out = self._call(machine, f'cd "$HOME" && exec {shlex.join(argv)}', min(timeout, EXEC_MAX))
        return CommandResult(code, _text(out, f"the output of {argv[0]} on {machine}"))

    def read_file(self, machine: str, path: str) -> str | None:
        """The text of `path` there (absolute, or from the home folder); None when there is no such file."""
        script = f'cd "$HOME" && {{ [ -e {shlex.quote(path)} ] || exit {MISSING}; }} && exec cat -- {shlex.quote(path)}'
        code, out = self._call(machine, script, FILE_TIMEOUT)
        if code == MISSING:
            return None
        if code != 0:
            raise PortError(f"orca: cannot read {path} on {machine}: {_why(out)}")
        return _text(out, f"{path} on {machine}")

    def write_file(self, machine: str, path: str, text: str) -> None:
        """Write `text` to `path` there (absolute, or from the home folder), making its folders: the content
        goes gzip+base64 to a temporary file in CHUNK-sized lines, then is unpacked and moved into place."""
        deadline = self._clock() + FILE_TIMEOUT
        data = base64.b64encode(gzip.compress(text.encode())).decode()
        tmp = f'"${{TMPDIR:-/tmp}}/bosun-write-{secrets.token_hex(8)}"'
        target = shlex.quote(path)
        steps = [f": > {tmp}"] + [f"printf %s '{data[i:i + CHUNK]}' >> {tmp}" for i in range(0, len(data), CHUNK)]
        steps.append(f'cd "$HOME" && mkdir -p -- "$(dirname -- {target})" && base64 -d < {tmp} | gunzip > '
                     f'{target}.bosun-tmp && mv -f -- {target}.bosun-tmp {target}; s=$?; rm -f {tmp}; exit $s')
        for step in steps:
            code, out = self._call(machine, step, max(1.0, deadline - self._clock()))
            if code != 0:
                raise PortError(f"orca: cannot write {path} on {machine}: {_why(out)}")

    # -- one call ----------------------------------------------------------

    def _call(self, machine: str, script: str, timeout: float) -> tuple[int, bytes]:
        """Run `script` with `sh -c` in the machine's helper: its exit code and its output (stdout and
        stderr together)."""
        with self._lock(machine):
            deadline = self._clock() + max(1.0, timeout)
            handle, cursor = self._helper(machine, deadline)
            nonce = secrets.token_hex(8)
            encoded = base64.b64encode(script.encode()).decode()
            self._send(machine, handle,
                       f"printf '%s-%s\\n' BOSUN-BEGIN {nonce}; {{ sh -c \"$(printf %s '{encoded}' | base64 -d)\" "
                       f"</dev/null 2>&1; printf '\\n%s' \"$?\"; }} | gzip | base64; printf '%s-%s\\n' BOSUN-END {nonce}")
            lines = self._await(machine, handle, cursor, f"BOSUN-END-{nonce}", deadline)
            if lines is None:
                self._close(machine, handle)
                raise PortError(f"orca: no answer from the helper on {machine} in time; it was closed (and what "
                                f"it ran with it), the next call opens a new one")
        try:
            start = lines.index(f"BOSUN-BEGIN-{nonce}") + 1
            payload = gzip.decompress(base64.b64decode("".join(lines[start:-1]), validate=True))
            out, _, code = payload.rpartition(b"\n")
            return int(code), out
        except (ValueError, binascii.Error, EOFError, OSError, zlib.error):
            raise PortError(f"orca: the helper on {machine} gave unreadable output (are gzip and base64 on "
                            f"its PATH?)") from None

    def _await(self, machine: str, handle: str, cursor: object, marker: str, deadline: float) -> list[str] | None:
        """The output lines from `cursor` up to the line `marker`; None once the deadline has passed."""
        lines: list[str] = []
        while True:
            cursor, page, more = self._read(machine, handle, cursor)
            lines += page
            if marker in lines:
                return lines[:lines.index(marker) + 1]
            if more:
                continue
            if self._clock() >= deadline:
                return None
            self._sleep(POLL)

    def _read(self, machine: str, handle: str, cursor: object) -> tuple[object, list[str], bool]:
        """One `terminal read` from `cursor`: the next cursor, the lines, and whether more are there now."""
        terminal = self._run(machine, ["terminal", "read", "--terminal", handle, "--cursor", str(cursor),
                                       "--limit", str(PAGE)]).get("terminal")
        if not isinstance(terminal, dict) or not isinstance(terminal.get("tail"), list):
            raise PortError(f"orca: `terminal read` gave no output for the helper on {machine}")
        if terminal.get("truncated"):
            self._close(machine, handle)
            raise PortError(f"orca: the helper's output on {machine} was no longer all there; it was closed")
        if terminal.get("status") == "exited":
            self._close(machine, handle)
            raise PortError(f"orca: the helper on {machine} exited; the next call opens a new one")
        nxt = terminal.get("nextCursor")
        if nxt is None:
            raise PortError(f"orca: the helper on {machine} has no line cursor to read by")
        more = bool(terminal.get("limited")) and nxt != terminal.get("latestCursor") and nxt != cursor
        return nxt, [str(line).strip() for line in terminal["tail"]], more

    def _send(self, machine: str, handle: str, line: str) -> None:
        result = self._run(machine, ["terminal", "send", "--terminal", handle, f"--text={line}", "--enter"],
                           any_exit=True)
        sent = result.get("send")
        if isinstance(sent, dict) and sent.get("accepted") is False:
            raise PortError(f"orca: the helper on {machine} did not take the input: "
                            f"{sent.get('refusedReason') or 'no reason given'}")

    # -- the helper --------------------------------------------------------

    def _helper(self, machine: str, deadline: float) -> tuple[str, object]:
        """The machine's helper and the cursor at the end of its output: the one recorded if Orca still
        has it, else a new one."""
        handle = self._recorded(machine)
        if handle:
            try:
                cursor = self._end(machine, handle)
            except PortError as e:
                if getattr(e, "code", None) not in GONE:
                    raise
            else:
                if cursor is not None:
                    return handle, cursor
            self._forget(machine)
        return self._create(machine, deadline)

    def _end(self, machine: str, handle: str) -> object:
        """The cursor after what the helper has printed so far; None when its shell has exited."""
        terminal = self._run(machine, ["terminal", "read", "--terminal", handle, "--limit", "1"]).get("terminal")
        terminal = terminal if isinstance(terminal, dict) else {}
        if terminal.get("status") == "exited":
            return None
        cursor = terminal.get("latestCursor", terminal.get("nextCursor"))
        if cursor is None:
            raise PortError(f"orca: the helper on {machine} has no line cursor to read by")
        return cursor

    def _create(self, machine: str, deadline: float) -> tuple[str, object]:
        """A new helper in the folder workspace, once its shell answers a ping (sent again every PING_EVERY
        seconds: what was typed before the shell started may be lost)."""
        folder = self._workspace(machine)
        result = self._run(machine, ["terminal", "create", "--worktree", f"path:{folder}", "--title", TITLE,
                                     "--command", "exec /bin/sh", "--keep-open"])
        terminal = result.get("terminal")
        handle = terminal.get("handle") if isinstance(terminal, dict) else None
        if not handle:
            raise PortError(f"orca: `terminal create` gave no handle for the helper on {machine}")
        handle = str(handle)
        self._record(machine, handle)
        ready = min(deadline, self._clock() + READY_TIMEOUT)
        while self._clock() < ready:
            cursor = self._end(machine, handle)
            if cursor is None:
                break
            nonce = secrets.token_hex(8)
            self._send(machine, handle, f"printf '%s-%s\\n' BOSUN-READY {nonce}")
            if self._await(machine, handle, cursor, f"BOSUN-READY-{nonce}", min(ready, self._clock() + PING_EVERY)):
                cursor = self._end(machine, handle)
                if cursor is not None:
                    return handle, cursor
        self._close(machine, handle)
        raise PortError(f"orca: the new helper terminal on {machine} did not answer; it was closed")

    def _workspace(self, machine: str) -> str:
        """The path there of the folder workspace `~/.local/share/bosun`, from `repo list`."""
        repos = self._run(machine, ["repo", "list"]).get("repos")
        found = [str(r["path"]) for r in repos or () if isinstance(r, dict)
                 and str(r.get("path") or "").rstrip("/").endswith("/" + WORKSPACE)]
        if not found:
            raise PortError(f"orca: {machine} has no folder workspace ~/{WORKSPACE} for bosun's helper terminal; "
                            f"there, `mkdir -p ~/{WORKSPACE}`, then here `{self._program} repo add --path "
                            f"<its absolute path> --kind folder --environment {machine}`")
        return found[0]

    def _close(self, machine: str, handle: str) -> None:
        self._forget(machine)
        with suppress(PortError):  # already gone, or Orca does not answer: either way it is not used again
            self._run(machine, ["terminal", "close", "--terminal", handle, "--tab"])

    # -- the record --------------------------------------------------------

    def _file(self, machine: str) -> Path | None:
        return None if self._root is None else self._root / "orca" / f"exec-{quote(machine, safe='')}.json"

    @contextmanager
    def _lock(self, machine: str) -> Iterator[None]:
        path = self._file(machine)
        with self._mutex, (locked(path) if path is not None else nullcontext()):
            yield

    def _recorded(self, machine: str) -> str | None:
        path = self._file(machine)
        if path is None:
            return self._handles.get(machine)
        try:
            return str(json.loads(path.read_text())["handle"]) or None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _record(self, machine: str, handle: str) -> None:
        self._handles[machine] = handle
        path = self._file(machine)
        if path is not None:
            atomic_write(path, json.dumps({"handle": handle}) + "\n")

    def _forget(self, machine: str) -> None:
        self._handles.pop(machine, None)
        path = self._file(machine)
        if path is not None:
            path.unlink(missing_ok=True)


def _text(data: bytes, what: str) -> str:
    try:
        return data.decode()
    except UnicodeDecodeError:
        raise PortError(f"orca: {what} is not UTF-8 text") from None


def _why(data: bytes) -> str:
    """The start of a failed command's output, for an error message."""
    return data.decode(errors="replace")[:200].strip()
