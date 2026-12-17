"""Data passed between the core and the ports. Frozen: a step changes data by returning a new value."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Mapping

from .errors import PortError


ROLES = ("coordinator", "builder", "frontend-builder", "team-lead", "reviewer", "design-reviewer", "debugger", "scout")
TIERS = ("swift", "standard", "deep", "top", "team")
# What a lane works in, set by its persona's `workspace:` frontmatter. branch: a new worktree on a new
# branch; commit: a detached worktree at the commit under review; none: the main checkout, read-only.
WORKSPACE_MODES = ("branch", "commit", "none")


def split_model(value: object) -> tuple[str, str]:
    """"harness:model" -> (harness, model); ("", "") for anything else."""
    harness, _, model = value.partition(":") if isinstance(value, str) else ("", "", "")
    return (harness, model) if harness and model else ("", "")


def tiers_of(table: Mapping[str, str], name: str) -> dict[str, str]:
    """Harness `name`'s part of a tier table: tier -> model."""
    split = {tier: split_model(entry) for tier, entry in table.items()}
    return {tier: model for tier, (harness, model) in split.items() if harness == name}


@dataclass(frozen=True)
class Issue:
    id: str
    title: str
    body: str = ""
    labels: tuple[str, ...] = ()
    status: str = "open"
    type: str = ""  # tracker issue type ("task", "epic", ...); "" when the tracker does not say
    priority: int = 2  # 0 (highest) .. 4
    # The tracker's own key/values on the issue; the core only reads them.
    metadata: Mapping[str, object] = field(default_factory=dict, hash=False)

    @property
    def on_done(self) -> str:
        """The owner's instruction for a queued item: only an exact `merge` is one; else ask."""
        return "merge" if self.metadata.get("on_done") == "merge" else "stop-and-ask"


@dataclass(frozen=True)
class Queue:
    """The owner's queue (docs/architecture.md), each part in the order to work it."""

    ready: tuple[Issue, ...] = ()
    in_progress: tuple[Issue, ...] = ()
    waiting: tuple[Issue, ...] = ()  # queued and open, but blocked or deferred


# The bash denies `net_commands = false` adds (docs/architecture.md, Lane policy).
NET_COMMAND_DENIES = ("curl *", "wget *", "nc *", "ssh *", "scp *")


@dataclass(frozen=True)
class Policy:
    """What a lane may do, from its role's built-in defaults and the machine and project config. The core
    builds it on the request; a harness translates it into its own rules. It holds honest agents, not a
    hostile one: patterns miss interpreters, absolute paths and shell wrappers."""
    write: tuple[str, ...] = ()  # path globs file tools may change; tokens {workspace}, {lane}, {tmp}
    read_deny: tuple[str, ...] = ()  # path globs never read
    web: str | tuple[str, ...] = "*"  # "*", "none", or allowed domains
    web_deny: tuple[str, ...] = ()  # denied domains or URLs (for example example.com, *.example.org)
    bash_allow: tuple[str, ...] = ()  # command globs pre-approved
    bash_deny: tuple[str, ...] = ()  # command globs denied; they beat the allows
    net_commands: bool = True  # off adds NET_COMMAND_DENIES to bash_deny when the core builds the policy

    def __post_init__(self) -> None:
        for key in ("write", "read_deny", "web_deny", "bash_allow", "bash_deny"):
            value = getattr(self, key)
            if not isinstance(value, tuple):
                object.__setattr__(self, key, tuple(value))
        if isinstance(self.web, list):
            object.__setattr__(self, "web", tuple(self.web))


@dataclass(frozen=True)
class LaneRequest:
    project: str
    issue: str
    role: str
    tier: str
    lane_id: str
    brief: Path | None = None
    parent: "LaneHandle | None" = None
    workspace: str = "branch"  # one of WORKSPACE_MODES
    commit: str | None = None  # the commit under review; set exactly when workspace is "commit"
    machine: str | None = None  # the machine to place the lane on, as the orchestrator names it; None: here
    base: str | None = None  # the branch a new branch is cut from (a ratchet lane: the away branch); None: the default
    model: str | None = None  # the "harness:model" the owner named (wins over the tier's); None: the tier's mapping
    policy: Policy = field(default_factory=Policy)  # the role policy built from config and defaults

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise ValueError(f"unknown role {self.role!r}; one of {', '.join(ROLES)}")
        if self.tier not in TIERS:
            raise ValueError(f"unknown tier {self.tier!r}; one of {', '.join(TIERS)}")
        if self.workspace not in WORKSPACE_MODES:
            raise ValueError(f"unknown workspace {self.workspace!r}; one of {', '.join(WORKSPACE_MODES)}")
        if (self.workspace == "commit") != bool(self.commit):
            raise ValueError("a commit workspace needs the commit under review, and only it takes one")

    def first_message(self, task: str) -> str:
        """What a harness asks the session first: to read its brief, or else the task itself."""
        return f"Read {self.brief} and do what it says." if self.brief else task


def resolve_model(table: Mapping[str, str], name: str, request: LaneRequest) -> str:
    """The model harness `name` runs `request` on: its own `model`, else its tier's. PortError when
    that is not one of `name`'s."""
    a_model = f"{'an' if name[0] in 'aeiou' else 'a'} {name} model"
    if request.model is not None:
        harness, model = split_model(request.model)
        if harness != name:
            raise PortError(f"{name}: {request.model!r} is not {a_model}")
        return model
    model = tiers_of(table, name).get(request.tier)
    if model is None:
        entry = table.get(request.tier, "none")
        raise PortError(f"{name}: tier {request.tier!r} is mapped to {entry!r}, not {a_model}")
    return model


@dataclass(frozen=True)
class Workspace:
    path: Path
    branch: str
    base: str
    machine: str | None = None  # None: this computer
    created: bool = False  # made by this run, so it may be removed when the open fails
    mode: str = "branch"  # one of WORKSPACE_MODES; branch is "" unless mode is "branch"
    commit: str | None = None  # mode "commit": the full sha checked out (detached)


@dataclass(frozen=True)
class LaunchSpec:
    """How to start a lane's program. Wrappers return a changed copy; they never start anything."""

    argv: tuple[str, ...]
    cwd: Path
    name: str
    env: Mapping[str, str] = field(default_factory=dict)
    files: Mapping[str, str] = field(default_factory=dict)  # path -> content, placed before start
    labels: Mapping[str, str] = field(default_factory=dict)
    machine: str | None = None
    template: str | None = None  # persona template name, when the orchestrator has persona_templates
    task: str = ""  # the first message
    parent: "LaneHandle | None" = None  # the lane (usually the coordinator) that opened this one


@dataclass(frozen=True)
class LaneHandle:
    lane_id: str
    address: str  # orchestrator-specific; opaque to the core
    machine: str | None = None


@dataclass(frozen=True)
class CommandResult:
    """What a command run on another machine (`Orchestrator.run_command`) gave back."""

    returncode: int  # 127: the program was not found there
    stdout: str = ""
    stderr: str = ""


class AgentStatus(str, Enum):
    WORKING = "working"
    BLOCKED = "blocked"
    DONE = "done"
    IDLE = "idle"
    EXITED = "exited"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class LaneStatus:
    handle: LaneHandle
    status: AgentStatus
    labels: Mapping[str, str] = field(default_factory=dict)
    parent: str | None = None  # address of the starter, when the orchestrator knows it


EVENT_KINDS = (
    "lane.requested", "lane.deferred", "lane.denied", "lane.started", "lane.reported",
    "lane.asked", "lane.stuck", "lane.exited", "lane.merged", "lane.closed",
    "coordinator.started", "coordinator.stopped",
    "ratchet.on", "ratchet.cycle", "ratchet.off", "ratchet.drained", "ratchet.sync", "ratchet.tick",
)


@dataclass(frozen=True)
class Event:
    kind: str
    lane_id: str | None
    at: float
    data: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in EVENT_KINDS:
            raise ValueError(f"unknown event kind {self.kind!r}")


class Decision(str, Enum):
    ALLOW = "allow"
    DEFER = "defer"
    DENY = "deny"


@dataclass(frozen=True)
class Verdict:
    decision: Decision
    reason: str = ""
    retry_after: float | None = None  # seconds, for DEFER

    @classmethod
    def allow(cls) -> "Verdict":
        return cls(Decision.ALLOW)

    @classmethod
    def defer(cls, reason: str, retry_after: float | None = None) -> "Verdict":
        return cls(Decision.DEFER, reason, retry_after)

    @classmethod
    def deny(cls, reason: str) -> "Verdict":
        return cls(Decision.DENY, reason)


@dataclass(frozen=True)
class Lesson:
    """One note in a project's lessons store. `id` is the store's own (one printable line, opaque to the
    core): what `Lessons.search` and `record` give and `Lessons.read` takes; "" for one not stored yet."""
    title: str
    body: str
    tags: tuple[str, ...] = ()
    id: str = ""
