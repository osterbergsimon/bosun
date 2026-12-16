"""The `bosun` command: the only thing agents and UIs call. Standard library only (argparse).

Every PortError, ConfigError or usage problem becomes one line on stderr and exit 1, never a traceback
(BOSUN_DEBUG=1 shows it). Command reference: docs/architecture.md (The CLI).
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import inspect
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import tomllib
import traceback
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .builtin import DEFAULT_HARNESS, register_builtins
from .builtin.gates import LaneCap, MachineLaneCap
from .builtin.remote_worktree import MachineWorkspaces, RemoteWorktreeProvider
from .config import (Config, ConfigError, RoleKit, _checks, build_registry, check_model, check_tiers,
                     load_config, tier_harness)
from .errors import ApiMismatch, PortError
from .lessons import private_data, shared_data
from .model import (ROLES, TIERS, WORKSPACE_MODES, AgentStatus, Event, LaneHandle, LaneRequest, Lesson,
                    Queue, Workspace)
from .pipeline import (LANE_DIR, OUTCOMES, Ports, SendResult, close_lane, delivery_of, file_persona_loader,
                       inbox_claimed_at, inbox_dir, inbox_pending, inbox_unseen,
                       make_inbox, message_header, model_label, open_lane, record_merged, send_message,
                       undelivered)
from .ports import PORTS
from . import away, ratchet, scan
from .registry import Registry
from .state import DELETE, LaneRecord, StateStore, check_name

ROOT = Path(__file__).resolve().parents[2]  # the bosun checkout: personas/, templates/, adapters/, bin/
REPORT_TEMPLATE = "report-template.md"  # beside them: a lane in another repo has no templates/
LANE_ROLES = tuple(r for r in ROLES if r != "coordinator")
PR_CACHE_SECONDS = 60
SETTLED_NO_PR_SECONDS = 600
GH_BUDGET_SECONDS = 8.0  # total time `bosun status` spends asking GitHub; stale beats slow
WAIT_SLICE = 2.0  # seconds between report-file scans in `bosun lane wait`
REMOTE_RETRY_AFTER = 30.0  # seconds after a failed read of a report on another machine before the next try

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
    path = projects_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# bosun projects on this machine: name = main checkout. Written by `bosun project init`.",
             "[projects]"]
    lines += [f"{json.dumps(n)} = {json.dumps(str(p))}" for n, p in sorted(projects.items())]
    tmp = path.with_suffix(".toml.tmp")
    tmp.write_text("\n".join(lines) + "\n")
    os.replace(tmp, path)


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
    store, tiers, base, root) plus this name's options ([gate.<name>] for gates)."""
    if not name:
        hint = ' (install an orchestrator adapter whose program is on PATH, or set orchestrator = "..." in ' \
               f"{config_dir() / 'config.toml'})" if port == "Orchestrator" else ""
        raise ConfigError(f"no {port} configured{hint}")
    try:
        factory = reg.factory(port, name)
    except KeyError as e:
        raise ConfigError(str(e.args[0])) from None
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


def build_orchestrator(cfg: Config, store: StateStore, reg: Registry | None = None) -> Any:
    reg = reg or make_registry(cfg)
    return create(reg, "Orchestrator", cfg.orchestrator, {"store": store, "environment": cfg.environment})


def lane_config(cfg: Config, rec: LaneRecord) -> Config:
    """`cfg` (the lane's project's) with the orchestrator and workspace provider the lane was opened with, so
    a project that changed its settings since still reaches it. A record from before they were kept: the
    machine's. The environment never falls back to the current setting: a lane stays on the server that
    issued its terminal handles ("" reads as the adapter's default, as at open)."""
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
    gates = [create(reg, "Gate", g, ctx, cfg.gate_options.get(g)) for g in cfg.gates]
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
        environment=cfg.environment,
    )


def trust_problem(harness: Any, repo: Path) -> str | None:
    """The harness's optional `trust_problem(repo)`: an owner action when an agent started in this main
    checkout (or a worktree of it) would stop at a folder-trust prompt. bosun never accepts trust."""
    get = getattr(harness, "trust_problem", None)
    try:
        return get(repo) if callable(get) else None
    except Exception:  # noqa: BLE001 - a diagnostic must not break a command
        return None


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


# -- install, doctor, project ----------------------------------------------------------------------

def _in_the_way(folder: Path) -> Path | None:
    """The first of folder and its parents that is neither a folder nor missing (a file, a dangling
    link), so mkdir could not make folder; None when it is a folder or can be made."""
    while not folder.is_dir():
        if folder.exists() or folder.is_symlink():
            return folder
        folder = folder.parent
    return None


def _link_target(link: Path) -> Path:
    """Where a symlink points, as written (made absolute), without following it further."""
    return Path(os.path.normpath(link.parent / os.readlink(link)))


def _made_by_bosun(old: Path, name: str, folder: str = "skills") -> bool:
    """A link bosun made points at <a bosun checkout>/<folder>/<name> (skills/<name>, or bin/bosun): into a
    checkout that has bin/bosun, or one that is gone (a checkout that moved). For bin/bosun `old` is that
    file itself, so a checkout must also hold the core (src/bosun/cli.py): a user's own <dir>/bin/bosun is not one."""
    if old.name != name or old.parent.name != folder:
        return False
    if not old.exists():
        return True
    checkout = old.parent.parent
    return (checkout / "bin" / "bosun").is_file() and (folder != "bin" or (checkout / "src" / "bosun" / "cli.py").is_file())


def skill_homes(harnesses: Mapping[str, Any]) -> list[Path]:
    """Where skills are read from: each harness's optional `skill_dirs()`, then ~/.agents/skills."""
    homes = [Path(d).expanduser() for h in harnesses.values() for d in optional(h, "skill_dirs")]
    return list(dict.fromkeys([*homes, Path.home() / ".agents" / "skills"]))


def read_homes(harness: Any) -> list[Path]:
    """The skill folders one harness reads: its `skill_dirs()`, else the shared ~/.agents/skills."""
    own = [Path(d).expanduser() for d in optional(harness, "skill_dirs")]
    return own or [Path.home() / ".agents" / "skills"]


def in_project(repo: Path, homes: Sequence[Path]) -> list[Path]:
    """A project's own counterparts of the home skill folders: the same path below the repo."""
    return [repo / h.relative_to(Path.home()) for h in homes if h.is_relative_to(Path.home())]


def doctor_skills(cfg: Config | None, harnesses: Mapping[str, Any], projects: Mapping[str, Path]) -> None:
    """Prints the bosun skills not installed in a skill home, and per role its tools (listed, not
    checked) and the configured skills (by folder name) found nowhere, or missing from the folders one
    harness in use reads. A project's table also counts the project's own skill folders. Never fails
    doctor: a harness may also load skills from places bosun cannot see (a plugin)."""
    homes = skill_homes(harnesses)
    print(f"skill folders: {', '.join(map(str, homes))}")
    ours = sorted(p.name for p in (ROOT / "skills").iterdir() if p.is_dir())
    missing = [f"{name} in {home}" for home in homes for name in ours if not (home / name).is_dir()]
    if missing:
        print(f"  bosun skills not installed (run bosun install): {'; '.join(missing)}")
    tables: list[tuple[str, Mapping[str, RoleKit], Path | None, set[str]]] = [
        ("", cfg.roles if cfg else {}, None, set(harnesses))]
    for n, repo in sorted(projects.items()):
        try:
            project = load(repo)
        except ConfigError:
            continue  # "harness error" above already names it
        if project.roles != tables[0][1]:
            used = set(harness_names(project.tiers)) or set(harnesses)
            tables.append((f"[{n}] ", project.roles, repo, used))
    for prefix, roles, repo, used in tables:
        def folders(base: Sequence[Path]) -> list[Path]:
            return [*base, *(in_project(repo, base) if repo else ())]

        def found(skill: str, base: Sequence[Path]) -> bool:
            return any((home / skill).is_dir() for home in folders(base))

        for role, kit in sorted(roles.items()):
            print(f"  {prefix}{role}: skills {', '.join(kit.skills) or 'none'}; tools {', '.join(kit.tools) or 'none'}")
            lost = [s for s in kit.skills if not found(s, homes)]
            if lost:
                print(f"    skills not found in any skill folder: {', '.join(lost)}")
            for name, harness in harnesses.items():
                unread = [s for s in kit.skills if s not in lost and not found(s, read_homes(harness))]
                if name in used and unread:
                    print(f"    skills not found for {name}: {', '.join(unread)}")


def cmd_install(args: argparse.Namespace) -> int:
    """Links bin/bosun into --bin-dir and each skills/<name> into the skill folders of the harnesses in
    use (their optional `skill_dirs()`) and into ~/.agents/skills."""
    bin_dir = Path(args.bin_dir).expanduser()
    cfg = load(None)
    harnesses, problems = harnesses_in_use(cfg, make_registry(cfg))
    for problem in problems:
        warn(problem)
    homes = skill_homes(harnesses)
    links = [(bin_dir / "bosun", ROOT / "bin" / "bosun")]
    links += [(home / skill.name, skill) for home in homes for skill in sorted((ROOT / "skills").iterdir())]
    for target, src in links:  # check every target first, so a refusal changes nothing
        folder = _in_the_way(target.parent)
        if folder is not None:
            raise CliError(f"{folder} is not a folder, so {target} cannot be made; remove it first")
        if target.exists() and not target.is_symlink():
            raise CliError(f"{target} exists and is not a symlink; remove it first")
        if target.is_symlink() and target.resolve() != src.resolve():
            old = _link_target(target)
            if not _made_by_bosun(old, src.name, src.parent.name):
                raise CliError(f"{target} links to {old}, which bosun did not make; remove it first")
    for target, src in links:
        if target.is_symlink() or target.exists():
            if target.resolve() == src.resolve():
                print(f"bosun: already installed: {target} -> {src}")
                continue
            # A fresh name each time: symlink_to never replaces, so nothing of the user's is touched.
            tmp = target.with_name(f".{target.name}.{os.getpid()}.{time.time_ns()}.bosun-tmp")
            tmp.symlink_to(src)
            os.replace(tmp, target)
            print(f"bosun: relinked {target} -> {src}")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(src)
            print(f"bosun: installed {target} -> {src}")
    if str(bin_dir) not in os.environ.get("PATH", "").split(os.pathsep):
        warn(f"{bin_dir} is not on PATH")
    return EXIT_OK


def cmd_doctor(args: argparse.Namespace) -> int:
    path = config_dir() / "config.toml"
    print(f"config: {path}" + ("" if path.exists() else " (missing: using defaults)"))
    ok = True
    harnesses: dict[str, Any] = {}
    orch_requires: list[str] = []
    cfg: Config | None = None
    reg: Registry | None = None
    projects: dict[str, Path] = {}
    stores: dict[str, str] = {}  # lessons setting -> the first project naming it
    try:
        cfg = load(None)
        print(f"orchestrator: {cfg.orchestrator or 'MISSING (install an orchestrator adapter whose program is on PATH, or set it)'}")
        ok &= bool(cfg.orchestrator)
        print(f"harness: {cfg.harness}   tracker: {cfg.tracker}   workspace: {cfg.workspace}")
        print(f"gates: {', '.join(cfg.gates) or 'none'}   wrappers: {', '.join(cfg.wrappers) or 'none'}"
              f"   hooks: {', '.join(cfg.hooks) or 'none'}")
        reg = make_registry(cfg)
        print(f"shared lessons: {cfg.shared_lessons or 'off'}")
        if cfg.shared_lessons and cfg.shared_lessons.partition(":")[0] not in reg.names("Lessons"):
            print(f"shared lessons error: no Lessons store named {cfg.shared_lessons.partition(':')[0]!r} "
                  f"(registered: {', '.join(reg.names('Lessons')) or 'none'})")
            ok = False
        orch_requires += orchestrator_check(reg, cfg, path)
        for line in environment_lines(reg, cfg):
            print(line)
        harnesses, problems = harnesses_in_use(cfg, reg)
        print(f"harnesses in use: {', '.join(harnesses) or 'none'}")
        for problem in problems:
            print(f"harness error: {problem}")
            ok = False
    except (ConfigError, ApiMismatch) as e:
        print(f"config error: {e}")
        ok = False
    try:
        projects = read_projects()
        print(f"projects: {projects_path()} ({len(projects)})")
        for n, repo in sorted(projects.items()):
            print(f"  {n}: {repo}" + ("" if (repo / '.bosun' / 'project.toml').exists() else "  (no .bosun/project.toml)"))
            try:
                pcfg = load(repo) if repo.is_dir() else None
                lessons = pcfg.lessons if pcfg is not None else ""
                print(f"    lessons: {lessons or 'off'}")
                if lessons and lessons in stores:
                    print(f"    lessons error: {stores[lessons]} names the same store; each project needs "
                          "its own")
                    ok = False
                stores.setdefault(lessons, n) if lessons else None
                if lessons and reg is not None and lessons.partition(":")[0] not in reg.names("Lessons"):
                    print(f"    lessons error: no Lessons store named {lessons.partition(':')[0]!r} "
                          f"(registered: {', '.join(reg.names('Lessons')) or 'none'})")
                    ok = False
                if pcfg is not None and reg is not None and cfg is not None:
                    ok &= doctor_project_orchestrator(reg, cfg, pcfg, repo, orch_requires)
            except ConfigError as e:
                print(f"    lessons error: {e}")
                ok = False
            problem = project_trust_problem(n, repo) if repo.is_dir() else None
            if problem:
                print(f"    UNTRUSTED: {problem}")
                ok = False
    except ConfigError as e:
        print(f"projects error: {e}")
        ok = False
    doctor_skills(cfg, harnesses, projects)
    print(f"state: {StateStore().root}")
    tools = {"git": True, "bd": True, "gh": False}
    tools.update((program, True) for program in orch_requires)
    for h in harnesses.values():
        tools.update((program, True) for program in optional(h, "requires"))
    for tool, needed in tools.items():
        where = shutil.which(tool)
        print(f"  {tool:6s} {where or ('MISSING' if needed else 'missing (optional)')}")
        ok &= bool(where) or not needed
    return EXIT_OK if ok else EXIT_ERROR


def doctor_project_orchestrator(reg: Registry, machine: Config, cfg: Config, repo: Path,
                                requires: list[str]) -> bool:
    """`doctor`'s lines for a project's orchestrator and workspace; adds the programs a project's own
    orchestrator requires to `requires`. False: one is missing or not registered."""
    own = (cfg.orchestrator, cfg.workspace) != (machine.orchestrator, machine.workspace)
    print(f"    orchestrator: {cfg.orchestrator or 'MISSING'}   workspace: {cfg.workspace}"
          + ("   (the project's own)" if own else ""))
    for line in environment_lines(reg, cfg, "    "):
        print(line)
    ok = bool(cfg.orchestrator)
    if own:
        for port, value in (("Orchestrator", cfg.orchestrator), ("Workspace", cfg.workspace)):
            if value and value not in reg.names(port):
                print(f"    config error: no {port} named {value!r} "
                      f"(registered: {', '.join(reg.names(port)) or 'none'})")
                ok = False
        requires += orchestrator_check(reg, cfg, repo / ".bosun" / "project.toml", "    ")
    return ok


def orchestrator_check(reg: Registry, cfg: Config, path: Path, indent: str = "") -> list[str]:
    """The programs `cfg`'s orchestrator requires; prints a warning when its workspace is not one the
    orchestrator runs lanes in, naming the file (`path`) to set it in."""
    if cfg.orchestrator not in reg.names("Orchestrator"):
        return []
    factory = reg.factory("Orchestrator", cfg.orchestrator)
    workspaces = optional(factory, "workspaces")
    if workspaces and cfg.workspace not in workspaces:
        print(f"{indent}  warning: orchestrator {cfg.orchestrator} runs lanes in workspace "
              f"{' or '.join(workspaces)}, not {cfg.workspace}: set workspace = "
              f'"{workspaces[0]}" in {path}')
    return optional(factory, "requires")


def environment_lines(reg: Registry, cfg: Config, indent: str = "") -> list[str]:
    """`bosun doctor`'s lines for the environment `cfg`'s orchestrator drives, from its optional
    `check_environment`; [] for an orchestrator without one. What the name means is the adapter's."""
    if cfg.orchestrator not in reg.names("Orchestrator"):
        return []
    check = getattr(reg.factory("Orchestrator", cfg.orchestrator), "check_environment", None)
    if not callable(check):
        return []
    shown, problem = check(cfg.environment)
    return [f"{indent}environment: {shown}"] + ([f"{indent}  warning: {problem}"] if problem else [])


def parse_tiers(items: Sequence[str] | None, defaults: Mapping[str, str]) -> dict[str, str]:
    tiers = dict(defaults)
    for item in items or ():
        for part in item.split(","):
            tier, sep, value = part.strip().partition("=")
            if not sep or tier not in TIERS:
                raise CliError(f"--tiers {part!r}: want tier=harness:model or tier=none ({', '.join(TIERS)})")
            try:
                value.encode()  # an undecodable argv byte is a lone surrogate, which no TOML file can hold
                tiers.update(check_tiers({tier: value}, "--tiers"))
            except (ConfigError, UnicodeEncodeError):
                raise CliError(f"--tiers {part!r}: want tier=harness:model or tier=none") from None
    return tiers


def parse_checks(items: Sequence[str] | None) -> list[str]:
    checks = list(items or ())
    for line in checks:
        try:
            line.encode()  # a lone surrogate, as in parse_tiers
            _checks({"checks": [line]}, "--check")  # the loader's own rule
        except (ConfigError, UnicodeEncodeError):
            raise CliError(f"--check {line!r}: want a command line, quotes closed") from None
    return checks


def toml_str(value: str) -> str:
    # TOML rejects JSON's surrogate pairs, so write characters as they are; a raw DEL it rejects too.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def cmd_project_init(args: argparse.Namespace) -> int:
    start = Path(args.repo or ".").expanduser().resolve()
    top = _git(["rev-parse", "--show-toplevel"], start) if start.is_dir() else None
    if top is None:
        raise CliError(f"{start} is not a git repository")
    repo = Path(top).resolve()
    name = args.name or re.sub(r"[^A-Za-z0-9._-]+", "-", repo.name).strip(".-")
    try:
        check_name("project", name)
    except ValueError as e:
        raise CliError(f"{e}; pass --name") from None
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,9}", args.key):
        raise CliError(f"--key {args.key!r}: want a short word of letters and digits, like ORC")
    projects = read_projects()
    if name in projects and projects[name].resolve() != repo:
        raise CliError(f"project {name!r} is already registered at {projects[name]}; pass --name")

    toml = repo / ".bosun" / "project.toml"
    if toml.exists() and not args.force:
        print(f"bosun: kept {toml} (exists; --force rewrites it)")
    else:
        cfg = load(None)
        tiers = parse_tiers(args.tiers, default_tiers(make_registry(cfg), cfg))
        checks = parse_checks(args.check)
        toml.parent.mkdir(parents=True, exist_ok=True)
        body = ", ".join(f"{t} = {toml_str(tiers[t])}" for t in TIERS)
        text = f"key = {json.dumps(args.key)}\ntiers = {{ {body} }}\n"
        if checks:
            text += f"checks = [{', '.join(map(toml_str, checks))}]\n"
        toml.write_text(text, encoding="utf-8")
        print(f"bosun: wrote {toml}")
    load_config(repo)  # validate what is there now

    gitignore = repo / ".gitignore"
    lines = gitignore.read_text().splitlines() if gitignore.exists() else []
    if not any(l.strip() in (".bosun/lanes/", ".bosun/lanes", "/.bosun/lanes/", "/.bosun/lanes") for l in lines):
        prefix = "" if not lines or gitignore.read_text().endswith("\n") else "\n"
        with open(gitignore, "a") as f:
            f.write(f"{prefix}# bosun: lane briefs and reports\n.bosun/lanes/\n")
        print(f"bosun: added .bosun/lanes/ to {gitignore}")

    projects[name] = repo
    write_projects(projects)
    print(f"bosun: registered {name} -> {repo} in {projects_path()}")
    print("bosun: commit .bosun/project.toml and .gitignore so lanes branch from them")
    return EXIT_OK


def cmd_project_list(args: argparse.Namespace) -> int:
    rows = []
    for n, repo in sorted(read_projects().items()):
        try:
            key = load_config(repo).project_key
        except ConfigError:
            key = ""
        rows.append({"name": n, "repo": str(repo), "key": key or None})
    if args.json:
        print_json(rows)
    elif not rows:
        print("no bosun projects yet; run `bosun project init --key KEY` in a repo")
    for r in rows if not args.json else ():
        print(f"{r['name']}  {r['key'] or '-'}  {r['repo']}")
    return EXIT_OK


# -- coordinator -------------------------------------------------------------------------------------

def live_status(orch: Any) -> dict[str, AgentStatus]:
    """address -> status for every terminal the orchestrator lists; {} when it cannot list."""
    try:
        return {s.handle.address: s.status for s in orch.list()}
    except PortError as e:
        warn(f"orchestrator list: {e.reason}")
        return {}


def coordinator_id(project: str) -> str:
    return f"{project}-coord"


def cmd_coordinator_start(args: argparse.Namespace) -> int:
    name, repo = resolve_project(args.project)
    store = StateStore()
    cfg = load(repo)
    tier = args.tier or persona_meta("coordinator").get("default_tier") or "deep"
    ports = build_ports(name, repo, cfg, store, tier, model=args.model)
    if ports.harness is None:
        raise CliError(f'tier {tier!r} is "none" in {name}: no agent runs on it; pass another --tier')
    orch = ports.orchestrator
    orchs = Orchestrators(store)
    elsewhere = [r.request.lane_id for r in open_lanes(store, name) if orchs.name_of(r) != cfg.orchestrator]
    if elsewhere:
        # Its `lane wait` would not see every event of a lane on another orchestrator: refuse the mix.
        raise CliError(f"{name} is on orchestrator {cfg.orchestrator}, but open lanes run on another "
                       f"({', '.join(elsewhere)}): finish and close them first, or set the project's "
                       "orchestrator back to theirs")
    # One start at a time per project (a tick and the owner's at once): the live check, the spawn and the
    # record are one locked step, so the second start sees the first coordinator and is refused.
    with store.coordinator_lock(name):
        return _start_coordinator(args, name, repo, store, cfg, tier, ports, orch, orchs)


def _start_coordinator(args: argparse.Namespace, name: str, repo: Path, store: StateStore, cfg: Config, tier: str,
                       ports: Ports, orch: Any, orchs: Orchestrators) -> int:
    old = store.get_coordinator(name)
    if old is not None:
        status = orchs.live(old).get(old.get("address"))
        if status is not None and status is not AgentStatus.EXITED:
            raise CliError(f"{name} already has a coordinator ({old['lane_id']} at {old['address']}, "
                           f"{status.value}); `bosun coordinator stop {name}` first")
    lane_id = coordinator_id(name)
    request = LaneRequest(project=name, issue="", role="coordinator", tier=tier, lane_id=lane_id,
                          model=args.model, policy=cfg.policies["coordinator"])
    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], repo) or ""
    ws = Workspace(path=repo, branch=branch, base=default_base(repo), created=False)
    persona = persona_loader()("coordinator")
    task = (f"You are the coordinator of the bosun project {name} (repo {repo}). Read the bd memories "
            f"standing-yes and handover, run `bosun status` and `bosun lane list`, then wait for the owner.")
    spec = ports.harness.launch(request, persona, task, ws)
    labels = {"bosun.project": name, "bosun.role": "coordinator", "bosun.lane": lane_id, "bosun.tier": tier}
    if ports.model:
        labels["bosun.model"] = model_label(ports.model, ports.default_harness)
    spec = dataclasses.replace(spec, labels={**spec.labels, **labels}, name=lane_id)
    trust = trust_problem(ports.harness, repo)
    if trust:
        warn(trust)
    delivery = delivery_of(ports.harness, request, ws)
    if delivery == "inbox":  # before the program starts, so its reader finds the folder
        try:
            make_inbox(orch, repo, lane_id, None)
        except OSError as e:
            warn(f"could not make {inbox_dir(repo, lane_id)} ({e}); messages to {lane_id} will be typed")
            delivery = "terminal"
    handle = orch.spawn(spec)
    # The terminal exists from here on: record it before anything else can fail.
    store.put_coordinator(name, {"lane_id": lane_id, "address": handle.address, "machine": handle.machine,
                                 "tier": tier, "model": ports.model or args.model, "started_at": time.time(),
                                 "delivery": delivery, "orchestrator": cfg.orchestrator,
                                 "environment": cfg.environment})
    emit(store, ports.hooks, "coordinator.started", lane_id, project=name, address=handle.address)
    problem = undelivered(orch, handle)
    if problem:
        warn(f"the first message did not reach {lane_id} at {handle.address} ({problem}); it is recorded, "
             f"but may be waiting at a prompt" + (" (folder trust, see above)" if trust else "")
             + f": answer it in that terminal, then `bosun coordinator send {name} <text>`")
    if args.json:
        print_json({"project": name, "lane_id": lane_id, "address": handle.address, "tier": tier,
                    "undelivered": problem})
    else:
        print(f"{lane_id} {handle.address}")
    return EXIT_OK


def cmd_coordinator_send(args: argparse.Namespace) -> int:
    timeout = send_timeout(args)
    name, repo = resolve_project(args.project)
    store = StateStore()
    rec = store.get_coordinator(name)
    if rec is None:
        raise CliError(f"{name} has no coordinator recorded; `bosun coordinator start {name}`")
    result, _ = send_to(name, repo, store, None, rec, args.text, timeout)
    return EXIT_ERROR if result.route == "pending" else EXIT_OK


def send_timeout(args: argparse.Namespace) -> float | None:
    """`--wait` or `--timeout` (one name each for the same wait) checked as the config's `send_timeout` is: a finite number of seconds from 0 to 3600."""
    flag, value = ("--wait", args.wait) if args.wait is not None else ("--timeout", args.timeout)
    if value is not None and not (math.isfinite(value) and 0 <= value <= 3600):
        raise CliError(f"{flag} must be a number of seconds from 0 to 3600, not {value:g}")
    return value


def message_sender(project: str, store: StateStore, orch: Any) -> str:
    """Who is sending, for an inbox message's header: the calling coordinator or lane, else the owner."""
    try:
        caller = caller_handle(project, store, orch)
    except CliError:  # $BOSUN_LANE names no open lane of the project
        return "an unknown sender"
    if caller is None:
        return "the owner"
    return f"{'coordinator' if caller.lane_id == coordinator_id(project) else 'lane'} {caller.lane_id}"


def send_to(project: str, repo: Path, store: StateStore, rec: LaneRecord | None, coord: Mapping[str, Any] | None,
            text: str, timeout: float | None) -> tuple[SendResult, str | None]:
    """Send `text` to a lane (`rec`) or the project's coordinator (`coord`) by the route its record names
    (pipeline.send_message) and say which route it took. Gives (the result, and for an inbox lane on another
    machine the text of a report there that was written before the lane got the message, else None).
    PortError when it could not be typed."""
    cfg = load(repo)
    orch = Orchestrators(store).of(rec if rec is not None else coord)
    if rec is not None:
        handle, delivery, target = rec.handle, rec.delivery, f"lane {rec.request.lane_id}"
        ws = rec.workspace
        inbox = inbox_dir(ws.path, rec.request.lane_id) if ws is not None else None
        machine = ws.machine if ws is not None else None
    else:
        handle = LaneHandle(coord["lane_id"], coord["address"], coord.get("machine"))
        delivery, target = coord.get("delivery", "terminal"), f"coordinator {coord['lane_id']}"
        inbox, machine = inbox_dir(repo, coord["lane_id"]), None  # the coordinator works in the main checkout
    sender = message_sender(project, store, orch) if delivery == "inbox" else ""
    wait = cfg.send_timeout if timeout is None else timeout
    remote = rec if rec is not None and delivery == "inbox" and remote_report_path(rec) is not None else None
    earlier: list[str] = []

    def note_report() -> None:
        found = report_there(remote, orch) if remote is not None else None
        if found is not None:
            earlier.append(found)

    result = send_message(orch, handle, text, delivery=delivery, inbox=inbox, machine=machine,
                          header=message_header(sender, target), timeout=wait, before_typing=note_report,
                          notify=lambda line: print(line, file=sys.stderr, flush=True))
    lane = handle.lane_id
    if result.route == "terminal":
        print(f"sent to {lane}")
    elif result.route == "inbox":
        print(f"sent to {lane} through its inbox ({result.path})")
    elif result.route == "typed":
        print(f"sent to {lane} by typing: {result.reason}")
    else:
        warn(f"not delivered to {lane}: {result.reason}")
    if remote is not None and result.route == "inbox" and result.path:
        found = report_before_claim(remote, orch, result.path.rsplit("/", 1)[1])
        if found is not None:
            earlier.append(found)
    return result, earlier[0] if earlier else None


def report_there(rec: LaneRecord, orch: Any) -> str | None:
    """The text of the report on the lane's machine; None: there is none, or it cannot be read (warned)."""
    text, reason = read_remote(rec, orch)
    if reason is not None:
        warn(f"{rec.request.lane_id}: an earlier report there may be taken as the answer: {reason}")
    return text


def report_before_claim(rec: LaneRecord, orch: Any, name: str) -> str | None:
    """The report on the lane's machine when it was written before the lane claimed message `name`, by that
    machine's own file times (`find -newermc`: report mtime against message ctime). None: there is none,
    it is newer (the answer), or that cannot be told (warned). Read first, then compare: a report that
    replaces the one read shows as newer."""
    text = report_there(rec, orch)
    if text is None:
        return None
    claimed = inbox_dir(rec.workspace.path, rec.request.lane_id) / "delivered" / name
    try:
        res = orch.run_command(rec.workspace.machine,
                               ["find", remote_report_path(rec), "-prune", "-newermc", str(claimed)], 15.0)
        failed = None if res.returncode == 0 else f"find: exit {res.returncode}"
    except PortError as e:
        failed = e.reason
    if failed:
        warn(f"{rec.request.lane_id}: an earlier report there may be taken as the answer: {failed}")
        return None
    return None if res.stdout.strip() else text


def cmd_coordinator_stop(args: argparse.Namespace) -> int:
    name, repo = resolve_project(args.project)
    store = StateStore()
    rec = store.get_coordinator(name)
    if rec is None:
        raise CliError(f"{name} has no coordinator recorded")
    cfg = load(repo)
    reg = make_registry(cfg)
    ctx = context(name, repo, cfg, store, reg, lenient=True)
    orch = Orchestrators(store).of(rec)  # the one it was started on, and its environment
    hooks = [create(reg, "Hook", h, ctx) for h in cfg.hooks]
    try:
        orch.stop(LaneHandle(rec["lane_id"], rec["address"], rec.get("machine")))
    except PortError as e:
        warn(f"stop {rec['address']}: {e.reason} (forgetting it anyway)")
    store.put_coordinator(name, None)
    emit(store, hooks, "coordinator.stopped", rec["lane_id"], project=name, address=rec["address"])
    print(f"{rec['lane_id']} stopped")
    return EXIT_OK


# -- lanes -------------------------------------------------------------------------------------------

def derive_lane_id(issue: str, key: str, role: str, taken: set[str]) -> str:
    """bosun-hka.3 -> hka-3 (the part after the tracker prefix); 42 -> <key>-42. A taken id gets
    -r1, -r2 ... for a review role and -2, -3 ... otherwise."""
    head, sep, rest = issue.partition("-")
    raw = rest if sep and rest else f"{key or 'lane'}-{issue}"
    base = re.sub(r"[^A-Za-z0-9]+", "-", raw).strip("-").lower() or f"{(key or 'lane').lower()}-1"
    if base not in taken:
        return base
    review = role in ("reviewer", "design-reviewer")
    n = 1 if review else 2
    while True:
        cand = f"{base}-r{n}" if review else f"{base}-{n}"
        if cand not in taken:
            return cand
        n += 1


def caller_handle(project: str, store: StateStore, orch: Any) -> LaneHandle | None:
    """The lane calling the CLI: $BOSUN_LANE (a lane id), else the orchestrator's caller_address()
    (optional method) matched against the project's coordinator and open lanes. None: the owner."""
    known: list[LaneHandle] = []
    coord = store.get_coordinator(project)
    if coord is not None:
        known.append(LaneHandle(coord["lane_id"], coord["address"], coord.get("machine")))
    known += [r.handle for r in store.list_lanes(project) if r.handle is not None and r.phase != "closed"]
    lane = os.environ.get("BOSUN_LANE")
    if lane:
        for h in known:
            if h.lane_id == lane:
                return h
        raise CliError(f"BOSUN_LANE={lane} is not an open lane or the coordinator of {project}")
    get = getattr(orch, "caller_address", None)
    address = get() if callable(get) else None
    if address:
        for h in known:
            if h.address == address:
                return h
    return None


CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)", re.S)  # may span lines of one paragraph
PLACEHOLDER = re.compile(r"(branch <branch>(?: from <base>)?)|<(report path|lane|branch|base|commit)>")
BLOCK_START = re.compile(r" {0,3}(?:[-*+]|\d+[.)])(?:\s|$)| {0,3}#{1,6}(?:\s|$)"
                         r"| {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")  # list item, heading, thematic break
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")


def fill_brief(text: str, report: Path, lane: str, ws: Workspace) -> str:
    """Fill <report path>, <lane>, <branch>, <base> and <commit>, except in text that is quoted: lines
    starting with `>` (and the unprefixed text lines right after one, a lazy continuation; a blank line,
    list item, heading, thematic break or fence ends it), fenced code blocks and inline code spans (which
    may wrap across lines of a paragraph, not across list items) stay word for word. A header phrase
    `branch <branch> from <base>` of a lane with no branch reads `commit <sha> from <base>` (a review
    lane) or `no branch, base <base>` (a lane in the main checkout), never "branch none"."""
    values = {"report path": str(report), "lane": lane, "branch": ws.branch or "none", "base": ws.base,
              "commit": ws.commit or "none"}
    hit = False

    def sub(m: re.Match) -> str:
        nonlocal hit
        if m.group(1):  # the header phrase
            if ws.branch:
                return m.group(1).replace("<branch>", ws.branch).replace("<base>", ws.base)
            if ws.commit:
                return f"commit {ws.commit}" + (f" from {ws.base}" if "from" in m.group(1) else "")
            return "no branch" + (f", base {ws.base}" if "from" in m.group(1) else "")
        hit = hit or m.group(2) == "report path"
        return values[m.group(2)]

    def fill_line(line: str) -> str:
        parts, at = [], 0
        for span in CODE_SPAN.finditer(line):
            parts += [PLACEHOLDER.sub(sub, line[at:span.start()]), span.group()]
            at = span.end()
        return "".join(parts) + PLACEHOLDER.sub(sub, line[at:])

    def closes(line: str, fence: str) -> bool:
        f = FENCE.match(line.rstrip("\n"))
        return bool(f) and f.group(1)[0] == fence[0] and len(f.group(1)) >= len(fence) and not f.group(2).strip()

    lines = text.splitlines(keepends=True)
    out, fence, plain, quoted = [], "", [], False

    def flush() -> None:  # a paragraph's plain lines, filled as one so a code span may wrap
        if plain:
            out.append(fill_line("".join(plain)))
            plain.clear()

    for i, line in enumerate(lines):
        f = FENCE.match(line.rstrip("\n"))
        opens = (f and not (f.group(1)[0] == "`" and "`" in f.group(2))
                 and any(closes(l, f.group(1)) for l in lines[i + 1:]))  # an opener needs a closer
        if fence:
            out.append(line)
            if closes(line, fence):
                fence = ""
        elif line.lstrip().startswith(">") or (
                quoted and line.strip() and not opens and not BLOCK_START.match(line)):
            flush()
            quoted = True
            out.append(line)
        elif opens:
            flush()
            fence, quoted = f.group(1), False
            out.append(line)
        else:
            quoted = False
            if line.strip():
                if BLOCK_START.match(line):  # a list item or heading starts a new block: no span across it
                    flush()
                plain.append(line)
            else:
                flush()
                out.append(line)
    flush()
    result = "".join(out)
    if not hit:
        result = result.rstrip("\n") + f"\n\nReport to: {report}\n"
    return result


WORKSPACE_WORDS = {  # the default brief's workspace line and where the lane works, by workspace mode
    "branch": ("branch <branch> from <base>", "in this worktree only"),
    "commit": ("commit <commit> (detached, no branch)", "in this checkout of the commit, read-only"),
    "none": ("no worktree: the main checkout", "read-only"),
}


def default_brief(request: LaneRequest) -> str:
    where, how = WORKSPACE_WORDS[request.workspace]
    return (f"# Brief: {request.issue}\n\n"
            f"Lane <lane> · role {request.role} · tier {request.tier} · issue {request.issue} · "
            f"{where}\nReport to: <report path>\n\n"
            f"Read AGENTS.md and `bd show {request.issue}`, then do what the issue asks, {how}. "
            f"When you stop, for any reason, write your report to <report path> in the "
            f"shape of the report template (`{REPORT_TEMPLATE}`, next to this brief), then end your turn.\n")


def kit_line(kit: RoleKit | None) -> str:
    """The brief's line naming the skills and tools config gives the lane's role; "" when none."""
    if kit is None or not (kit.skills or kit.tools):
        return ""
    if not kit.tools:
        return f"Use these skills: {', '.join(kit.skills)}."
    if not kit.skills:
        return f"Use these tools: {', '.join(kit.tools)}."
    return f"Use these skills: {', '.join(kit.skills)}; tools: {', '.join(kit.tools)}."


def add_kit_line(brief: str, report: Path, line: str) -> str:
    """The filled brief with `line` right after its `Report to: <report>` line, else at the end."""
    if not line:
        return brief
    lines = brief.splitlines(keepends=True)
    for i, l in enumerate(lines):
        if l.rstrip("\n") == f"Report to: {report}":
            return "".join([*lines[:i + 1], f"{line}\n", *lines[i + 1:]])
    return brief.rstrip("\n") + f"\n\n{line}\n"


class BriefPlacer:
    """A Workspace provider around another: after create, writes the lane's brief (report path filled
    in, and the role's skills and tools line when config sets one) to <workspace>/.bosun/lanes/<lane>/brief.md,
    with the report template beside it.
    The folder ignores itself. A workspace on another
    machine gets both files through the orchestrator's optional `write_file`."""

    def __init__(self, inner: Any, brief_text: str | None, orchestrator: Any = None, kit: str = ""):
        self.inner, self.brief_text, self.orchestrator, self.kit = inner, brief_text, orchestrator, kit

    def requires(self) -> list[str]:
        return optional(self.inner, "requires")

    def create(self, request: LaneRequest) -> Workspace:
        ws = self.inner.create(request)
        folder = ws.path / LANE_DIR / request.lane_id
        text = self.brief_text if self.brief_text is not None else default_brief(request)
        report = folder / "report.md"
        brief = add_kit_line(fill_brief(text, report, request.lane_id, ws), report, self.kit)
        try:
            if ws.machine is not None:
                write = getattr(self.orchestrator, "write_file", None)
                if not callable(write):
                    raise PortError(f"the orchestrator cannot write the brief on {ws.machine}")
                write(ws.machine, str(ws.path / LANE_DIR / ".gitignore"), "*\n")
                write(ws.machine, str(folder / "brief.md"), brief)
                write(ws.machine, str(folder / REPORT_TEMPLATE), (ROOT / "templates" / "report.md").read_text())
                return ws
            try:
                folder.mkdir(parents=True, exist_ok=True)
                ignore = ws.path / LANE_DIR / ".gitignore"
                if not ignore.exists():
                    ignore.write_text("*\n")
                (folder / "brief.md").write_text(brief)
                (folder / REPORT_TEMPLATE).write_text((ROOT / "templates" / "report.md").read_text())
            except OSError as e:
                raise PortError(f"could not write the brief into {ws.path}: {e}") from None
        except Exception:
            # The pipeline never sees a workspace whose create raised, so it cannot undo it: do it here.
            if ws.created:
                try:
                    self.inner.remove(ws, force=False)
                except Exception as e:  # noqa: BLE001 - the brief's failure is the one to report
                    warn(f"could not remove the workspace {ws.path} after the brief failed: {e}")
            raise
        return ws

    def remove(self, workspace: Workspace, force: bool = False) -> None:
        self.inner.remove(workspace, force=force)

    def list(self) -> list[Workspace]:
        return self.inner.list()


class PushScanPlacer:
    """A Workspace provider around another, for a ratchet lane: after create, every push from the lane's
    worktree first runs `bosun ratchet push-scan`, through a pre-push hook set for that worktree only
    (scan.install_push_scan). A push that would publish a secret, private data or (in a public repo) a
    private name is refused before it leaves the machine. Not for a workspace on another machine."""

    def __init__(self, inner: Any, project: str):
        self.inner, self.project = inner, project

    def requires(self) -> list[str]:
        return optional(self.inner, "requires")

    def create(self, request: LaneRequest) -> Workspace:
        ws = self.inner.create(request)
        try:
            if ws.machine is not None or ws.mode != "branch":
                raise PortError(f"the push scan is set up for a new branch on this machine only, not for a "
                                f"{ws.mode} workspace on {ws.machine or 'this machine'}")
            try:
                scan.install_push_scan(ws.path, push_scan_command(self.project))
            except (away.AwayError, OSError) as e:
                raise PortError(f"could not set up the push scan in {ws.path}: {e}") from None
        except Exception:
            if ws.created:  # as BriefPlacer: the pipeline cannot undo a create that raised
                try:
                    self.inner.remove(ws, force=False)
                except Exception as e:  # noqa: BLE001 - the scan's failure is the one to report
                    warn(f"could not remove the workspace {ws.path} after the push scan failed: {e}")
            raise
        return ws

    def remove(self, workspace: Workspace, force: bool = False) -> None:
        self.inner.remove(workspace, force=force)

    def list(self) -> list[Workspace]:
        return self.inner.list()


def push_scan_command(project: str) -> list[str]:
    """How a ratchet lane's pre-push hook runs `bosun ratchet push-scan`: this checkout's launcher by this
    Python, else `bosun` from PATH."""
    launcher = ROOT / "bin" / "bosun"
    found = [sys.executable, str(launcher)] if launcher.is_file() else [shutil.which("bosun") or ""]
    if not found[-1]:
        raise PortError("cannot find the bosun launcher for the push scan hook")
    return [*found, "ratchet", "push-scan", "--project", project]


def cmd_ratchet_push_scan(args: argparse.Namespace) -> int:
    """Run by a ratchet lane's pre-push hook, with git's pre-push input on stdin and the worktree as the
    current folder: refuse (exit 1) a push any of whose new commits adds a hit in a line, a path or its
    message."""
    repo = Path.cwd()
    heads = scan.pushed_heads(sys.stdin.read().splitlines())
    if not heads:
        return EXIT_OK
    try:
        hits = scan.push_hits(repo, heads, names_to_scan(args.project, repo))
    except away.AwayError as e:
        raise CliError(f"push refused: cannot scan what it would publish ({e}); nothing pushed") from None
    if hits:
        raise CliError("push refused: " + scan_refusal(hits, "nothing pushed") + "\n"
                       "  fix: rewrite the unpushed commits so that none holds it (a new commit on top "
                       "still pushes the one that does): git commit --amend for the last one, git rebase -i "
                       "to edit or drop an earlier one")
    return EXIT_OK


def issue_titles(store: StateStore, project: str) -> dict[str, str]:
    try:
        return json.loads((store.root / project / "issues.json").read_text())
    except (FileNotFoundError, ValueError):
        return {}


def remember_title(store: StateStore, project: str, issue: str, title: str) -> None:
    titles = issue_titles(store, project)
    titles[issue] = title
    path = store.root / project / "issues.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(titles, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def cmd_lane_open(args: argparse.Namespace) -> int:
    name, repo = resolve_project(args.project)
    store = StateStore()
    cfg = load(repo)
    brief_text = None
    if args.brief:
        try:
            brief_text = Path(args.brief).expanduser().read_text()
        except OSError as e:
            raise CliError(f"--brief: {e}") from None
    meta = persona_meta(args.role)
    mode = meta.get("workspace") or "branch"
    if mode not in WORKSPACE_MODES:
        raise CliError(f"persona {args.role}: workspace {mode!r}: one of {', '.join(WORKSPACE_MODES)}")
    if mode == "commit" and not args.commit:
        raise CliError(f"a {args.role} lane checks out the commit under review: pass --commit <sha>")
    if mode != "commit" and args.commit:
        raise CliError(f"--commit is for review roles; a {args.role} lane gets "
                       + ("a new branch" if mode == "branch" else "no worktree"))
    base = None
    if args.ratchet:
        if mode != "branch":
            raise CliError(f"--ratchet is for a lane on a new branch; a {args.role} lane gets "
                           + ("the commit under review" if mode == "commit" else "no worktree"))
        if args.machine:
            raise CliError("--ratchet runs the lane on this machine: its push scan hook is set up here only")
        st = shown(store, name)
        if st is None:
            raise CliError(f"the ratchet is off for {name}; a ratchet lane needs a period (`bosun ratchet on`)")
        base = st["git"]["branch"]
    tier = args.tier or meta.get("default_tier") or "standard"
    if tier not in TIERS:
        raise CliError(f"tier {tier!r}: one of {', '.join(TIERS)}")
    ports = build_ports(name, repo, cfg, store, tier, model=args.model)
    if ports.harness is None:
        raise CliError(f'tier {tier!r} is "none" in {name}: no agent runs on it; pass another --tier')
    if args.ratchet:
        why = ratchet_open_refusal(store, name, args.issue, ports.tracker)
        if why:
            raise CliError(f"refused: {why}; the owner's work and open lanes come first")
    taken = {r.request.lane_id for r in store.list_lanes(name)} | {coordinator_id(name)}
    lane_id = args.lane or derive_lane_id(args.issue, cfg.project_key, args.role, taken)
    try:
        check_name("lane", lane_id)
    except ValueError as e:
        raise CliError(str(e)) from None
    if lane_id in taken:
        raise CliError(f"lane {lane_id} already exists in {name}")
    coord = store.get_coordinator(name)
    if coord is not None and (on := Orchestrators(store).name_of(coord)) != cfg.orchestrator:
        # Its `lane wait` would not see every event of a lane on another orchestrator: refuse the mix.
        raise CliError(f"{name}'s coordinator runs on orchestrator {on}, the project is now on "
                       f"{cfg.orchestrator}: restart the coordinator (`bosun coordinator stop {name}`, then "
                       f"`bosun coordinator start {name}`), or set the project's orchestrator back to {on}")
    parent = caller_handle(name, store, ports.orchestrator)
    trust = trust_problem(ports.harness, repo)
    if trust:
        warn(trust)
    request = LaneRequest(project=name, issue=args.issue, role=args.role, tier=tier, lane_id=lane_id,
                          brief=LANE_DIR / lane_id / "brief.md", parent=parent, workspace=mode,
                          commit=args.commit if mode == "commit" else None, machine=args.machine or None,
                          base=base, model=args.model, policy=cfg.policies[args.role])
    ports = dataclasses.replace(ports, workspace=BriefPlacer(ports.workspace, brief_text, ports.orchestrator,
                                                             kit_line(cfg.roles.get(args.role))))
    if args.ratchet:  # every push the lane makes is scanned first (docs/ratchet.md, The push scan)
        ports = dataclasses.replace(ports, workspace=PushScanPlacer(ports.workspace, name))
    result = open_lane(request, ports, store, persona_loader(), home=cfg.machine)
    for err in result.errors:
        warn(err)
    if result.ok:
        try:
            remember_title(store, name, args.issue, ports.tracker.get(args.issue).title)
        except (PortError, OSError) as e:
            warn(f"issue title: {e}")
    if args.json:
        print_json(result)
    elif result.ok:
        ws = result.workspace
        print(f"{lane_id} {result.handle.address} {ws.branch or ws.commit or '-'}")
    if result.ok:
        return EXIT_OK
    if not args.json:
        extra = f" (retry after {int(result.retry_after)}s)" if result.retry_after else ""
        print(f"bosun: lane {lane_id} {result.status}: {result.reason}{extra}", file=sys.stderr)
    return EXIT_DEFERRED if result.status == "deferred" else EXIT_ERROR


def ratchet_open_refusal(store: StateStore, project: str, issue: str, tracker: Any) -> str | None:
    """Why a ratchet build lane may not open for `issue`, or None: the rules bosun can check exactly. The
    free slot, one working ratchet builder (a blocked item's lane waits open beside its fix item's) and the
    files open lanes change stay with the coordinator (skills/bosun-ratchet)."""
    for r in store.list_lanes(project):
        if r.phase in ("closed", "failed"):  # as the pipeline counts the lanes that hold an issue
            continue
        if r.request.issue == issue:
            return f"{issue} has an open lane ({r.request.lane_id})"
    try:
        status = tracker.get(issue).status
    except PortError as e:
        return f"cannot read {issue} ({e.reason})"
    if status != "open":
        return f"{issue} is {status}, not open: a claimed issue is someone's work"
    return None


def find_lane(lane_id: str, project: str | None) -> tuple[str, Path, LaneRecord | None, dict | None]:
    """(project, repo, lane record or None, coordinator record or None) for a lane id."""
    store = StateStore()
    projects = read_projects()
    if project is None:
        try:
            project = resolve_project(None)[0]
        except CliError:
            project = None
    order = [project] if project else sorted(projects)
    hits = []
    for p in order:
        if p not in projects:
            raise CliError(f"no project named {p!r}")
        try:
            hits.append((p, projects[p], store.read_lane(p, lane_id), None))
        except (FileNotFoundError, ValueError):
            coord = store.get_coordinator(p)
            if coord is not None and coord.get("lane_id") == lane_id:
                hits.append((p, projects[p], None, coord))
    if not hits:
        raise CliError(f"no lane {lane_id!r}" + (f" in {project}" if project else ""))
    if len(hits) > 1:
        raise CliError(f"lane {lane_id!r} is in several projects ({', '.join(h[0] for h in hits)}); pass --project")
    return hits[0]


def cmd_lane_send(args: argparse.Namespace) -> int:
    timeout = send_timeout(args)
    project, repo, rec, coord = find_lane(args.lane, args.project)
    if rec is not None and (rec.handle is None or rec.phase == "closed"):
        raise CliError(f"lane {args.lane} is {rec.phase}; nothing to send to")
    store = StateStore()
    at = time.time()  # before sending: a report written in answer is newer
    result, earlier = send_to(project, repo, store, rec, coord, args.text, timeout)
    if result.route == "pending":  # not typed and maybe never read: not a send the lane works on
        return EXIT_ERROR
    if rec is not None:
        delivered = result.delivered  # None for a terminal lane: the send's time counts
        if result.route == "inbox" and (inbox := local_inbox(rec)):  # exact where the folder is here
            delivered = inbox_claimed_at(inbox) or delivered

        def sent(now: LaneRecord) -> LaneRecord:
            # A lane that reported is at work again: its phase says so until its next report.
            phase = "started" if now.phase == "reported" else now.phase
            times = {**now.times, "sent": at}
            if delivered is not None:
                times["delivered"] = delivered
            new = dataclasses.replace(now, phase=phase, times=times)
            if earlier is None or now.times.get("reported", 0) > (delivered or at):  # an answer was taken
                return new
            # Seen, not taken: `lane wait` takes only a report that differs from this one.
            return dataclasses.replace(new, remote_report=seen_report(earlier))
        store.update_lane(project, args.lane, sent)
    return EXIT_OK


def cmd_lane_close(args: argparse.Namespace) -> int:
    project, repo, rec, _ = find_lane(args.lane, args.project)
    if rec is None:
        raise CliError(f"{args.lane} is a coordinator; use `bosun coordinator stop {project}`")
    if rec.phase == "closed":
        raise CliError(f"lane {args.lane} is already closed")
    store = StateStore()
    ports = build_ports(project, repo, lane_config(load(repo), rec), store)
    result = close_lane(project, args.lane, args.outcome, ports, store, reason=args.reason or "",
                        force=args.force)
    if args.json:
        print_json(result)
    elif result.ok:
        print(f"{args.lane} closed ({args.outcome}" + (", workspace removed)" if result.workspace_removed else ")"))
    else:
        print(f"{args.lane} not closed ({args.outcome}"
              + (", workspace removed)" if result.workspace_removed else ")"))
    for err in result.errors:
        print(f"bosun: {args.lane}: {err}", file=sys.stderr)
    return EXIT_OK if result.ok else EXIT_ERROR


_GOOD_CHECK = {"SUCCESS", "SKIPPED", "NEUTRAL"}


def check_problems(rollup: Any) -> list[str]:
    """`name (state)` for every check in a gh statusCheckRollup that is not success, skipped or neutral."""
    bad = []
    for c in rollup or []:
        name = c.get("name") or c.get("context") or "check"
        status = str(c.get("status") or "").upper()
        value = str(c.get("conclusion") or c.get("state") or "").upper()
        if status and status != "COMPLETED":
            bad.append(f"{name} (pending)")
        elif value not in _GOOD_CHECK:
            bad.append(f"{name} ({(value or 'pending').lower()})")
    return bad


def merge_refusal(pr: Mapping[str, Any], head: str) -> str | None:
    """Why this PR may not be merged at `head`, as one line, or None when it may."""
    n, actual = pr.get("number"), str(pr.get("headRefOid") or "")
    if str(pr.get("state", "")).upper() != "OPEN":
        return f"PR #{n} is {str(pr.get('state', '')).lower()}, not open"
    if pr.get("isDraft"):
        return f"PR #{n} is a draft"
    if actual != head:
        return f"head moved, review the new commit: PR #{n} is at {actual[:12]}, you passed {head[:12]}"
    bad = check_problems(pr.get("statusCheckRollup"))
    if bad:
        return f"PR #{n} checks not green: {', '.join(bad)}"
    mergeable = str(pr.get("mergeable", "")).upper()
    state = str(pr.get("mergeStateStatus", "")).upper()
    if mergeable == "CONFLICTING" or state == "DIRTY":
        return f"PR #{n} has merge conflicts with {pr.get('baseRefName') or 'the base'}"
    if state == "BEHIND":
        return f"PR #{n} is behind {pr.get('baseRefName') or 'the base'}; merge the base in and rerun the checks"
    if mergeable != "MERGEABLE":
        return f"PR #{n} is not mergeable yet (mergeable={mergeable.lower() or 'unknown'}); try again shortly"
    return None


def pr_of_branch(repo: Path, branch: str) -> tuple[int, dict[str, Any]]:
    """The lane's PR, as `gh pr view <branch>` gives it: (number, fields)."""
    if shutil.which("gh") is None:
        raise CliError("gh is not installed; cannot merge")
    fields = ("number,state,headRefOid,isDraft,mergeable,mergeStateStatus,statusCheckRollup,baseRefName,"
              "headRefName,isCrossRepository,body")
    try:
        p = subprocess.run(["gh", "pr", "view", branch, "--json", fields], cwd=repo,
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise CliError(f"gh pr view failed: {e}") from None
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip().splitlines()
        raise CliError(f"no PR for {branch}" + (f" ({detail[0]})" if detail else ""))
    try:
        pr = json.loads(p.stdout)
        return int(pr["number"]), pr
    except (ValueError, KeyError, TypeError):
        raise CliError(f"no PR for {branch} (unreadable gh output)") from None


def pull_base(repo: Path, base: str) -> str | None:
    """Fast-forward the main checkout after a merge into `base`, when it is clean and on `base`; else why not."""
    if _git(["status", "--porcelain"], repo) != "" or _git(["rev-parse", "--abbrev-ref", "HEAD"], repo) != base:
        return f"{repo} is not clean and on {base}; not updated"
    if _git(["pull", "--ff-only"], repo) is None:
        return f"{repo}: git pull --ff-only failed; update it yourself"
    return None


def cmd_lane_merge(args: argparse.Namespace) -> int:
    project, repo, rec, _ = find_lane(args.lane, args.project)
    if rec is None:
        raise CliError(f"{args.lane} is a coordinator, not a lane")
    if rec.phase == "closed":
        raise CliError(f"lane {args.lane} is already closed")
    if rec.workspace is None:
        raise CliError(f"lane {args.lane} has no branch")
    branch = rec.workspace.branch
    if rec.workspace.mode != "branch" or not branch:
        raise CliError(f"lane {args.lane} is a {rec.request.role} lane with no branch; "
                       "merge the builder's lane")
    if rec.workspace.base.startswith("away/"):
        return merge_away(args, project, repo, rec)
    number, pr = pr_of_branch(repo, branch)
    refusal = merge_refusal(pr, args.head)
    if not refusal and str(pr.get("baseRefName") or "").startswith("away/"):
        refusal = (f"PR #{number} targets {pr['baseRefName']}; only a ratchet lane (`bosun lane open --ratchet`) "
                   "merges into an away branch")
    if not refusal:
        try:
            refusal = away.away_commits(repo, rec.workspace.base, branch, args.head)
        except away.AwayError as e:
            refusal = f"cannot check the head for away commits ({e})"
    if refusal:
        raise CliError(f"{args.lane}: {refusal}")
    sha = str(pr["headRefOid"])
    try:
        m = subprocess.run(["gh", "pr", "merge", str(number), "--squash", "--delete-branch",
                            "--match-head-commit", sha], cwd=repo, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        raise CliError(f"{args.lane}: gh pr merge failed: {e}; lane left open") from None
    if m.returncode != 0:
        detail = (m.stderr or m.stdout).strip()
        raise CliError(f"{args.lane}: gh pr merge failed: {detail}; lane left open")
    store = StateStore()
    ports = build_ports(project, repo, lane_config(load(repo), rec), store)
    record_merged(project, args.lane, ports, store, pr=number, sha=sha)
    result = close_lane(project, args.lane, "merged", ports, store,
                        reason=args.reason or f"PR #{number} merged")
    note = pull_base(repo, str(pr.get("baseRefName") or default_base(repo)))
    if args.json:
        print_json({"lane": args.lane, "project": project, "pr": number, "sha": sha,
                    "workspace_removed": result.workspace_removed, "errors": list(result.errors), "note": note})
    else:
        print(f"merged {args.lane} PR #{number} {sha[:7]}")
    if note:
        print(f"bosun: {note}", file=sys.stderr)
    for err in result.errors:
        print(f"bosun: {args.lane}: {err}", file=sys.stderr)
    return EXIT_OK if result.ok else EXIT_ERROR


def away_refusal(pr: Mapping[str, Any], head: str, branch: str) -> str | None:
    """Why a ratchet lane's PR may not merge into `branch` at `head`, or None. CI is not asked."""
    n, actual = pr.get("number"), str(pr.get("headRefOid") or "")
    if str(pr.get("state", "")).upper() != "OPEN":
        return f"PR #{n} is {str(pr.get('state', '')).lower()}, not open"
    if pr.get("isDraft"):
        return f"PR #{n} is a draft"
    if actual != head:
        return f"head moved, review the new commit: PR #{n} is at {actual[:12]}, you passed {head[:12]}"
    if pr.get("baseRefName") != branch:
        return f"PR #{n} targets {pr.get('baseRefName')}, not the away branch {branch}"
    return None


def names_to_scan(project: str, repo: Path) -> dict[str, str] | None:
    """The private names an away merge or `drained` refuses, or None when the repo is private. Its
    visibility is read through gh once; unreadable counts as public (fail closed)."""
    rc, out = run_tool(["gh", "repo", "view", "--json", "visibility", "--jq", ".visibility"], repo, timeout=60)
    if rc == 0 and out.strip().upper() in ("PRIVATE", "INTERNAL"):
        return None
    return scan.private_names(project, read_projects())


def scan_refusal(hits: Sequence[str], outcome: str = "nothing merged") -> str:
    """A scan's refusal: one line, then one line per hit (kind and where, never the value)."""
    return (f"what it would publish holds {len(hits)} secret or private-name hit(s), values not shown; "
            f"{outcome}\n{scan.refusal(hits)}")


def merge_away(args: argparse.Namespace, project: str, repo: Path, rec: LaneRecord) -> int:
    """A ratchet lane: merge its reviewed head into the away branch, gated on the project's own checks
    run on that very merge, and record it under the project's ratchet lock. GitHub CI is shown only."""
    store = StateStore()
    cfg = load(repo)
    lane, branch, target = args.lane, rec.workspace.branch, rec.workspace.base
    paths: list[str] = []

    def gate(st: Mapping[str, Any] | None) -> str | None:
        if st is None:
            return f"the ratchet is off for {project}; nothing merges into {target}"
        if st["git"]["branch"] != target:
            return f"the lane was cut from {target}, but the ratchet's away branch is {st['git']['branch']}"
        why = ratchet.why_no_merge(st, lane)
        if why:
            return why
        hits = ratchet.deny_hits(paths, st["owner"].get("deny_paths") or ())
        if hits:
            return f"the item changes a denied path: {', '.join(hits[:5])}" + (" ..." if len(hits) > 5 else "")
        return None

    st = shown(store, project)
    refusal = gate(st)
    if refusal:
        raise CliError(f"{lane}: {refusal}")
    item = st["cycle"]["item"]
    if not cfg.checks:
        raise CliError(f"{lane}: {project} names no local checks, and an away merge is gated on them: set "
                       'checks = ["<command>", ...] in .bosun/project.toml')
    number, pr = pr_of_branch(repo, branch)
    refusal = away_refusal(pr, args.head, target)
    if refusal:
        raise CliError(f"{lane}: {refusal}")
    bad = check_problems(pr.get("statusCheckRollup"))
    ci = ("CI not run" if not pr.get("statusCheckRollup")
          else "CI green" if not bad else f"CI not green: {', '.join(bad)}")
    try:
        away.fetch_commit(repo, branch, args.head)
        tip = away.away_tip(repo, target)
        trial = away.Trial(repo, tip, args.head,
                           f"away: {item}\n\nPull request #{number} (lane {lane}, head {args.head})")
    except away.AwayError as e:
        raise CliError(f"{lane}: {e}") from None
    try:
        paths = trial.changed_paths()
        refusal = gate(shown(store, project))
        if refusal:
            raise CliError(f"{lane}: {refusal}")
        # What the item publishes: its added lines, the messages of the commits it carries, its title and its
        # PR's body (docs: The ratchet, Away merge).
        names = names_to_scan(project, repo)
        try:
            hits = (scan.text_hits("item title", item, names)
                    + scan.text_hits("PR body", str(pr.get("body") or ""), names)
                    + scan.diff_hits(scan.added_paths(repo, trial.tip, trial.merge),
                                     scan.added_lines(repo, trial.tip, trial.merge), names)
                    + scan.message_hits(scan.commit_messages(repo, args.head, trial.tip), names))
        except away.AwayError as e:
            raise CliError(f"{lane}: cannot scan the item ({e}); nothing merged") from None
        if hits:
            raise CliError(f"{lane}: {scan_refusal(hits)}")
        log = store.root / project / "checks" / f"{lane}.log"
        failed = away.run_checks(cfg.checks, trial.path, cfg.checks_timeout, log)
        if failed:
            raise CliError(f"{lane}: {failed}; nothing merged ({ci})")

        def record(st: dict[str, Any], at: Any) -> Any:
            why = gate(st)  # again, under the lock: another coordinator may have taken the last slot
            if why:
                raise CliError(f"{lane}: {why}; nothing merged")
            new, data = ratchet.merged(st, at, lane, trial.merge, number, issue=rec.request.issue)
            try:
                away.push(repo, trial.merge, target, trial.tip)  # under the lock: the count and the branch move together
            except away.AwayError as e:
                raise CliError(f"{lane}: {e}") from None
            new = _ensure_summary_pr(project, repo, new)
            return new, new, [("ratchet.cycle", {"project": project, **data})]

        st = settled(store, project_hooks(project, repo, cfg, store), project, record)
    finally:
        trial.close()
    rc, why = run_tool(["git", "push", "-q", "origin", "--delete", branch], repo)
    note = None if rc == 0 else f"could not delete {branch} on origin ({why})"
    ports = build_ports(project, repo, lane_config(cfg, rec), store)
    record_merged(project, lane, ports, store, pr=number, sha=args.head, merge=trial.merge, target=target)
    result = close_lane(project, lane, "merged", ports, store,
                        reason=args.reason or f"PR #{number} merged into {target}")
    most = st["caps"].get("max_items")
    items = f"{len(st['merges'])}/{most if most is not None else '-'}"
    if args.json:
        print_json({"lane": lane, "project": project, "pr": number, "sha": args.head, "merge": trial.merge,
                    "target": target, "items": len(st["merges"]), "ci": ci,
                    "workspace_removed": result.workspace_removed, "errors": list(result.errors), "note": note})
    else:
        print(f"merged {lane} PR #{number} {args.head[:7]} into {target} as {trial.merge[:7]} "
              f"(items {items}; checks passed; {ci})")
    if note:
        print(f"bosun: {note}", file=sys.stderr)
    for err in result.errors:
        print(f"bosun: {lane}: {err}", file=sys.stderr)
    return EXIT_OK if result.ok else EXIT_ERROR


def lane_json(rec: LaneRecord, titles: Mapping[str, str], live: Mapping[str, AgentStatus],
              pr: Any = None, default_harness: str = "") -> dict[str, Any]:
    q, h = rec.request, rec.handle
    return {
        "lane_id": q.lane_id, "issue": q.issue, "issue_title": titles.get(q.issue), "role": q.role,
        "tier": q.tier,
        "model": model_label(q.model, default_harness) if q.model else None,
        "branch": (rec.workspace.branch or None) if rec.workspace else None, "pr": pr,
        "phase": rec.phase, "address": h.address if h else None,
        "machine": lane_machine(rec),
        "parent": q.parent.lane_id if q.parent else None,
        "status": live.get(h.address, AgentStatus.UNKNOWN) if h else AgentStatus.UNKNOWN,
        "report_path": str(path) if (path := report_path(rec)) else None,
        "doc": doc_of(rec),
        "pending": inbox_pending(inbox) if rec.phase != "closed" and (inbox := local_inbox(rec)) else None,
        "unseen": inbox_unseen(inbox) if rec.phase != "closed" and rec.seen_marker and inbox else None,
    }


def lane_machine(rec: LaneRecord) -> str | None:
    """The machine the lane runs on, as the orchestrator names it; None: this one."""
    return ((rec.handle.machine if rec.handle else None) or (rec.workspace.machine if rec.workspace else None)
            or rec.request.machine)


def coordinator_pending(repo: Path, coord: Mapping[str, Any]) -> int | None:
    """Messages waiting in the coordinator's inbox; None for one that is typed to."""
    if coord.get("delivery") != "inbox":
        return None
    return inbox_pending(inbox_dir(repo, coord["lane_id"]))


def coordinator_json(repo: Path, coord: Mapping[str, Any], live: Mapping[str, AgentStatus],
                     default_harness: str = "") -> dict[str, Any]:
    """A `lane list` row for the coordinator: the lane keys, role "coordinator", no issue or branch."""
    address = coord.get("address")
    return {
        "lane_id": coord["lane_id"], "issue": None, "issue_title": None, "role": "coordinator",
        "tier": coord.get("tier"),
        "model": model_label(coord["model"], default_harness) if coord.get("model") else None,
        "branch": None, "pr": None, "phase": "started", "address": address,
        "machine": coord.get("machine"),
        "parent": None, "status": live.get(address, AgentStatus.UNKNOWN) if address else AgentStatus.UNKNOWN,
        "report_path": None, "doc": None, "pending": coordinator_pending(repo, coord), "unseen": None,
    }


def open_lanes(store: StateStore, project: str) -> list[LaneRecord]:
    recs = [r for r in store.list_lanes(project) if r.phase != "closed"]
    return sorted(recs, key=lambda r: (r.times.get("requested", r.times.get("started", 0)), r.request.lane_id))


def cmd_lane_list(args: argparse.Namespace) -> int:
    projects = read_projects()
    if args.project:
        names = [resolve_project(args.project)[0]]
    else:
        try:
            names = [resolve_project(None)[0]]
        except CliError:
            names = sorted(projects)
    store = StateStore()
    orchs = Orchestrators(store)  # each lane's live status from the orchestrator it runs on
    rows = []
    lanes = 0
    for n in names:
        titles = issue_titles(store, n)
        default_harness = default_harness_of(n, projects[n], store)
        coord = store.get_coordinator(n)
        if coord is not None:  # first, so `lane send` targets are all in one list
            rows.append({"project": n, **coordinator_json(projects[n], coord, orchs.live(coord),
                                                          default_harness)})
        recs = open_lanes(store, n)
        lanes += len(recs)
        rows += [{"project": n, **lane_json(r, titles, orchs.live(r), default_harness=default_harness)}
                 for r in recs]
    if args.json:
        print_json(rows)
        return EXIT_OK
    for r in rows:
        status = to_json(r["status"])
        print(f"{r['lane_id']}  {r['phase']}/{status}  {r['role']}·{r['tier']}  {r['issue'] or '-'}  "
              f"{r['branch'] or '-'}  {r['address'] or '-'}" + (f"  on {r['machine']}" if r.get("machine") else "")
              + (f"  parent {r['parent']}" if r["parent"] else ""))
    if not lanes:
        print("no open lanes")
    return EXIT_OK


# -- wait ---------------------------------------------------------------------------------------------

def parse_result(text: str) -> dict[str, str]:
    """The `key: value` lines at the top of a report's `## Result` section."""
    out: dict[str, str] = {}
    lines = text.splitlines()
    try:
        start = next(i for i, l in enumerate(lines) if l.strip() == "## Result")
    except StopIteration:
        return out
    for line in lines[start + 1:]:
        s = line.strip()
        if s.startswith("## "):
            break
        if not s:
            if out:
                break
            continue
        m = re.match(r"^([a-z][a-z0-9_-]*):\s*(.*)$", s)
        if not m:
            break
        out[m.group(1)] = m.group(2).strip()
    return out


def report_path(rec: LaneRecord) -> Path | None:
    if rec.workspace is None or rec.workspace.machine is not None:
        return None
    return rec.workspace.path / LANE_DIR / rec.request.lane_id / "report.md"


def remote_report_path(rec: LaneRecord) -> str | None:
    """The absolute path of the lane's report.md on the machine its workspace is on; None: a local lane."""
    if rec.workspace is None or rec.workspace.machine is None:
        return None
    return str(rec.workspace.path / LANE_DIR / rec.request.lane_id / "report.md")


def local_inbox(rec: LaneRecord) -> Path | None:
    """The inbox of a lane that reads one, when its workspace is on this machine; else None."""
    if rec.delivery != "inbox" or rec.workspace is None or rec.workspace.machine is not None:
        return None
    return inbox_dir(rec.workspace.path, rec.request.lane_id)


def answers_after(rec: LaneRecord) -> float:
    """A report answers the last message only when it is newer than this: the time of the last `lane send`,
    or, later than that, when the lane's reader claimed a message (as the record has it, or, for a lane here,
    as `inbox/delivered/` shows it, which covers a message claimed after `lane send` had ended). For a lane
    whose reader queues, the newest claimed message counts from when its agent saw it, and math.inf until
    then (`inbox_claimed_at`): the report of the turn it was queued behind is no answer. 0: neither."""
    inbox = local_inbox(rec)
    return max(rec.times.get("sent", 0), rec.times.get("delivered", 0),
               (inbox_claimed_at(inbox, queued=rec.seen_marker) if inbox else None) or 0)


def report_time(rec: LaneRecord) -> float | None:
    """When the lane's current report was written: the file's mtime here, or, for a lane on another machine,
    when `lane wait` read it there (times["reported"]). None: no report."""
    if remote_report_path(rec) is not None:
        return rec.times.get("reported") if rec.remote_report else None
    path = report_path(rec)
    try:
        return path.stat().st_mtime if path else None
    except OSError:
        return None


def plain_file(path: Path, root: Path | None = None) -> os.stat_result | None:
    """The lstat of a regular file with one link that is not a symlink, else None: the lane agent writes its
    folder, and a UI shows what we name. With `root` (the workspace), no folder from root down to the file may
    be a symlink either. The check holds when it runs, not when the file is read later."""
    try:
        if root is not None:
            cur = root
            for part in path.relative_to(root).parts[:-1]:
                cur = cur / part
                if not stat.S_ISDIR(os.lstat(cur).st_mode):
                    return None
        st = os.lstat(path)
    except (OSError, ValueError):
        return None
    return st if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 else None


def doc_of(rec: LaneRecord) -> dict[str, str] | None:
    """What a UI shows for the lane: its report.md, else brief.md, as {name, path}. A report counts when it is
    a plain file written after the last message (`answers_after`); the brief when it is a plain file. None: neither."""
    path = report_path(rec)
    if path is None:
        return None
    root = rec.workspace.path
    st = plain_file(path, root)
    if st is not None and st.st_mtime > answers_after(rec):
        return {"name": "report", "path": str(path)}
    brief = path.with_name("brief.md")
    return {"name": "brief", "path": str(brief)} if plain_file(brief, root) is not None else None


def read_result(path: Path) -> dict[str, str]:
    """A report's `## Result` lines; {} when it cannot be read (it is announced all the same)."""
    try:
        return parse_result(path.read_text())
    except (OSError, UnicodeError):
        return {}


def report_digest(path: Path, result: Mapping[str, str]) -> str:
    """What `lane wait` reports for a local report: the parsed `## Result` (what the event carries), or
    the file's bytes when it has none. A rewrite of prose outside `## Result` is the same report."""
    if result:
        data = json.dumps(dict(result), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    else:
        try:
            data = path.read_bytes()
        except OSError:
            data = b""
    return hashlib.sha256(data).hexdigest()


def report_of(rec: LaneRecord) -> dict[str, str | None] | None:
    """What the lane's report says, or None: no report, or the lane got a message after it was written. For a
    lane on another machine, the report `lane wait` last read there (status never reaches that machine)."""
    if remote_report_path(rec) is not None:
        taken = rec.remote_report or {}
        result = taken.get("result") or {}
        if not result or rec.times.get("reported", 0) <= answers_after(rec):
            return None
        return {k: result.get(k) for k in ("status", "verdict", "counts", "summary")}
    path = report_path(rec)
    if path is None:
        return None
    st = plain_file(path, rec.workspace.path)
    if st is None or st.st_mtime <= answers_after(rec):
        return None
    try:
        result = parse_result(path.read_text())
    except (OSError, UnicodeError):
        return None
    if not result:
        return None
    return {k: result.get(k) for k in ("status", "verdict", "counts", "summary")}


def resumed(store: StateStore, project: str, rec: LaneRecord, status: AgentStatus) -> bool:
    """Is the lane's agent at work again after a report it was seen waiting on? A fresh report of a lane
    that never stopped (it waits on a reviewer, polls CI) stays. "Waiting" includes a permission prompt
    (BLOCKED). Writes the lane record, always through the locked `update_lane`, which re-reads it: the
    first time the agent is seen not working after the report it notes `times["idle"]`; when it works
    again, a `reported` phase goes back to `started`, so `lane list` and `status` agree; when the agent
    stops working and the report shows again, the phase goes back to `reported`."""
    found = report_time(rec)
    if found is None:
        return False
    mtime = found
    lane_id = rec.request.lane_id

    def note_idle(now: LaneRecord) -> LaneRecord | None:
        if now.times.get("idle", 0) >= mtime:
            return None  # another status got there first
        return dataclasses.replace(now, times={**now.times, "idle": time.time()})

    def back_to_started(now: LaneRecord) -> LaneRecord | None:
        if now.phase != "reported" or now.times.get("idle", 0) < now.times.get("reported", 0):
            return None  # a newer report was taken since we looked
        return dataclasses.replace(now, phase="started")

    def back_to_reported(now: LaneRecord) -> LaneRecord | None:
        if now.phase != "started" or now.times.get("reported", 0) != mtime or answers_after(now) >= mtime:
            return None
        return dataclasses.replace(now, phase="reported")

    try:
        if status is AgentStatus.WORKING:
            if not rec.times.get("idle", 0) >= mtime > 0:
                return False
            store.update_lane(project, lane_id, back_to_started)
            return True
        if status in (AgentStatus.BLOCKED, AgentStatus.DONE, AgentStatus.IDLE) and rec.times.get("idle", 0) < mtime:
            store.update_lane(project, lane_id, note_idle)
        if rec.phase == "started" and rec.times.get("reported", 0) == mtime > 0:
            store.update_lane(project, lane_id, back_to_reported)  # hidden before, shown again
    except FileNotFoundError:  # the lane was removed under us
        return False
    return False


def take_report(store: StateStore, project: str, lane_id: str, mtime: float, digest: str = "") -> bool:
    """Mark the report written at `mtime` as taken, unless the lane record says it already was, that it
    answers an earlier message, or its `## Result` digest is the one already taken and no message came
    since (a rewrite of other prose is the same report). The check and the write are one locked step: of
    two waits, one gets True."""
    def take(cur: LaneRecord) -> LaneRecord | None:
        if cur.phase == "closed" or mtime <= max(cur.times.get("reported", 0), answers_after(cur)):
            return None
        if (digest and cur.report_digest == digest
                and cur.times.get("reported", 0) >= answers_after(cur)):
            return None  # the same report, not an answer to a new message
        return dataclasses.replace(cur, phase="reported", times={**cur.times, "reported": mtime},
                                   report_digest=digest)
    try:
        return store.update_lane(project, lane_id, take)[1]
    except FileNotFoundError:
        return False


def scan_reports(store: StateStore, projects: Sequence[str]) -> Event | None:
    """lane.reported for the first open lane whose report.md is newer than the last one seen."""
    for project in projects:
        for rec in open_lanes(store, project):
            path = report_path(rec)
            if path is None:
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime <= max(rec.times.get("reported", 0), answers_after(rec)):
                continue  # taken already, or it answers an earlier message
            result = read_result(path)  # before it counts as taken: a wait that dies here repeats it
            digest = report_digest(path, result)
            if not take_report(store, project, rec.request.lane_id, mtime, digest):
                continue  # another wait took it between our look and now, or it is the same result
            return Event("lane.reported", rec.request.lane_id, time.time(),
                         {"project": project, "report": str(path), "result": result, "source": "report"})
    return None


def read_remote(rec: LaneRecord, orch: Any) -> tuple[str | None, str | None]:
    """Read a remote lane's report there: (text, None), (None, reason) when it cannot be read, or
    (None, None) when there is no such file. Runs outside any lock: a read may take the adapter's timeout."""
    machine, path = rec.workspace.machine, remote_report_path(rec)
    read = getattr(orch, "read_file", None)
    if read is None:
        return None, f"report not read: the orchestrator cannot read files on {machine}"
    try:
        text = read(machine, path)
    except (PortError, OSError, UnicodeError, ValueError) as e:
        return None, f"report unreadable: {e}"
    if text is None:
        return None, None
    # The lane's output, untrusted: a lone surrogate becomes U+FFFD here, once, so the digest, the result,
    # the event log and a strict UTF-8 stdout all see valid text (a valid pair is kept).
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace"), None


def seen_report(text: str) -> dict[str, Any]:
    """What the lane record keeps of a report read on another machine."""
    return {"digest": hashlib.sha256(text.encode("utf-8")).hexdigest(), "result": parse_result(text)}


def settle_remote(store: StateStore, project: str, rec: LaneRecord,
                  text: str | None) -> tuple[LaneRecord | None, bool, dict[str, str]]:
    """Clear the lane's pending read and, when `text` differs from the last report taken, take it (phase
    `reported`, its result on the lane record), in one locked step. Gives (record as it stands, or None when
    the lane is gone; whether this call took the report; its result)."""
    seen = None if text is None else seen_report(text)
    result = {} if seen is None else seen["result"]
    digest = None if seen is None else seen["digest"]
    at = time.time()

    def change(cur: LaneRecord) -> LaneRecord | None:
        if cur.phase == "closed":
            return None
        times = {k: v for k, v in cur.times.items() if k not in ("pending", "failed")}
        if digest is not None and (cur.remote_report or {}).get("digest") != digest:
            return dataclasses.replace(cur, phase="reported", times={**times, "reported": at},
                                       remote_report=seen)
        return dataclasses.replace(cur, times=times) if times != cur.times else None
    try:
        cur, _ = store.update_lane(project, rec.request.lane_id, change)
    except FileNotFoundError:
        return None, False, result
    taken = digest is not None and cur.times.get("reported") == at and (cur.remote_report or {}).get("digest") == digest
    return cur, taken, result


def mark_pending(store: StateStore, project: str, lane_id: str) -> None:
    """Note on the lane record that its report there is still to be read (times["pending"]), before the
    read: a read that fails, or a wait killed while it reads, leaves it for the next `lane wait`."""
    at = time.time()

    def change(cur: LaneRecord) -> LaneRecord | None:
        return None if cur.phase == "closed" else dataclasses.replace(cur, times={**cur.times, "pending": at})
    try:
        store.update_lane(project, lane_id, change)
    except FileNotFoundError:
        pass


def mark_failed(store: StateStore, project: str, lane_id: str) -> None:
    """Note when the lane's report read last failed (times["failed"]): `scan_remote` waits
    REMOTE_RETRY_AFTER from then before it reads again, so an unreachable machine costs one read per
    interval, not one per wait slice."""
    at = time.time()

    def change(cur: LaneRecord) -> LaneRecord | None:
        if cur.phase == "closed" or "pending" not in cur.times:
            return None
        return dataclasses.replace(cur, times={**cur.times, "failed": at})
    try:
        store.update_lane(project, lane_id, change)
    except FileNotFoundError:
        pass


def adopt_remote(data: dict[str, Any], store: StateStore, project: str, rec: LaneRecord,
                 orch: Any) -> bool:
    """The turn end of a lane on another machine: read its report there with the orchestrator's `read_file`
    (an absolute path) and fill `data` in. A report whose text differs from the last one taken is taken
    (phase `reported`, its result kept on the lane record for `status`) and given with `report` and
    `result`. One that cannot be read, or is not there, is given with `report` and a `reason`; one that
    cannot be read stays pending, for the next `lane wait` to read (`scan_remote`). False: the report is the
    one already taken, still current (no `lane send` since): the turn end is dropped."""
    machine, path = rec.workspace.machine, remote_report_path(rec)
    data["report"] = f"{machine}:{path}"
    mark_pending(store, project, rec.request.lane_id)
    text, reason = read_remote(rec, orch)
    if reason is not None:
        mark_failed(store, project, rec.request.lane_id)
        data["reason"] = reason
        return True
    cur, taken, result = settle_remote(store, project, rec, text)
    if text is None:
        data["reason"] = f"no report at {data['report']}"
        return True
    if taken:
        data["result"] = result
        return True
    if cur is None or cur.phase == "closed" or cur.times.get("reported", 0) > answers_after(cur):
        return False  # current and taken already (by an earlier turn end or another wait)
    del data["report"]  # unchanged since the last `lane send`: it answers an earlier message
    return True


def scan_remote(store: StateStore, projects: Sequence[str], orch_of: Callable[[LaneRecord], Any],
                deadline: float | None = None) -> Event | None:
    """lane.reported for the first lane on another machine whose report read is pending (a turn end whose
    read failed or was cut off) and now succeeds. A read that fails again stays pending, with no event, and
    is not tried again for REMOTE_RETRY_AFTER. Once `deadline` (time.monotonic) has passed, no more reads
    start in this scan."""
    for project in projects:
        for rec in open_lanes(store, project):
            pending = rec.times.get("pending")
            if remote_report_path(rec) is None or pending is None or pending <= answers_after(rec):
                continue
            if time.time() - rec.times.get("failed", float("-inf")) < REMOTE_RETRY_AFTER:
                continue
            if deadline is not None and time.monotonic() > deadline:
                return None
            text, reason = read_remote(rec, orch_of(rec))
            if reason is not None:
                mark_failed(store, project, rec.request.lane_id)
                continue
            cur, taken, result = settle_remote(store, project, rec, text)
            where = f"{rec.workspace.machine}:{remote_report_path(rec)}"
            data: dict[str, Any] = {"project": project, "report": where, "source": "report"}
            if text is None and cur is not None:
                data["reason"] = f"no report at {where}"
            elif taken:
                data["result"] = result
            else:
                continue
            return Event("lane.reported", rec.request.lane_id, time.time(), data)
    return None


def adopt(event: Event, store: StateStore, projects: Sequence[str], orch: Any = None,
          ours: Callable[[LaneRecord], bool] = lambda rec: True) -> Event | None:
    """An orchestrator event for one of our open lanes, with its project (and report, when one is there).
    `ours` says which lanes run on the orchestrator `orch` that gave the event. None: not ours (a coordinator
    is no lane: its own turns never wake it), or the end of a turn whose report is current (newer than the
    last `lane send`) and already taken."""
    index = {r.request.lane_id: (p, r) for p in projects for r in open_lanes(store, p) if ours(r)}
    if event.lane_id not in index:
        return None
    project, rec = index[event.lane_id]
    data = {**dict(event.data), "project": project, "source": "orchestrator"}
    if event.kind == "lane.reported" and remote_report_path(rec) is not None:
        if not adopt_remote(data, store, project, rec, orch):
            return None
    elif event.kind == "lane.reported":
        path = report_path(rec)
        if path is not None and path.exists():
            mtime = path.stat().st_mtime
            if mtime > answers_after(rec):  # else it answers an earlier message: not shown
                if mtime <= rec.times.get("reported", 0):
                    return None
                data["report"] = str(path)
                data["result"] = read_result(path)
                digest = report_digest(path, data["result"])
                if not take_report(store, project, rec.request.lane_id, mtime, digest):
                    try:
                        cur = store.read_lane(project, rec.request.lane_id)
                    except FileNotFoundError:
                        return None
                    if cur.phase == "closed" or mtime <= cur.times.get("reported", 0):
                        return None  # another wait delivered it first
                    if (digest and cur.report_digest == digest
                            and cur.times.get("reported", 0) >= answers_after(cur)):
                        return None  # the same report (its ## Result), not a new one
                    # A `lane send` got in since we looked: the report answers an earlier message, but the
                    # turn's end is news all the same.
                    del data["report"], data["result"]
    return Event(event.kind, event.lane_id, event.at, data)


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


def format_event(e: Event) -> str:
    parts = [e.kind, e.lane_id or "-", str(e.data.get("project", "-"))]
    result = e.data.get("result")
    if isinstance(result, Mapping):
        keys = ["status"] + [k for k in result if k != "status"]
        parts += [f"{k}={result[k]}" for k in keys if k in result and k != "summary"]
        if "summary" in result:
            parts.append(f"summary={result['summary']}")
    for k in ("report", "reason"):
        if e.data.get(k):
            parts.append(f"{k}={e.data[k]}")
    return " ".join(parts)


def cmd_lane_wait(args: argparse.Namespace) -> int:
    if args.project:
        projects = [resolve_project(args.project)[0]]
    else:
        try:
            projects = [resolve_project(None)[0]]
        except CliError:
            projects = sorted(read_projects())
    store = StateStore()
    orchs = Orchestrators(store)
    configured = [project_runtime(p, orchs) for p in projects] or [(orchs.machine().orchestrator, "")]
    broken: set[tuple[str, str]] = set()  # orchestrators warned about once already

    def shown(key: tuple[str, str]) -> str:
        return key[0] + (f" ({key[1]})" if key[1] else "")

    def failed(key: tuple[str, str], e: Exception) -> None:
        if key not in broken:
            broken.add(key)
            warn(f"orchestrator {shown(key) or '(none)'}: {e.reason if isinstance(e, PortError) else e}; "
                 "waiting on the others")

    errors: list[Exception] = []
    for key in dict.fromkeys(configured):
        try:
            orchs.get(*key)
        except (ConfigError, ApiMismatch) as e:
            errors.append(e)
    if len(errors) == len(dict.fromkeys(configured)):
        raise errors[0]  # none can be built: the wait fails now, as before
    deadline = None if args.timeout is None else time.monotonic() + max(0.0, args.timeout)
    first = True
    turn = 0
    while True:
        # Retries of pending remote reads: the first scan always, later ones only before the deadline.
        event = scan_reports(store, projects) or scan_remote(store, projects, orchs.of, None if first else deadline)
        first = False
        if event is None:
            remaining = None if deadline is None else deadline - time.monotonic()
            slice_ = WAIT_SLICE if remaining is None else max(0.0, min(WAIT_SLICE, remaining))
            started = time.monotonic()
            # Every orchestrator (and environment) the waited projects use - their settings and their open
            # lanes, which keep the one they were opened on - each asked in turn for its share of the slice;
            # the one after the last asked goes first next time. One that fails is warned about and the
            # others still asked; the wait fails only when all of them do.
            keys = list(dict.fromkeys(
                configured + [(orchs.name_of(r), orchs.environment_of(r))
                              for p in projects for r in open_lanes(store, p)]))
            raw = None
            errors = []
            for i in range(len(keys)):
                key = keys[(turn + i) % len(keys)]
                try:
                    orch = orchs.get(*key)
                    raw = orch.next_event(timeout=slice_ / len(keys))
                except (ConfigError, ApiMismatch, PortError) as e:
                    errors.append(e)
                    failed(key, e)
                    continue
                if raw is not None:
                    turn = (turn + i + 1) % len(keys)
                    # By name only: which environment strings are the same one is the adapter's to know, and it
                    # reports only its own lanes. An event refused here is already taken, so it would be lost.
                    event = adopt(raw, store, projects, orch, lambda rec, n=key[0]: orchs.name_of(rec) == n)
                    break
            if len(errors) == len(keys):
                raise errors[0]
            if event is None and raw is None:
                left = slice_ - (time.monotonic() - started)
                if left > 0:
                    time.sleep(left)
        if event is not None:
            try:
                store.append_event(event)
            except OSError as e:
                warn(f"event log: {e}")
            if args.json:
                print_json({"kind": event.kind, "lane_id": event.lane_id, "at": event.at, "data": event.data})
            else:
                print(format_event(event))
            return EXIT_OK
        if deadline is not None and time.monotonic() >= deadline:
            print("bosun: timeout: no lane event", file=sys.stderr)
            return EXIT_TIMEOUT


# -- status -------------------------------------------------------------------------------------------

_FAIL = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}


def checks_of(rollup: Any) -> str:
    if not rollup:
        return "none"
    pending = False
    for c in rollup:
        conclusion = str(c.get("conclusion") or "").upper()
        state = str(c.get("state") or "").upper()
        status = str(c.get("status") or "").upper()
        if conclusion in _FAIL or state in _FAIL:
            return "failing"
        if (status and status != "COMPLETED") or state in ("PENDING", "EXPECTED"):
            pending = True
    return "pending" if pending else "passing"


def pr_of(item: Mapping[str, Any]) -> dict[str, Any]:
    state = str(item.get("state", "")).upper()
    pr_state = {"MERGED": "merged", "CLOSED": "closed"}.get(state, "draft" if item.get("isDraft") else "open")
    url = item.get("url")
    return {"number": int(item["number"]), "state": pr_state, "checks": checks_of(item.get("statusCheckRollup")),
            "url": url if isinstance(url, str) and url else None}


def with_url(pr: Any) -> Any:
    """A cached PR from before `url` was kept has none: say null, never leave the key out."""
    return {**pr, "url": pr.get("url")} if isinstance(pr, dict) else pr


class PrLookup:
    """`gh pr list --head <branch>` per branch, cached in <state>/pr-cache.json for 60 s. Best effort:
    any failure gives the cached value (however old) or null, never an error."""

    def __init__(self, store: StateStore):
        self.path = store.root / "pr-cache.json"
        try:
            self.cache = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.cache = {}
        self.spent = 0.0
        self.gh_missing = shutil.which("gh") is None
        self.dirty = False

    def get(self, repo: Path, branch: str | None, settled: bool = False) -> dict[str, Any] | None:
        return with_url(self.lookup(repo, branch, settled))

    def lookup(self, repo: Path, branch: str | None, settled: bool = False) -> dict[str, Any] | None:
        """`settled` (a parked lane's check): a merged or closed PR in the cache stays good however old,
        and "no PR" for ten minutes (a PR opened after the lane closed shows by then), or every lane
        that ever was kept would ask gh again every minute."""
        if not branch:
            return None
        key = f"{repo}|{branch}"
        hit = self.cache.get(key)
        age = time.time() - hit.get("at", 0) if hit else None
        if hit and (age <= PR_CACHE_SECONDS
                    or (settled and ((hit.get("pr") or {}).get("state") in ("merged", "closed")
                                     or (hit.get("pr") is None and age <= SETTLED_NO_PR_SECONDS)))):
            return hit.get("pr")
        if self.gh_missing or self.spent >= GH_BUDGET_SECONDS:
            return hit.get("pr") if hit else None
        started = time.monotonic()
        try:
            p = subprocess.run(
                ["gh", "pr", "list", "--head", branch, "--state", "all", "--limit", "1",
                 "--json", "number,state,statusCheckRollup,isDraft,url"],
                cwd=repo, capture_output=True, text=True, timeout=max(1.0, GH_BUDGET_SECONDS - self.spent))
            items = json.loads(p.stdout) if p.returncode == 0 else None
            pr = pr_of(items[0]) if items else None
            if items is None:
                return hit.get("pr") if hit else None
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
            return hit.get("pr") if hit else None
        finally:
            self.spent += time.monotonic() - started
        self.cache[key] = {"at": time.time(), "pr": pr}
        self.dirty = True
        return pr

    def save(self) -> None:
        if not self.dirty:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.cache))
            os.replace(tmp, self.path)
        except OSError:
            pass


def ratchet_of(store: StateStore, project: str) -> dict[str, Any] | None:
    """The status entry: null while off. `on` stays true until `drained`; `phase` is the cycle's, or
    "draining" once the period drains and the cycle is idle. Read only: the lazy end rule is applied to
    what is shown, not written. An unreadable ratchet.json is a warning and null."""
    try:
        data = store.get_ratchet(project)
        if not data:
            return None
        st = ratchet.check(data)
    except (ValueError, OSError, ratchet.RatchetError) as e:
        warn(f"{project}: ratchet.json: {e}")
        return None
    draining = st["phase"] == "draining" or ratchet.ended(st, ratchet.now())
    phase = st["cycle"]["phase"]
    return {"on": True, "phase": "draining" if draining and phase == "idle" else phase,
            "until": st["period"]["end"]}


READY_CAP = 25
NOT_WORKABLE = ("epic", "decision")  # containers and open questions: ready, but nobody builds them


def workable(issues: Any) -> list[dict[str, Any]]:
    """Ready issues a lane could take, as status JSON entries, by priority then id."""
    rows = [{"id": i.id, "title": i.title, "priority": i.priority, "type": i.type}
            for i in issues if i.type not in NOT_WORKABLE]
    return sorted(rows, key=lambda r: (r["priority"], r["id"]))


def queue_of(tracker: Any) -> Queue:
    """The owner's queue; a tracker without one has an empty queue."""
    read = getattr(tracker, "queue", None)
    return read() if read else Queue()


def queue_json(queue: Queue) -> dict[str, list[dict[str, Any]]]:
    return {part: [{"id": i.id, "title": i.title, "priority": i.priority, "type": i.type, "on_done": i.on_done,
                    "lane_work": i.type not in NOT_WORKABLE} for i in getattr(queue, part)]
            for part in ("ready", "in_progress", "waiting")}


def queue_hold(store: StateStore, project: str, tracker: Any) -> str | None:
    """Why the owner's queue holds back a new ratchet cycle, or None: an item is ready, or has an open
    lane. Unreadable: why too. An epic or decision is not lane work and holds nothing."""
    try:
        queue = queue_of(tracker)
    except PortError as e:
        return f"cannot read the owner's queue ({e.reason})"
    ready, rest = ([i for i in part if i.type not in NOT_WORKABLE]
                   for part in (queue.ready, (*queue.in_progress, *queue.waiting)))
    if ready:
        return f"the owner's queue comes first: {ready[0].id} is ready"
    lanes = {r.request.issue: r.request.lane_id for r in store.list_lanes(project)
             if r.phase not in ("closed", "failed")}
    for issue in rest:
        if issue.id in lanes:
            return f"the owner's queue comes first: {issue.id} has an open lane ({lanes[issue.id]})"
    return None


def running_return(store: StateStore, project: str, st: Mapping[str, Any], phase: str,
                   lane: str | None) -> bool:
    """A build that takes up a recorded block again, which the owner's queue does not hold back: the blocked
    item with its still-open lane, or its one fix item."""
    held = st["cycle"].get("blocked_item")
    if phase != "build" or not held:
        return False
    if not any(r.request.lane_id == held.get("lane") and r.phase not in ("closed", "failed")
               for r in store.list_lanes(project)):
        return False
    return lane == held.get("lane") or not held.get("fix")


def capacity_of(store: StateStore, project: str, gate: Any) -> dict[str, Any]:
    """Lanes in use against the lane-cap gate's caps; a cap is null when no lane-cap gate applies."""
    used = getattr(gate, "used", None)
    caps = (getattr(gate, "max", None), getattr(gate, "reviewers", None)) if used else (None, None)
    counts = used if used else LaneCap(store).used
    return {"builders": {"used": counts(project, False), "cap": caps[0]},
            "reviewers": {"used": counts(project, True), "cap": caps[1]}}


PARKED_ROLES = ("builder", "frontend-builder", "team-lead", "debugger", "scout")  # a reviewer's branch is the builder's: its PR shows there


def branch_exists(repo: Path, branch: str | None) -> bool:
    """Is the branch still in the checkout, here or on origin? A lane whose branch is gone has no PR to wait on."""
    if not branch:
        return False
    try:
        p = subprocess.run(["git", "for-each-ref", "--count=1", "--format=x", f"refs/heads/{branch}",
                            f"refs/remotes/origin/{branch}"], cwd=repo, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return True  # cannot tell: ask gh
    return p.returncode != 0 or bool(p.stdout.strip())


def parked_lanes(store: StateStore, project: str, repo: Path, titles: Mapping[str, str],
                 prs: PrLookup, default_harness: str = "") -> list[dict[str, Any]]:
    """Lanes closed as kept whose PR is still open: nobody's row shows the PR otherwise."""
    recs = [r for r in store.list_lanes(project)
            if r.phase == "closed" and r.outcome == "kept" and r.request.role in PARKED_ROLES and r.workspace]
    recs.sort(key=lambda r: (r.times.get("requested", r.times.get("started", 0)), r.request.lane_id))
    rows = []
    for rec in recs:
        if not branch_exists(repo, rec.workspace.branch):
            continue
        pr = prs.get(repo, rec.workspace.branch, settled=True)
        if pr is not None and pr["state"] in ("open", "draft"):
            rows.append({**lane_json(rec, titles, {}, pr, default_harness),
                         "status": AgentStatus.EXITED, "report": None})
    return rows


def build_status(store: StateStore) -> dict[str, Any]:
    projects = read_projects()
    orchs = Orchestrators(store)  # each lane's live status from the orchestrator it runs on
    prs = PrLookup(store)
    out = []
    later: list[tuple[dict[str, Any], str, Path, Mapping[str, str], str]] = []
    for name, repo in sorted(projects.items()):
        ready: list[dict[str, Any]] = []
        cap_gate = None
        queue = Queue()
        default_harness = ""
        try:
            cfg = load(repo)
            reg = make_registry(cfg)
            ctx = context(name, repo, cfg, store, reg, lenient=True)
            default_harness = tier_harness(ctx["tiers"], "standard") or cfg.harness
            if "lane-cap" in cfg.gates:
                try:
                    cap_gate = create(reg, "Gate", "lane-cap", ctx, cfg.gate_options.get("lane-cap"))
                except (ConfigError, ApiMismatch, PortError, ValueError) as e:
                    warn(f"{name}: lane capacity: {e}")  # caps stay null; the ready list survives
            tracker = create(reg, "Tracker", cfg.tracker, ctx)
            ready = workable(tracker.ready())
            try:
                queue = queue_of(tracker)
            except PortError as e:
                warn(f"{name}: queue: {e}")
        except (ConfigError, ApiMismatch, PortError) as e:
            warn(f"{name}: ready count: {e}")
        coord = store.get_coordinator(name)
        titles = issue_titles(store, name)
        lanes = []
        for rec in open_lanes(store, name):
            branch = rec.workspace.branch if rec.workspace else None
            row = lane_json(rec, titles, orchs.live(rec), prs.get(repo, branch), default_harness)
            report = report_of(rec)
            if report is not None and resumed(store, name, rec, row["status"]):
                # Answered by hand: the agent was seen waiting after it wrote this report, and works again.
                report = None
                if row["phase"] == "reported":
                    row["phase"] = "started"
            elif report is not None and rec.phase == "started":
                try:  # `resumed` may have put a shown-again report's phase back to reported
                    row["phase"] = store.read_lane(name, rec.request.lane_id).phase
                except FileNotFoundError:
                    pass
            lanes.append({**row, "report": report})
        out.append({
            "name": name, "repo": str(repo), "ready_count": len(ready), "ready": ready[:READY_CAP],
            "queue": queue_json(queue),
            "ratchet": ratchet_of(store, name),
            "capacity": capacity_of(store, name, cap_gate),
            "coordinator": None if coord is None else {
                "lane_id": coord["lane_id"], "address": coord.get("address"),
                "status": orchs.live(coord).get(coord.get("address"), AgentStatus.UNKNOWN),
                "model": model_label(coord["model"], default_harness) if coord.get("model") else None,
                "pending": coordinator_pending(repo, coord)},
            "lanes": lanes,
            "parked": [],
        })
        later.append((out[-1], name, repo, titles, default_harness))
    # Parked lanes ask gh last, so they never use up the budget the open lanes of any project need.
    for entry, name, repo, titles, default_harness in later:
        entry["parked"] = parked_lanes(store, name, repo, titles, prs, default_harness)
    prs.save()
    return to_json({"version": 1, "generated_at": time.time(), "projects": out})


def pending_note(row: Mapping[str, Any]) -> str:
    """`  inbox: 2 pending` for messages not claimed yet; `, 1 not seen` (`unseen`) for claimed messages the
    agent has not got yet, which hold back its reports."""
    notes = [f"{row['pending']} pending"] if row["pending"] else []
    if row.get("unseen"):
        notes.append(f"{row['unseen']} not seen (reports held back)")
    return f"  inbox: {', '.join(notes)}" if notes else ""


def cmd_status(args: argparse.Namespace) -> int:
    status = build_status(StateStore())
    if args.json:
        print(json.dumps(status, indent=2))
        return EXIT_OK
    if not status["projects"]:
        print("no bosun projects yet; run `bosun project init --key KEY` in a repo")
    for p in status["projects"]:
        badge = f"  [ratchet · {p['ratchet']['phase'] or 'on'}]" if p["ratchet"] else ""
        print(f"{p['name']}  {p['ready_count']} ready{badge}  {p['repo']}")
        for part, items in p["queue"].items():
            for i in items:
                note = "" if i["lane_work"] else "  (not lane work)"
                print(f"  queued  {i['id']}  {part}  on_done={i['on_done']}  {i['title']}{note}")
        c = p["coordinator"]
        print(f"  coordinator: {c['lane_id']} {c['address']} {c['status']}{pending_note(c)}" if c else "  coordinator: none")
        for l in p["lanes"]:
            pr = f"  #{l['pr']['number']} {l['pr']['state']}/{l['pr']['checks']}" if l["pr"] else ""
            print(f"  {l['lane_id']}  {l['phase']}/{l['status']}  {l['role']}·{l['tier']}  {l['issue']}"
                  f"  {l['branch'] or '-'}{pr}{pending_note(l)}")
        if p["parked"]:
            print("  parked (closed, PR open):")
        for l in p["parked"]:
            print(f"    {l['lane_id']}  {l['role']}·{l['tier']}  {l['issue']}  {l['branch'] or '-'}"
                  f"  #{l['pr']['number']} {l['pr']['state']}/{l['pr']['checks']}")
    return EXIT_OK


# -- argument parsing ---------------------------------------------------------------------------------

# -- lessons -------------------------------------------------------------------------------------

def lessons_off_error(name: str) -> CliError:
    return CliError(f"lessons are off for {name}: it has no lessons store "
                    f'(set lessons = "<store>:<where>" in its .bosun/project.toml)')


def _store_from(setting: str, name: str, repo: Path, cfg: Config) -> Any:
    """The Lessons implementation a `"<store>:<where>"` setting names, with <where> as `target`."""
    kind, _, target = setting.partition(":")
    return create(make_registry(cfg), "Lessons", kind, {"repo": repo, "project": name, "target": target})


def lessons_store(name: str, repo: Path, cfg: Config) -> Any:
    """The project's own lessons store, built from its `lessons` setting ("<store>:<where>"). Unset:
    lessons are off for the project, and every lessons command says so and fails."""
    if not cfg.lessons:
        raise lessons_off_error(name)
    return _store_from(cfg.lessons, name, repo, cfg)


def shared_store(name: str, repo: Path, cfg: Config) -> Any | None:
    """The machine's shared lessons store (its `shared_lessons` setting), or None when none is
    configured: then only the project's own store is reached, exactly as before."""
    if not cfg.shared_lessons:
        return None
    return _store_from(cfg.shared_lessons, name, repo, cfg)


def _no_shared() -> CliError:
    return CliError('no shared lessons store is configured '
                    '(set shared_lessons = "<store>:<where>" in the machine config)')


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


def first_line(text: str, width: int = 100) -> str:
    line = next((x.strip() for x in text.splitlines() if x.strip() and not x.startswith("#")), "")
    return line if len(line) <= width else line[:width - 1] + "…"


def cmd_lessons_search(args: argparse.Namespace) -> int:
    name, repo = resolve_project(args.project)
    query = " ".join(args.words).strip()
    if not query:
        raise CliError("lessons search needs words to search for")
    if args.limit < 1:
        raise CliError("--limit must be 1 or more")
    cfg = load(repo)
    own = lessons_store(name, repo, cfg) if cfg.lessons else None
    shared = shared_store(name, repo, cfg)
    if own is None and shared is None:
        raise lessons_off_error(name)
    hits = [(False, lesson) for lesson in (own.search(query, args.limit) if own else ())]
    if shared is not None:
        hits += [(True, lesson) for lesson in shared.search(query, args.limit)]
    if not hits:
        print(f"no lessons in {name} match: {query}")
        return EXIT_OK
    mark = shared is not None  # only when a shared store is set is each hit marked with its store
    for is_shared, lesson in hits:
        label = f"{'shared' if is_shared else 'own'}  " if mark else ""
        print(f"{label}{lesson.id}  {lesson.title}")
        excerpt = first_line(lesson.body)
        if excerpt:
            print(f"    {excerpt}")
    return EXIT_OK


def cmd_lessons_read(args: argparse.Namespace) -> int:
    name, repo = resolve_project(args.project)
    cfg = load(repo)
    if args.shared:
        store = shared_store(name, repo, cfg)
        if store is None:
            raise _no_shared()
        lesson = store.read(args.id)
        if lesson is None:
            raise CliError(f"no lesson {args.id!r} in the shared lessons store")
    else:
        lesson = lessons_store(name, repo, cfg).read(args.id)
        if lesson is None:
            raise CliError(f"no lesson {args.id!r} in {name}'s lessons store")
    print(f"# {lesson.title}\n\n{lesson.body.strip()}")
    return EXIT_OK


def cmd_lessons_add(args: argparse.Namespace) -> int:
    name, repo = resolve_project(None)  # only the caller's own project: no --project (other stores are read only)
    cfg = load(repo)
    if args.shared:
        store = shared_store(name, repo, cfg)
        if store is None:
            raise _no_shared()
    else:
        store = lessons_store(name, repo, cfg)
    why = lane_caller(name, cfg, StateStore())
    if why:
        raise CliError(f"not written: lanes never write lessons ({why}). Put the lesson in your report; "
                       "the coordinator records it")
    title = args.title.strip()
    if not title or len(title.splitlines()) > 1:
        raise CliError("--title is one line of text")
    if args.body is not None:
        body = args.body
    elif sys.stdin.isatty():
        raise CliError("lessons add needs the note's body: give it after --title, or on stdin")
    else:
        body = sys.stdin.read()
    if not body.strip():
        raise CliError("the note's body is empty")
    hits = [f"{kind} in the {where}" for where, text in (("title", title), ("body", body))
            for kind in private_data(text)]
    if args.shared:
        names = tuple(read_projects())
        hits += [f"{kind} in the {where}" for where, text in (("title", title), ("body", body))
                 for kind in shared_data(text, names)]
    if hits:
        raise CliError(f"not written: the note holds {'; '.join(hits)} (not shown). Say it without them")
    print(store.record(Lesson(title, body.strip() + "\n")))
    return EXIT_OK


# -- ratchet -----------------------------------------------------------------------------------------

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


def flush_owner_notices(name: str, repo: Path, store: StateStore) -> bool:
    """Post the pending owner notices (and daily digest) on the summary PR, oldest first. Each is posted
    and removed from `tick.owner` in one hold of the ratchet lock, so two runners never both post it: the
    second waits and finds it gone. A crash between the post and the write leaves it pending, so it errs
    toward posting it once more, never toward losing it. False when one could not be posted; it stays
    pending for a later tick."""

    def post_head(raw: dict[str, Any]) -> Any:
        if not raw:
            return None, "done"  # off (or drained meanwhile)
        owner = ratchet.owner_of(raw)
        if not owner["pending"]:
            return None, "done"
        pr = raw.get("git", {}).get("pr")
        if not isinstance(pr, int) or isinstance(pr, bool):
            warn(f"{name}: no draft summary PR is recorded; the owner notice waits")
            return None, "failed"
        what = "digest" if owner["pending"][0]["kind"] == "digest" else "owner notice"
        rc, why = run_tool(["gh", "pr", "comment", str(pr), "--body", owner["pending"][0]["text"]], repo)
        if rc:
            warn(f"{name}: posting the {what} on PR #{pr} failed ({why}); it will be retried on a later tick")
            return None, "failed"
        owner["pending"].pop(0)
        return ratchet.tick_owner_set(raw, owner), "posted"

    while True:
        try:
            outcome = store.update_ratchet(name, post_head)
        except ValueError as e:
            warn(f"{name}: ratchet.json is unreadable ({e}); the owner notice cannot be read")
            return False
        if outcome != "posted":
            return outcome == "done"


def update_owner_state(store: StateStore, name: str, change: Callable[[dict[str, Any], Any], dict[str, Any]]) -> None:
    """Write an owner-notice change under the ratchet lock (off or unreadable: warn and leave it)."""

    def apply(raw: dict[str, Any]) -> Any:
        if not raw:
            return None, None
        try:
            return change(ratchet.check(raw), ratchet.now()), True
        except ratchet.RatchetError as e:
            warn(f"{name}: {e}; the owner notice was not recorded")
            return None, False

    try:
        store.update_ratchet(name, apply)
    except ValueError as e:
        warn(f"{name}: ratchet.json is unreadable ({e}); the owner notice was not recorded")


SUMMARY_MAX = 8000  # the coordinator's summary region, as in docs/research/ratchet-port.md
BODY_MAX = 60000  # the whole body; generated content is shortened to fit, never refused
SUMMARY_PLACEHOLDER = "(no summary from the coordinator yet)"


def _shorten(text: str, limit: int, note: str = "\n... (shortened to fit)") -> str:
    if len(text) <= limit:
        return text
    if limit <= len(note):
        return text[:max(0, limit)]
    return text[:limit - len(note)] + note


def _digest(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _region_text(name: str, content: str) -> str:
    content = content.replace("\r\n", "\n")
    return f"<!-- bosun:{name} digest={_digest(content)} -->\n{content}\n<!-- /bosun:{name} -->"


def _summary_intro(project: str, st: Mapping[str, Any]) -> str:
    g = st["git"]
    return (f"The ratchet's work on {project} since {st['period']['started']}, on `{g['branch']}`.\n\n"
            "For the owner: it lands only on their typed yes for this PR (`bosun ratchet land`), as a merge "
            "commit; no agent closes it. Revert one item with `git revert -m 1 <sha>`.")


def _summary_region_content(summary: str | None) -> str:
    if summary is None or not summary.strip():
        return SUMMARY_PLACEHOLDER
    text = summary.strip().replace("\r\n", "\n").replace("<!--", "&lt;!--")
    return _shorten(text, SUMMARY_MAX)


def _item_line(m: Mapping[str, Any]) -> str:
    title = " ".join(str(m.get("item", "")).split()).replace("<!--", "&lt;!--")
    title = _shorten(title, 240)
    sha = str(m.get("sha", ""))[:12]
    issue = m.get("issue")
    extra = f", issue {issue}" if isinstance(issue, str) and issue else ""
    return f"- #{m.get('pr')} {title} (`{sha}`{extra})"


def _items_region_content(st: Mapping[str, Any], limit: int) -> str:
    """The merged-items region: counts and one line per merge, shortened to fit `limit`."""
    merges = st.get("merges") or []
    most = (st.get("caps") or {}).get("max_items")
    header = f"## Merged items\nitems {len(merges)}/{most if most is not None else '-'}"
    if not merges:
        return _shorten(header + "\n\n- nothing merged yet", limit)
    lines = [_item_line(m) for m in merges]

    def render(kept: list[str], omitted: int) -> str:
        block = "\n".join(kept)
        if omitted:
            note = f"- ... {omitted} earlier item(s) not shown (shortened to fit)"
            block = note + ("\n" + block if block else "")
        return header + "\n\n" + block

    full = render(lines, 0)
    if len(full) <= limit:
        return full
    lo, hi = 0, len(lines)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        kept = lines[len(lines) - mid:]
        if len(render(kept, len(lines) - mid)) <= limit:
            lo = mid
        else:
            hi = mid - 1
    text = render(lines[len(lines) - lo:], len(lines) - lo)
    return _shorten(text, limit)


def summary_body(project: str, st: Mapping[str, Any], summary: str | None = None) -> str:
    """The summary PR's body: fixed intro, the coordinator's summary region, and the merged-items region.
    Both generated regions carry a digest of what bosun wrote, so a refresh can leave a human edit alone."""
    intro = _summary_intro(project, st)
    summary_content = _summary_region_content(summary)
    summary_region = _region_text("away-summary", summary_content)
    items_base = _region_text("away-items", "")
    items_limit = max(0, BODY_MAX - len(intro) - len(summary_region) - len(items_base) - 5)
    items_content = _items_region_content(st, items_limit)
    return intro + "\n\n" + summary_region + "\n\n" + _region_text("away-items", items_content) + "\n"


def _find_region(body: str, name: str) -> tuple[str, Any]:
    """(state, match): state is ok, missing or malformed; the match has digest and content groups.
    Line endings are normalised first: GitHub's web editor saves a whole body with CRLF."""
    body = body.replace("\r\n", "\n")
    start_re = re.compile(rf"<!-- bosun:{re.escape(name)} digest=([0-9a-f]{{64}}) -->")
    starts = list(start_re.finditer(body))
    if not starts:
        return "missing", None
    if len(starts) > 1:
        return "malformed", None
    m = re.search(rf"<!-- bosun:{re.escape(name)} digest=([0-9a-f]{{64}}) -->\n(.*?)\n"
                  rf"<!-- /bosun:{re.escape(name)} -->", body, re.S)
    if not m:
        return "malformed", None
    return "ok", m


def _insert_region(body: str, name: str, block: str) -> str:
    if name == "away-summary":
        idx = body.find("<!-- bosun:away-items ")
        if idx >= 0:
            prefix = body[:idx]
            sep = "" if prefix.endswith("\n\n") else ("\n" if prefix.endswith("\n") else "\n\n")
            return prefix + sep + block + "\n\n" + body[idx:]
    if not body:
        return block + "\n"
    sep = "" if body.endswith("\n\n") else ("\n" if body.endswith("\n") else "\n\n")
    return body + sep + block + "\n"


def _refresh_region(body: str, name: str, content: str) -> tuple[str, str]:
    """Rewrite one generated region only when its digest still matches what bosun wrote. Gives
    (new body, status), status updated|same|added|edited|malformed."""
    body = body.replace("\r\n", "\n")
    content = content.replace("\r\n", "\n")
    state, m = _find_region(body, name)
    if state == "missing":
        return _insert_region(body, name, _region_text(name, content)), "added"
    if state == "malformed":
        return body, "malformed"
    stored, old = m.group(1), m.group(2)
    if _digest(old) != stored:
        return body, "edited"
    if old == content:
        return body, "same"
    return body[:m.start()] + _region_text(name, content) + body[m.end():], "updated"


def _read_pr_body(pr: int, repo: Path) -> tuple[str | None, str]:
    rc, out = run_tool(["gh", "pr", "view", str(pr), "--json", "body"], repo)
    if rc:
        return None, out
    try:
        data = json.loads(out)
    except ValueError:
        return None, "gh pr view gave no JSON"
    if not isinstance(data, dict) or "body" not in data:
        return None, "gh pr view gave no body"
    body = data.get("body")
    if body is None:
        return "", ""
    return (body, "") if isinstance(body, str) else (None, "gh pr view gave a body that is not text")


def _write_pr_body(pr: int, body: str, repo: Path) -> tuple[bool, str]:
    """REST PATCH through `gh api` first (gh pr edit fails on organisations with classic Projects), then
    `gh pr edit` as fallback."""
    rc, why = run_tool(["gh", "api", "--method", "PATCH", f"repos/{{owner}}/{{repo}}/pulls/{pr}",
                        "-f", f"body={body}"], repo)
    if rc == 0:
        return True, ""
    rc, why2 = run_tool(["gh", "pr", "edit", str(pr), "--body", body], repo)
    if rc == 0:
        return True, ""
    return False, why2 or why


def _update_summary_body(project: str, repo: Path, st: Mapping[str, Any], summary: str | None = None,
                         strict: bool = False) -> bool:
    """Bring the summary PR's generated regions up to date. A human-edited region is left alone and warns.
    `strict` (drained): read/write failures raise so the wrap-up stays draining; otherwise they warn."""
    pr = st["git"].get("pr")

    def fail_if_strict_or_warn(message: str) -> bool:
        if strict:
            raise CliError(message)
        warn(message)
        return False

    if not isinstance(pr, int) or isinstance(pr, bool):
        return fail_if_strict_or_warn(f"{project}: no draft summary PR is recorded; the body was not refreshed")
    raw, why = _read_pr_body(pr, repo)
    if raw is None:
        tail = "; still draining, run `drained` again" if strict else "; it will catch up on the next merge or drained"
        return fail_if_strict_or_warn(f"{project}: reading the summary PR #{pr} failed ({why}){tail}")
    old = raw.replace("\r\n", "\n")
    body = old
    edited = False

    def note(status: str, name: str) -> None:
        nonlocal edited
        if status == "edited":
            edited = True
            warn(f"{project}: PR #{pr}'s generated {name} region was edited by hand; left as it is")
        elif status == "malformed":
            edited = True
            warn(f"{project}: PR #{pr}'s generated {name} region has malformed markers; left as it is")

    # Leave an existing summary region alone on an ordinary refresh unless a new summary is given.
    if summary is not None:
        new_summary = _summary_region_content(summary)
        body, status = _refresh_region(body, "away-summary", new_summary)
        note(status, "away-summary")
    else:
        state, m = _find_region(body, "away-summary")
        if state == "missing":
            body, status = _refresh_region(body, "away-summary", _summary_region_content(None))
        elif state == "malformed":
            edited = True
            warn(f"{project}: PR #{pr}'s generated away-summary region has malformed markers; left as it is")
        elif _digest(m.group(2)) != m.group(1):
            edited = True
            warn(f"{project}: PR #{pr}'s generated away-summary region was edited by hand; left as it is")
    # Size the items region from the actual body: text outside the markers counts too.
    state_items, m_items = _find_region(body, "away-items")
    if state_items == "ok":
        fixed = len(body) - len(m_items.group(0))
    elif state_items == "missing":
        sep_len = 0 if not body or body.endswith("\n\n") else (1 if body.endswith("\n") else 2)
        fixed = len(body) + sep_len + 1
    else:
        fixed = len(body)
    items_limit = max(0, BODY_MAX - fixed - len(_region_text("away-items", "")))
    items_content = _items_region_content(st, items_limit)
    body, status = _refresh_region(body, "away-items", items_content)
    note(status, "away-items")
    if body == old:
        if raw == old or edited:
            return True
        body = old  # normalise CRLF when the regions themselves did not change
    ok, why = _write_pr_body(pr, body, repo)
    if not ok:
        tail = "; still draining, run `drained` again" if strict else "; it will catch up on the next merge or drained"
        return fail_if_strict_or_warn(f"{project}: writing the summary into PR #{pr} failed ({why}){tail}")
    return True


def _ensure_summary_pr(project: str, repo: Path, st: Mapping[str, Any],
                       summary: str | None = None) -> dict[str, Any]:
    """Open the draft summary PR if none is recorded yet (a failed refresh only warns) and return the
    state, with `git.pr` filled when it was just opened. Never raises for a best-effort refresh."""
    pr = st["git"].get("pr")
    if not isinstance(pr, int) or isinstance(pr, bool):
        opened, why = open_summary_pr(project, repo, st, summary)
        if opened is None:
            warn(f"{project}: could not open the draft summary PR ({why}); the next merge or drained tries")
            return st
        return {**st, "git": {**st["git"], "pr": opened}}  # opened with the current body
    try:
        _update_summary_body(project, repo, st, summary=summary)
    except Exception as e:  # a refresh must never fail or undo a merge/sync
        warn(f"{project}: refreshing the summary PR body failed ({e})")
    return st


def open_summary_pr(project: str, repo: Path, st: Mapping[str, Any],
                    summary: str | None = None) -> tuple[int | None, str]:
    """The draft summary PR from the away branch into the integration branch: (number, "") or (None, why)."""
    if shutil.which("gh") is None:
        return None, "gh is not installed"
    g = st["git"]
    title = f"away: {g['branch'].split('/', 1)[1]} ({project})"
    rc, out = run_tool(["gh", "pr", "create", "--draft", "--base", g["integration"], "--head", g["branch"],
                        "--title", title, "--body", summary_body(project, st, summary)], repo)
    m = re.search(r"/pull/(\d+)", out) if rc == 0 else None
    if m:
        return int(m.group(1)), ""
    # gh may have made it and still failed (a timeout, no url), or an earlier run made it: look it up.
    found_rc, found = run_tool(["gh", "pr", "list", "--head", g["branch"], "--base", g["integration"],
                                "--state", "open", "--json", "number"], repo)
    try:
        numbers = [int(p["number"]) for p in json.loads(found)] if found_rc == 0 else []
    except (ValueError, KeyError, TypeError):
        numbers = []
    if len(numbers) == 1:
        return numbers[0], ""
    return None, out or "gh pr create gave no PR url"


def cut_away_branch(repo: Path, integration: str, branch: str, at: Any) -> str:
    """Push `branch` to origin: the integration branch plus one empty commit `away: start <date>` (so the
    draft PR can open). The main checkout is not touched. Gives the start commit's sha."""
    rc, why = run_tool(["git", "fetch", "-q", "origin", integration], repo)
    if rc:
        raise CliError(f"git fetch origin {integration} failed: {why}")
    rc, taken = run_tool(["git", "ls-remote", "--heads", "origin", branch], repo)
    if rc:
        raise CliError(f"git ls-remote origin failed: {taken}")
    if taken:
        tip = taken.split()[0]
        fetched = run_tool(["git", "fetch", "-q", "origin", f"refs/heads/{branch}"], repo)[0] == 0
        parent = run_tool(["git", "rev-parse", f"{tip}^"], repo)[1] if fetched else ""
        subject = run_tool(["git", "log", "-1", "--format=%s", tip], repo)[1] if fetched else ""
        if parent == run_tool(["git", "rev-parse", f"origin/{integration}"], repo)[1] and \
                subject == f"away: start {at.date().isoformat()}" and \
                run_tool(["git", "diff", "--quiet", parent, tip], repo)[0] == 0:
            raise CliError(f"origin has {branch} holding only the start commit of an `on` that did not finish "
                           f"(no ratchet state); delete it (git push origin --delete {branch}) and run `on` again")
        raise CliError(f"origin already has {branch} (an earlier period today); the owner settles its "
                       "summary PR and deletes the branch first")
    rc, sha = run_tool(["git", "commit-tree", f"origin/{integration}^{{tree}}", "-p", f"origin/{integration}",
                        "-m", f"away: start {at.date().isoformat()}"], repo)
    if rc:
        raise CliError(f"git commit-tree failed: {sha}")
    rc, why = run_tool(["git", "push", "-q", "origin", f"{sha}:refs/heads/{branch}"], repo)
    if rc:
        raise CliError(f"git push origin {branch} failed: {why}")
    return sha


def ratchet_project(args: argparse.Namespace, guard: bool = True) -> tuple[str, Path, StateStore, list[Any]]:
    name, repo = resolve_project(args.project)
    cfg = load(repo)
    store = StateStore()
    if guard:
        why = lane_caller(name, cfg, store)
        if why:
            raise CliError(f"refused: lanes never run the ratchet ({why}); the owner or the coordinator does")
    return name, repo, store, project_hooks(name, repo, cfg, store)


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


def settled(store: StateStore, hooks: Sequence[Any], name: str, change: Any) -> Any:
    """Run `change(state, at)` on the project's ratchet under its lock, after the lazy end rule. `change`
    gives (new state or None or DELETE, value, [(event kind, data)]). Off: CliError."""
    events: list[tuple[str, dict[str, Any]]] = []

    def apply(raw: dict[str, Any]) -> Any:
        if not raw:
            raise CliError(f"the ratchet is off for {name}")
        at = ratchet.now()
        try:
            st, moved = ratchet.settle(ratchet.check(raw), at)
            new, value, evs = change(st, at)
        except ratchet.RatchetError as e:
            raise CliError(f"{name}: {e}") from None
        if moved:
            events.append(("ratchet.off", {"project": name, "reason": "end", "branch": st["git"]["branch"]}))
            new = st if new is None else new
        events.extend(evs)
        return new, value

    try:
        value = store.update_ratchet(name, apply)
    except ValueError as e:
        raise CliError(f"{name}: ratchet.json is unreadable ({e}); nothing changed") from None
    for kind, data in events:
        emit(store, hooks, kind, None, **data)
    return value


def project_tracker(name: str, repo: Path, store: StateStore) -> Any:
    cfg = load(repo)
    reg = make_registry(cfg)
    return create(reg, "Tracker", cfg.tracker, context(name, repo, cfg, store, reg, lenient=True))


def cmd_ratchet_on(args: argparse.Namespace) -> int:
    name, repo, store, hooks = ratchet_project(args)
    if args.max_items is not None and args.max_items < 1:
        raise CliError("--max-items must be 1 or more")
    deny = None if args.deny_paths is None else tuple(p.strip() for p in args.deny_paths.split(",") if p.strip())
    events: list[dict[str, Any]] = []

    def change(raw: dict[str, Any]) -> Any:
        at = ratchet.now()
        try:
            end = ratchet.parse_until(args.until, at) if args.until else None
            if raw:
                st = ratchet.check(raw)
                if not args.continue_:
                    raise CliError(f"the ratchet is already {st['phase']} for {name} on {st['git']['branch']}; "
                                   "change its caps with `on --continue`")
                st, _ = ratchet.settle(st, at)
                new = ratchet.change_caps(st, at, end if args.until else "keep", args.max_items,
                                          args.focus, deny)
                events.append({"continued": True})
                return new, new
            if args.continue_:
                raise CliError(f"the ratchet is off for {name}; nothing to continue")
            integration = default_base(repo)
            st = ratchet.start(at, integration, "", end, args.max_items, args.focus or "", deny or ())
            sha = cut_away_branch(repo, integration, st["git"]["branch"], at)
            st["git"]["start_sha"] = sha
            pr, why = open_summary_pr(name, repo, st)
            if pr is None:
                warn(f"no draft summary PR yet ({why}); `bosun ratchet drained` opens it")
            st["git"]["pr"] = pr
            events.append({"continued": False})
            return st, st
        except ratchet.RatchetError as e:
            raise CliError(f"{name}: {e}") from None

    try:
        st = store.update_ratchet(name, change)
    except ValueError as e:
        raise CliError(f"{name}: ratchet.json is unreadable ({e}); nothing changed") from None
    g = st["git"]
    emit(store, hooks, "ratchet.on", None, project=name, branch=g["branch"], pr=g["pr"],
         end=st["period"]["end"], max_items=st["caps"]["max_items"], **events[-1])
    print(f"{name}: {ratchet.describe(st)}")
    return EXIT_OK


def cmd_ratchet_off(args: argparse.Namespace) -> int:
    name, _, store, hooks = ratchet_project(args)
    try:
        if not store.get_ratchet(name):
            print(f"{name}: the ratchet is already off")
            return EXIT_OK
    except ValueError as e:
        raise CliError(f"{name}: ratchet.json is unreadable ({e}); nothing changed") from None

    def change(st: dict[str, Any], at: Any) -> Any:
        if st["phase"] == "draining":
            return None, st, []
        new = ratchet.drain(st, at)
        return new, new, [("ratchet.off", {"project": name, "reason": "off", "branch": st["git"]["branch"]})]

    st = settled(store, hooks, name, change)
    print(f"{name}: draining; no new cycle, the running one still lands, then `bosun ratchet drained` "
          f"({ratchet.describe(st)})")
    return EXIT_OK


def cmd_ratchet_cycle(args: argparse.Namespace) -> int:
    if args.phase and args.close:
        raise CliError("give --phase or --close, not both")
    if args.blocked and args.phase != "idle":
        raise CliError("--blocked goes with --phase idle")
    if args.scouts_empty and (args.phase != "idle" or args.blocked):
        raise CliError("--scouts-empty goes with --phase idle")
    if args.ask is not None and args.close != "parked":
        raise CliError("--ask goes with --close parked")
    name, repo, store, hooks = ratchet_project(args, guard=bool(args.phase or args.close))
    if not (args.phase or args.close):
        if lane_caller(name, load(repo), store):  # a lane reads, never writes
            st = shown(store, name)
            if st is None:
                raise CliError(f"the ratchet is off for {name}")
        else:
            st = settled(store, hooks, name, lambda st, at: (None, st, []))
        print(json.dumps(st["cycle"], indent=2))
        return EXIT_OK

    if args.phase:
        st = shown(store, name)
        # A scout's pick builds on the away branch as it is; the sync runs before the next cycle.
        from_scout = st is not None and st["cycle"]["phase"] == "scout" and args.phase == "build"
        if (st is not None and ratchet.starts_lane(st, args.phase) and not from_scout
                and not ratchet.why_no_new_cycle(st)):
            why = None
            if not running_return(store, name, st, args.phase, args.lane):
                why = queue_hold(store, name, project_tracker(name, repo, store))
            why = why or behind(repo, st)
            if why:
                raise CliError(f"{name}: no new cycle: {why}")

    def change(st: dict[str, Any], at: Any) -> Any:
        if args.close:
            issue = None
            lane = st["cycle"].get("lane")
            if args.close == "merged" and lane:
                try:
                    issue = store.read_lane(name, lane).request.issue
                except (FileNotFoundError, ValueError, OSError):
                    issue = None
            new, data = ratchet.close(st, at, args.close, args.sha, args.pr, args.findings, issue=issue)
            if args.ask is not None:
                new = ratchet.record_report(new, at, "parked-ask", args.ask)
            return new, new, [("ratchet.cycle", {"project": name, **data})]
        new = ratchet.step(st, at, args.phase, args.item, args.lane, args.pr, args.budget_min, args.blocked)
        if args.scouts_empty:
            new = ratchet.record_report(new, at, "scouts-empty")
        c = new["cycle"]
        return new, new, [("ratchet.cycle", {"project": name, "phase": c["phase"], "item": c["item"],
                                             "lane": c["lane"], "reviewer": c["reviewer"], "pr": c["pr"],
                                             "round": c["round"], "deadline": c["deadline"]})]

    st = settled(store, hooks, name, change)
    print(f"{name}: {ratchet.describe(st)}")
    if args.close:
        why = ratchet.why_no_new_cycle(st)
        if why:
            print(f"{name}: no new cycle ({why}); wrap up with `bosun ratchet drained`")
    if args.scouts_empty or args.ask is not None:
        if not flush_owner_notices(name, repo, store):
            return EXIT_ERROR
    return EXIT_OK


def behind(repo: Path, st: Mapping[str, Any]) -> str | None:
    """Why the away branch is not up with the integration branch on origin, or None. Unreadable: why too."""
    g = st["git"]
    try:
        lacking = away.lacks(repo, away.away_tip(repo, g["branch"]), away.away_tip(repo, g["integration"]))
    except (away.AwayError, ValueError) as e:
        return f"cannot tell whether {g['branch']} has {g['integration']} ({e})"
    if lacking:
        return (f"{g['branch']} lacks {lacking} commit(s) of {g['integration']}; "
                "run `bosun ratchet sync` first")
    return None


def cmd_ratchet_sync(args: argparse.Namespace) -> int:
    """Take the integration branch into the away branch, lane-free, between cycles (`sync_in`)."""
    name, repo, store, hooks = ratchet_project(args)
    st = shown(store, name)
    if st is None:
        raise CliError(f"the ratchet is off for {name}")
    print(sync_in(name, repo, store, hooks, st))
    return EXIT_OK


def sync_in(name: str, repo: Path, store: StateStore, hooks: Sequence[Any], st: Mapping[str, Any],
            wrap_up: bool = False) -> str:
    """A trial merge of the integration branch onto the away branch in a clean worktree, the project's
    checks run on it, then a compare-and-swap push, as the away merge does. A conflict or a red check pushes
    nothing and records a block: no new cycle (or, `wrap_up`, no wrap-up) until a sync lands. Gives the line
    to print."""
    cfg = load(repo)
    why = ratchet.why_no_sync(st, wrap_up)
    if why:
        raise CliError(f"{name}: {why}")
    branch, integration = st["git"]["branch"], st["git"]["integration"]

    def record(main: str, merge: str | None = None, tip: str | None = None) -> Any:
        def change(st: dict[str, Any], at: Any) -> Any:
            if st["git"]["branch"] != branch:
                raise CliError(f"{name}: the away branch is now {st['git']['branch']}, not {branch}; nothing pushed")
            new, data = ratchet.synced(st, at, main, merge, wrap_up)  # refuses if a cycle started meanwhile
            if merge:
                try:
                    away.push(repo, merge, branch, tip)  # under the lock, as the away merge
                except away.AwayError as e:
                    raise CliError(f"{name}: {e}") from None
            new = _ensure_summary_pr(name, repo, new)
            return new, new, [("ratchet.sync", {"project": name, **data})]
        return settled(store, hooks, name, change)

    def block(main: str, outcome: str, reason: str) -> str:
        def change(st: dict[str, Any], at: Any) -> Any:
            new, data = ratchet.sync_blocked(st, at, outcome, reason, main)
            return new, new, [("ratchet.sync", {"project": name, **data})]
        settled(store, hooks, name, change)
        held = ("still draining, the summary PR not made ready" if wrap_up
                else "no new cycle until a sync lands")
        raise CliError(f"{name}: sync refused, nothing pushed: {reason}; {held}. "
                       "Tell the owner; never resolve it by dropping either side")

    try:
        tip = away.away_tip(repo, branch)
        main = away.away_tip(repo, integration)
        lacking = away.lacks(repo, tip, main)
    except (away.AwayError, ValueError) as e:
        raise CliError(f"{name}: {e}") from None
    if not lacking:
        if st.get("blocked"):
            record(main)
        else:
            def refresh(st: dict[str, Any], at: Any) -> Any:
                new = _ensure_summary_pr(name, repo, st)
                return (new if new != st else None), new, []
            settled(store, hooks, name, refresh)
        return (f"{name}: {branch} already has {integration} at {main[:7]}; nothing to sync"
                + (" (block cleared)" if st.get("blocked") else ""))
    if not cfg.checks:
        raise CliError(f"{name} names no local checks, and a sync is gated on them: set "
                       'checks = ["<command>", ...] in .bosun/project.toml')
    try:
        trial = away.Trial(repo, tip, main, f"away: sync {integration}\n\n{integration} at {main}",
                           conflict=f"{integration} at {main[:12]} does not merge cleanly onto {branch} at {tip[:12]}")
    except away.Conflict as e:
        return block(main, "conflict", str(e))
    except away.AwayError as e:
        raise CliError(f"{name}: {e}") from None
    try:
        log = store.root / name / "checks" / "sync.log"
        failed = away.run_checks(cfg.checks, trial.path, cfg.checks_timeout, log)
        if failed:
            return block(main, "red", failed)
        new = record(main, trial.merge, trial.tip)
    finally:
        trial.close()
    return (f"{name}: synced {integration} {main[:7]} ({lacking} commit(s)) into {branch} as {trial.merge[:7]} "
            f"(checks passed; not counted: {ratchet.describe(new)})")


def cmd_ratchet_drained(args: argparse.Namespace) -> int:
    name, repo, store, hooks = ratchet_project(args)
    summary = None
    if args.summary_file:
        try:
            summary = Path(args.summary_file).read_text()
        except OSError as e:
            raise CliError(f"--summary-file: {e}") from None
        if not summary.strip():
            raise CliError("--summary-file is empty")
        hits = scan.text_hits("summary", summary, names_to_scan(name, repo))
        if hits:
            raise CliError(f"{name}: --summary-file: {scan_refusal(hits, 'nothing changed')}")

    def record_pr(st: dict[str, Any], at: Any) -> Any:
        """First, on its own write: the PR, so a failed comment below never loses one gh made."""
        ratchet.may_drain(st)
        if st["git"]["pr"] is not None:
            return None, None, []
        pr, why = open_summary_pr(name, repo, st)
        if pr is None:
            raise CliError(f"{name}: could not open the draft summary PR ({why}); nothing changed")
        return {**st, "git": {**st["git"], "pr": pr}}, None, []

    settled(store, hooks, name, record_pr)
    st = shown(store, name)
    if st is None:
        raise CliError(f"the ratchet is off for {name}")
    synced_line = sync_in(name, repo, store, hooks, st, wrap_up=True)

    def change(st: dict[str, Any], at: Any) -> Any:
        ratchet.may_drain(st)
        g = st["git"]
        pr = g["pr"]
        if shutil.which("gh") is None:
            raise CliError("gh is not installed; cannot ready the summary PR")
        _update_summary_body(name, repo, st, summary=summary, strict=True)
        rc, why = run_tool(["gh", "pr", "ready", str(pr)], repo)
        if rc:
            raise CliError(f"{name}: marking PR #{pr} ready failed ({why}); still draining, run `drained` again")
        # Record the wrap-up notice under the lock before posting it; the PR stays recorded until it posts.
        new = ratchet.tick_owner_drained(st, at)
        return new, new, []

    st = settled(store, hooks, name, change)
    if not flush_owner_notices(name, repo, store):
        raise CliError(f"{name}: the wrap-up notice on PR #{st['git']['pr']} could not be posted; "
                       "still draining with its PR ready, the tick retries it (`bosun ratchet drained` retries too)")

    def finish(st: dict[str, Any], at: Any) -> Any:
        ratchet.may_drain(st)
        g = st["git"]
        pr = g["pr"]
        data = {"project": name, "branch": g["branch"], "integration": g["integration"], "pr": pr,
                "merged": len(st["merges"]), "items": [m["item"] for m in st["merges"]],
                "started": st["period"]["started"]}
        return DELETE, data, [("ratchet.drained", data)]

    data = settled(store, hooks, name, finish)
    if "nothing to sync" not in synced_line:
        print(synced_line)
    print(f"{name}: drained; {data['merged']} item(s); {ready_line(repo, data)}")
    return EXIT_OK


def ready_line(repo: Path, data: Mapping[str, Any]) -> str:
    """The summary PR as the owner would see it: head sha, CI and mergeability, read from gh now."""
    pr, branch, base = data["pr"], data["branch"], data["integration"]
    rc, out = run_tool(["gh", "pr", "view", str(pr), "--json",
                        "headRefOid,statusCheckRollup,mergeable,mergeStateStatus"], repo)
    try:
        view = json.loads(out) if rc == 0 else None
    except ValueError:
        view = None
    if not isinstance(view, dict):
        return f"PR #{pr} ({branch} into {base}) ready for the owner; head, CI and mergeability unread ({out})"
    rollup = view.get("statusCheckRollup")
    bad = check_problems(rollup)
    ci = ("CI not run" if not rollup else "CI green" if not bad
          else ("CI pending: " if all(b.endswith("(pending)") for b in bad) else "CI not green: ") + ", ".join(bad))
    mergeable = {"MERGEABLE": "mergeable", "CONFLICTING": "conflicting"}.get(
        str(view.get("mergeable") or "").upper(), "mergeable unknown")
    if str(view.get("mergeStateStatus") or "").upper() == "BEHIND":
        mergeable += f", behind {base}"
    return f"PR #{pr} ({branch} into {base}) ready for the owner at {view.get('headRefOid')}; {ci}; {mergeable}"


def summary_refusal(store: StateStore, name: str, repo: Path, pr: Mapping[str, Any]) -> str | None:
    """Why `pr` is not the project's summary PR as `drained` left it, or None: from an away/* branch of this
    repository, into the integration branch, and the PR of the project's last wrap-up of that branch."""
    n, head, base = pr.get("number"), str(pr.get("headRefName") or ""), str(pr.get("baseRefName") or "")
    if not head.startswith("away/") or pr.get("isCrossRepository"):
        return f"PR #{n} is from {head or 'an unknown branch'}, not from an away/* branch; only a summary PR lands"
    last = None
    for e, _ in store.read_events():
        if e.kind == "ratchet.drained" and e.data.get("project") == name and e.data.get("branch") == head:
            last = e.data
    if last is None or last.get("pr") != n:
        return f"PR #{n} is not a summary PR wrapped up for {name} (`bosun ratchet drained`)"
    want = str(last.get("integration") or default_base(repo))
    if base != want:
        return f"PR #{n} targets {base}, not {want}"
    return None


def cmd_ratchet_land(args: argparse.Namespace) -> int:
    """On the owner's typed yes for this PR: merge the wrapped-up summary PR, pinned to the head they saw."""
    name, repo, store, _ = ratchet_project(args)
    st = shown(store, name)
    if st is not None:
        raise CliError(f"the ratchet is {st['phase']} for {name}; wrap it up (`bosun ratchet drained`) first")
    number, pr = pr_of_branch(repo, str(args.pr))
    refusal = summary_refusal(store, name, repo, pr) or merge_refusal(pr, args.head)
    if not refusal and not pr.get("statusCheckRollup"):  # the lane gate passes no checks; CI gates the summary PR
        refusal = f"PR #{number} has no checks yet; wait for CI and run land again"
    if refusal:
        raise CliError(f"{name}: {refusal}")
    sha, branch, base = str(pr["headRefOid"]), str(pr["headRefName"]), str(pr["baseRefName"])
    # A merge commit, not a squash: each item is already its own reviewed --no-ff merge on the away branch.
    try:
        m = subprocess.run(["gh", "pr", "merge", str(number), "--merge", "--match-head-commit", sha],
                           cwd=repo, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        raise CliError(f"{name}: gh pr merge failed: {e}; nothing else changed") from None
    if m.returncode != 0:
        raise CliError(f"{name}: gh pr merge failed: {(m.stderr or m.stdout).strip()}; nothing else changed")
    print(f"landed PR #{number} {sha[:7]} ({branch}) into {base} with a merge commit")
    note = pull_base(repo, base)
    if note:
        print(f"bosun: {note}", file=sys.stderr)
    return EXIT_OK


def cmd_ratchet_status(args: argparse.Namespace) -> int:
    store = StateStore()
    try:
        names = [resolve_project(args.project)[0]]
    except CliError:
        if args.project:
            raise
        names = sorted(read_projects())
    rows, bad = [], False
    for name in names:
        try:
            raw = store.get_ratchet(name)
            if not raw:
                rows.append({"project": name, "phase": "off"})
                continue
            repo = read_projects()[name]
            cfg = load(repo)
            if lane_caller(name, cfg, store):  # a lane reads, never writes
                st = shown(store, name) or {}
            else:
                st = settled(store, project_hooks(name, repo, cfg, store), name, lambda st, at: (None, st, []))
            rows.append({"project": name, **st})
        except (CliError, ConfigError, ValueError, OSError) as e:
            bad = True
            rows.append({"project": name, "phase": "unreadable", "error": str(e)})
    if args.json:
        print(json.dumps(rows, indent=2))
    elif not rows:
        print("no bosun projects yet")
    for r in rows if not args.json else []:
        if r["phase"] == "off":
            print(f"{r['project']}: off")
        elif r["phase"] == "unreadable":
            print(f"{r['project']}: unreadable: {r['error']}")
        else:
            print(f"{r['project']}: {ratchet.describe(r)}")
    return EXIT_ERROR if bad else EXIT_OK


TICK_MESSAGE_END = "Read bosun ratchet status and follow bosun-ratchet."


def coordinator_state(coord: Mapping[str, Any] | None, orchs: Orchestrators) -> tuple[str, str]:
    """(state, why) of the project's coordinator for the tick: one of ratchet.COORD_STATES. Only an
    orchestrator that answered can say a coordinator is gone; one that cannot be asked is `unreachable`."""
    if coord is None:
        return "gone", "no coordinator is recorded"
    try:
        listed = {s.handle.address: s.status for s in orchs.of(coord).list()}
    except (ConfigError, ApiMismatch, PortError) as e:
        return "unreachable", f"the orchestrator could not be asked ({e.reason if isinstance(e, PortError) else e})"
    status = listed.get(coord.get("address"))
    if status is None:
        return "gone", f"coordinator {coord['lane_id']} at {coord.get('address')} is not listed"
    if status is AgentStatus.EXITED:
        return "gone", f"coordinator {coord['lane_id']} at {coord.get('address')} has exited"
    if status is AgentStatus.WORKING:
        return "working", ""
    if status is AgentStatus.BLOCKED:
        return "blocked", f"coordinator {coord['lane_id']} is blocked (waiting at a prompt)"
    if status is AgentStatus.UNKNOWN:
        return "unknown", (f"coordinator {coord['lane_id']} at {coord.get('address')} is listed but its status "
                           "is unknown (alive: neither started again nor typed to)")
    return "idle", f"coordinator {coord['lane_id']} is {status.value}"


def lanes_pending(repo: Path, store: StateStore, name: str, coord: Mapping[str, Any] | None,
                  orchs: Orchestrators) -> tuple[list[str], list[str]]:
    """(the project's open lane ids, what they and the coordinator's inbox have pending for it)."""
    out: list[str] = []
    recs = open_lanes(store, name)
    for rec in recs:
        lane = rec.request.lane_id
        if report_of(rec) is not None:  # `blocked` too: the coordinator answers it or parks the item
            out.append(f"lane {lane} has a report not answered yet")
        elif rec.handle is not None and orchs.live(rec).get(rec.handle.address) is AgentStatus.EXITED:
            out.append(f"lane {lane} exited without a report")
    waiting = coordinator_pending(repo, coord) if coord is not None else None
    if waiting:
        out.append(f"{waiting} message{'s' if waiting != 1 else ''} wait{'' if waiting != 1 else 's'} in your inbox")
    return [r.request.lane_id for r in recs], out


def tick_project(name: str, repo: Path, store: StateStore, orchs: Orchestrators,
                 digest_hour: tuple[int, int] = (8, 0), hook_sink: list[Any] | None = None) -> bool:
    """One tick of one project's ratchet. False when it could not act (or the state is unreadable)."""
    try:
        raw = store.get_ratchet(name)
        if not raw:
            return True  # off
        ratchet.check(raw)
    except (ValueError, OSError, ratchet.RatchetError) as e:
        warn(f"{name}: ratchet.json is unreadable ({e}); the tick does nothing")
        return False
    cfg = load(repo)
    hooks = project_hooks(name, repo, cfg, store)
    if hook_sink is not None:
        hook_sink.extend(hooks)
    if ratchet.owner_of(raw)["drained"] is not None:
        # `drained` got the PR ready and recorded its notice, but posting it failed: retry here, then finish.
        if not flush_owner_notices(name, repo, store):
            return False

        def finish(st: dict[str, Any], at: Any) -> Any:
            ratchet.may_drain(st)
            g = st["git"]
            data = {"project": name, "branch": g["branch"], "integration": g["integration"], "pr": g["pr"],
                    "merged": len(st["merges"]), "items": [m["item"] for m in st["merges"]],
                    "started": st["period"]["started"]}
            return DELETE, data, [("ratchet.drained", data)]

        try:
            data = settled(store, hooks, name, finish)
        except CliError as e:
            warn(str(e))  # it names the project already
            return False
        print(f"{name}: drained; {data['merged']} item(s); PR #{data['pr']} ready for the owner (notice posted)")
        return True
    coord = store.get_coordinator(name)
    state, why = coordinator_state(coord, orchs)
    open_ids, pending = lanes_pending(repo, store, name, coord, orchs)
    try:
        hold = queue_hold(store, name, project_tracker(name, repo, store))
    except (ConfigError, ApiMismatch, PortError) as e:
        hold = f"cannot read the owner's queue ({e})"

    def change(st: dict[str, Any], at: Any) -> Any:
        todo = pending + ratchet.tick_pending(st, open_ids, hold)
        late = ratchet.past_deadline(st, at)
        dying = state == "gone" and ratchet.tick_crash_loop(st, at)
        due, clear, about = ratchet.tick_due(st, at, state, todo)
        new = ratchet.tick_record(st, at, due, clear, about)
        what_now = todo + ([late] if late else [])
        new = ratchet.tick_owner_observe(new, at, state, bool(what_now), ratchet.tick_stalled(st), dying=dying)
        new = ratchet.tick_digest(new, at, digest_hour)
        return new, (due, todo, late, new["tick"]["sent"], dying), []

    try:
        due, todo, late, sent, dying = settled(store, hooks, name, change)
    except CliError:
        try:
            if store.get_ratchet(name):
                raise
        except ValueError:
            raise CliError(f"{name}: ratchet.json became unreadable; the tick did nothing") from None
        return True  # turned off since we looked
    what = todo + ([late] if late else [])
    # Could not act: the orchestrator cannot be asked, a coordinator at a prompt (or of unknown status) has
    # work waiting, or a gone one waits out its restart backoff.
    ok = (state != "unreachable" and not (state in ("blocked", "unknown") and what)
          and not (state == "gone" and "start" not in due))

    def record(action: str, done: bool, reason: str = "") -> None:
        emit(store, hooks, "ratchet.tick", None, project=name, action=action, ok=done, reason=reason or why,
             pending=what, count=(sent.get(action) or {}).get("count"))

    if "start" in due:
        print(f"{name}: {why}; starting it")
        args = argparse.Namespace(project=name, tier=(coord or {}).get("tier"), model=None, json=False)
        try:
            # Do not let the time limit cut a start between creating its terminal and recording it: the
            # alarm is held until the start returns (a pending timeout fires right after the record).
            old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
            try:
                cmd_coordinator_start(args)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
            coord = store.get_coordinator(name)
            text = (f"bosun ratchet tick started you: {why}."
                    + (f" Pending: {'; '.join(what)}." if what else "") + f" {TICK_MESSAGE_END}")
            delivered = send_to(name, repo, store, None, coord, text, None)[0].route != "pending"
            record("start", delivered, why if delivered else f"{why}; started, but the message was not delivered")
            if delivered:
                update_owner_state(store, name, ratchet.tick_owner_coord_recovered)
            else:
                update_owner_state(store, name, lambda st, at: ratchet.tick_owner_coord_failed(st, at, "start-failed"))
            ok = ok and delivered
        except (CliError, ConfigError, ApiMismatch, PortError) as e:
            warn(f"{name}: could not start the coordinator: {e.reason if isinstance(e, PortError) else e}")
            record("start", False, f"{why}; start failed: {e.reason if isinstance(e, PortError) else e}")
            update_owner_state(store, name, lambda st, at: ratchet.tick_owner_coord_failed(st, at, "start-failed"))
            ok = False
    elif "nudge" in due or "deadline" in due:
        text = f"bosun ratchet tick: you are idle with work pending: {'; '.join(what)}. {TICK_MESSAGE_END}"
        try:
            delivered = send_to(name, repo, store, None, coord, text, None)[0].route != "pending"
        except PortError as e:
            warn(f"{name}: could not nudge {coord['lane_id']}: {e.reason}")
            delivered = False
        for action in ("nudge", "deadline"):
            if action in due:
                record(action, delivered, "" if delivered else "the nudge was not delivered")
        ok = ok and delivered
    elif "unreachable" in due:
        warn(f"{name}: {why}; nothing started, nothing sent")
        record("unreachable", False)
    elif "blocked" in due or "unknown" in due:
        warn(f"{name}: {why}, with work pending: {'; '.join(what)}")
        record(state, False)
    elif dying:
        warn(f"{name}: {why}; coordinator keeps dying ({ratchet.TICK_START_MAX} starts in "
             f"{ratchet.TICK_START_WINDOW_MIN // 60}h); not started again until the window passes")
    elif state == "gone":
        nxt = (sent.get("start") or {}).get("next_at")
        warn(f"{name}: {why}; not started again before {nxt} (backoff after a start that did not hold)")
    elif not ok:
        warn(f"{name}: {why}" + (f", with work pending: {'; '.join(what)}" if what else "")
             + "; recorded earlier, the next record after the backoff")
    elif state == "working" or not what:
        print(f"{name}: coordinator {state}; nothing to do")
    else:
        print(f"{name}: coordinator {state}, pending: {'; '.join(what)}; the next nudge at "
              f"{(sent.get('nudge') or sent.get('deadline') or {}).get('next_at')} at the earliest (backoff)")
    if not flush_owner_notices(name, repo, store):
        ok = False
    return ok


class _TickTimeout(BaseException):
    """One project's tick ran past its time limit."""


def tick_with_timeout(seconds: float, fn: Callable[[], Any]) -> Any:
    """Run one project's tick under its own time limit (SIGALRM); past it raise _TickTimeout. The signal
    interrupts whatever the tick is waiting on, cancels the timer and restores the old handler."""
    def expired(signum: int, frame: Any) -> None:
        raise _TickTimeout

    old = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        return fn()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def cmd_ratchet_tick(args: argparse.Namespace) -> int:
    try:
        digest_hour = ratchet.parse_digest_hour(args.digest_hour)
    except ratchet.RatchetError as e:
        raise CliError(str(e)) from None
    store = StateStore()
    if args.project:
        names = [resolve_project(args.project)[0]]
    else:
        names = sorted(read_projects())
    projects = read_projects()
    orchs = Orchestrators(store)
    limit = ratchet.TICK_PROJECT_TIMEOUT
    ok = True
    for name in names:
        repo = projects[name]
        hooks: list[Any] = []

        def tick_one(name: str = name, repo: Path = repo, hooks: list[Any] = hooks) -> bool:
            why = lane_caller(name, load(repo), store)
            if why:
                raise CliError(f"refused: lanes never run the ratchet tick ({why})")
            return tick_project(name, repo, store, orchs, digest_hour, hooks)

        try:
            ok = tick_with_timeout(limit, tick_one) and ok
        except _TickTimeout:
            reason = f"the tick timed out after {limit:g}s"
            warn(f"{name}: {reason}")
            emit(store, hooks, "ratchet.tick", None, project=name, action="timeout", ok=False, reason=reason)
            ok = False
        except (CliError, ConfigError, ApiMismatch, PortError, OSError) as e:
            warn(f"{name}: {e.reason if isinstance(e, PortError) else e}")
            ok = False
    return EXIT_OK if ok else EXIT_ERROR


def add_send_wait(p: argparse.ArgumentParser) -> None:
    group = p.add_mutually_exclusive_group()
    group.add_argument("--wait", type=float, metavar="SECONDS",
                       help="for a lane that reads an inbox: how long it has to take the message before it is "
                            "typed instead (default: send_timeout in the machine config, else 30)")
    group.add_argument("--timeout", type=float, metavar="SECONDS", help="the same as --wait")


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="bosun", description="Run software projects with coding agents.")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    text = ("link bin/bosun into --bin-dir and each skill into ~/.agents/skills and the skill folders of "
            "the harnesses in use; "
            "replaces only links bosun made, and changes nothing when it refuses one")
    p = sub.add_parser("install", help=text, description=text)
    p.add_argument("--bin-dir", default="~/.local/bin", help="where bin/bosun is linked (default: %(default)s)")
    p.set_defaults(fn=cmd_install)

    p = sub.add_parser("doctor", help="show the configuration and what is missing")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("status", help="every project, coordinator and lane (--json: docs/status-json.md)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_status)

    proj = sub.add_parser("project", help="register projects").add_subparsers(dest="sub", required=True,
                                                                              metavar="SUBCOMMAND")
    p = proj.add_parser("init", help="write <repo>/.bosun/project.toml and register the repo")
    p.add_argument("repo", nargs="?")
    p.add_argument("--key", required=True, help="short prefix for lane ids, e.g. ORC")
    p.add_argument("--name", help="project name (default: the repo folder's name)")
    p.add_argument("--tiers", action="append", metavar="TIER=HARNESS:MODEL",
                   help="set tiers, e.g. swift=none (repeatable, comma-separated); the rest come from "
                        "the machine's default harness")
    p.add_argument("--check", action="append", metavar="COMMAND",
                   help="a local check an away merge runs, without a shell (repeatable, kept in order)")
    p.add_argument("--force", action="store_true", help="rewrite an existing project.toml")
    p.set_defaults(fn=cmd_project_init)
    p = proj.add_parser("list", help="registered projects")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_project_list)

    coord = sub.add_parser("coordinator", help="start, stop or message a project's coordinator").add_subparsers(
        dest="sub", required=True, metavar="SUBCOMMAND")
    p = coord.add_parser("start", help="start the project's coordinator")
    p.add_argument("project")
    p.add_argument("--tier", choices=TIERS)
    p.add_argument("--model", metavar="HARNESS:MODEL",
                   help="run the coordinator on this harness and model instead of the tier's mapping "
                        "(the tier is still recorded)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_coordinator_start)
    p = coord.add_parser("stop", help="stop the project's coordinator and forget it")
    p.add_argument("project")
    p.set_defaults(fn=cmd_coordinator_stop)
    p = coord.add_parser("send", help="send a message to the project's coordinator")
    p.add_argument("project")
    p.add_argument("text")
    add_send_wait(p)
    p.set_defaults(fn=cmd_coordinator_send)

    lane = sub.add_parser("lane", help="open, wait on, message, list and close lanes").add_subparsers(
        dest="sub", required=True, metavar="SUBCOMMAND")
    p = lane.add_parser("open", help="open a lane for an issue")
    p.add_argument("issue")
    p.add_argument("--role", required=True, choices=LANE_ROLES)
    p.add_argument("--tier", choices=TIERS)
    p.add_argument("--model", metavar="HARNESS:MODEL",
                   help="run this lane on this harness and model instead of the tier's mapping, for this "
                        "lane only (the tier is still recorded)")
    p.add_argument("--brief", help="brief file; copied into the lane with its report path filled in")
    p.add_argument("--project")
    p.add_argument("--lane", help="lane id (default: derived from the issue)")
    p.add_argument("--commit", metavar="SHA", help="the commit under review (reviewer, design-reviewer)")
    p.add_argument("--machine", metavar="NAME",
                   help="open the lane on another machine, as the orchestrator names it (that machine must opt in)")
    p.add_argument("--ratchet", action="store_true",
                   help="a ratchet build lane: its branch is cut from the project's away branch and merges back there")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_lane_open)
    p = lane.add_parser("wait", help="wait for the next lane event (exit 2 on timeout)")
    p.add_argument("--timeout", type=float)
    p.add_argument("--project")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_lane_wait)
    p = lane.add_parser("send", help="send a message to a lane (or the coordinator, by its lane id)")
    p.add_argument("lane")
    p.add_argument("text")
    p.add_argument("--project")
    add_send_wait(p)
    p.set_defaults(fn=cmd_lane_send)
    p = lane.add_parser("list", help="open lanes")
    p.add_argument("--project")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_lane_list)
    p = lane.add_parser("close", help="stop a lane and settle its issue and workspace")
    p.add_argument("lane")
    p.add_argument("--outcome", required=True, choices=OUTCOMES)
    p.add_argument("--reason")
    p.add_argument("--force", action="store_true", help="remove the workspace even with unmerged work")
    p.add_argument("--project")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_lane_close)
    p = lane.add_parser("merge", help="merge a lane's PR, pinned to the commit that was reviewed")
    p.add_argument("lane")
    p.add_argument("--head", required=True, help="the commit sha the review passed")
    p.add_argument("--reason")
    p.add_argument("--project")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_lane_merge)

    les = sub.add_parser("lessons", help="search, read and add to this project's lessons store and the shared one").add_subparsers(
        dest="sub", required=True, metavar="SUBCOMMAND")
    p = les.add_parser("search", help="this project's and the shared store's lessons that match some words")
    p.add_argument("words", nargs="+")
    p.add_argument("--limit", type=int, default=5, help="at most this many from each store (default 5)")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_lessons_search)
    p = les.add_parser("read", help="one lesson in full, by the id search prints")
    p.add_argument("id")
    p.add_argument("--project")
    p.add_argument("--shared", action="store_true", help="read from the shared store, not this project's")
    p.set_defaults(fn=cmd_lessons_read)
    p = les.add_parser("add", help="record a new lesson (coordinators only; refused from a lane)")
    p.add_argument("--title", required=True, help="one line")
    p.add_argument("body", nargs="?", help="the note (Markdown); read from stdin when left out")
    p.add_argument("--shared", action="store_true", help="write to the shared store, not this project's")
    p.set_defaults(fn=cmd_lessons_add)

    rat = sub.add_parser("ratchet", help="unattended improvement on an away/<date> branch").add_subparsers(
        dest="sub", required=True, metavar="SUBCOMMAND")
    p = rat.add_parser("on", help="start a period: cut away/<date> and open its draft summary PR (the owner)")
    p.add_argument("--until", help="when no new cycle starts: HH:MM or ISO 8601 (default: until off)")
    p.add_argument("--max-items", type=int, help="no new cycle after this many merges")
    p.add_argument("--focus", help="what to prefer (text for the scout)")
    p.add_argument("--deny-paths", help="comma-separated globs no item may touch")
    p.add_argument("--continue", dest="continue_", action="store_true",
                   help="change the caps of the running period; what is not given stays")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_on)
    p = rat.add_parser("off", help="drain: no new cycle; the running one still lands")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_off)
    p = rat.add_parser("cycle", help="record the cycle's next step (no flags: print the cycle)")
    p.add_argument("--phase", choices=ratchet.CYCLE_PHASES)
    p.add_argument("--item", help="the item the cycle works on (the scout's pick)")
    p.add_argument("--lane", help="the lane id doing this step (a reviewer's at review)")
    p.add_argument("--pr", type=int, help="the item's PR into the away branch")
    p.add_argument("--budget-min", type=int, help=f"a new lane's budget in minutes (default {ratchet.BUDGET_MIN})")
    p.add_argument("--blocked", action="store_true",
                   help="--phase idle: the item waits, its lane open, for a fix item")
    p.add_argument("--scouts-empty", action="store_true",
                   help="--phase idle: record that both scout passes came up empty and queue the owner notice")
    p.add_argument("--close", choices=("merged", "parked"), help="close the cycle")
    p.add_argument("--sha", help="--close merged: the merge commit on the away branch")
    p.add_argument("--findings", help="--close parked: why it did not land")
    p.add_argument("--ask", metavar="ISSUE",
                   help="--close parked: the item asks the owner; its bosun issue id, for the owner notice")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_cycle)
    p = rat.add_parser("sync", help="merge the integration branch into the away branch, between cycles, "
                                    "gated on the project's checks")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_sync)
    p = rat.add_parser("drained", help="close the period once nothing more lands: sync, summary in the PR body, "
                                       "PR ready for the owner")
    p.add_argument("--summary-file", help="a summary for the owner, put in the summary PR's body")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_drained)
    p = rat.add_parser("push-scan", help="run by a ratchet lane's pre-push hook: refuse a push holding a "
                                         "secret or private name (git's pre-push input on stdin)")
    p.add_argument("--project", required=True)
    p.set_defaults(fn=cmd_ratchet_push_scan)
    p = rat.add_parser("land", help="merge the wrapped-up summary PR at the head the owner saw (their typed yes only)")
    p.add_argument("--pr", type=int, required=True, help="the summary PR")
    p.add_argument("--head", required=True, help="the head sha the owner said yes to")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_ratchet_land)
    p = rat.add_parser("status", help="the ratchet of this project, or of every project")
    p.add_argument("--project")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_ratchet_status)
    p = rat.add_parser("tick", help="the watchdog (a systemd timer runs it): restart a gone coordinator, nudge an "
                                    "idle one with work pending, post the daily digest")
    p.add_argument("--project", help="one project (default: every registered one)")
    p.add_argument("--digest-hour", default=ratchet.DIGEST_HOUR, metavar="HH:MM",
                   help="post the once-a-day digest on the first tick at or after this local time "
                        f"(default: {ratchet.DIGEST_HOUR})")
    p.set_defaults(fn=cmd_ratchet_tick)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.fn(args)
    except PortError as e:
        return _fail(e.reason)
    except (ConfigError, ApiMismatch, CliError) as e:
        return _fail(str(e))
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # noqa: BLE001 - agents get one line, never a traceback
        return _fail(f"internal error: {type(e).__name__}: {e} (BOSUN_DEBUG=1 shows the traceback)")


def _fail(message: str) -> int:
    if os.environ.get("BOSUN_DEBUG"):
        traceback.print_exc()
    print(f"bosun: {message}", file=sys.stderr)
    return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
