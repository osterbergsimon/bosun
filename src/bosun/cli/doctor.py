"""`bosun install` and `bosun doctor`."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import threading
import time

from pathlib import Path
from typing import Any, Mapping, Sequence

from ..config import Config, ConfigError, RoleKit, missing_checks
from ..errors import ApiMismatch, PortError
from ..machine import Profile, active_profile, all_profiles, machine_path
from ..model import TIERS
from ..pipeline import machine_problem, missing_programs
from ..registry import Registry
from ..state import StateStore
from . import core
from .lessons import _store_from
from .project import prefix_check
from .core import (CliError, EXIT_ERROR, EXIT_OK, ROOT, build_orchestrator, config_dir, context, create,
                   default_base, _git, harness_names, harnesses_in_use, load, make_registry, optional,
                   project_trust_problem, projects_path, warn)

STORE_FIX = "; load its extension in {config} (see {readme})"
GH_TIMEOUT = 20  # seconds `gh auth status` gets


def no_store(name: str, reg: Registry, config: Path) -> str:
    """The error for a lessons setting naming a store nothing registered, with where to fix it."""
    return (f"no Lessons store named {name!r} (registered: {', '.join(reg.names('Lessons')) or 'none'})"
            + STORE_FIX.format(config=config, readme=ROOT / "extensions" / "basic-memory" / "README.md"))


def lessons_problem(setting: str, name: str, repo: Path, cfg: Config) -> str | None:
    """Why the store `setting` names does not run here (its optional `check()`: first error line), else None."""
    try:
        check = getattr(_store_from(setting, name, repo, cfg), "check", None)
        if callable(check):
            check()
    except (ConfigError, ApiMismatch, PortError) as e:
        return next((l.strip() for l in str(getattr(e, "reason", e)).splitlines() if l.strip()), "no output")
    return None


def tracker_problem(name: str, repo: Path, cfg: Config, reg: Registry | None = None, backup: bool = False) -> str | None:
    """Why the project's tracker cannot be read (its optional `check()`), else None. With `backup`, instead
    why its issues are not backed up (its optional `backup_problem()`)."""
    try:
        reg = reg or make_registry(cfg)
        tracker = create(reg, "Tracker", cfg.tracker or "beads", context(name, repo, cfg, StateStore(), reg, True))
        ask = getattr(tracker, "backup_problem" if backup else "check", None)
        return (ask() or None) if callable(ask) else None
    except (ConfigError, ApiMismatch, PortError) as e:
        return getattr(e, "reason", None) or str(e)


def git_problems(repo: Path) -> list[str]:
    """One line for each thing wrong with the repo's git setup that lanes and `lane merge` rely on."""
    if _git(["remote", "get-url", "origin"], repo) is None:
        return ["no origin remote: lanes branch from and push to origin (git remote add origin <url>)"]
    problems = []
    if _git(["symbolic-ref", "refs/remotes/origin/HEAD"], repo) is None:
        problems.append("origin/HEAD is unset, so bosun uses main as the base (git remote set-head origin -a)")
    base = default_base(repo)
    if (repo / ".bosun" / "project.toml").exists() and \
            _git(["cat-file", "-e", f"origin/{base}:.bosun/project.toml"], repo) is None:
        problems.append(f".bosun/project.toml is not on origin/{base}: lanes never see it (commit and push it)")
    return problems


def gh_problem() -> str | None:
    """Why `gh` cannot merge here (installed but not signed in), None when it can or is not installed
    (the program list says so)."""
    if not shutil.which("gh"):
        return None
    try:
        r = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True, timeout=GH_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return "`gh auth status` did not answer; `bosun lane merge` needs gh signed in (gh auth login)"
    return None if r.returncode == 0 else "gh is not signed in; `bosun lane merge` needs it (gh auth login)"


def doctor_project_ready(name: str, repo: Path, cfg: Config, reg: Registry | None) -> bool:
    """`doctor`'s lines for a project's tracker and git setup; False: the tracker cannot be read."""
    ok = True
    if (problem := tracker_problem(name, repo, cfg, reg)):
        print(f"    tracker error: cannot read it: {problem}")
        ok = False
    elif why := tracker_problem(name, repo, cfg, reg, backup=True):
        print(f"    warning: {why}")
    for line in git_problems(repo):
        print(f"    warning: {line}")
    return ok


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
    file itself, so a checkout must also hold the core (src/bosun/cli/, or cli.py in a checkout from before the split): a user's own <dir>/bin/bosun is not one."""
    if old.name != name or old.parent.name != folder:
        return False
    if not old.exists():
        return True
    checkout = old.parent.parent
    core = checkout / "src" / "bosun"
    return (checkout / "bin" / "bosun").is_file() and (
        folder != "bin" or any((core / p).is_file() for p in ("cli.py", "cli/__init__.py")))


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


def tier_sources(reg: Registry, cfg: Config) -> str:
    """Each tier's mapping and where it comes from: the machine file, the project, or the harness default."""
    try:
        defaults = core.default_tiers(reg, cfg, lenient=True)
    except ConfigError:
        defaults = {}
    out = []
    for tier in TIERS:
        src = ("machine" if tier in cfg.machine_tiers else
               "project" if tier in cfg.tiers else "default")
        out.append(f"{tier}={cfg.tiers.get(tier) or defaults.get(tier, 'none')} ({src})")
    return "  ".join(out)


def lane_limits(values: Mapping[str, Any]) -> str:
    """A profile's lane limits on one line, "" when it sets none."""
    tiers = " ".join(f"{tier} {cap}" for tier, cap in values.get("lanes_per_tier", {}).items())
    shown = {**values, "lanes_per_tier": tiers or None}
    return ", ".join(f"{key} {shown[key]}" for key in ("lanes_max", "lanes_max_machine", "lanes_per_tier", "room_floor_gib")
                     if shown.get(key) is not None)


def doctor_profiles(profiles: Sequence[Profile], cfg: Config, reg: Registry) -> bool:
    """A note for each limit, in any profile, that is no tighter than the machine config's own, which each
    gate's optional `configured()` tells. False: a gate cannot tell."""
    ok, configured = True, {}
    if cfg.max_lanes is not None:
        configured["lanes_max_machine"] = cfg.max_lanes
    for name in cfg.gates:
        if name not in reg.names("Gate") or not hasattr(reg.factory("Gate", name), "configured"):
            continue
        try:
            configured |= create(reg, "Gate", name, {"store": StateStore()}, cfg.gate_options.get(name)).configured()
        except (ConfigError, ApiMismatch, ValueError) as e:
            print(f"gate {name} error: {e}")
            ok = False
    for profile in profiles:
        for key, limit in configured.items():
            table, _, tier = key.partition(".")
            value = profile.values.get(table)
            if tier and value is not None:
                value = value.get(tier)
            if value is not None and (value <= limit if key == "room_floor_gib" else value >= limit):
                print(f"  note: profiles.{profile.name}.{key} {value} has no effect on the configured {limit}")
    return ok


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
        def shown(key: str) -> str:
            return f"{', '.join(getattr(cfg, key)) or 'none'} ({'default' if key in cfg.defaulted else 'set'})"
        print(f"gates: {shown('gates')}   wrappers: {', '.join(cfg.wrappers) or 'none'}   hooks: {shown('hooks')}")
        reg = make_registry(cfg)
        print(f"shared lessons: {cfg.shared_lessons or 'off'}")
        if cfg.shared_lessons and cfg.shared_lessons.partition(":")[0] not in reg.names("Lessons"):
            print(f"shared lessons error: {no_store(cfg.shared_lessons.partition(':')[0], reg, path)}")
            ok = False
        elif cfg.shared_lessons and (problem := lessons_problem(cfg.shared_lessons, "", ROOT, cfg)):
            print(f"shared lessons error: the store does not run: {problem}")
            ok = False
        orch_requires += orchestrator_check(reg, cfg, path)
        for line in environment_lines(reg, cfg):
            print(line)
        harnesses, problems = harnesses_in_use(cfg, reg)
        print(f"harnesses in use: {', '.join(harnesses) or 'none'}")
        for line in machine_lines(reg, cfg, harnesses):
            print(line)
        for name, h in harnesses.items():
            if callable(get := getattr(h, "simplifier", None)):
                print(f"code-simplifier: {get()} ({name})")
        for problem in problems:
            print(f"harness error: {problem}")
            ok = False
    except (ConfigError, ApiMismatch) as e:
        print(f"config error: {e}")
        ok = False
    try:
        profile = active_profile()
        if profile.why == "no machine.toml":
            print(f"machine profile: none ({profile.why} at {machine_path()})")
        else:
            print(f"machine profile: {profile.name or 'none'} ({profile.why}) from {machine_path()}")
        if limits := lane_limits(profile.values):
            print(f"  lane limits: {limits}")
        profiles = [p for p in all_profiles() or () if lane_limits(p.values)]
        if profiles and cfg is not None and reg is not None:
            ok &= doctor_profiles(profiles, cfg, reg)
    except ConfigError as e:
        print(f"machine profile error: {e}")
        ok = False
    try:
        projects = core.read_projects()
        print(f"projects: {projects_path()} ({len(projects)})")
        for n, repo in sorted(projects.items()):
            print(f"  {n}: {repo}" + ("" if (repo / '.bosun' / 'project.toml').exists() else "  (no .bosun/project.toml)"))
            try:
                pcfg = load(repo) if repo.is_dir() else None
                lessons = pcfg.lessons if pcfg is not None else ""
                print(f"    lessons: {lessons or 'off'}")
                first = lessons not in stores  # a store several projects name is probed once, for the first
                if lessons and lessons in stores:
                    print(f"    lessons error: {stores[lessons]} names the same store; each project needs "
                          "its own")
                    ok = False
                if lessons:
                    stores.setdefault(lessons, n)
                if lessons and reg is not None and lessons.partition(":")[0] not in reg.names("Lessons"):
                    print(f"    lessons error: {no_store(lessons.partition(':')[0], reg, path)}")
                    ok = False
                elif lessons and first and reg is not None and (problem := lessons_problem(lessons, n, repo, pcfg)):
                    print(f"    lessons error: the store does not run: {problem}")
                    ok = False
                if pcfg is not None and reg is not None and cfg is not None:
                    print(f"    tiers: {tier_sources(reg, pcfg)}")
                if pcfg is not None:
                    for line in missing_checks(pcfg.checks + (pcfg.away_checks or ()), repo):
                        print(f"    warning: check `{line}` is not found on PATH; the away merge would fail it")
                if pcfg is not None and repo.is_dir() and (problem := prefix_check(n, repo, pcfg)):
                    print(f"    warning: {problem}")
                if pcfg is not None and reg is not None and cfg is not None:
                    ok &= doctor_project_orchestrator(reg, cfg, pcfg, repo, orch_requires)
                if pcfg is not None and repo.is_dir():
                    ok &= doctor_project_ready(n, repo, pcfg, reg)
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
    if problem := gh_problem():
        print(f"  warning: {problem}")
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
    if cfg.orchestrator in reg.names("Orchestrator") and repo.is_dir():
        try:
            ask = getattr(build_orchestrator(cfg, StateStore(), reg), "repo_problem", None)
            problem = ask(repo) if callable(ask) else None
        except (ConfigError, PortError) as e:
            problem = f"cannot ask the orchestrator about this repo: {getattr(e, 'reason', e)}"
        if problem:
            print(f"    orchestrator error: {problem}")
            ok = False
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


MACHINE_TIMEOUT = 120.0  # seconds one machine gets to answer all of doctor's questions


def machine_lines(reg: Registry, cfg: Config, harnesses: Mapping[str, Any],
                  timeout: float = MACHINE_TIMEOUT) -> list[str]:
    """`bosun doctor`'s lines for the machines the orchestrator can place lanes on (its optional
    `machines()`; [] for one without): per machine whether it answers, accepts lanes from this machine
    (`accept_lanes_from`) and has the programs a lane needs on its PATH. A machine that does not answer
    within `timeout` is a warning line; nothing here fails doctor."""
    if cfg.orchestrator not in reg.names("Orchestrator") or \
            not callable(getattr(reg.factory("Orchestrator", cfg.orchestrator), "machines", None)):
        return []
    try:
        orch = build_orchestrator(cfg, StateStore(), reg)
        names = list(orch.machines())
    except (ConfigError, PortError) as e:
        return [f"machines: cannot list them: {getattr(e, 'reason', e)}"]
    lines = [f"machines to place lanes on: {', '.join(names) or 'none'}"]
    programs = list(dict.fromkeys(["bosun", "git", *(p for h in harnesses.values() for p in optional(h, "requires"))]))
    # Every machine is asked at once, each by its own orchestrator, and all share one deadline: a stale
    # call to a machine that never answered then cannot meet another's, and doctor takes `timeout` at most.
    outs: dict[str, list[str]] = {name: [] for name in names}
    workers = []
    for name in names:
        try:
            own = build_orchestrator(cfg, StateStore(), reg)
        except ConfigError as e:
            outs[name].append(f"  {name}: warning: cannot ask: {e}")
            continue
        workers.append(threading.Thread(target=_machine_line, args=(outs[name], own, cfg.machine, name, programs),
                                        daemon=True))
        workers[-1].start()
    deadline = time.monotonic() + timeout
    for worker in workers:
        worker.join(max(0.0, deadline - time.monotonic()))
    lines += [out[0] if out else f"  {name}: warning: no answer within {timeout:g} s" for name, out in outs.items()]
    return lines


def _machine_line(out: list[str], orch: Any, home: str, machine: str, programs: list[str]) -> None:
    """Adds one line for `machine` to `out`: what it runs, or why a lane cannot be placed there."""
    try:
        shown, note = (orch.machine_status(machine) if callable(getattr(orch, "machine_status", None))
                       else ("answers", None))
        problem = machine_problem(machine, None, orch, home)
        if problem is None:
            missing = missing_programs(orch, machine, programs)
            problem = f"not on its PATH there: {', '.join(missing)}" if missing else None
    except PortError as e:
        out.append(f"  {machine}: warning: does not answer: {e.reason}")
        return
    problem = problem and problem.replace(f"cannot place the lane on {machine}: ", "")
    if problem or note:
        out.append(f"  {machine}: {shown}; warning: {problem or note}")
    else:
        out.append(f"  {machine}: {shown}; accepts lanes from {home}; programs on PATH: {', '.join(programs)}")


def register(sub: argparse._SubParsersAction) -> None:
    text = ("link bin/bosun into --bin-dir and each skill into ~/.agents/skills and the skill folders of "
            "the harnesses in use; "
            "replaces only links bosun made, and changes nothing when it refuses one")
    p = sub.add_parser("install", help=text, description=text)
    p.add_argument("--bin-dir", default="~/.local/bin", help="where bin/bosun is linked (default: %(default)s)")
    p.set_defaults(fn=cmd_install)

    p = sub.add_parser("doctor", help="show the configuration and what is missing")
    p.set_defaults(fn=cmd_doctor)

