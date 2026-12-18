"""The ports: every place where something outside the core plugs in. See docs/architecture.md.

Each port has an API version. An extension declares the versions it implements in a module-level
`API = {"Wrapper": 1, ...}`; the registry refuses any it does not speak. Methods may raise
`bosun.errors.PortError`. Hooks must not raise.
"""

from __future__ import annotations

from typing import Iterable, Protocol, runtime_checkable

from .model import (
    Event, Issue, LaneHandle, LaneRequest, LaneStatus, LaunchSpec, Lesson, Verdict, Workspace,
)

API: dict[str, int] = {
    "Tracker": 1,
    "Gate": 1,
    "Workspace": 1,
    "Harness": 1,
    "Wrapper": 1,
    "Orchestrator": 1,
    "Hook": 1,
    "Lessons": 2,
}

# Orchestrator capability flags. The core degrades on a missing flag; it never branches on a name.
PARENT_CHILD = "parent_child"
LABELS = "labels"
PERSONA_TEMPLATES = "persona_templates"
REMOTE = "remote"  # spec.machine can name another machine: the starter starts a lane there
REMOTE_REPORT = "remote_report"  # a lane on another machine reaches the starter that opened it
UI = "ui"
CAPABILITIES = frozenset({PARENT_CHILD, LABELS, PERSONA_TEMPLATES, REMOTE, REMOTE_REPORT, UI})

# A LaunchSpec label: the flag that takes the first message in argv, set by a harness whose program never
# reports that it is ready (docs/architecture.md, "The `bosun.prompt_flag` label").
PROMPT_FLAG = "bosun.prompt_flag"


@runtime_checkable
class Tracker(Protocol):
    """Optional, found with getattr: `queue() -> Queue`: the issues the owner queued, split into ready,
    in progress and waiting. A tracker without it has an empty queue.

    Optional: `drop_claim(issue_id, lane_id)` removes one lane's mark and leaves the issue claimed.

    The core calls it instead of `release` when a lane gives up its claim (a close, or an open that fails
    after its claim) on an issue that is still open while another open lane of the project holds it. It is
    not called when no other lane holds the issue (the core releases it) or when the issue is closed (the
    core leaves it alone). It must remove only that lane's mark: never reopen the issue, clear its assignee
    or touch another lane's mark. A tracker without it keeps the claim unchanged. If the core cannot read
    the issue first, it still calls `drop_claim`, then reports the error.

    Optional: `issue_prefix() -> str | None`: the prefix of the issue ids this tracker's database gives new
    issues, without a separator (`bsn` for `bsn-12`), or None when the project has no database yet.
    `set_issue_prefix(prefix) -> bool`: makes `prefix` the database's prefix and returns True, or returns
    False and changes nothing when the tracker will not (a database that already holds issues). The core
    uses them to make the project key the prefix (`bosun project init`, `bosun doctor`); a tracker without
    them is left alone.

    Optional, for `bosun doctor` and `coordinator start`: `check()` is a cheap, time-bounded read that
    raises PortError (first error line) when the tracker cannot be read here; `backup_problem() -> str |
    None` says why its issues are not backed up off this machine (no remote), None when they are or it
    cannot tell. A tracker without them is not checked."""

    def ready(self) -> list[Issue]: ...
    def get(self, issue_id: str) -> Issue: ...
    def claim(self, issue_id: str, lane_id: str) -> None: ...
    def release(self, issue_id: str) -> None: ...
    def close(self, issue_id: str, reason: str) -> None: ...
    def comment(self, issue_id: str, text: str) -> None: ...


@runtime_checkable
class Gate(Protocol):
    """Runs before anything is created. DEFER means try again later; DENY means don't."""

    def check(self, request: LaneRequest) -> Verdict: ...


@runtime_checkable
class WorkspaceProvider(Protocol):
    def create(self, request: LaneRequest) -> Workspace: ...
    def remove(self, workspace: Workspace, force: bool = False) -> None: ...
    def list(self) -> list[Workspace]: ...


@runtime_checkable
class Harness(Protocol):
    """Turns a request into the command for one agent program. A tier's "harness:model" names the
    harness that runs it; the harness gets the whole tier table and launches only its own tiers.

    Optional, found with getattr (not part of the port's API version):
    `default_tiers() -> {tier: "harness:model" | "none"}`: the tiers a project gets when this is the
    machine's default harness and the project does not set them; `requires() -> [program]`: programs
    that must be on PATH (`bosun doctor`); `skill_dirs() -> [Path]`: where this agent program reads
    skills (`bosun install`); `trust_problem(repo) -> str | None`: an owner action when an agent there
    would stop at a folder-trust prompt; `simplifier() -> str`: whether its lanes get a code-simplifier
    agent for the pre-PR simplification pass, in a few words (`enabled`, `not enabled`; `bosun doctor`).
    `unattended() -> Harness`: a copy whose agents refuse what would stop at a permission prompt, whatever
    the lane policy; the ratchet's coordinator and lanes run on it. Without it they may stop at a prompt
    (`bosun` warns when it starts one).

    Optional, found with getattr: `inbox(request, workspace) -> bool`: True when the program `launch`
    starts for this request reads its lane's inbox, `<workspace>/.bosun/lanes/<lane>/inbox/`. The core
    then records the lane's delivery as `inbox` and `lane send` writes each message there as one file,
    `<name>.md`, in place by rename (so a reader never sees half of one). The reader claims a message by
    renaming it into `inbox/delivered/` before it reads it, and hands it to its agent; a message it cannot
    rename is not its own (bosun took it back to type it). Hidden files (`.*`) are not messages.
    Without it, or False, the lane's delivery is `terminal`: messages are typed (`Orchestrator.send`).

    Optional class attribute `inbox_queues = True`: the reader claims a message at once but its agent gets it
    only when a turn starts (after the current one). The reader then writes the seen marker
    `inbox/delivered/.<name>.seen`, and a report counts as the answer only when newer than that. A reader that
    hands a message to its agent when it claims it needs no marker: its claim is the seen time."""

    def tiers(self) -> dict[str, str]: ...  # tier -> model this harness uses for it
    def launch(self, request: LaneRequest, persona: str, task: str, workspace: Workspace) -> LaunchSpec: ...
    def resume(self, handle: LaneHandle) -> LaunchSpec | None: ...


@runtime_checkable
class Wrapper(Protocol):
    """Changes how a lane is launched (sandbox, nix shell, env). Applied in configured order;
    torn down in reverse."""

    def prepare(self, request: LaneRequest, workspace: Workspace) -> None: ...
    def wrap(self, spec: LaunchSpec, request: LaneRequest, workspace: Workspace) -> LaunchSpec: ...
    def teardown(self, lane_id: str) -> None: ...


@runtime_checkable
class Orchestrator(Protocol):
    """Starts, messages, watches and stops terminals.

    Optional, found with getattr on the registered factory (a class's `requires` staticmethod, so no
    instance is built): `requires() -> [program]`: programs that must be on PATH for it to be usable
    here. With no `orchestrator` configured, the default is the first registered one that declares it
    and has all its programs on PATH; one that declares nothing is never the default.
    With several usable, the first by name (alphabetical) wins; set `orchestrator` to choose.

    Optional, found the same way: `workspaces() -> [name]`: the Workspace providers whose workspaces it
    can run lanes in, the preferred first. With no `workspace` configured the first is used (git-worktree
    when it declares nothing); `doctor` warns when the configured one is not among them.

    Optional on the registered factory: `never_default = True`: never the default, whatever is on PATH
    (an adapter that cannot run a lane yet); setting `orchestrator` still chooses it.

    Optional on an instance: `read_file(machine, path) -> str | None`: the text of a file on another
    machine, `path` absolute or relative to the home folder there; None when there is no such file. The
    core reads that machine's bosun config with it before it places a lane there (its opt-in); without it
    no lane is placed on another machine. `bosun lane wait` reads a lane's report there with it (an
    absolute path) when that lane's turn ends. It raises PortError when the machine cannot be reached or the file cannot be
    read, and must not block indefinitely (time out and raise PortError).

    Optional on an instance, for `bosun doctor`: `machines() -> [name]`: the machines it can place lanes
    on, as `--machine` names them (PortError when it cannot list them); `machine_status(machine) ->
    (shown, warning?)`: what it knows of one (a version), and why it is a problem (a version gap), PortError
    when the machine does not answer. Both must not block indefinitely.

    Optional on an instance, for a workspace on another machine (`bosun lane open --machine`); without
    them no lane is opened there:
    `run_command(machine, argv, timeout=60.0) -> CommandResult`: run `argv` (no shell) in the home folder
    of `machine`, with the PATH a login shell there gets, and give its exit code and output. A program not
    found there gives returncode 127. It may cap `timeout` (an adapter says to what); a command that does not finish
    in time, a machine it cannot reach and output it can give only in part raise PortError.
    `write_file(machine, path, text)`: write a file there (an absolute path, or one from the home folder),
    making its folders; PortError when it cannot. It must not block indefinitely (time out and raise
    PortError).

    Optional on an instance, for `bosun doctor`: `repo_problem(repo) -> str | None`: why the orchestrator
    does not know the project's repo (with the command that adds it), None when it does. PortError when it
    cannot ask; it must not block indefinitely."""

    def capabilities(self) -> frozenset[str]: ...
    def spawn(self, spec: LaunchSpec) -> LaneHandle: ...
    def send(self, handle: LaneHandle, text: str) -> None: ...
    def next_event(self, timeout: float | None = None) -> Event | None: ...
    def list(self) -> list[LaneStatus]: ...
    def stop(self, handle: LaneHandle) -> None: ...
    def install_persona(self, role: str, tier: str, text: str, argv: Iterable[str]) -> str | None: ...


@runtime_checkable
class Hook(Protocol):
    def on_event(self, event: Event) -> None: ...


@runtime_checkable
class Lessons(Protocol):
    """One project's lessons store, built from that project's `lessons` setting. `search` gives at most
    `limit` matching notes (a body may be an excerpt), `read` one note whole (None: no such note),
    `record` stores a new note and gives its id (PortError when one with that title exists).

    Optional, for `bosun doctor`: `check()` is a cheap, time-bounded probe that raises PortError (first
    error line) when the store does not run here. A store without it is not probed."""
    def search(self, query: str, limit: int = 5) -> list[Lesson]: ...
    def read(self, lesson_id: str) -> Lesson | None: ...
    def record(self, lesson: Lesson) -> str: ...


PORTS: dict[str, type] = {
    "Tracker": Tracker,
    "Gate": Gate,
    "Workspace": WorkspaceProvider,
    "Harness": Harness,
    "Wrapper": Wrapper,
    "Orchestrator": Orchestrator,
    "Hook": Hook,
    "Lessons": Lessons,
}
