"""Shared by every command: constants, project and config lookup, ports, output helpers."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib

from pathlib import Path
from typing import Any, Iterator, Mapping, NamedTuple, Sequence

from .. import ratchet
from ..builtin import DEFAULT_HARNESS, register_builtins
from ..builtin.gates import MachineLaneCap
from ..builtin.remote_worktree import MachineWorkspaces, RemoteWorktreeProvider
from ..config import Config, ConfigError, build_registry, check_model, check_tiers, load_config, tier_harness
from ..errors import ApiMismatch, PortError
from ..fsutil import atomic_write
from ..model import AgentStatus, Event, Policy, ROLES, TIERS, Workspace
from ..pipeline import Ports, file_persona_loader
from ..ports import PORTS
from ..registry import Registry
from ..state import LaneRecord, StateStore


ROOT = Path(__file__).resolve().parents[3]  # the bosun checkout: personas/, templates/, adapters/, bin/


REPORT_TEMPLATE = "report-template.md"  # beside them: a lane in another repo has no templates/


LANE_ROLES = tuple(r for r in ROLES if r != "coordinator")


EXIT_OK, EXIT_ERROR, EXIT_TIMEOUT, EXIT_DEFERRED = 0, 1, 2, 3


class CliError(Exception):
    """A usage or state problem; shown as one line."""


# -- paths and the project registry --------------------------------------------------------------

def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "bosun"


def projects_path() -> Path:
    return config_dir() / "projects.toml"


def read_projects() -> dict[str, Path]:
    """name -> main checkout, from ~/.config/bosun/projects.toml ([projects] name = "path")."""
    path = projects_path()
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: invalid TOML: {e}") from None
    table = data.get("projects", {})
    if not isinstance(table, dict) or not all(isinstance(v, str) for v in table.values()):
        raise ConfigError(f'{path}: [projects] must map names to repo paths (name = "/path")')
    return {k: Path(v) for k, v in table.items()}


def write_projects(projects: Mapping[str, Path]) -> None:
    lines = ["# bosun projects on this machine: name = main checkout. Written by `bosun project init`.",
             "[projects]"]
    lines += [f"{json.dumps(n)} = {json.dumps(str(p))}" for n, p in sorted(projects.items())]
    atomic_write(projects_path(), "\n".join(lines) + "\n")


def _git(args: Sequence[str], cwd: Path) -> str | None:
    try:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def main_checkout(path: Path) -> Path | None:
    """The main checkout of the git repo containing `path` (a lane's worktree maps to its project)."""
    common = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], path)
    if common is None:
        return None
    common_path = Path(common)
    if common_path.name == ".git":
        return common_path.parent.resolve()
    top = _git(["rev-parse", "--show-toplevel"], path)
    return Path(top).resolve() if top else None


def resolve_project(name: str | None, cwd: Path | None = None) -> tuple[str, Path]:
    projects = read_projects()
    if name:
        if name not in projects:
            known = ", ".join(sorted(projects)) or "none; run `bosun project init`"
            raise CliError(f"no project named {name!r} (registered: {known})")
        return name, projects[name]
    here = main_checkout(cwd or Path.cwd())
    if here is not None:
        for n, repo in projects.items():
            if repo.resolve() == here:
                return n, repo
    raise CliError("no bosun project here; pass --project, or run `bosun project init` in the repo")


def chosen_projects(name: str | None) -> list[str]:
    """The project named, else the one here, else every registered project."""
    if name:
        return [resolve_project(name)[0]]
    try:
        return [resolve_project(None)[0]]
    except CliError:
        return sorted(read_projects())


class ProjectCtx(NamedTuple):
    name: str
    repo: Path
    store: StateStore


def project_ctx(args: argparse.Namespace) -> ProjectCtx:
    """What most commands start with: the project `--project` names (else the one here) and the state store."""
    name, repo = resolve_project(args.project)
    return ProjectCtx(name, repo, StateStore())


def default_base(repo: Path) -> str:
    ref = _git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], repo)
    if ref and "/" in ref:
        return ref.split("/", 1)[1]
    return "main"


# -- configuration and ports ---------------------------------------------------------------------

def adapter_registry() -> Registry:
    """Built-ins and the installed adapters, before any configured extension."""
    reg = Registry()
    register_builtins(reg)
    for pkg in sorted(ROOT.glob("adapters/*/bosun_*/__init__.py")):
        try:
            reg.load_extension(pkg.parent.name, pkg.parent.parent)
        except (ImportError, ApiMismatch, ValueError) as e:
            raise ConfigError(f"adapter {pkg.parent.name}: {e}") from None
    return reg


def default_orchestrator(reg: Registry) -> str:
    """The first registered Orchestrator that declares `requires()` and has all its programs on PATH
    ("" if none). The core names none: an adapter says what it needs to be usable here, and one that
    declares nothing (headless, for tests), or sets `never_default`, is never picked by default."""
    for name in reg.names("Orchestrator"):
        factory = reg.factory("Orchestrator", name)
        if getattr(factory, "never_default", False):
            continue
        if callable(getattr(factory, "requires", None)) and all(shutil.which(p) for p in optional(factory, "requires")):
            return name
    return ""


def machine_defaults(reg: Registry | None = None) -> dict[str, Any]:
    """What a machine without ~/.config/bosun/config.toml gets."""
    reg = reg or adapter_registry()
    return {"orchestrator": default_orchestrator(reg), "harness": DEFAULT_HARNESS,
            "gates": ["clean-checkout", "lane-cap"], "hooks": ["ledger"]}


def default_workspace(cfg: Config, orchestrator: str, reg: Registry) -> str:
    """The workspace when none is configured: the first the orchestrator's optional `workspaces()` names,
    else git-worktree."""
    if orchestrator not in reg.names("Orchestrator"):
        try:
            build_registry(cfg, reg)  # it may come from a configured extension
        except (ConfigError, ApiMismatch, ValueError):
            pass  # make_registry reports it to the commands that build ports
    if orchestrator not in reg.names("Orchestrator"):
        return "git-worktree"
    return next(iter(optional(reg.factory("Orchestrator", orchestrator), "workspaces")), "git-worktree")


def load(repo: Path | None) -> Config:
    reg = adapter_registry()
    fallback = default_orchestrator(reg)
    cfg = load_config(repo, defaults=machine_defaults(reg), default_orchestrator=fallback)
    orchestrator = cfg.orchestrator or fallback
    return dataclasses.replace(
        cfg,
        orchestrator=orchestrator,
        harness=cfg.harness or DEFAULT_HARNESS, tracker=cfg.tracker or "beads",
        workspace=cfg.workspace or default_workspace(cfg, orchestrator, reg),
    )


def make_registry(cfg: Config) -> Registry:
    return build_registry(cfg, adapter_registry())


def create(reg: Registry, port: str, name: str, ctx: Mapping[str, Any],
           opts: Mapping[str, Any] | None = None) -> Any:
    """Build a port implementation. Its factory gets the context values it names (repo, project,
    store, tiers, base, root) plus this name's options ([gate.<name>] for gates). An option may not
    take the name of a context value: a project's file could then tell a required gate what to see."""
    if not name:
        hint = ' (install an orchestrator adapter whose program is on PATH, or set orchestrator = "..." in ' \
               f"{config_dir() / 'config.toml'})" if port == "Orchestrator" else ""
        raise ConfigError(f"no {port} configured{hint}")
    try:
        factory = reg.factory(port, name)
    except KeyError as e:
        raise ConfigError(str(e.args[0])) from None
    if taken := sorted(set(opts or {}) & set(ctx)):
        raise ConfigError(f"{port.lower()}.{name}: {', '.join(taken)} cannot be set as a {port.lower()} option; "
                          "bosun gives that value itself")
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        params = {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        kwargs = dict(ctx)
    else:
        kwargs = {k: v for k, v in ctx.items() if k in params}
    kwargs.update(opts or {})
    try:
        impl = factory(**kwargs)
    except TypeError as e:
        raise ConfigError(f"{port} {name!r}: {e}") from None
    if not isinstance(impl, PORTS[port]):
        raise ConfigError(f"{port} {name!r} does not implement the {port} port")
    return impl


def worktree_root() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "bosun" / "worktrees"


def optional(impl: Any, method: str) -> list[Any]:
    """A port implementation's optional list-returning method (`requires`, `skill_dirs`); [] without it."""
    get = getattr(impl, method, None)
    if not callable(get):
        return []
    got = get()
    return [got] if isinstance(got, (str, os.PathLike)) else list(got)


def default_tiers(reg: Registry, cfg: Config, lenient: bool = False) -> dict[str, str]:
    """Every tier "none", then what the machine's default harness's optional `default_tiers()` gives.
    Lenient (commands that never launch an agent): a default harness that cannot be built, or whose
    default_tiers() is invalid, gives a warning and no defaults, instead of failing the command.
    doctor reports it."""
    tiers = {t: "none" for t in TIERS}
    try:
        harness = create(reg, "Harness", cfg.harness, {"tiers": {}})
        get = getattr(harness, "default_tiers", None)
        if callable(get):
            tiers.update(check_tiers(get(), f"harness {cfg.harness!r}: default_tiers()"))
    except ConfigError as e:
        if not lenient:
            raise
        warn(f"default harness: {e}")
        return {t: "none" for t in TIERS}
    return tiers


def harness_names(tiers: Mapping[str, str]) -> list[str]:
    """The harnesses a tier table uses, in tier order, each once."""
    return list(dict.fromkeys(h for t in TIERS if (h := tier_harness(tiers, t))))


def harnesses_in_use(cfg: Config, reg: Registry) -> tuple[dict[str, Any], list[str]]:
    """The harnesses the registered projects' tiers use (with no project, the default tiers'), built
    once each by name, and one line per problem met on the way."""
    tables, problems = [], []
    try:
        defaults = default_tiers(reg, cfg)
    except ConfigError as e:
        defaults = {t: "none" for t in TIERS}
        problems.append(str(e))
    try:
        projects = read_projects()
    except ConfigError as e:
        projects, problems = {}, [str(e)]
    for n, repo in sorted(projects.items()):
        try:
            tables.append({**defaults, **load(repo).tiers})
        except ConfigError as e:
            problems.append(f"{n}: {e}")
    if not projects:
        tables.append(defaults)
    out = {}
    for name in dict.fromkeys(h for table in tables for h in harness_names(table)):
        try:
            out[name] = create(reg, "Harness", name, {"tiers": defaults})
        except ConfigError as e:
            problems.append(str(e))
    return out, problems


def context(name: str, repo: Path, cfg: Config, store: StateStore, reg: Registry,
            lenient: bool = False) -> dict[str, Any]:
    tiers = {**default_tiers(reg, cfg, lenient), **cfg.tiers}
    return {"repo": repo, "project": name, "store": store, "tiers": tiers, "base": default_base(repo),
            "root": worktree_root(), "environment": cfg.environment}


def default_harness_of(name: str, repo: Path, store: StateStore) -> str:
    """The project's default harness: its standard tier's, else the machine's; "" when unreadable."""
    try:
        cfg = load(repo)
        ctx = context(name, repo, cfg, store, make_registry(cfg), lenient=True)
        return tier_harness(ctx["tiers"], "standard") or cfg.harness
    except (ConfigError, ApiMismatch, PortError, ValueError):
        return ""


def create_gate(reg: Registry, name: str, ctx: Mapping[str, Any], cfg: Config) -> Any:
    """A Gate, with its options and, as `required_options`, the machine's own for it (None: not required)."""
    return create(reg, "Gate", name, {**ctx, "required_options": cfg.required_options.get(name)},
                  cfg.gate_options.get(name))


def build_orchestrator(cfg: Config, store: StateStore, reg: Registry | None = None) -> Any:
    reg = reg or make_registry(cfg)
    return create(reg, "Orchestrator", cfg.orchestrator, {"store": store, "environment": cfg.environment})


def lane_config(cfg: Config, rec: LaneRecord) -> Config:
    """`cfg` (the lane's project's) with the orchestrator and workspace provider the lane was opened with, so
    a project that changed its settings since still reaches it. A record from before they were kept: the
    machine's. The environment never falls back to the current setting: a lane stays on the server that
    issued its terminal handles ("" reads as the adapter's default, as at open). The wrappers are the ones
    the lane was opened with, less any no longer registered (a warning names each); a record from before
    they were kept: the current config's."""
    if rec.wrappers is not None:
        known = make_registry(cfg).names("Wrapper")
        for name in rec.wrappers:
            if name not in known:
                warn(f"lane {rec.request.lane_id} was opened with wrapper {name!r}, which is no longer "
                     "registered; carrying on without it")
        cfg = dataclasses.replace(cfg, wrappers=tuple(n for n in rec.wrappers if n in known))
    if rec.orchestrator and rec.workspace_provider:
        return dataclasses.replace(cfg, orchestrator=rec.orchestrator, workspace=rec.workspace_provider,
                                   environment=rec.environment)
    machine = load(None)
    return dataclasses.replace(cfg, orchestrator=rec.orchestrator or machine.orchestrator,
                               workspace=rec.workspace_provider or machine.workspace,
                               environment=rec.environment)


class Orchestrators:
    """The orchestrators that lanes and coordinators were started with, each built once, by name. A lane
    record (or coordinator record) names its own; one recorded before that was kept means the machine's.
    Extensions are machine-wide, so the machine's config builds any of them."""

    def __init__(self, store: StateStore):
        self.store = store
        self._machine: Config | None = None
        self._built: dict[tuple[str, str], Any] = {}
        self._live: dict[tuple[str, str], dict[str, AgentStatus]] = {}

    def machine(self) -> Config:
        if self._machine is None:
            self._machine = load(None)
        return self._machine

    def name_of(self, rec: LaneRecord | Mapping[str, Any]) -> str:
        own = rec.orchestrator if isinstance(rec, LaneRecord) else str(rec.get("orchestrator") or "")
        return own or self.machine().orchestrator

    def environment_of(self, rec: LaneRecord | Mapping[str, Any]) -> str:
        """The environment the lane (or coordinator) was opened on. Never the machine's current setting:
        a lane stays on the server that issued its terminal handles ("" reads as the adapter's default)."""
        return rec.environment if isinstance(rec, LaneRecord) else str(rec.get("environment") or "")

    def get(self, name: str, environment: str = "") -> Any:
        key = (name, environment)
        if key not in self._built:
            cfg = dataclasses.replace(self.machine(), orchestrator=name, environment=environment)
            self._built[key] = build_orchestrator(cfg, self.store)
        return self._built[key]

    def of(self, rec: LaneRecord | Mapping[str, Any]) -> Any:
        return self.get(self.name_of(rec), self.environment_of(rec))

    def live(self, rec: LaneRecord | Mapping[str, Any]) -> Mapping[str, AgentStatus]:
        """address -> status from the orchestrator `rec` runs on, asked once per orchestrator and
        environment; {} (warned once) when it cannot be built or cannot list."""
        key = None  # the machine config could not be read: no orchestrator to ask
        try:
            key = (self.name_of(rec), self.environment_of(rec))
            if key not in self._live:
                self._live[key] = live_status(self.get(*key))
        except (ConfigError, ApiMismatch, PortError) as e:
            if key not in self._live:
                warn(f"no live status: {e}")
            self._live[key] = {}
        return self._live[key]


def build_ports(name: str, repo: Path, cfg: Config, store: StateStore, tier: str | None = None,
                model: str | None = None) -> Ports:
    """The project's ports. The harness is the one `tier` runs on (its "harness:model" prefix), or the
    `model` override's prefix when one is given; None without a tier, or when the tier is "none"."""
    reg = make_registry(cfg)
    ctx = context(name, repo, cfg, store, reg, lenient=tier is None)  # tier defaults matter only with a tier
    if model:
        harness, _ = check_model(model, "--model")  # a bad form or unregistered harness is refused here
    else:
        harness = tier_harness(ctx["tiers"], tier) if tier else None
    orchestrator = create(reg, "Orchestrator", cfg.orchestrator, ctx)
    # A lane asked for on another machine (`lane open --machine`) gets its workspace there from the
    # built-in remote provider, through the orchestrator; every other lane from the configured one.
    workspace = MachineWorkspaces(create(reg, "Workspace", cfg.workspace, ctx),
                                  RemoteWorktreeProvider(orchestrator, repo, name, ctx["base"]))
    gates = [create_gate(reg, g, ctx, cfg) for g in cfg.gates]
    if cfg.max_lanes is not None:
        # Machine-only and independent of the project's gates: a project cannot remove or override it.
        gates.append(MachineLaneCap(store, cfg.max_lanes, lambda: tuple(sorted(read_projects()))))
    return Ports(
        tracker=create(reg, "Tracker", cfg.tracker, ctx),
        workspace=workspace,
        harness=create(reg, "Harness", harness, ctx) if harness else None,
        orchestrator=orchestrator,
        gates=tuple(gates),
        wrappers=tuple(create(reg, "Wrapper", w, ctx) for w in cfg.wrappers),
        hooks=tuple(create(reg, "Hook", h, ctx) for h in cfg.hooks),
        model=model or (ctx["tiers"].get(tier, "") if tier else ""),
        default_harness=tier_harness(ctx["tiers"], "standard") or cfg.harness,
        orchestrator_name=cfg.orchestrator, workspace_name=cfg.workspace,
        environment=cfg.environment, wrapper_names=cfg.wrappers,
    )


def trust_problem(harness: Any, repo: Path) -> str | None:
    """The harness's optional `trust_problem(repo)`: an owner action when an agent started in this main
    checkout (or a worktree of it) would stop at a folder-trust prompt. bosun never accepts trust."""
    get = getattr(harness, "trust_problem", None)
    try:
        return get(repo) if callable(get) else None
    except Exception:  # noqa: BLE001 - a diagnostic must not break a command
        return None


def can_refuse(harness: Any) -> bool:
    """Has the harness the optional `unattended()`, whose agents refuse instead of prompting?"""
    return callable(getattr(harness, "unattended", None))


def unattended(ports: Ports) -> Ports:
    """`ports` with the harness's optional `unattended()` copy, for the ratchet's coordinator and lanes: they
    refuse instead of waiting at a permission prompt. A harness without it is kept, with a warning."""
    if not can_refuse(ports.harness):
        warn(f"harness {getattr(ports.harness, 'name', type(ports.harness).__name__)} cannot refuse instead of "
             "prompting: this ratchet agent may stop at a permission prompt")
        return ports
    return dataclasses.replace(ports, harness=ports.harness.unattended())


def project_trust_problem(name: str, repo: Path) -> str | None:
    """Every harness the project's tiers use, asked for its trust problem in this checkout."""
    try:
        cfg = load(repo)
        reg = make_registry(cfg)
        ctx = context(name, repo, cfg, StateStore(), reg)
        harnesses = [create(reg, "Harness", h, ctx) for h in harness_names(ctx["tiers"])]
    except (ConfigError, ApiMismatch, PortError, CliError):
        return None
    return "; ".join(p for h in harnesses if (p := trust_problem(h, repo))) or None


def persona_meta(role: str) -> dict[str, str]:
    try:
        text = (ROOT / "personas" / f"{role}.md").read_text()
    except FileNotFoundError:
        return {}
    m = re.match(r"\A---\n(.*?)\n---\n", text, re.DOTALL)
    if not m:
        return {}
    return {k.strip(): v.strip() for k, _, v in (l.partition(":") for l in m.group(1).splitlines()) if k.strip()}


def persona_loader():
    """The persona loader, plus frontmatter `extends: <role>`: that role's body leads, so its rules
    are written once."""
    load = file_persona_loader(ROOT)

    def full(role: str) -> str:
        base = persona_meta(role).get("extends")
        return f"{load(base)}\n\n{load(role)}" if base else load(role)

    return full


def emit(store: StateStore, hooks: Sequence[Any], kind: str, lane_id: str | None, **data: Any) -> Event:
    event = Event(kind, lane_id, time.time(), data)
    try:
        store.append_event(event)
    except OSError as e:
        warn(f"event log: {e}")
    for hook in hooks:
        try:
            hook.on_event(event)
        except Exception as e:  # noqa: BLE001 - hooks must never break a command
            warn(f"hook {type(hook).__name__}: {e}")
    return event


def warn(text: str) -> None:
    print(f"bosun: warning: {text}", file=sys.stderr)


def error_text(e: Exception) -> str:
    """A PortError's reason, else the exception's text."""
    return e.reason if isinstance(e, PortError) else str(e)


def to_json(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        out = {f.name: to_json(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
        if isinstance(obj, Workspace) and not out["branch"]:
            out["branch"] = None  # a lane with no branch (review, scout) says null, never ""
        return out
    if isinstance(obj, Mapping):
        return {str(k): to_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json(v) for v in obj]
    if isinstance(obj, Path):
        return str(obj)
    if hasattr(obj, "value") and isinstance(getattr(obj, "value"), str):  # enums
        return obj.value
    return obj


def print_json(obj: Any) -> None:
    print(json.dumps(to_json(obj), indent=2))


def live_status(orch: Any) -> dict[str, AgentStatus]:
    """address -> status for every terminal the orchestrator lists; {} when it cannot list."""
    try:
        return {s.handle.address: s.status for s in orch.list()}
    except PortError as e:
        warn(f"orchestrator list: {e.reason}")
        return {}


def coordinator_id(project: str) -> str:
    return f"{project}-coord"


def lane_policy(cfg: Config, role: str) -> Policy:
    """The policy a lane's request carries: its role's when the machine turns policy on, else none."""
    return cfg.policies[role] if cfg.policy else Policy()


def pull_base(repo: Path, base: str) -> str | None:
    """Fast-forward the main checkout after a merge into `base`, when it is clean and on `base`; else why not."""
    if _git(["status", "--porcelain"], repo) != "" or _git(["rev-parse", "--abbrev-ref", "HEAD"], repo) != base:
        return f"{repo} is not clean and on {base}; not updated"
    if _git(["pull", "--ff-only"], repo) is None:
        return f"{repo}: git pull --ff-only failed; update it yourself"
    return None


def project_runtime(project: str, orchs: Orchestrators) -> tuple[str, str]:
    """The orchestrator and environment a registered project's settings name (the machine's when the
    project names none)."""
    repo = read_projects().get(project)
    if repo is None or not repo.is_dir():
        return orchs.machine().orchestrator, ""
    try:
        cfg = load(repo)
        return cfg.orchestrator, cfg.environment
    except ConfigError as e:
        warn(f"{project}: {e}; waiting on the machine's orchestrator for it")
        return orchs.machine().orchestrator, ""


def lane_caller(project: str, cfg: Config, store: StateStore) -> str | None:
    """Why the caller is not `project`'s coordinator or its owner but a lane (None: it is not a lane):
    $BOSUN_LANE names anything but `project`'s coordinator (another project's coordinator included),
    the current folder is in an open lane's workspace, or the orchestrator's optional caller_address()
    is an open lane's: the open lanes of every registered project, so a lane of one project is caught
    writing to another's store. A lane without a worktree works in the main checkout, as the coordinator
    does, so its folder says nothing. A guard against a lane writing by mistake, not a boundary: a lane
    that leaves its worktree and hides its terminal is not caught."""
    lane = os.environ.get("BOSUN_LANE")
    if lane and lane != coordinator_id(project):
        return f"BOSUN_LANE is {lane}"
    names = {project, *read_projects()}
    lanes = [r for n in sorted(names) for r in store.list_lanes(n) if r.phase != "closed"]
    here = Path.cwd().resolve()
    for r in lanes:
        ws = r.workspace
        if ws is not None and ws.machine is None and ws.mode != "none":
            path = Path(ws.path).resolve()
            if here == path or path in here.parents:
                return f"this folder is lane {r.request.lane_id}'s workspace"
    orchs = Orchestrators(store)
    # The project's orchestrator and every one an open lane runs on: a lane's terminal is known to its own.
    used = ([cfg.orchestrator] if cfg.orchestrator else []) + [orchs.name_of(r) for r in lanes]
    for name in dict.fromkeys(n for n in used if n):
        get = getattr(orchs.get(name), "caller_address", None)
        address = get() if callable(get) else None
        if address:
            for r in lanes:
                if r.handle is not None and r.handle.address == address and orchs.name_of(r) == name:
                    return f"this terminal is lane {r.request.lane_id}"
    return None


def project_hooks(name: str, repo: Path, cfg: Config, store: StateStore) -> list[Any]:
    reg = make_registry(cfg)
    ctx = context(name, repo, cfg, store, reg, lenient=True)
    return [create(reg, "Hook", h, ctx) for h in cfg.hooks]


def run_tool(argv: Sequence[str], cwd: Path, timeout: float = 120) -> tuple[int, str]:
    """(exit status, stdout or the first line of what went wrong) of git or gh."""
    try:
        p = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)
    if p.returncode == 0:
        return 0, p.stdout.strip()
    lines = (p.stderr or p.stdout).strip().splitlines()
    return p.returncode, lines[0] if lines else f"exit {p.returncode}"


def shown(store: StateStore, name: str) -> dict[str, Any] | None:
    """The project's ratchet with the lazy end rule applied to what is shown, never written: a lane's read.
    None: off."""
    try:
        raw = store.get_ratchet(name)
        if not raw:
            return None
        return ratchet.settle(ratchet.check(raw), ratchet.now())[0]
    except ValueError as e:
        raise CliError(f"{name}: ratchet.json is unreadable ({e})") from None
    except ratchet.RatchetError as e:
        raise CliError(f"{name}: {e}") from None


class TickTimeout(BaseException):
    """One project's tick ran past its time limit."""


tick_alarm = {"held": False, "expired": False}


@contextlib.contextmanager
def tick_alarm_held() -> Iterator[None]:
    """Hold the tick's time limit over a span that must not be cut (a coordinator's spawn and its record).
    An alarm that goes off meanwhile is remembered, and TickTimeout is raised when the span ends, also in
    place of an error the span raised (kept as its __cause__); an interrupt or exit still goes through.
    The signal mask stays as it is, so no child inherits a blocked SIGALRM."""
    tick_alarm["held"] = True
    try:
        yield
    finally:
        tick_alarm["held"] = False
        expired, tick_alarm["expired"] = tick_alarm["expired"], False
        error = sys.exc_info()[1]
        if expired and (error is None or isinstance(error, Exception)):
            raise TickTimeout from error


def add_send_wait(p: argparse.ArgumentParser) -> None:
    group = p.add_mutually_exclusive_group()
    group.add_argument("--wait", type=float, metavar="SECONDS",
                       help="for a lane that reads an inbox: how long it has to take the message before it is "
                            "typed instead (default: send_timeout in the machine config, else 30)")
    group.add_argument("--timeout", type=float, metavar="SECONDS", help="the same as --wait")
